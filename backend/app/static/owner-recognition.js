"use strict";

state.ownerRecognition = {
  status: null,
  imageDataUrl: null,
  busy: false,
  cameraStream: null,
  cameraFacingMode: "environment",
  result: null,
  selectedCandidate: null,
  intakeKey: null,
  mode: "raw",
  slab: {
    lookup: null,
    scan: null,
    selectedCatalogue: null,
    qrDetector: null,
    qrTimer: null,
    qrBusy: false,
    lastQrValue: null,
  },
  batch: {
    items: [],
    enabled: false,
    processing: false,
    paused: false,
    timer: null,
    previousFingerprint: null,
    lastAcceptedFingerprint: null,
    stableFrames: 0,
    presenceFrames: 0,
    absenceFrames: 0,
    awaitingRemoval: false,
    armed: false,
    previousBox: null,
    currentCorrectionId: null,
    searchTimer: null,
    latestResultId: null,
    statusTimer: null,
    flashTimer: null,
    lastAutoCaptureFingerprint: null,
    lastAutoCaptureAt: 0,
  },
};

function ownerScanMode() {
  return document.querySelector('input[name="owner-scan-mode"]:checked')?.value || "raw";
}

function ownerSlabMessage(text = "", kind = "") {
  const node = byId("owner-slab-lookup-message");
  if (!node) return;
  node.textContent = text;
  node.className = `owner-card-message${kind ? ` ${kind}` : ""}`;
}

function ownerSlabReset({keepInputs = false} = {}) {
  const slab = state.ownerRecognition.slab;
  window.clearTimeout(slab.qrTimer);
  slab.qrTimer = null;
  slab.qrBusy = false;
  slab.lastQrValue = null;
  slab.lookup = null;
  slab.scan = null;
  slab.selectedCatalogue = null;
  byId("owner-slab-evidence")?.classList.add("hidden");
  byId("owner-slab-evidence")?.replaceChildren();
  byId("owner-slab-search-results")?.replaceChildren();
  if (byId("owner-slab-search-input")) byId("owner-slab-search-input").value = "";
  ownerSlabMessage();
  if (!keepInputs) {
    if (byId("owner-slab-grader")) byId("owner-slab-grader").value = "PSA";
    if (byId("owner-slab-certificate")) byId("owner-slab-certificate").value = "";
  }
}

function ownerScanApplyMode() {
  const mode = ownerScanMode();
  state.ownerRecognition.mode = mode;
  const graded = mode === "graded";
  byId("owner-slab-tools")?.classList.toggle("hidden", !graded);
  byId("owner-batch-sheet")?.classList.toggle("hidden", graded);
  byId("owner-scan-camera-title").textContent = graded ? "Scan graded slab" : "Batch scan";
  byId("owner-scan-camera-hint").textContent = graded
    ? "Show the full slab · QR and label visible · avoid glare"
    : "Fill the frame · keep card flat · avoid glare";
  byId("owner-scan-upload-title").textContent = graded
    ? "Choose slab photo"
    : "Choose card photo";
  byId("owner-scan-upload-help").textContent = graded
    ? "Front label visible; back/QR can be scanned live"
    : "JPEG, PNG or WebP";
  byId("owner-scan-run-label").textContent = graded
    ? "Read slab label"
    : "Recognise card";
  byId("owner-scan-result-title").textContent = graded
    ? "Confirm the exact graded card"
    : "Confirm the exact card";
  byId("owner-scan-result-help").textContent = graded
    ? "Certificate and slab-label evidence narrow the search; you still confirm the canonical card."
    : "Compare the top match and alternatives before adding anything.";
  byId("owner-scan-open-camera").querySelector("strong").textContent = graded
    ? "Open slab / QR camera"
    : "Open live camera";
  byId("owner-scan-open-camera").querySelector("small").textContent = graded
    ? "QR-first, label OCR fallback"
    : "Recommended on mobile";
  if (state.ownerRecognition.status) {
    byId("owner-scan-open-camera").disabled =
      graded ? false : !state.ownerRecognition.status.configured;
    byId("owner-scan-run").disabled =
      !state.ownerRecognition.status.configured || !state.ownerRecognition.imageDataUrl;
  }

  if (graded) {
    state.ownerRecognition.batch.enabled = false;
    ownerBatchStopLoop();
  } else {
    ownerSlabStopQrLoop();
  }
  ownerScanRenderEmpty();
}

// Slab labels: an official QR link (ACE, newer PSA) or the label's printed
// barcode of the certificate number (PSA: Code 128 / Code 39). Free, on the
// phone; the photo is only read when neither is found.
const SLAB_CODE_FORMATS = ["qr_code", "code_128", "code_39"];

// The code that names a certificate: an official link first, then a digits-only label barcode.
function ownerSlabPickCode(codes) {
  const found = (codes || []).filter((code) => code?.rawValue);
  const link = found.find((code) => /^https?:\/\//i.test(String(code.rawValue).trim()));
  if (link) return {raw: String(link.rawValue).trim(), format: link.format || "qr_code"};
  const digits = found.find((code) => /^[0-9\s-]{4,20}$/.test(String(code.rawValue).trim()));
  return digits ? {raw: String(digits.rawValue).trim(), format: digits.format || null} : null;
}

async function ownerSlabEnsureQrDetector() {
  const slab = state.ownerRecognition.slab;
  if (slab.qrDetector) return slab.qrDetector;
  if (!("BarcodeDetector" in globalThis)) {
    // iPhone Safari: the self-hosted pure-JS reader, loaded only now (slab-barcode-fallback.js).
    slab.qrDetector = (await globalThis.DropRateSlabBarcode?.fallbackDetector?.()) || null;
    return slab.qrDetector;
  }
  try {
    let formats = SLAB_CODE_FORMATS;
    if (typeof BarcodeDetector.getSupportedFormats === "function") {
      const supported = await BarcodeDetector.getSupportedFormats();
      formats = SLAB_CODE_FORMATS.filter((format) => supported.includes(format));
      if (!formats.length) return null;
    }
    slab.qrDetector = new BarcodeDetector({formats});
    return slab.qrDetector;
  } catch (_error) {
    return null;
  }
}

async function ownerSlabDetectQr(source) {
  const detector = await ownerSlabEnsureQrDetector();
  if (!detector || !source) return null;
  try {
    return ownerSlabPickCode(await detector.detect(source));
  } catch (_error) {
    return null;
  }
}

function ownerSlabStopQrLoop() {
  const slab = state.ownerRecognition.slab;
  window.clearTimeout(slab.qrTimer);
  slab.qrTimer = null;
  slab.qrBusy = false;
}

async function ownerSlabResolveQr(rawValue) {
  // A detected code ({raw, format}) or a plain string (older callers).
  const code = rawValue && typeof rawValue === "object" ? rawValue : {raw: rawValue, format: null};
  const raw = String(code.raw || "").trim();
  const slab = state.ownerRecognition.slab;
  if (!raw || slab.qrBusy || raw === slab.lastQrValue) return false;
  slab.qrBusy = true;
  slab.lastQrValue = raw;
  try {
    const parsed = await apiRequest("/api/v1/grading-certificates/qr/resolve", {
      method: "POST",
      body: JSON.stringify({
        qr_value: raw,
        grader_hint: /^https?:\/\//i.test(raw)
          ? null
          : (byId("owner-slab-grader").value || null),
        code_format: code.format || null,
      }),
    });
    byId("owner-slab-grader").value = parsed.provider;
    byId("owner-slab-certificate").value = parsed.certificate_number;
    ownerSlabMessage(
      `${parsed.provider} ${parsed.source === "LABEL_BARCODE_WITH_GRADER_HINT" ? "barcode" : "QR"} read · certificate ${parsed.certificate_number}. Verifying…`,
      "success"
    );
    const verified = await ownerSlabLookupCertificate({fromQr: true});
    return Boolean(verified);
  } catch (error) {
    ownerSlabMessage(error.message, "error");
    return false;
  } finally {
    slab.qrBusy = false;
  }
}

function ownerSlabStartQrLoop() {
  ownerSlabStopQrLoop();
  const slab = state.ownerRecognition.slab;
  const tick = async () => {
    if (
      ownerScanMode() !== "graded"
      || !state.ownerRecognition.cameraStream
      || document.visibilityState === "hidden"
    ) {
      slab.qrTimer = null;
      return;
    }
    const video = byId("owner-scan-video");
    if (video?.readyState >= 2 && !slab.qrBusy) {
      const raw = await ownerSlabDetectQr(video);
      if (raw) {
        const complete = await ownerSlabResolveQr(raw);
        if (complete) {
          ownerScanStopCamera();
          return;
        }
        ownerBatchSetCameraState("QR read · capture full slab to read the label");
      }
    }
    slab.qrTimer = window.setTimeout(tick, 450);
  };
  slab.qrTimer = window.setTimeout(tick, 250);
}

function ownerSlabEvidenceValues(data) {
  const provider = data?.provider_result || data || {};
  const observation = data?.observation || {};
  return {
    provider: data?.normalized_provider || provider.provider || observation.grader || byId("owner-slab-grader")?.value || "",
    certificate: data?.normalized_certificate || provider.certificate_number || observation.certificate_number || byId("owner-slab-certificate")?.value || "",
    status: provider.status || data?.provider_error || "LABEL_READ_ONLY",
    grade: Object.prototype.hasOwnProperty.call(data || {}, "normalized_grade") ? data.normalized_grade || ""
      : provider.display_grade ?? provider.grade ?? observation.grade ?? "",
    name: provider.subject || observation.card_name || "",
    number: provider.card_number || observation.card_number || "",
    setName: provider.set_brand || observation.set_name || "",
    language: provider.language_printing || observation.language || "",
    searchSeed: data?.catalogue_search_seed || provider.card_number || observation.card_number || provider.subject || observation.card_name || "",
    verified: Boolean(provider.verified),
    conflicts: data?.conflicts || [],
    verificationUrl: provider.verification_url || "",
  };
}

function ownerSlabRenderEvidence(data) {
  const values = ownerSlabEvidenceValues(data);
  const node = byId("owner-slab-evidence");
  node.replaceChildren();

  const summary = document.createElement("div");
  summary.className = "owner-slab-evidence-summary";
  const status = document.createElement("strong");
  status.textContent = values.verified ? "Provider verified" : "Verification / review required";
  const meta = document.createElement("span");
  meta.textContent = [
    values.provider,
    values.certificate ? `Cert ${values.certificate}` : null,
    values.grade ? `Grade ${values.grade}` : null,
  ].filter(Boolean).join(" · ");
  summary.append(status, meta);

  const details = document.createElement("div");
  details.className = "owner-slab-evidence-grid";
  [
    ["Card", values.name],
    ["Number", values.number],
    ["Set", values.setName],
    ["Language", values.language],
    ["Status", String(values.status || "").replaceAll("_", " ")],
  ].forEach(([labelText, valueText]) => {
    const box = document.createElement("div");
    const label = document.createElement("span");
    label.textContent = labelText;
    const value = document.createElement("strong");
    value.textContent = valueText || "—";
    box.append(label, value);
    details.append(box);
  });

  node.append(summary, details);
  if (values.conflicts.length) {
    const warning = document.createElement("p");
    warning.className = "owner-slab-conflict";
    warning.textContent = `Provider/label conflict: ${values.conflicts.join(", ").replaceAll("_", " ")}. Do not add this slab until reviewed.`;
    node.append(warning);
  }
  if (values.verificationUrl) {
    const link = document.createElement("a");
    link.href = values.verificationUrl;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = "Open official verification";
    node.append(link);
  }
  node.classList.remove("hidden");

  if (values.provider && ["PSA","ACE","CGC","BGS","BVG","BCCG"].includes(values.provider)) {
    byId("owner-slab-grader").value = values.provider;
  }
  if (values.certificate) byId("owner-slab-certificate").value = values.certificate;
  if (values.searchSeed) {
    byId("owner-slab-search-input").value = values.searchSeed;
  }
  return values;
}

async function ownerSlabLookupCertificate({fromQr = false} = {}) {
  const grader = byId("owner-slab-grader").value;
  const certificate = byId("owner-slab-certificate").value.trim();
  if (!certificate) {
    ownerSlabMessage("Enter or scan a certificate number.", "error");
    return false;
  }
  ownerSlabMessage(`Checking ${grader} certificate…`);
  try {
    const data = await apiRequest("/api/v1/grading-certificates/lookup", {
      method: "POST",
      body: JSON.stringify({grader, certificate_number: certificate}),
    });
    state.ownerRecognition.slab.lookup = data;
    const values = ownerSlabRenderEvidence(data);
    if (values.searchSeed.length >= 2) {
      await ownerSlabSearchCards(values.searchSeed);
      ownerSlabMessage(
        data.verified
          ? "Certificate verified. Confirm the exact Drop Rate catalogue card."
          : "Certificate route found. Confirm the card manually before inventory.",
        data.verified ? "success" : ""
      );
      return true;
    }
    ownerSlabMessage(
      fromQr
        ? "QR read successfully. Capture the full slab so Drop Rate can read the label and find the card."
        : "Certificate route is ready. Search the exact card number/name to continue.",
      ""
    );
    return false;
  } catch (error) {
    const missingPsa = grader === "PSA" && /not configured/i.test(error.message || "");
    ownerSlabMessage(
      missingPsa
        ? "PSA QR/cert was read, but the PSA API token is not configured yet. Capture the full slab to read the label, or search the card manually."
        : error.message,
      missingPsa ? "" : "error"
    );
    return false;
  }
}

function ownerSlabSearchResultCard(row) {
  const card = document.createElement("button");
  card.type = "button";
  card.className = "owner-batch-search-result";
  const imageWrap = document.createElement("div");
  imageWrap.className = "owner-batch-search-image";
  if (row.image_url) {
    const image = document.createElement("img");
    image.src = row.image_url;
    image.alt = safeText(row.name, "Trading card");
    image.loading = "lazy";
    imageWrap.append(image);
  } else {
    imageWrap.textContent = safeText(row.game, "DR").slice(0, 3).toUpperCase();
  }
  const copy = document.createElement("div");
  const name = document.createElement("strong");
  name.textContent = safeText(row.name);
  const meta = document.createElement("span");
  meta.textContent = [
    row.game,row.set_name,row.card_number,row.variant,row.rarity,row.language,
  ].filter(Boolean).join(" · ");
  const value = document.createElement("small");
  value.textContent = row.market_value_minor == null
    ? "Value unavailable"
    : `Value: ${formatMoney(row.market_value_minor)}`;
  copy.append(name, meta, value);
  const choose = document.createElement("em");
  choose.textContent = "Confirm";
  card.append(imageWrap, copy, choose);
  card.addEventListener("click", () => ownerSlabChooseCatalogue(row));
  return card;
}

async function ownerSlabSearchCards(query) {
  const q = String(query || "").trim();
  if (q.length < 2) {
    ownerSlabMessage("Search needs at least 2 characters.", "error");
    return;
  }
  const results = byId("owner-slab-search-results");
  results.replaceChildren();
  ownerSlabMessage("Searching Drop Rate catalogue…");
  try {
    const params = new URLSearchParams({q, limit: "20"});
    const data = await apiRequest(`/api/v1/owner/catalogue-search?${params.toString()}`);
    const items = data.items || [];
    items.forEach((row) => results.append(ownerSlabSearchResultCard(row)));
    ownerSlabMessage(
      items.length
        ? "Choose the exact card/printing that matches the slab."
        : "No matching cards found. Try the exact collector/card number.",
      items.length ? "" : "error"
    );
  } catch (error) {
    ownerSlabMessage(error.message, "error");
  }
}

function ownerSlabChooseCatalogue(row) {
  const evidence = ownerSlabEvidenceValues(
    state.ownerRecognition.slab.scan || state.ownerRecognition.slab.lookup || {}
  );
  if (evidence.conflicts.length) {
    ownerSlabMessage("Resolve the provider/label conflict before adding this slab.", "error");
    return;
  }
  state.ownerRecognition.slab.selectedCatalogue = row;
  state.ownerRecognition.selectedCandidate = {
    catalogue_id: row.id,
    image_url: row.image_url,
    score: null,
    manual_search: true,
    candidate_snapshot: {
      game: row.game,
      name: row.name,
      set_name: row.set_name,
      card_number: row.card_number,
      variant: row.variant,
      rarity: row.rarity,
      language: row.language,
    },
  };
  state.ownerRecognition.intakeKey = crypto.randomUUID();
  ownerScanRenderSelected(state.ownerRecognition.selectedCandidate);

  document.querySelector('input[name="owner-scan-state"][value="graded"]').checked = true;
  byId("owner-scan-grading-company").value = evidence.provider || byId("owner-slab-grader").value;
  byId("owner-scan-grade").value = evidence.grade || "";
  byId("owner-scan-certificate").value = evidence.certificate || byId("owner-slab-certificate").value.trim();
  byId("owner-scan-language").value = evidence.language || row.language || "";
  ownerScanUpdatePhysicalState();

  byId("owner-scan-intake-panel").classList.remove("hidden");
  byId("owner-scan-success").classList.add("hidden");
  ownerScanIntakeMessage(
    evidence.verified
      ? "Provider evidence verified. Confirm the physical details and add as DRAFT."
      : "Card selected. Provider verification is incomplete, so this will remain pending Drop Rate review."
  );
  ownerScanMessage("Graded card selected. Review the slab details before adding it.", "success");
  byId("owner-scan-intake-panel").scrollIntoView({behavior: "smooth", block: "start"});
}

async function ownerSlabScanPhoto() {
  if (!state.ownerRecognition.imageDataUrl || state.ownerRecognition.busy) return;
  state.ownerRecognition.busy = true;
  byId("owner-scan-run").disabled = true;
  byId("owner-scan-clear").disabled = true;
  ownerScanMessage("Reading slab label and checking certificate evidence…");

  const result = byId("owner-scan-result");
  const loading = document.createElement("div");
  loading.className = "owner-scan-empty";
  loading.innerHTML = "<span>◌</span><strong>Reading graded slab…</strong><small>Looking for grader, certificate, grade and exact card identity on the label.</small>";
  result.replaceChildren(loading);

  try {
    const data = await apiRequest("/api/v1/grading-certificates/scan", {
      method: "POST",
      body: JSON.stringify({image_data_url: state.ownerRecognition.imageDataUrl}),
    });
    state.ownerRecognition.slab.scan = data;
    const values = ownerSlabRenderEvidence(data);
    if (values.provider && values.provider !== "Unknown") byId("owner-slab-grader").value = values.provider;
    if (values.certificate) byId("owner-slab-certificate").value = values.certificate;

    const summary = document.createElement("div");
    summary.className = `owner-scan-decision ${values.verified ? "exact_candidate" : "needs_review"}`;
    const title = document.createElement("strong");
    title.textContent = values.verified ? "Certificate verified" : "Slab label read · review required";
    const detail = document.createElement("span");
    detail.textContent = values.conflicts.length
      ? "The slab label conflicts with provider evidence. Do not add until reviewed."
      : "Use the certificate/label evidence below to confirm the exact canonical card.";
    summary.append(title, detail);
    result.replaceChildren(summary);

    const evidenceClone = byId("owner-slab-evidence").cloneNode(true);
    evidenceClone.removeAttribute("id");
    evidenceClone.classList.remove("hidden");
    result.append(evidenceClone);

    if (values.searchSeed.length >= 2 && !values.conflicts.length) {
      byId("owner-slab-search-input").value = values.searchSeed;
      await ownerSlabSearchCards(values.searchSeed);
    }
    ownerScanMessage(
      values.conflicts.length
        ? "Slab evidence conflict detected. This scan is blocked for review."
        : "Slab evidence read. Confirm the exact catalogue card before adding anything.",
      values.conflicts.length ? "error" : (values.verified ? "success" : "")
    );
  } catch (error) {
    ownerScanRenderEmpty();
    ownerScanMessage(error.message, "error");
  } finally {
    state.ownerRecognition.busy = false;
    byId("owner-scan-clear").disabled = !state.ownerRecognition.imageDataUrl;
    byId("owner-scan-run").disabled =
      !state.ownerRecognition.status?.configured || !state.ownerRecognition.imageDataUrl;
  }
}


function ownerScanMessage(text = "", kind = "") {
  const node = byId("owner-scan-message");
  if (!node) return;
  node.textContent = text;
  node.className = `owner-card-message${kind ? ` ${kind}` : ""}`;
}

function ownerScanIntakeMessage(text = "", kind = "") {
  const node = byId("owner-scan-intake-message");
  if (!node) return;
  node.textContent = text;
  node.className = `owner-card-message${kind ? ` ${kind}` : ""}`;
}

function ownerScanPercent(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  return `${(Number(value) * 100).toFixed(1)}%`;
}

function ownerScanDecisionLabel(value) {
  return {
    EXACT_CANDIDATE: "Exact candidate",
    NEEDS_REVIEW: "Review required",
    NO_MATCH: "No exact match",
    FAILED: "Recognition failed",
  }[value] || safeText(value, "Pending");
}

async function ownerScanLoadCandidateImage(image, runId, candidateId) {
  if (!image || !runId || !candidateId || !state.session?.access_token) return;
  try {
    let response = await fetch(
      `/api/v1/recognition/runs/${runId}/candidates/${candidateId}/image`,
      {
        headers: {Authorization: `Bearer ${state.session.access_token}`},
        cache: "no-store",
      }
    );
    if (response.status === 401) {
      const token = await refreshSession();
      response = await fetch(
        `/api/v1/recognition/runs/${runId}/candidates/${candidateId}/image`,
        {headers: {Authorization: `Bearer ${token}`}, cache: "no-store"}
      );
    }
    if (!response.ok) throw new Error("image unavailable");
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    image.addEventListener("load", () => URL.revokeObjectURL(url), {once: true});
    image.src = url;
  } catch (_error) {
    image.closest(".owner-scan-candidate-image")?.classList.add("image-missing");
  }
}

function ownerScanStopCamera({hide = true} = {}) {
  ownerBatchStopLoop();
  ownerSlabStopQrLoop();
  const batch = state.ownerRecognition.batch;
  window.clearTimeout(batch.statusTimer);
  window.clearTimeout(batch.flashTimer);
  document.querySelector(".owner-scan-card-guide")?.classList.remove("scan-ok", "scan-review");
  document.body.classList.remove("owner-batch-camera-open");
  batch.enabled = false;
  if (state.ownerRecognition.cameraStream) {
    state.ownerRecognition.cameraStream.getTracks().forEach((track) => {
      try { track.stop(); } catch (_error) {}
    });
  }
  state.ownerRecognition.cameraStream = null;
  const video = byId("owner-scan-video");
  if (video) video.srcObject = null;
  if (hide) {
    byId("owner-scan-camera-stage")?.classList.add("hidden");
    byId("owner-scan-open-camera")?.classList.remove("hidden");
  }
}

function ownerSharedScanner() {
  if (!window.dropRateScanner || !window.dropRateScanner.active()) {
      window.dropRateScanner?.destroy();
      window.dropRateScanner = new window.DropRateScanner.Scanner({
        role: "seller", session: () => state.session,
        // Scanner owns account-bound refresh; do not retry a stale request using a new login.
        request: (path, options) => apiRequest(path, options, false),
        // 8 Dec 2026: apiRequest can read an event-stream answer (the early sheet, founder and test accounts).
        streams: typeof apiRequest === "function" && apiRequest.supportsStreams === true,
        // Task 17c: how many photos to read at once, and whether to show a quick match.
        scanSettings: () => apiRequest("/api/v1/recognition/status", {}, false),
        // 8 Dec 2026: founders see a marker when those settings fail to load (the scanner then runs on defaults).
        founder: () => Boolean(window.DropRateQuickSell?.isFounder?.()),
        // Plan 17 WP-E: one refresh at a time for the whole page. A second
        // refresh of the same token (scanner + portal) revokes the session.
        refreshSession: async token => {
          const refreshed = await window.PullTheoryHubSession.refresh(() => authRequest("/token?grant_type=refresh_token", {
            method: "POST", body: JSON.stringify({refresh_token: token}),
          }));
          return refreshed?.access_token ? refreshed : state.session;
        },
        saveSession: session => saveSession(session),
        // 24-G: the card just added is first in the collection and on Home.
        afterSave: () => Promise.all([loadOwnerOverview(),
          window.DropRateCollection?.showNewestAfterAdd ? window.DropRateCollection.showNewestAfterAdd() : loadOwnerInventory()]),
        viewInventory: () => activateOwnerView("inventory"),
        openBooks: options => window.DropRateBooks?.open(options) ?? false,
        onClose: () => {
          // Closing the mobile modal must not expose the legacy photo-upload page.
          // Do not redirect if another tab already closed this scanner.
          if (window.matchMedia?.("(max-width: 900px)")?.matches
              && !byId("owner-view-scan")?.classList.contains("hidden")) {
            activateOwnerView("overview", true);
          }
        },
      });
    }
  return window.dropRateScanner;
}

async function ownerScanStartCamera(facingMode = "environment") {
  if (window.DropRateScanner) {
    ownerScanStopCamera();
    ownerSharedScanner();
    // A tab click always opens the LIVE view even when previous scans still
    // await review. They stay safely queued for Next / Review, not discarded.
    const mode = window.matchMedia?.("(max-width: 900px)")?.matches
      ? window.dropRateScanner.mode : ownerScanMode().toUpperCase();
    await window.dropRateScanner.open(mode, {preferCamera: true});
    return;
  }
  if (window.matchMedia?.("(max-width: 900px)")?.matches) {
    throw new Error("Live scanner is temporarily unavailable. Reload the page and try again.");
  }
  if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
    throw new Error("Live camera is not supported in this browser. Upload a photo instead.");
  }
  ownerScanStopCamera({hide: false});
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: false,
    video: {
      facingMode: {ideal: facingMode},
      width: {ideal: 1920},
      height: {ideal: 1080},
    },
  });
  state.ownerRecognition.cameraStream = stream;
  state.ownerRecognition.cameraFacingMode = facingMode;
  const video = byId("owner-scan-video");
  video.srcObject = stream;
  await video.play();
  byId("owner-scan-camera-stage").classList.remove("hidden");
  byId("owner-scan-open-camera").classList.add("hidden");
  if (ownerScanMode() === "raw" && ownerBatchIsMobile()) {
    state.ownerRecognition.batch.enabled = true;
    state.ownerRecognition.batch.paused = false;
    document.body.classList.add("owner-batch-camera-open");
    ownerBatchStartLoop();
    ownerBatchRender();
    ownerBatchSetCameraState("Auto-scan on · tap Capture now any time");
  } else if (ownerScanMode() === "graded") {
    state.ownerRecognition.batch.enabled = false;
    ownerBatchSetCameraState("QR scan ready · capture the slab if no QR is detected");
    ownerSlabStartQrLoop();
  }
  ownerScanMessage(
    facingMode === "environment"
      ? "Rear camera ready. Fill the guide with the whole card."
      : "Front camera ready. Rear camera usually gives better recognition."
  );
}

function ownerScanCrop(videoWidth, videoHeight) {
  const ratio = 5 / 7;
  let height = videoHeight * 0.88;
  let width = height * ratio;
  const maxWidth = videoWidth * 0.88;
  if (width > maxWidth) {
    width = maxWidth;
    height = width / ratio;
  }
  return {
    sx: Math.max(0, (videoWidth - width) / 2),
    sy: Math.max(0, (videoHeight - height) / 2),
    sw: Math.max(1, width),
    sh: Math.max(1, height),
  };
}

/* On-phone photo check (scanner-flow.js) for a chosen photo on this page.
   Advice only: the seller can still run the scan, and the scan row then
   records that the photo was used anyway. The photo itself is not changed. */
async function ownerScanCheckPhoto(dataUrl) {
  state.ownerRecognition.captureQuality = null;
  const checks = window.DropRateScanner;
  if (!checks?.prepareCardShot || ownerScanMode() !== "raw") return;
  try {
    const image = new Image();
    image.src = dataUrl;
    await image.decode();
    if (state.ownerRecognition.imageDataUrl !== dataUrl) return;
    const shot = checks.prepareCardShot(image, {sx: 0, sy: 0, sw: image.naturalWidth, sh: image.naturalHeight},
      {mode: "RAW", upload: true});
    if (!shot.checked) return;
    const refusals = shot.quality.ok ? {} : {[shot.quality.reason]: 1};
    state.ownerRecognition.captureQuality = {...checks.captureQualityRecord(shot, refusals, !shot.quality.ok), straightened: false};
    if (!shot.quality.ok) ownerScanMessage(`${shot.quality.hint} Choose another photo, or run the scan anyway.`, "error");
  } catch (_error) { /* Checks are advice only. */ }
}

function ownerScanSetImage(dataUrl, name, meta) {
  state.ownerRecognition.imageDataUrl = dataUrl;
  state.ownerRecognition.captureQuality = null;
  state.ownerRecognition.result = null;
  state.ownerRecognition.selectedCandidate = null;
  state.ownerRecognition.intakeKey = null;
  byId("owner-scan-preview").src = dataUrl;
  byId("owner-scan-file-name").textContent = name;
  byId("owner-scan-file-meta").textContent = meta;
  byId("owner-scan-preview-wrap").classList.remove("hidden");
  byId("owner-scan-run").disabled = !state.ownerRecognition.status?.configured;
  byId("owner-scan-clear").disabled = false;
  byId("owner-scan-intake-panel").classList.add("hidden");
  byId("owner-scan-success").classList.add("hidden");
}

async function ownerScanCapture() {
  if (state.ownerRecognition.busy) return;
  const video = byId("owner-scan-video");
  if (!state.ownerRecognition.cameraStream || !video.videoWidth || !video.videoHeight) {
    ownerScanMessage("Camera is still starting. Try again in a moment.", "error");
    return;
  }

  try {
    if (ownerScanMode() === "graded") {
      const qrValue = await ownerSlabDetectQr(video);
      if (qrValue) {
        await ownerSlabResolveQr(qrValue);
      }
    }
    const crop = ownerScanCrop(video.videoWidth, video.videoHeight);
    const maxOutput = 1800;
    const scale = Math.min(1, maxOutput / Math.max(crop.sw, crop.sh));
    const width = Math.max(400, Math.round(crop.sw * scale));
    const height = Math.max(560, Math.round(crop.sh * scale));
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const context = canvas.getContext("2d", {alpha: false});
    if (!context) throw new Error("Camera capture is unavailable in this browser.");
    context.drawImage(
      video,
      crop.sx,
      crop.sy,
      crop.sw,
      crop.sh,
      0,
      0,
      width,
      height
    );
    const dataUrl = canvas.toDataURL("image/jpeg", 0.9);
    const approxBytes = Math.max(0, Math.floor((dataUrl.length - dataUrl.indexOf(",") - 1) * 0.75));
    ownerScanSetImage(
      dataUrl,
      "Live camera capture",
      `JPEG · ${width}×${height} · ~${(approxBytes / 1_000_000).toFixed(2)} MB`
    );
    ownerScanStopCamera();
    await ownerScanRun();
  } catch (error) {
    ownerScanMessage(error.message || "Card capture failed.", "error");
  }
}

function ownerScanHandleFile(event) {
  const file = event.target.files?.[0];
  if (!file) return;
  const allowed = new Set(["image/jpeg", "image/png", "image/webp"]);
  const maxBytes = Number(state.ownerRecognition.status?.max_image_bytes || 8_000_000);
  if (!allowed.has(file.type)) {
    ownerScanMessage("Use a JPEG, PNG or WebP card photo.", "error");
    event.target.value = "";
    return;
  }
  if (file.size > maxBytes) {
    ownerScanMessage(`Image is too large. Maximum is ${(maxBytes / 1_000_000).toFixed(1)} MB.`, "error");
    event.target.value = "";
    return;
  }
  const reader = new FileReader();
  reader.onload = async () => {
    ownerScanSetImage(
      String(reader.result || ""),
      file.name || (ownerScanMode() === "graded" ? "Slab photo" : "Card photo"),
      `${file.type.replace("image/", "").toUpperCase()} · ${(file.size / 1_000_000).toFixed(2)} MB`
    );
    if (ownerScanMode() === "graded") {
      const preview = byId("owner-scan-preview");
      try { if (typeof preview.decode === "function") await preview.decode(); } catch (_error) {}
      const qrValue = await ownerSlabDetectQr(preview);
      if (qrValue) await ownerSlabResolveQr(qrValue);
    }
    ownerScanMessage();
    await ownerScanCheckPhoto(String(reader.result || ""));
  };
  reader.onerror = () => ownerScanMessage("The card photo could not be read.", "error");
  reader.readAsDataURL(file);
}

function ownerScanClear({keepMessage = false} = {}) {
  ownerScanStopCamera();
  ownerSlabReset({keepInputs: ownerScanMode() === "graded"});
  state.ownerRecognition.imageDataUrl = null;
  state.ownerRecognition.captureQuality = null;
  state.ownerRecognition.result = null;
  state.ownerRecognition.selectedCandidate = null;
  state.ownerRecognition.intakeKey = null;
  byId("owner-scan-file").value = "";
  byId("owner-scan-preview").removeAttribute("src");
  byId("owner-scan-preview-wrap").classList.add("hidden");
  byId("owner-scan-run").disabled = true;
  byId("owner-scan-clear").disabled = true;
  byId("owner-scan-intake-panel").classList.add("hidden");
  byId("owner-scan-success").classList.add("hidden");
  ownerScanRenderEmpty();
  if (!keepMessage) ownerScanMessage();
  ownerScanIntakeMessage();
}

function ownerScanRenderEmpty() {
  const result = byId("owner-scan-result");
  if (!result) return;
  const empty = document.createElement("div");
  empty.className = "owner-scan-empty";
  const icon = document.createElement("span");
  icon.textContent = "◎";
  const title = document.createElement("strong");
  title.textContent = "No scan yet";
  const copy = document.createElement("small");
  copy.textContent = ownerScanMode() === "graded"
    ? "QR, certificate and slab-label evidence will appear here."
    : "Your recognition result and evidence will appear here.";
  empty.append(icon, title, copy);
  result.replaceChildren(empty);
}


function ownerScanCanMaterializeCandidate(candidate) {
  if (!candidate || candidate.catalogue_id || candidate.hard_rejected) return false;
  if (candidate.source_kind !== "PROVIDER") return false;
  if (!candidate.provider || !candidate.provider_id || !candidate.provider_language) return false;
  const signals = candidate.signals || {};
  return Number(candidate.score || 0) >= Number(state.ownerRecognition.status?.exact_threshold ?? 0.82)
    && Number(signals?.card_number?.match || 0) >= 0.99
    && !signals?.card_number?.ocr_conflict
    && Number(signals?.provider?.match || 0) >= 0.90
    && Number(signals?.language?.match || 0) >= 0.99;
}

async function ownerScanMaterializeCandidate(run, candidate) {
  if (!run?.id || !candidate?.id || !ownerScanCanMaterializeCandidate(candidate)) return;
  ownerScanMessage("Adding this new printing to Drop Rate for review…");
  const buttons = document.querySelectorAll(".owner-scan-confirm-button");
  buttons.forEach((button) => { button.disabled = true; });
  try {
    const data = await apiRequest(
      `/api/v1/recognition/runs/${run.id}/candidates/${candidate.id}/materialize`,
      {method: "POST"}
    );
    state.ownerRecognition.result = data;
    const updated = (data.candidates || []).find((item) => item.id === candidate.id);
    if (!updated?.catalogue_id) {
      throw new Error("The new card was not linked to the Drop Rate catalogue.");
    }
    ownerScanRenderResult(data);
    ownerScanMessage(
      "New card linked as review-gated catalogue data. Confirm it once more to add your physical copy.",
      "success"
    );
    await ownerScanConfirmCandidate(data.run || run, updated);
  } catch (error) {
    ownerScanMessage(error.message || "This new card could not be linked safely.", "error");
    ownerScanRenderResult(state.ownerRecognition.result || {run, candidates: [candidate]});
  }
}

function ownerScanCandidateCard(candidate, run, index) {
  const snapshot = candidate.candidate_snapshot || {};
  const card = document.createElement("article");
  card.className = "owner-scan-candidate";

  const imageWrap = document.createElement("div");
  imageWrap.className = "owner-scan-candidate-image";
  const image = document.createElement("img");
  image.alt = [snapshot.name, snapshot.card_number, snapshot.language].filter(Boolean).join(" · ") || "Candidate card";
  image.loading = "lazy";
  imageWrap.append(image);
  if (candidate.id && run.id) ownerScanLoadCandidateImage(image, run.id, candidate.id);

  const body = document.createElement("div");
  body.className = "owner-scan-candidate-body";
  const rank = document.createElement("span");
  rank.className = "owner-scan-rank";
  rank.textContent = index === 0 ? "Top candidate" : `Candidate ${index + 1}`;
  const title = document.createElement("strong");
  title.textContent = snapshot.name || "Candidate";
  const meta = document.createElement("small");
  meta.textContent = [
    snapshot.game,
    snapshot.set_name,
    snapshot.card_number || snapshot.base_card_id,
    snapshot.variant,
    snapshot.rarity,
    snapshot.language,
  ].filter(Boolean).join(" · ");

  const evidence = document.createElement("div");
  evidence.className = "owner-scan-evidence-grid";
  for (const [labelText, valueText] of [
    ["Identity", ownerScanPercent(candidate.score)],
    ["Printing", ownerScanPercent(candidate?.signals?.printing_confidence?.match)],
    [candidate.pricing_status === "REFERENCE_ESTIMATE" ? "Guide (GBP)" : "Market (GBP)", candidate.market_value_minor == null ? "—" : formatMoney(candidate.market_value_minor)],
  ]) {
    const box = document.createElement("div");
    const label = document.createElement("span");
    label.textContent = labelText;
    const value = document.createElement("strong");
    value.textContent = valueText;
    box.append(label, value);
    evidence.append(box);
  }

  const button = document.createElement("button");
  button.type = "button";
  button.className = "owner-scan-confirm-button";
  const canMaterialize = ownerScanCanMaterializeCandidate(candidate);
  button.disabled = candidate.hard_rejected || (!candidate.catalogue_id && !canMaterialize);
  if (candidate.catalogue_id) {
    button.textContent = candidate.hard_rejected ? "Rejected by evidence" : "This is my card";
    if (!button.disabled) {
      button.addEventListener("click", () => ownerScanConfirmCandidate(run, candidate));
      // Owner decision 28 Nov: Scan -> Capture -> Sell, three taps. Sell
      // confirms this match and lists it with Near Mint, the match's language,
      // its market price and "I'll post it"; "This is my card" still opens the
      // details form for anyone who wants to change them first.
      if (ownerScanMode() !== "graded") {
        const sell = document.createElement("button");
        sell.type = "button";
        sell.className = "owner-scan-sell-button";
        sell.textContent = "Sell";
        sell.addEventListener("click", () => ownerScanQuickSell(run, candidate, sell));
        body.append(sell);
        button.textContent = "This is my card · edit details";
      }
    }
  } else if (canMaterialize) {
    button.textContent = "This is my card · add to Drop Rate";
    button.addEventListener("click", () => ownerScanMaterializeCandidate(run, candidate));
  } else {
    button.textContent = "Needs Drop Rate review";
  }

  body.prepend(rank, title, meta, evidence);
  body.append(button);
  card.append(imageWrap, body);
  return card;
}

async function ownerScanQuickSell(run, candidate, sellButton) {
  if (sellButton) sellButton.disabled = true;
  try {
    const confirmed = await ownerScanConfirmCandidate(run, candidate);
    if (!confirmed) return;
    const form = byId("owner-scan-intake-form");
    const submitter = byId("owner-scan-add-sell");
    if (!byId("owner-scan-price")?.value) {
      ownerScanIntakeMessage("No market price yet: enter a price, then tap Add and sell.", "error");
      byId("owner-scan-price")?.focus();
      return;
    }
    if (typeof form.requestSubmit === "function") form.requestSubmit(submitter);
    else submitter.click();
  } finally {
    if (sellButton) sellButton.disabled = false;
  }
}

function ownerScanRenderResult(data) {
  state.ownerRecognition.result = data;
  const result = byId("owner-scan-result");
  result.replaceChildren();

  const run = data.run || {};
  const summary = document.createElement("div");
  summary.className = `owner-scan-decision ${String(run.decision || run.status || "").toLowerCase()}`;
  const label = document.createElement("strong");
  label.textContent = ownerScanDecisionLabel(run.decision || run.status);
  const detail = document.createElement("span");
  detail.textContent = run.decision === "EXACT_CANDIDATE"
    ? "One printing leads the evidence. Check it visually before confirming."
    : "The engine will not choose silently. Compare the candidates and confirm the exact printing yourself.";
  summary.append(label, detail);
  result.append(summary);

  const candidates = (data.candidates || [])
    .filter((candidate) => !candidate.hard_rejected)
    .sort((a, b) => Number(a.rank ?? 9999) - Number(b.rank ?? 9999))
    .filter((candidate) => candidate.catalogue_id || candidate.source_kind === "PROVIDER")
    .slice(0, 5);

  if (!candidates.length) {
    const empty = document.createElement("div");
    empty.className = "owner-scan-empty";
    const title = document.createElement("strong");
    title.textContent = "No confirmable catalogue match";
    const copy = document.createElement("small");
    copy.textContent = "No safe canonical or provider-backed candidate was found. Try another photo; if the card is new, Drop Rate will only onboard it when exact provider evidence is available.";
    empty.append(title, copy);
    result.append(empty);
  } else {
    const list = document.createElement("div");
    list.className = "owner-scan-candidates";
    candidates.forEach((candidate, index) => list.append(ownerScanCandidateCard(candidate, run, index)));
    result.append(list);
  }

  const reasons = [...new Set([...(run.decision_reasons || []), ...(run.risk_flags || [])])];
  if (reasons.length) {
    const evidence = document.createElement("details");
    evidence.className = "owner-scan-evidence-details";
    const summaryNode = document.createElement("summary");
    summaryNode.textContent = "Why the engine decided this";
    const list = document.createElement("ul");
    reasons.forEach((reason) => {
      const item = document.createElement("li");
      item.textContent = String(reason).replaceAll("_", " ");
      list.append(item);
    });
    evidence.append(summaryNode, list);
    result.append(evidence);
  }
}

async function ownerScanRun() {
  if (ownerScanMode() === "graded") {
    await ownerSlabScanPhoto();
    return;
  }
  if (!state.ownerRecognition.imageDataUrl || state.ownerRecognition.busy) return;
  state.ownerRecognition.busy = true;
  state.ownerRecognition.selectedCandidate = null;
  state.ownerRecognition.intakeKey = null;
  byId("owner-scan-run").disabled = true;
  byId("owner-scan-clear").disabled = true;
  byId("owner-scan-intake-panel").classList.add("hidden");
  byId("owner-scan-success").classList.add("hidden");

  const result = byId("owner-scan-result");
  const loading = document.createElement("div");
  loading.className = "owner-scan-empty";
  const icon = document.createElement("span");
  icon.textContent = "◌";
  const title = document.createElement("strong");
  title.textContent = "Recognising this card…";
  const copy = document.createElement("small");
  copy.textContent = "Reading text, exact-printing evidence and visual/provider signals.";
  loading.append(icon, title, copy);
  result.replaceChildren(loading);
  ownerScanMessage("Checking exact card identity and runner-up evidence…");

  try {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 70000);
    let data;
    try {
      data = await apiRequest("/api/v1/recognition/resolve", {
        method: "POST",
        signal: controller.signal,
        body: JSON.stringify({
          image_data_url: state.ownerRecognition.imageDataUrl,
          ...(state.ownerRecognition.captureQuality ? {capture_quality: state.ownerRecognition.captureQuality} : {}),
        }),
      });
    } finally {
      window.clearTimeout(timeout);
    }
    ownerScanRenderResult(data);
    ownerScanMessage(
      data.run?.decision === "EXACT_CANDIDATE"
        ? "Match found. Confirm the exact card before adding it."
        : "Recognition completed. Review the candidates before adding anything.",
      data.run?.decision === "EXACT_CANDIDATE" ? "success" : ""
    );
  } catch (error) {
    ownerScanRenderEmpty();
    ownerScanMessage(
      error?.name === "AbortError"
        ? "Recognition took too long and was safely stopped. Try a clearer photo."
        : error.message,
      "error"
    );
  } finally {
    state.ownerRecognition.busy = false;
    byId("owner-scan-clear").disabled = !state.ownerRecognition.imageDataUrl;
    byId("owner-scan-run").disabled =
      !state.ownerRecognition.status?.configured || !state.ownerRecognition.imageDataUrl;
  }
}

function ownerScanRenderSelected(candidate) {
  const snapshot = candidate.candidate_snapshot || {};
  const container = byId("owner-scan-selected-card");
  container.replaceChildren();

  const imageWrap = document.createElement("div");
  imageWrap.className = "owner-scan-selected-image";
  const image = document.createElement("img");
  image.alt = safeText(snapshot.name, "Selected card");
  image.loading = "lazy";
  imageWrap.append(image);
  const runId = state.ownerRecognition.result?.run?.id;
  if (candidate.image_url) image.src = candidate.image_url;
  else if (candidate.id && runId) ownerScanLoadCandidateImage(image, runId, candidate.id);

  const copy = document.createElement("div");
  copy.className = "owner-scan-selected-copy";
  const kicker = document.createElement("span");
  kicker.textContent = "Confirmed match";
  const title = document.createElement("strong");
  title.textContent = safeText(snapshot.name, "Card");
  const meta = document.createElement("small");
  meta.textContent = [
    snapshot.game,
    snapshot.set_name,
    snapshot.card_number || snapshot.base_card_id,
    snapshot.variant,
    snapshot.rarity,
    snapshot.language,
  ].filter(Boolean).join(" · ");
  const score = document.createElement("em");
  score.textContent = candidate.score === null || candidate.score === undefined
    ? "Human-confirmed slab catalogue match"
    : `${ownerScanPercent(candidate.score)} identity confidence`;
  copy.append(kicker, title, meta, score);
  container.append(imageWrap, copy);
  ownerScanPrepareSellChoices(candidate);
}

// Prefill the price from the match's known values and show founders their
// storage locations instead of "Who posts it?". Rules stay server-side.
function ownerScanPrepareSellChoices(candidate) {
  const quick = window.DropRateQuickSell;
  const price = byId("owner-scan-price");
  if (price) {
    const minor = candidate?.recommended_retail_minor || candidate?.market_value_minor || null;
    price.value = minor ? (minor / 100).toFixed(2) : "";
  }
  const founder = Boolean(quick?.isFounder());
  byId("owner-scan-who-wrap")?.classList.toggle("hidden", founder);
  byId("owner-scan-location-wrap")?.classList.toggle("hidden", !founder);
  if (founder) quick.loadLocations(byId("owner-scan-location"));
  const result = byId("owner-scan-sell-result");
  if (result) result.hidden = true;
}

async function ownerScanConfirmCandidate(run, candidate) {
  if (!run?.id || !candidate?.catalogue_id) return false;
  ownerScanMessage("Saving your confirmed card identity…");
  try {
    const outcome = candidate.catalogue_id === run.top_catalogue_id
      ? "CONFIRMED_TOP"
      : "CORRECTED_TO_CANDIDATE";
    await apiRequest(`/api/v1/recognition/runs/${run.id}/feedback`, {
      method: "POST",
      body: JSON.stringify({
        outcome,
        selected_catalogue_id: candidate.catalogue_id,
        notes: "Seller-confirmed from owner portal scan intake",
      }),
    });
    state.ownerRecognition.selectedCandidate = candidate;
    state.ownerRecognition.intakeKey = crypto.randomUUID();
    ownerScanRenderSelected(candidate);

    const snapshot = candidate.candidate_snapshot || {};
    byId("owner-scan-language").value =
      snapshot.language || state.ownerRecognition.result?.run?.ai_observation?.language || "";
    // Owner decision 28 Nov: default Near Mint; editable before selling.
    byId("owner-scan-condition").value = "Near Mint";
    byId("owner-scan-grading-company").value = "";
    byId("owner-scan-grade").value = "";
    byId("owner-scan-certificate").value = "";
    document.querySelector('input[name="owner-scan-state"][value="raw"]').checked = true;
    ownerScanUpdatePhysicalState();

    byId("owner-scan-intake-panel").classList.remove("hidden");
    byId("owner-scan-success").classList.add("hidden");
    ownerScanIntakeMessage();
    ownerScanMessage("Match confirmed. Check the details, then add or sell it.", "success");
    byId("owner-scan-intake-panel").scrollIntoView({behavior: "smooth", block: "start"});
    return true;
  } catch (error) {
    ownerScanMessage(error.message, "error");
    return false;
  }
}

function ownerScanUpdatePhysicalState() {
  const graded = document.querySelector('input[name="owner-scan-state"]:checked')?.value === "graded";
  byId("owner-scan-condition-wrap").classList.toggle("hidden", graded);
  byId("owner-scan-grade-fields").classList.toggle("hidden", !graded);
  byId("owner-scan-condition").required = !graded;
  byId("owner-scan-grading-company").required = graded;
  byId("owner-scan-grade").required = graded;
}

async function ownerScanSubmitIntake(event) {
  event.preventDefault();
  const candidate = state.ownerRecognition.selectedCandidate;
  const run = state.ownerRecognition.result?.run;
  const slabCatalogue = state.ownerRecognition.slab.selectedCatalogue;
  const slabFlow = ownerScanMode() === "graded" && slabCatalogue;

  if (!candidate?.catalogue_id || (!slabFlow && !run?.id)) {
    ownerScanIntakeMessage("Confirm a recognition candidate first.", "error");
    return;
  }

  const graded = document.querySelector('input[name="owner-scan-state"]:checked')?.value === "graded";
  const wantsSale = event.submitter?.dataset?.action === "sell";
  const quick = window.DropRateQuickSell;
  const salePrice = wantsSale ? quick?.poundsToMinor(byId("owner-scan-price")?.value) : null;
  if (wantsSale && !salePrice) {
    ownerScanIntakeMessage("Enter a price of at least £1 to sell, or choose Add to collection only.", "error");
    return;
  }
  const payload = {
    recognition_run_id: run?.id || null,
    selected_catalogue_id: candidate.catalogue_id,
    condition: graded ? null : byId("owner-scan-condition").value || null,
    grading_company: graded ? byId("owner-scan-grading-company").value.trim() || null : null,
    grade: graded ? byId("owner-scan-grade").value.trim() || null : null,
    certificate_number: graded ? byId("owner-scan-certificate").value.trim() || null : null,
    language: byId("owner-scan-language").value.trim() || null,
  };

  if (!graded && !payload.condition) {
    ownerScanIntakeMessage("Choose the card condition.", "error");
    return;
  }
  if (graded && (!payload.grading_company || !payload.grade)) {
    ownerScanIntakeMessage("Enter both grading company and grade.", "error");
    return;
  }

  const button = event.submitter || byId("owner-scan-add");
  const buttons = [byId("owner-scan-add"), byId("owner-scan-add-sell")].filter(Boolean);
  buttons.forEach(node => { node.disabled = true; });
  ownerScanIntakeMessage(wantsSale ? "Adding your card and putting it on sale…" : "Adding your card and calculating valuation…");
  state.ownerRecognition.intakeKey ||= crypto.randomUUID();

  try {
    const data = slabFlow
      ? await apiRequest("/api/v1/owner/graded-certificate-intake", {
          method: "POST",
          headers: {"Idempotency-Key": state.ownerRecognition.intakeKey},
          body: JSON.stringify({
            selected_catalogue_id: candidate.catalogue_id,
            grading_company: payload.grading_company,
            grade: payload.grade,
            certificate_number: payload.certificate_number,
            language: payload.language,
          }),
        })
      : await apiRequest("/api/v1/owner/recognition-intake", {
          method: "POST",
          headers: {"Idempotency-Key": state.ownerRecognition.intakeKey},
          body: JSON.stringify(payload),
        });
    byId("owner-scan-market-value").textContent =
      data.inventory?.market_value_minor == null ? "—" : formatMoney(data.inventory.market_value_minor);
    byId("owner-scan-inventory-code").textContent = safeText(data.inventory?.inventory_code);

    const note = byId("owner-scan-valuation-note");
    if (data.valuation?.status === "CALCULATED") {
      note.textContent = "Valuation calculated by the same deterministic Drop Rate pricing engine used in Founder HQ.";
      note.className = "owner-scan-valuation-note success";
    } else {
      note.textContent = data.valuation?.detail
        ? `Valuation is not available yet: ${data.valuation.detail}`
        : "Valuation is not available yet. The card is still safely saved in your inventory.";
      note.className = "owner-scan-valuation-note";
    }

    const sellResult = byId("owner-scan-sell-result");
    if (sellResult) sellResult.hidden = true;
    if (wantsSale && quick && data.inventory?.id) {
      const answer = await quick.sell(data.inventory, {
        store_price_minor: salePrice,
        condition: graded ? null : payload.condition,
        who_posts: document.querySelector('input[name="owner-scan-who"]:checked')?.value || "SELF",
        storage_location_id: byId("owner-scan-location")?.value || null,
      });
      quick.render(sellResult, answer);
    }

    byId("owner-scan-success").classList.remove("hidden");
    ownerScanIntakeMessage("Item added successfully.", "success");
    await Promise.all([loadOwnerOverview(), loadOwnerInventory()]);
    byId("owner-scan-success").scrollIntoView({behavior: "smooth", block: "start"});
  } catch (error) {
    ownerScanIntakeMessage(error.message, "error");
  } finally {
    buttons.forEach(node => { node.disabled = false; });
    if (button) button.disabled = false;
  }
}


function ownerBatchIsMobile() {
  return window.matchMedia("(max-width: 900px)").matches;
}

function ownerBatchFormatValue(value) {
  return value == null ? "—" : formatMoney(value);
}

function ownerBatchFingerprintDelta(left, right) {
  if (!left || !right || left.length !== right.length || !left.length) return 1;
  let total = 0;
  for (let index = 0; index < left.length; index += 1) {
    total += Math.abs(left[index] - right[index]);
  }
  return total / left.length / 255;
}

function ownerBatchFrameAnalysis(video) {
  if (!video?.videoWidth || !video?.videoHeight) return null;
  // The authoritative four-edge detector is shipped by scanner-flow.js.
  // If that module fails to load, FAIL CLOSED to manual capture rather than
  // restore the old false-positive high-variance auto-capture heuristic.
  const crop = ownerScanCrop(video.videoWidth, video.videoHeight);
  const width = 48, height = 68, xMargin = crop.sw * 0.11, yMargin = crop.sh * 0.11;
  const sx = Math.max(0, crop.sx - xMargin), sy = Math.max(0, crop.sy - yMargin);
  const sw = Math.min(video.videoWidth - sx, crop.sw + 2 * xMargin);
  const sh = Math.min(video.videoHeight - sy, crop.sh + 2 * yMargin);
  if (!(sw > 0 && sh > 0)) return null;
  const canvas = document.createElement("canvas");
  canvas.width = width; canvas.height = height;
  const context = canvas.getContext("2d", {willReadFrequently: true});
  if (!context) return null;
  context.drawImage(video, sx, sy, sw, sh, 0, 0, width, height);
  const pixels = context.getImageData(0, 0, width, height).data;
  const fingerprint = new Uint8Array(width * height);
  for (let output = 0; output < fingerprint.length; output += 1) {
    const pixel = output * 4;
    fingerprint[output] = Math.round(
      pixels[pixel] * 0.299 + pixels[pixel + 1] * 0.587 + pixels[pixel + 2] * 0.114);
  }
  const detected = window.DropRateScanner?.analyzeCardPresence?.(pixels, width, height, ownerScanMode().toUpperCase());
  return {fingerprint, present: detected?.present === true, box: detected?.box || null};
}

function ownerBatchFrameFingerprint(video) {
  return ownerBatchFrameAnalysis(video)?.fingerprint || null;
}

function ownerBatchCaptureDataUrl(video) {
  const crop = ownerScanCrop(video.videoWidth, video.videoHeight);
  const maxOutput = 1500;
  const scale = Math.min(1, maxOutput / Math.max(crop.sw, crop.sh));
  const width = Math.max(420, Math.round(crop.sw * scale));
  const height = Math.max(588, Math.round(crop.sh * scale));
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext("2d", {alpha: false});
  if (!context) throw new Error("Camera capture is unavailable in this browser.");
  context.drawImage(
    video,
    crop.sx,
    crop.sy,
    crop.sw,
    crop.sh,
    0,
    0,
    width,
    height
  );
  return canvas.toDataURL("image/jpeg", 0.88);
}

function ownerBatchStopLoop() {
  if (state.ownerRecognition.batch.timer) {
    window.clearInterval(state.ownerRecognition.batch.timer);
  }
  state.ownerRecognition.batch.timer = null;
  state.ownerRecognition.batch.previousFingerprint = null;
  state.ownerRecognition.batch.stableFrames = 0;
  state.ownerRecognition.batch.presenceFrames = 0;
  state.ownerRecognition.batch.absenceFrames = 0;
  state.ownerRecognition.batch.awaitingRemoval = false;
  state.ownerRecognition.batch.armed = false;
  state.ownerRecognition.batch.previousBox = null;
}

function ownerBatchStartLoop() {
  ownerBatchStopLoop();
  if (!state.ownerRecognition.batch.enabled) return;
  state.ownerRecognition.batch.timer = window.setInterval(ownerBatchTick, 420);
}

function ownerBatchSetCameraState(text) {
  const node = byId("owner-batch-camera-state");
  if (node) node.textContent = text;
}

function ownerBatchFlashResult(status) {
  const guide = document.querySelector(".owner-scan-card-guide");
  if (!guide) return;
  window.clearTimeout(state.ownerRecognition.batch.flashTimer);
  guide.classList.remove("scan-ok", "scan-review");
  guide.classList.add(status === "recognised" || status === "corrected" ? "scan-ok" : "scan-review");
  state.ownerRecognition.batch.flashTimer = window.setTimeout(() => {
    guide.classList.remove("scan-ok", "scan-review");
  }, 720);
}

function ownerBatchScheduleReady(itemId) {
  const batch = state.ownerRecognition.batch;
  window.clearTimeout(batch.statusTimer);
  batch.statusTimer = window.setTimeout(() => {
    if (
      batch.enabled
      && !batch.paused
      && !batch.processing
      && batch.latestResultId === itemId
    ) {
      ownerBatchSetCameraState("Move to the next card · auto-scan ready");
    }
  }, 1450);
}

function ownerBatchShouldSuppressAutoCapture(fingerprint) {
  const batch = state.ownerRecognition.batch;
  if (!fingerprint || !batch.lastAutoCaptureFingerprint) return false;
  if (Date.now() - batch.lastAutoCaptureAt > 1800) return false;
  return ownerBatchFingerprintDelta(fingerprint, batch.lastAutoCaptureFingerprint) < 0.012;
}

async function ownerBatchCaptureNow() {
  const batch = state.ownerRecognition.batch;
  const video = byId("owner-scan-video");
  const button = byId("owner-batch-capture-now");

  if (batch.processing) {
    ownerBatchSetCameraState("Already recognising this card…");
    return;
  }
  if (!state.ownerRecognition.cameraStream || !video?.videoWidth || !video?.videoHeight) {
    ownerBatchSetCameraState("Camera is still starting · try again in a moment");
    return;
  }

  if (button) button.disabled = true;
  try {
    const fingerprint = ownerBatchFrameFingerprint(video);
    if (fingerprint) {
      batch.previousFingerprint = fingerprint;
      batch.lastAcceptedFingerprint = fingerprint;
      batch.lastAutoCaptureFingerprint = fingerprint;
      batch.lastAutoCaptureAt = Date.now();
      batch.armed = false;
      batch.stableFrames = 0;
    }
    const dataUrl = ownerBatchCaptureDataUrl(video);
    await ownerBatchRecognise(dataUrl);
  } catch (error) {
    ownerBatchSetCameraState(error.message || "Capture failed · try again");
  } finally {
    if (button) button.disabled = false;
  }
}

async function ownerBatchTick() {
  const batch = state.ownerRecognition.batch;
  const video = byId("owner-scan-video");
  if (
    !batch.enabled
    || batch.paused
    || batch.processing
    || !state.ownerRecognition.cameraStream
    || !video?.videoWidth
  ) return;

  const analysis = ownerBatchFrameAnalysis(video);
  if (!analysis) return;
  const fingerprint = analysis.fingerprint;

  if (!analysis.present) {
    batch.presenceFrames = 0;
    batch.absenceFrames += 1;
    batch.stableFrames = 0;
    batch.previousFingerprint = fingerprint;
    batch.previousBox = null;
    if (batch.awaitingRemoval && batch.absenceFrames >= 3) {
      batch.awaitingRemoval = false;
      batch.armed = true;
      batch.lastAcceptedFingerprint = null;
      ownerBatchSetCameraState("Ready · place the next item in the guide");
    } else if (batch.awaitingRemoval) {
      ownerBatchSetCameraState("Remove the scanned item to continue");
    } else {
      if (batch.absenceFrames >= 3) batch.armed = true;
      ownerBatchSetCameraState("Place a card or sealed product inside the guide");
    }
    return;
  }

  batch.absenceFrames = 0;
  if (batch.awaitingRemoval) {
    batch.stableFrames = 0;
    ownerBatchSetCameraState("Item scanned · remove it before showing the next one");
    return;
  }
  if (!batch.armed) {
    ownerBatchSetCameraState("Clear the guide briefly, then place the card inside");
    return;
  }

  batch.presenceFrames += 1;
  const movement = ownerBatchFingerprintDelta(fingerprint, batch.previousFingerprint);
  const previousBox = batch.previousBox, box = analysis.box;
  const aligned = !previousBox || !box || (
    Math.abs(previousBox.left - box.left) <= 2
    && Math.abs(previousBox.right - box.right) <= 2
    && Math.abs(previousBox.top - box.top) <= 2
    && Math.abs(previousBox.bottom - box.bottom) <= 2);
  batch.previousFingerprint = fingerprint;
  batch.previousBox = box;
  batch.stableFrames = movement <= 0.022 && aligned ? batch.stableFrames + 1 : 0;

  if (batch.presenceFrames < 3) {
    ownerBatchSetCameraState("Card detected · hold steady");
    return;
  }
  if (batch.stableFrames < 3) {
    ownerBatchSetCameraState("Hold item steady");
    return;
  }
  if (!batch.armed) return;

  batch.stableFrames = 0;
  batch.armed = false;
  batch.awaitingRemoval = true;
  batch.lastAcceptedFingerprint = fingerprint;
  batch.lastAutoCaptureFingerprint = fingerprint;
  batch.lastAutoCaptureAt = Date.now();
  const dataUrl = ownerBatchCaptureDataUrl(video);
  await ownerBatchRecognise(dataUrl);
}
function ownerBatchCandidateSnapshot(candidate) {
  return candidate?.candidate_snapshot || {};
}

function ownerBatchDisplayCandidate(item) {
  return item?.selected || item?.suggested || null;
}

function ownerBatchIsSealed(item) {
  const selected = ownerBatchDisplayCandidate(item);
  const snapshot = ownerBatchCandidateSnapshot(selected);
  return snapshot.collectible_type === "SEALED"
    || snapshot.product_type === "SEALED"
    || selected?.collectible_type === "SEALED"
    || selected?.product_type === "SEALED";
}

function ownerBatchSelectedName(item) {
  const selected = ownerBatchDisplayCandidate(item);
  const snapshot = ownerBatchCandidateSnapshot(selected);
  return snapshot.name || selected?.name || item.guess || "Item needs review";
}

function ownerBatchSelectedMeta(item) {
  const selected = ownerBatchDisplayCandidate(item);
  const snapshot = ownerBatchCandidateSnapshot(selected);
  if (selected?.manual_search) {
    return [
      selected.game,
      selected.set_name,
      selected.card_number,
      selected.variant,
      selected.language,
    ].filter(Boolean).join(" · ");
  }
  return [
    snapshot.game,
    snapshot.set_name,
    snapshot.product_code || snapshot.card_number || snapshot.base_card_id,
    snapshot.sealed_product_type || snapshot.variant,
    snapshot.language,
  ].filter(Boolean).join(" · ");
}

function ownerBatchMarketValue(item) {
  return item.selected?.market_value_minor ?? null;
}

function ownerBatchReferenceTotal() {
  return state.ownerRecognition.batch.items.reduce((total, item) => {
    if (!["recognised", "corrected", "added"].includes(item.status)) return total;
    return total + Number(ownerBatchMarketValue(item) || 0);
  }, 0);
}

function ownerBatchUnresolvedCount() {
  return state.ownerRecognition.batch.items.filter(
    (item) => !["recognised", "corrected", "added"].includes(item.status)
  ).length;
}

function ownerBatchPopulateThumb(image, item) {
  const selected = ownerBatchDisplayCandidate(item);
  if (selected?.image_url) {
    image.src = selected.image_url;
    return;
  }
  image.src = item.captureDataUrl;
  if (selected?.id && item.runId) {
    ownerScanLoadCandidateImage(image, item.runId, selected.id);
  }
}

function ownerBatchCreateThumb(item, className = "owner-batch-thumb") {
  const wrap = document.createElement("div");
  wrap.className = className;
  const image = document.createElement("img");
  ownerBatchPopulateThumb(image, item);
  image.alt = ownerBatchSelectedName(item);
  wrap.append(image);
  return wrap;
}

function ownerBatchRenderStrip() {
  const strip = byId("owner-batch-strip");
  if (!strip) return;
  strip.replaceChildren();
  const items = state.ownerRecognition.batch.items;

  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "owner-batch-strip-empty";
    empty.textContent = "Recognised cards and sealed products will appear here automatically.";
    strip.append(empty);
    return;
  }

  for (const item of items.slice().reverse()) {
    const card = document.createElement("article");
    card.className = `owner-batch-strip-card ${item.status}`;
    card.append(ownerBatchCreateThumb(item));

    const copy = document.createElement("div");
    copy.className = "owner-batch-strip-copy";
    const name = document.createElement("strong");
    name.textContent = ownerBatchSelectedName(item);
    const value = document.createElement("span");
    value.textContent = item.status === "unresolved"
      ? "Needs review"
      : ownerBatchFormatValue(ownerBatchMarketValue(item));
    copy.append(name, value);

    const fix = document.createElement("button");
    fix.type = "button";
    fix.textContent = item.status === "unresolved" ? "Fix" : "Change";
    fix.addEventListener("click", () => ownerBatchOpenCorrection(item.id));

    card.append(copy, fix);
    strip.append(card);
  }
  strip.scrollLeft = 0;
}

function ownerBatchLatestItem() {
  const batch = state.ownerRecognition.batch;
  return batch.items.find((item) => item.id === batch.latestResultId)
    || batch.items[batch.items.length - 1]
    || null;
}

function ownerBatchRemoveItem(itemId) {
  const batch = state.ownerRecognition.batch;
  const item = ownerBatchFindItem(itemId);
  if (!item || item.status === "added") return;
  batch.items = batch.items.filter((candidate) => candidate.id !== itemId);
  batch.latestResultId = batch.items[batch.items.length - 1]?.id || null;
  ownerBatchRender();
  if (!byId("owner-batch-review").classList.contains("hidden")) {
    ownerBatchRenderReview();
  }
  ownerBatchSetCameraState(
    batch.items.length ? "Item removed · keep scanning" : "Point at a card or sealed product"
  );
}

function ownerBatchRenderLatest() {
  const card = byId("owner-batch-latest");
  const item = ownerBatchLatestItem();
  if (!card || !item) {
    if (card) card.classList.add("hidden");
    return;
  }

  state.ownerRecognition.batch.latestResultId = item.id;
  card.dataset.itemId = item.id;
  card.className = `owner-batch-latest ${item.status}`;
  card.classList.remove("hidden");

  const thumb = byId("owner-batch-latest-thumb");
  thumb.replaceChildren();
  const image = document.createElement("img");
  ownerBatchPopulateThumb(image, item);
  image.alt = ownerBatchSelectedName(item);
  thumb.append(image);

  byId("owner-batch-latest-name").textContent = ownerBatchSelectedName(item);
  byId("owner-batch-latest-meta").textContent =
    ownerBatchSelectedMeta(item) || item.guess || "Check this match";
  byId("owner-batch-latest-value").textContent =
    item.status === "unresolved" || item.status === "error"
      ? "Value pending until match is confirmed"
      : `Market ${ownerBatchFormatValue(ownerBatchMarketValue(item))}`;

  const status = byId("owner-batch-latest-status");
  const labels = {
    recognised: "Match found",
    corrected: "Corrected",
    unresolved: "Needs review",
    error: "Needs attention",
    added: "Added",
  };
  status.textContent = labels[item.status] || "Scanned";
  status.className = `owner-batch-latest-status ${item.status}`;

  const fix = byId("owner-batch-latest-fix");
  fix.textContent = item.status === "unresolved" || item.status === "error"
    ? "Fix match"
    : "Change";
  fix.disabled = item.status === "added";
  byId("owner-batch-latest-remove").disabled = item.status === "added";
}

function ownerBatchRender() {
  const items = state.ownerRecognition.batch.items;
  const unresolved = ownerBatchUnresolvedCount();
  byId("owner-batch-count").textContent = `${items.length} ${items.length === 1 ? "item" : "items"}`;
  byId("owner-batch-total").textContent = formatMoney(ownerBatchReferenceTotal());
  byId("owner-batch-unresolved").textContent = String(unresolved);
  byId("owner-batch-unresolved-wrap").classList.toggle("hidden", unresolved === 0);
  byId("owner-batch-review-button").disabled = items.length === 0;
  ownerBatchRenderLatest();
  ownerBatchRenderStrip();
}

async function ownerBatchRecognise(dataUrl) {
  const batch = state.ownerRecognition.batch;
  if (batch.processing) return;
  batch.processing = true;
  byId("owner-batch-scan-pulse").classList.remove("hidden");
  ownerBatchSetCameraState("Captured · recognising…");

  try {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 70000);
    let data;
    try {
      data = await apiRequest("/api/v1/recognition/resolve", {
        method: "POST",
        signal: controller.signal,
        // A new capture is a new reading; never pay twice for one photo (task 17c).
        body: JSON.stringify({image_data_url: dataUrl}),
      });
    } finally {
      window.clearTimeout(timeout);
    }

    const candidates = (data.candidates || [])
      .filter((candidate) => !candidate.hard_rejected)
      .filter((candidate) => candidate.catalogue_id || candidate.source_kind === "PROVIDER")
      .sort((left, right) => Number(left.rank ?? 9999) - Number(right.rank ?? 9999));
    const top = candidates[0] || null;
    const autoRecognised =
      data.run?.decision === "EXACT_CANDIDATE"
      && top?.catalogue_id
      && top.catalogue_id === data.run?.top_catalogue_id;

    const observation = data.run?.ai_observation || {};
    const item = {
      id: crypto.randomUUID(),
      runId: data.run?.id,
      run: data.run,
      result: data,
      captureDataUrl: dataUrl,
      selected: autoRecognised ? top : null,
      suggested: top,
      status: autoRecognised ? "recognised" : "unresolved",
      guess: observation.name_guess || top?.candidate_snapshot?.name || "Unresolved item",
      searchSeed: observation.product_code || observation.card_number
        || top?.candidate_snapshot?.product_code || top?.candidate_snapshot?.card_number || "",
      feedbackOutcome: null,
      intakeKey: crypto.randomUUID(),
      inventoryCode: null,
      error: null,
    };
    batch.items.push(item);
    batch.latestResultId = item.id;
    ownerBatchRender();
    ownerBatchFlashResult(item.status);

    if (autoRecognised) {
      ownerBatchSetCameraState(
        `${ownerBatchSelectedName(item)} · ${ownerBatchFormatValue(ownerBatchMarketValue(item))}`
      );
    } else {
      ownerBatchSetCameraState("Needs review · keep scanning or tap Fix match");
    }
    ownerBatchScheduleReady(item.id);
  } catch (error) {
    const item = {
      id: crypto.randomUUID(),
      runId: null,
      run: null,
      result: null,
      captureDataUrl: dataUrl,
      selected: null,
      suggested: null,
      status: "unresolved",
      guess: "Recognition failed",
      searchSeed: "",
      feedbackOutcome: null,
      intakeKey: crypto.randomUUID(),
      inventoryCode: null,
      error: error?.name === "AbortError" ? "Recognition timed out" : error.message,
    };
    batch.items.push(item);
    batch.latestResultId = item.id;
    ownerBatchRender();
    ownerBatchFlashResult("unresolved");
    ownerBatchSetCameraState("Couldn’t identify that card · tap Fix match or keep scanning");
    ownerBatchScheduleReady(item.id);
  } finally {
    batch.processing = false;
    byId("owner-batch-scan-pulse").classList.add("hidden");
  }
}

function ownerBatchFindItem(id) {
  return state.ownerRecognition.batch.items.find((item) => item.id === id) || null;
}

function ownerBatchCloseCorrection() {
  const batch = state.ownerRecognition.batch;
  batch.currentCorrectionId = null;
  byId("owner-batch-correction").classList.add("hidden");
  byId("owner-batch-search-results").replaceChildren();
  byId("owner-batch-search-message").textContent = "";
  if (batch.enabled && state.ownerRecognition.cameraStream) {
    batch.paused = false;
    batch.stableFrames = 0;
    batch.previousFingerprint = null;
    ownerBatchSetCameraState("Correction saved · show the next card");
  }
}

function ownerBatchOpenCorrection(itemId) {
  const item = ownerBatchFindItem(itemId);
  if (!item) return;
  const batch = state.ownerRecognition.batch;
  batch.currentCorrectionId = itemId;
  batch.paused = true;
  batch.stableFrames = 0;
  byId("owner-batch-correction").classList.remove("hidden");
  const input = byId("owner-batch-search-input");
  input.value = item.searchSeed || "";
  byId("owner-batch-search-results").replaceChildren();
  byId("owner-batch-search-message").textContent = "";
  input.focus();
  if (input.value.trim().length >= 2) ownerBatchSearchCards(input.value.trim());
}

function ownerBatchSearchResultCard(row) {
  const card = document.createElement("button");
  card.type = "button";
  card.className = "owner-batch-search-result";

  const imageWrap = document.createElement("div");
  imageWrap.className = "owner-batch-search-image";
  if (row.image_url) {
    const image = document.createElement("img");
    image.src = row.image_url;
    image.alt = safeText(row.name, "Trading card");
    image.loading = "lazy";
    imageWrap.append(image);
  } else {
    imageWrap.textContent = safeText(row.game, "DR").slice(0, 3).toUpperCase();
  }

  const copy = document.createElement("div");
  const name = document.createElement("strong");
  name.textContent = safeText(row.name);
  const meta = document.createElement("span");
  meta.textContent = [
    row.game,row.set_name,row.card_number,row.variant,row.rarity,row.language,
  ].filter(Boolean).join(" · ");
  const value = document.createElement("small");
  value.textContent = row.market_value_minor == null
    ? "Value unavailable"
    : `Value: ${formatMoney(row.market_value_minor)}`;
  copy.append(name, meta, value);

  const choose = document.createElement("em");
  choose.textContent = row.requires_materialization ? "Add + choose" : "Choose";
  if (row.requires_materialization) {
    const reference = document.createElement("small");
    reference.textContent = "New to Drop Rate · human review required";
    copy.append(reference);
  }
  card.append(imageWrap, copy, choose);
  card.addEventListener("click", () => ownerBatchChooseSearchResult(row));
  return card;
}

async function ownerBatchSearchCards(query) {
  const message = byId("owner-batch-search-message");
  const results = byId("owner-batch-search-results");
  message.textContent = "Searching Drop Rate catalogue…";
  results.replaceChildren();
  try {
    const params = new URLSearchParams({q: query, limit: "20"});
    const correctionItem = ownerBatchFindItem(state.ownerRecognition.batch.currentCorrectionId);
    if (correctionItem?.runId) {
      params.set("include_reference", "true");
      params.set("run_id", correctionItem.runId);
    }
    const data = await apiRequest(`/api/v1/owner/catalogue-search?${params.toString()}`);
    const items = data.items || [];
    message.textContent = items.length ? "" : "No matching cards found. Try the exact card number.";
    items.forEach((row) => results.append(ownerBatchSearchResultCard(row)));
  } catch (error) {
    message.textContent = error.message;
    message.className = "owner-card-message error";
  }
}

async function ownerBatchChooseSearchResult(row) {
  const item = ownerBatchFindItem(state.ownerRecognition.batch.currentCorrectionId);
  if (!item) return;

  if (!item.runId) {
    item.error = "Rescan this card first so the correction can be attached to recognition evidence.";
    ownerBatchCloseCorrection();
    ownerBatchRenderReview();
    return;
  }

  byId("owner-batch-search-message").textContent = "Saving correction…";
  try {
    let catalogueId = row.id;
    if (row.requires_materialization) {
      const materialized = await apiRequest(
        `/api/v1/recognition/runs/${item.runId}/references/select`,
        {
          method: "POST",
          body: JSON.stringify({
            provider: row.provider,
            system_code: row.system_code,
            language: row.language,
            provider_id: row.provider_id,
          }),
        }
      );
      catalogueId = materialized.catalogue_id;
    }
    if (!catalogueId) throw new Error("Selected reference did not resolve to a Drop Rate card.");
    await apiRequest(`/api/v1/recognition/runs/${item.runId}/feedback`, {
      method: "POST",
      body: JSON.stringify({
        outcome: "CORRECTED_BY_SEARCH",
        selected_catalogue_id: catalogueId,
        notes: row.requires_materialization
          ? "Seller corrected batch scan using governed reference library"
          : "Seller corrected batch scan using catalogue search",
      }),
    });
    item.selected = {
      manual_search: true,
      catalogue_id: catalogueId,
      game: row.game,
      name: row.name,
      set_name: row.set_name,
      card_number: row.card_number,
      variant: row.variant,
      rarity: row.rarity,
      language: row.language,
      market_value_minor: row.market_value_minor,
      recommended_retail_minor: row.recommended_retail_minor,
      image_url: row.image_url,
    };
    item.status = "corrected";
    item.feedbackOutcome = "CORRECTED_BY_SEARCH";
    item.error = null;
    item.searchSeed = row.card_number || row.name || "";
    state.ownerRecognition.batch.latestResultId = item.id;
    ownerBatchCloseCorrection();
    ownerBatchRender();
    ownerBatchFlashResult("corrected");
    ownerBatchRenderReview();
  } catch (error) {
    byId("owner-batch-search-message").textContent = error.message;
    byId("owner-batch-search-message").className = "owner-card-message error";
  }
}

function ownerBatchRenderReview() {
  const list = byId("owner-batch-review-list");
  if (!list) return;
  list.replaceChildren();
  const items = state.ownerRecognition.batch.items;
  const unresolved = ownerBatchUnresolvedCount();

  byId("owner-batch-review-count").textContent = String(items.length);
  byId("owner-batch-review-total").textContent = formatMoney(ownerBatchReferenceTotal());

  for (const item of items) {
    const row = document.createElement("article");
    row.className = `owner-batch-review-item ${item.status}`;
    row.append(ownerBatchCreateThumb(item, "owner-batch-review-thumb"));

    const copy = document.createElement("div");
    copy.className = "owner-batch-review-copy";
    const name = document.createElement("strong");
    name.textContent = ownerBatchSelectedName(item);
    const meta = document.createElement("span");
    meta.textContent = ownerBatchSelectedMeta(item) || item.error || "Needs a corrected match";
    const value = document.createElement("small");
    value.textContent = item.status === "unresolved"
      ? "Needs review before inventory"
      : `Value: ${ownerBatchFormatValue(ownerBatchMarketValue(item))}`;
    copy.append(name, meta, value);

    const actions = document.createElement("div");
    actions.className = "owner-batch-review-item-actions";
    if (item.status !== "added") {
      const fix = document.createElement("button");
      fix.type = "button";
      const providerOnlySealed =
        item.status === "unresolved"
        && item.suggested?.source_kind === "PROVIDER"
        && ownerBatchIsSealed(item);
      if (providerOnlySealed) {
        fix.textContent = "Needs Drop Rate review";
        fix.disabled = true;
      } else {
        fix.textContent = item.status === "unresolved" ? "Fix match" : "Change";
        fix.addEventListener("click", () => ownerBatchOpenCorrection(item.id));
      }
      actions.append(fix);
    }
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = item.status === "added" ? "Added" : "Remove";
    remove.disabled = item.status === "added";
    remove.addEventListener("click", () => ownerBatchRemoveItem(item.id));
    actions.append(remove);

    row.append(copy, actions);
    list.append(row);
  }

  const condition = byId("owner-batch-condition").value;
  const needsCardCondition = items.some(
    (item) => item.status !== "added" && !ownerBatchIsSealed(item)
  );
  const blocked =
    !items.length
    || unresolved > 0
    || (needsCardCondition && !condition)
    || items.every((item) => item.status === "added");
  byId("owner-batch-add-all").disabled = blocked;
  const sellAll = byId("owner-batch-sell-all");
  if (sellAll) sellAll.disabled = blocked;
}

function ownerBatchOpenReview() {
  state.ownerRecognition.batch.paused = true;
  ownerScanStopCamera();
  byId("owner-batch-review").classList.remove("hidden");
  ownerBatchRenderReview();
  byId("owner-batch-review").scrollIntoView({behavior: "smooth", block: "start"});
}

async function ownerBatchResume() {
  byId("owner-batch-review").classList.add("hidden");
  try {
    await ownerScanStartCamera(state.ownerRecognition.cameraFacingMode || "environment");
  } catch (error) {
    ownerScanMessage(error.message, "error");
  }
}

async function ownerBatchEnsureFeedback(item) {
  if (item.feedbackOutcome) return;
  if (!item.runId || !item.selected?.catalogue_id) {
    throw new Error("This item still needs a confirmed identity.");
  }
  const topCatalogueId = item.run?.top_catalogue_id;
  const outcome = item.selected.catalogue_id === topCatalogueId
    ? "CONFIRMED_TOP"
    : "CORRECTED_TO_CANDIDATE";
  await apiRequest(`/api/v1/recognition/runs/${item.runId}/feedback`, {
    method: "POST",
    body: JSON.stringify({
      outcome,
      selected_catalogue_id: item.selected.catalogue_id,
      notes: "Seller confirmed during batch scan review",
    }),
  });
  item.feedbackOutcome = outcome;
}

async function ownerBatchAddAll(event) {
  // "Sell all" (owner decision 28 Nov: three taps) adds each card and then
  // lists it with its market price and "I'll post it"; the server decides
  // whether it goes live, waits for a Drop Rate check, or cannot sell yet.
  const sellAll = event?.currentTarget?.id === "owner-batch-sell-all";
  const quick = window.DropRateQuickSell;
  const sold = {LIVE: 0, CHECKING: 0, QUEUED: 0, BLOCKED: 0};
  const condition = byId("owner-batch-condition").value;
  const items = state.ownerRecognition.batch.items;
  const unresolved = ownerBatchUnresolvedCount();
  const message = byId("owner-batch-review-message");
  const needsCardCondition = items.some(
    (item) => item.status !== "added" && !ownerBatchIsSealed(item)
  );
  if (needsCardCondition && !condition) {
    message.textContent = "Choose the default condition for the raw cards in this batch.";
    message.className = "owner-card-message error";
    return;
  }
  if (unresolved) {
    message.textContent = `Fix ${unresolved} unresolved ${unresolved === 1 ? "item" : "items"} before adding the batch.`;
    message.className = "owner-card-message error";
    return;
  }

  const button = byId("owner-batch-add-all");
  button.disabled = true;
  if (byId("owner-batch-sell-all")) byId("owner-batch-sell-all").disabled = true;
  let added = 0;
  let failed = 0;
  let marketPending = 0;

  for (const item of items) {
    if (item.status === "added") continue;
    try {
      message.textContent = `Adding ${ownerBatchSelectedName(item)}…`;
      message.className = "owner-card-message";
      await ownerBatchEnsureFeedback(item);
      const language = item.selected?.manual_search
        ? item.selected.language
        : ownerBatchCandidateSnapshot(item.selected).language;
      const sealed = ownerBatchIsSealed(item);
      const data = await apiRequest("/api/v1/owner/recognition-intake", {
        method: "POST",
        headers: {"Idempotency-Key": item.intakeKey},
        body: JSON.stringify({
          recognition_run_id: item.runId,
          selected_catalogue_id: item.selected.catalogue_id,
          condition: sealed ? null : condition,
          seal_status: sealed ? "SEALED" : null,
          grading_company: null,
          grade: null,
          certificate_number: null,
          language: language || null,
        }),
      });
      item.status = "added";
      item.inventoryCode = data.inventory?.inventory_code || null;
      item.identityStatus = data.identity_status || null;
      if (data.inventory?.market_value_minor != null) {
        item.selected.market_value_minor = data.inventory.market_value_minor;
      } else if (
        sealed
        && data.inventory?.identity_confirmed
        && item.inventoryCode
      ) {
        try {
          const market = await apiRequest(
            `/api/v1/owner/inventory/${encodeURIComponent(item.inventoryCode)}/refresh-market`,
            {method: "POST", body: "{}"}
          );
          const marketValue = market.valuation?.market_value_minor;
          if (marketValue != null) {
            item.selected.market_value_minor = marketValue;
          } else {
            marketPending += 1;
          }
        } catch (marketError) {
          marketPending += 1;
          item.marketValueError = marketError.message || "Market value needs more UK sold evidence.";
        }
      }
      added += 1;
      if (sellAll && quick && !sealed && data.inventory?.id) {
        const price = quick.priceFromValues(data.inventory) || quick.priceFromValues(item.selected);
        const answer = price
          ? await quick.sell(data.inventory, {store_price_minor: price, condition, who_posts: "SELF"})
          : {state: "BLOCKED", reasons: ["No market price yet: set a price from your collection."]};
        item.sellState = answer?.state || "BLOCKED";
        item.sellReasons = answer?.reasons || [];
        sold[item.sellState in sold ? item.sellState : "BLOCKED"] += 1;
      }
    } catch (error) {
      item.error = error.message;
      item.status = "error";
      failed += 1;
    }
    ownerBatchRenderReview();
  }

  await Promise.all([loadOwnerOverview(), loadOwnerInventory()]);
  ownerBatchRender();
  ownerBatchRenderReview();
  if (failed) {
    message.textContent = `${added} added, ${failed} need attention. Nothing was duplicated on retry.`;
    message.className = "owner-card-message error";
  } else {
    const pending = items.filter(
      (item) => item.status === "added"
        && item.identityStatus !== "VERIFIED_CANONICAL_IDENTITY"
    ).length;
    message.textContent = pending
      ? `${added} ${added === 1 ? "item" : "items"} added; ${pending} still ${pending === 1 ? "needs" : "need"} Drop Rate identity review.`
      : `${added} ${added === 1 ? "item" : "items"} added with verified identity.`;
    if (!pending && marketPending) {
      message.textContent += ` ${marketPending} market ${marketPending === 1 ? "value is" : "values are"} pending exact UK sold evidence.`;
    }
    message.className = "owner-card-message success";
  }
  if (sellAll) {
    const parts = [];
    if (sold.LIVE) parts.push(`${sold.LIVE} on sale`);
    if (sold.QUEUED) parts.push(`${sold.QUEUED} approved and queued`);
    if (sold.CHECKING) parts.push(`${sold.CHECKING} waiting for a Drop Rate check`);
    if (sold.BLOCKED) parts.push(`${sold.BLOCKED} can't sell yet (see each card in your collection)`);
    message.textContent = `${added} added. ${parts.join(", ") || "Nothing listed"}.` + (failed ? ` ${failed} need attention.` : "");
    message.className = `owner-card-message ${failed || sold.BLOCKED ? "error" : "success"}`;
  }
}

// This entry point is called *synchronously from the Scan navigation click*.
// Do not await recognition status, fetch config, or an animation before calling
// ownerScanStartCamera: browsers require a user gesture for camera permission.
function ownerRecognitionLaunchCamera() {
  if (!state.session?.access_token || byId("owner-view-scan")?.classList.contains("hidden")) return;
  if (window.dropRateScanner?.dialog?.open) return;
  void ownerScanStartCamera("environment").catch(error => {
    const reason = error?.name === "NotAllowedError"
      ? (window.matchMedia?.("(max-width: 900px)")?.matches
          ? "Allow camera access in your browser settings, then reopen Scan."
          : "Allow camera access in your browser, or choose a photo instead.")
      : error?.message || "Camera unavailable. Try opening Scan again.";
    if (!byId("owner-view-scan")?.classList.contains("hidden")) {
      ownerScanMessage(reason, "error");
      window.dropRateScanner?.status?.(reason);
    }
  });
}
window.ownerRecognitionLaunchCamera = ownerRecognitionLaunchCamera;
byId("owner-mobile-open-scanner")?.addEventListener("click", ownerRecognitionLaunchCamera);

function ownerRecognitionLeave() {
  // Invalidate pending camera permission grants, even on browser Back/hash
  // navigation. Keep queued recognised cards intact until the user saves them.
  ownerScanStopCamera();
  const scanner = window.dropRateScanner;
  if (!scanner) return;
  scanner.stopCamera();
  if (scanner.dialog?.open && !scanner.saving && !scanner.editBusy) scanner.close();
}
window.ownerRecognitionLeave = ownerRecognitionLeave;

async function ownerRecognitionEnter() {
  if (!state.session?.access_token || state.ownerRecognition.status) return;
  const badge = byId("owner-scan-engine-status");
  try {
    const data = await apiRequest("/api/v1/recognition/status");
    let grading = null;
    try {
      grading = await apiRequest("/api/v1/grading-certificates/status");
    } catch (_error) {
      grading = null;
    }
    state.ownerRecognition.status = {...data, grading};
    badge.textContent = data.configured ? `${data.vision_model} · READY` : "UNAVAILABLE";
    badge.className = `owner-status-pill ${data.configured ? "approved" : "inspection"}`;
    byId("owner-scan-open-camera").disabled = !data.configured;
    byId("owner-scan-run").disabled = !data.configured || !state.ownerRecognition.imageDataUrl;
    if (!data.configured) {
      ownerScanMessage("Recognition is temporarily unavailable. Your existing inventory is unaffected.", "error");
    }
  } catch (error) {
    badge.textContent = "UNAVAILABLE";
    badge.className = "owner-status-pill inspection";
    ownerScanMessage(error.message, "error");
  }
}
window.ownerRecognitionEnter = ownerRecognitionEnter;
// 8 Dec 2026 (found by the scanner end-to-end test): deferred scripts run in order, but a network answer can be handled
// between them, so a page opened straight on /owner#scan could enter Scan before this file had run. Its status was
// then never read and "Recognise card" stayed disabled until the seller left Scan and came back. Enter it now.
if (state.session?.access_token && state.access && byId("owner-view-scan")
    && !byId("owner-view-scan").classList.contains("hidden")) ownerRecognitionEnter();

document.querySelectorAll('input[name="owner-scan-mode"]').forEach((input) => {
  input.addEventListener("change", () => {
    ownerScanStopCamera();
    ownerScanClear({keepMessage: true});
    ownerScanApplyMode();
    ownerScanMessage(
      ownerScanMode() === "graded"
        ? "Graded Slab mode ready. Scan a QR, enter a certificate, or photograph the full slab."
        : "Raw Card mode ready."
    );
  });
});
byId("owner-slab-lookup").addEventListener("click", () => ownerSlabLookupCertificate());
byId("owner-slab-search-button").addEventListener("click", () => {
  ownerSlabSearchCards(byId("owner-slab-search-input").value);
});
byId("owner-slab-search-input").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    ownerSlabSearchCards(event.currentTarget.value);
  }
});
ownerScanApplyMode();

byId("owner-scan-open-camera").addEventListener("click", async () => {
  try {
    await ownerScanStartCamera("environment");
  } catch (error) {
    ownerScanMessage(
      error?.name === "NotAllowedError"
        ? "Camera permission was blocked. Allow camera access or upload a photo instead."
        : error.message,
      "error"
    );
  }
});
byId("owner-scan-switch-camera").addEventListener("click", async () => {
  try {
    await ownerScanStartCamera(
      state.ownerRecognition.cameraFacingMode === "environment" ? "user" : "environment"
    );
  } catch (error) {
    ownerScanMessage(error.message, "error");
  }
});
byId("owner-scan-close-camera").addEventListener("click", () => ownerScanStopCamera());
byId("owner-batch-close").addEventListener("click", () => ownerScanStopCamera());
byId("owner-batch-switch-camera").addEventListener("click", async () => {
  try {
    await ownerScanStartCamera(
      state.ownerRecognition.cameraFacingMode === "environment" ? "user" : "environment"
    );
  } catch (error) {
    ownerScanMessage(error.message, "error");
  }
});
byId("owner-batch-capture-now").addEventListener("click", ownerBatchCaptureNow);
byId("owner-batch-latest-fix").addEventListener("click", () => {
  const item = ownerBatchLatestItem();
  if (item && item.status !== "added") ownerBatchOpenCorrection(item.id);
});
byId("owner-batch-latest-remove").addEventListener("click", () => {
  const item = ownerBatchLatestItem();
  if (item) ownerBatchRemoveItem(item.id);
});
byId("owner-batch-review-button").addEventListener("click", ownerBatchOpenReview);
byId("owner-batch-resume").addEventListener("click", ownerBatchResume);
byId("owner-batch-correction-close").addEventListener("click", ownerBatchCloseCorrection);
byId("owner-batch-search-input").addEventListener("input", (event) => {
  window.clearTimeout(state.ownerRecognition.batch.searchTimer);
  const query = event.currentTarget.value.trim();
  state.ownerRecognition.batch.searchTimer = window.setTimeout(() => {
    if (query.length >= 2) ownerBatchSearchCards(query);
    else {
      byId("owner-batch-search-results").replaceChildren();
      byId("owner-batch-search-message").textContent = "";
    }
  }, 260);
});
byId("owner-batch-condition").addEventListener("change", ownerBatchRenderReview);
byId("owner-batch-add-all").addEventListener("click", ownerBatchAddAll);
byId("owner-batch-sell-all")?.addEventListener("click", ownerBatchAddAll);
byId("owner-scan-capture").addEventListener("click", ownerScanCapture);
byId("owner-scan-file").addEventListener("change", ownerScanHandleFile);
byId("owner-scan-run").addEventListener("click", ownerScanRun);
byId("owner-scan-clear").addEventListener("click", () => ownerScanClear());
byId("owner-scan-intake-form").addEventListener("submit", ownerScanSubmitIntake);
byId("owner-scan-change-match").addEventListener("click", () => {
  byId("owner-scan-intake-panel").classList.add("hidden");
  state.ownerRecognition.selectedCandidate = null;
  state.ownerRecognition.intakeKey = null;
  byId("owner-scan-result").scrollIntoView({behavior: "smooth", block: "start"});
});
document.querySelectorAll('input[name="owner-scan-state"]').forEach((input) => {
  input.addEventListener("change", ownerScanUpdatePhysicalState);
});
byId("owner-scan-another").addEventListener("click", () => {
  ownerScanClear({keepMessage: true});
  ownerScanMessage("Ready for your next card.");
  byId("owner-scan-open-camera").scrollIntoView({behavior: "smooth", block: "center"});
});
// Scan navigation owns readiness and automatic camera launch; no duplicate listeners.

window.addEventListener("pagehide", () => ownerScanStopCamera());
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") ownerScanStopCamera();
});

