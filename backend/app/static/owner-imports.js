"use strict";

/* Seller Hub Inventory → Import. Reuses the canonical founder import engine
   through an owner-only, allowlisted API. No file silently publishes to
   Shopify: an explicit upload adds verified matches as Draft and leaves exceptions for review. */
(() => {
  const $ = (id) => document.getElementById(id);
  const menu = $("owner-import-menu");
  const trigger = $("owner-import-trigger");
  const template = $("owner-import-template");
  if (!menu || !trigger || !template) return;

  const PAGE_SIZE = 40;
  const MAP_FIELDS = [
    ["name", "Card / product name"],
    ["game", "TCG / game"],
    ["set_name", "Set"],
    ["card_number", "Card number"],
    ["quantity", "Quantity"],
    ["variant", "Variant / foil"],
    ["rarity", "Rarity"],
    ["language", "Language"],
    ["condition", "Condition"],
    ["grade", "Grade"],
    ["grading_company", "Grading company"],
    ["certificate_number", "Certificate number"],
    ["purchase_price", "Cost paid"],
    ["seal_status", "Sealed status"],
    ["product_type", "Product type"],
  ];
  const KNOWN_ADAPTERS = new Set(["COLLECTR", "HOLODEX", "GENERIC_CSV", "AUTO"]);
  const CARD_DETAIL_ISSUES = new Set([
    "unrecognised_card_condition", "unrecognised_collectr_grade",
    "incomplete_grading_pair", "certificate_without_grade",
  ]);
  const state = {
    dialog: null, generation: 0, historyRevision: 0, busy: false, batch: null,
    candidates: [], summary: null, warnings: [], page: 0,
    filter: "ALL", headers: [], fileContents: null,
  };

  const setText = (id, value) => {$(id).textContent = String(value ?? "");};
  const node = (tag, value, className = "") => {
    const result = document.createElement(tag);
    if (className) result.className = className;
    result.textContent = String(value ?? "");
    return result;
  };
  const parseJSON = (v, fallback) => {
    if (typeof v !== "string") return v ?? fallback;
    try {return JSON.parse(v);} catch (_error) {return fallback;}
  };
  const normalizeCandidate = (source) => ({
    ...source,
    normalized_record: parseJSON(source.normalized_record, {}),
    issues: parseJSON(source.issues, []),
  });

  function message(value, mode = "") {
    const current = $("owner-import-message");
    if (!current) return;
    current.textContent = String(value || "");
    current.className = "owner-import-message" + (mode ? " is-" + mode : "");
  }

  function current(generation, batchId = null) {
    return generation === state.generation && Boolean(state.dialog?.open)
      && (batchId === null || state.batch?.id === batchId);
  }

  function setBusy(active) {
    state.busy = Boolean(active);
    for (const id of ["owner-import-preview", "owner-import-commit"]) {
      const control = $(id);
      if (control) control.disabled = state.busy || (
        id === "owner-import-commit" && !canCommit()
      );
    }
    for (const id of ["owner-import-file", "owner-import-adapter", "owner-import-game", "owner-import-language"]) {
      if ($(id)) $(id).disabled = state.busy;
    }
  }

  function ensureDialog() {
    if (state.dialog) return state.dialog;
    // Lazy mounting protects pre-existing inventory/scanner dialog order.
    const dialog = template.content.firstElementChild.cloneNode(true);
    document.body.append(dialog);
    state.dialog = dialog;

    $("owner-import-preview").textContent = "Import collection";
    $("owner-import-preview-title").textContent = "Import results";
    $("owner-import-close").addEventListener("click", closeDialog);
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      closeDialog();
    });
    $("owner-import-form").addEventListener("submit", previewFile);
    $("owner-import-file").addEventListener("change", inspectFile);
    $("owner-import-commit").addEventListener("click", commitDrafts);
    $("owner-import-adapter").addEventListener("change", () => {
      inspectFile();
      updateMappingHelp();
    });
    $("owner-import-filter").addEventListener("change", (event) => {
      state.filter = event.currentTarget.value || "ALL";
      state.page = 0;
      renderCandidates();
    });
    $("owner-import-prev").addEventListener("click", () => {
      state.page = Math.max(0, state.page - 1);
      renderCandidates();
    });
    $("owner-import-next").addEventListener("click", () => {
      state.page += 1;
      renderCandidates();
    });
    $("owner-import-refresh-history").addEventListener("click", loadHistory);
    return dialog;
  }

  function hideMenu() {
    menu.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
  }
  trigger.addEventListener("click", (event) => {
    event.stopPropagation();
    menu.hidden = !menu.hidden;
    trigger.setAttribute("aria-expanded", String(!menu.hidden));
  });
  document.addEventListener("click", (event) => {
    if (!menu.hidden && !menu.contains(event.target) && event.target !== trigger) hideMenu();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") hideMenu();
  });
  menu.querySelectorAll("[data-owner-import-adapter]").forEach((button) => {
    button.addEventListener("click", () => openImport(button.dataset.ownerImportAdapter));
  });

  function resetPreview() {
    state.batch = null;
    state.candidates = [];
    state.summary = null;
    state.warnings = [];
    state.page = 0;
    state.filter = "ALL";
    if ($("owner-import-preview-section")) $("owner-import-preview-section").hidden = true;
    if ($("owner-import-commit")) {
      $("owner-import-commit").disabled = true;
      $("owner-import-commit").hidden = true;
    }
    if ($("owner-import-filter")) $("owner-import-filter").value = "ALL";
    if ($("owner-import-rows")) $("owner-import-rows").replaceChildren();
    for (const id of ["owner-import-summary", "owner-import-warnings", "owner-import-page"]) {
      $(id)?.replaceChildren();
    }
  }

  function clearUpload() {
    state.fileContents = null;
    state.headers = [];
    $("owner-import-form")?.reset();
    if ($("owner-import-file")) $("owner-import-file").value = "";
    $("owner-import-map-fields")?.replaceChildren();
    if ($("owner-import-map-details")) $("owner-import-map-details").open = false;
  }

  function closeDialog() {
    state.generation++;
    state.historyRevision++;
    clearUpload();
    resetPreview();
    setBusy(false);
    $("owner-import-history-list")?.replaceChildren();
    message("");
    if (state.dialog?.open) state.dialog.close();
  }

  async function openImport(adapter) {
    if (!KNOWN_ADAPTERS.has(adapter)) return;
    hideMenu();
    const dialog = ensureDialog();
    state.generation++;
    clearUpload();
    $("owner-import-adapter").value = adapter;
    resetPreview();
    setBusy(false);
    message("Upload your collection: verified matches are added as Draft; only uncertain rows need confirmation.");
    updateMappingHelp();
    if (!dialog.open) dialog.showModal();
    dialog.querySelector(".owner-import-dialog-body").scrollTop = 0;
    await loadHistory();
  }

  function updateMappingHelp() {
    const adapter = $("owner-import-adapter")?.value;
    const details = $("owner-import-map-details");
    if (details) details.hidden = adapter === "COLLECTR";
  }

  // Parse only a header record, including quoted delimiter/newline and a
  // UTF-8 BOM; leave authoritative CSV data parsing to FastAPI.
  function readHeaders(contents, delimiter) {
    const input = String(contents || "").replace(/^\uFEFF/, "");
    const result = [];
    let field = "";
    let quoted = false;
    for (let i = 0; i < input.length && i < 20000; i++) {
      const char = input[i];
      if (char === '"') {
        if (quoted && input[i + 1] === '"') {field += '"'; i++;}
        else quoted = !quoted;
      } else if (!quoted && char === delimiter) {
        result.push(field.trim()); field = "";
      } else if (!quoted && (char === "\n" || char === "\r")) {
        result.push(field.trim());
        return result.filter(Boolean).slice(0, 80);
      } else {
        field += char;
      }
    }
    if (field.trim()) result.push(field.trim());
    return result.filter(Boolean).slice(0, 80);
  }

  async function inspectFile() {
    if (state.busy) return;
    state.generation++;
    state.fileContents = null;
    state.headers = [];
    resetPreview();
    const file = $("owner-import-file").files?.[0];
    $("owner-import-map-fields").replaceChildren();
    if (!file) return;
    if (!/\.(csv|tsv)$/i.test(file.name)) {
      message("Choose a CSV or tab-separated TSV file.", "error");
      return;
    }
    if (file.size > 8_000_000) {
      message("The import limit is 8 MB per file.", "error");
      return;
    }
    const generation = state.generation;
    try {
      const contents = await file.text();
      if (generation !== state.generation || !state.dialog?.open ||
          file !== $("owner-import-file").files?.[0]) return;
      if (contents.length > 8_000_000) throw new Error("File contains more than 8 MB of text.");
      const headers = readHeaders(contents, /\.tsv$/i.test(file.name) ? "\t" : ",");
      if (!headers.length) throw new Error("No column headers were found in this file.");
      state.headers = headers;
      state.fileContents = contents;
      buildMappings(headers);
      message(`${file.name} · ${headers.length} headers detected. Import to add recognised cards and review the remainder.`);
    } catch (_error) {
      if (!current(generation) || file !== $("owner-import-file").files?.[0]) return;
      message("Could not read this CSV/TSV file. Export again as UTF-8 text.", "error");
    }
  }

  function buildMappings(headers) {
    const container = $("owner-import-map-fields");
    container.replaceChildren();
    for (const [key, label] of MAP_FIELDS) {
      const wrap = node("label", label);
      const select = document.createElement("select");
      select.dataset.ownerImportField = key;
      select.append(node("option", "Auto-detect"));
      select.firstChild.value = "";
      for (const header of headers) {
        const option = node("option", header);
        option.value = header;
        select.append(option);
      }
      wrap.append(select);
      container.append(wrap);
    }
  }

  function chosenMapping() {
    const mapped = {};
    $("owner-import-map-fields").querySelectorAll("[data-owner-import-field]").forEach((select) => {
      if (select.value) mapped[select.dataset.ownerImportField] = select.value;
    });
    return mapped;
  }

  async function requestPreview(event) {
    event.preventDefault();
    await previewFile();
  }

  async function previewFile(event) {
    event?.preventDefault?.();
    if (state.busy) return;
    const file = $("owner-import-file").files?.[0];
    if (!file || !state.fileContents || !state.headers.length) {
      message("Select a valid CSV or TSV file first.", "error");
      return;
    }
    const generation = state.generation;
    setBusy(true);
    message("Checking exact matches and adding recognised copies…");
    try {
      const preview = await apiRequest("/api/v1/owner/imports/upload", {
        method: "POST",
        body: JSON.stringify({
          filename: file.name,
          content: state.fileContents,
          adapter: $("owner-import-adapter").value,
          default_game: $("owner-import-game").value || null,
          default_language: $("owner-import-language").value || null,
          column_mapping: chosenMapping(),
        }),
      });
      if (generation !== state.generation || !state.dialog?.open) return;
      const stored = await apiRequest(
        `/api/v1/owner/imports/${encodeURIComponent(preview.batch_id)}`
      );
      if (generation !== state.generation || !state.dialog?.open) return;
      loadPreview(stored, preview);
      message(`${state.summary.added_units} copies added to your inventory. ${state.summary.review_rows} rows need confirmation. Nothing is published.`, "success");
      await refreshInventory();
      await loadHistory();
    } catch (_error) {
      if (generation !== state.generation || !state.dialog?.open) return;
      message("Import could not finish. Check Recent imports for any copies already added and rows still needing review; do not upload it as Other.", "error");
      await loadHistory();
    } finally {
      if (generation === state.generation) setBusy(false);
    }
  }

  function loadPreview(stored, compact = null) {
    if (!stored?.batch || !Array.isArray(stored.candidates)) {
      throw new Error("Invalid stored CSV preview");
    }
    state.batch = {
      id: String(stored.batch.id),
      status: stored.batch.status,
      automatic_intake: Boolean(stored.batch.automatic_intake),
      version: Number(stored.batch.version),
      adapter: stored.batch.adapter,
      source_rows: Number(stored.batch.source_rows || 0),
      physical_units: Number(stored.batch.physical_units || 0),
    };
    state.candidates = stored.candidates.map(normalizeCandidate);
    state.warnings = parseJSON(stored.batch.warnings, []);
    if (!Array.isArray(state.warnings)) state.warnings = [];
    const summary = {
      added_units: state.candidates.filter(x => x.status === "COMMITTED").reduce((total, x) => total + Number(x.quantity || 0), 0),
      review_units: state.candidates.filter(x => x.status === "REVIEW").reduce((total, x) => total + Number(x.quantity || 0), 0),
      ready_units: state.candidates.filter(x => x.status === "READY")
        .reduce((total, x) => total + Number(x.quantity || 0), 0),
      review_rows: state.candidates.filter(x => x.status === "REVIEW").length,
      skipped_rows: state.candidates.filter(x => x.status === "SKIPPED").length,
    };
    // Use authoritative totals when the mutation returns them.
    state.summary = {...summary, ...(compact?.summary || {})};
    state.filter = state.batch.automatic_intake && summary.review_rows ? "REVIEW" : "ALL";
    state.page = 0;
    $("owner-import-filter").value = state.filter;
    $("owner-import-preview-section").hidden = false;
    renderPreview();
  }

  function canCommit() {
    return Boolean(state.batch && state.batch.status === "PREVIEW" &&
      state.summary && Number.isInteger(state.batch.version) && (!state.batch.automatic_intake || state.summary.ready_units > 0));
  }

  function renderPreview() {
    const summary = $("owner-import-summary");
    summary.replaceChildren();
    for (const [value, title] of [
      [state.batch.physical_units, "Copies in source"],
      [state.summary.added_units, "Copies added to inventory"],
      [state.summary.review_rows, `Rows needing review (${state.summary.review_units} copies)`],
    ]) {
      const block = document.createElement("div");
      block.append(node("strong", String(value)), node("span", title));
      summary.append(block);
    }
    setText("owner-import-warnings",
      state.warnings.join(" ") +
      (state.batch.adapter === "COLLECTR"
        ? " Collectr re-exports reconcile changed quantities; do not import the same collection as Other."
        : " Other exports add new physical copies; only exact-file retries are deduplicated.")
    );
    const commit = $("owner-import-commit");
    commit.hidden = state.batch.status !== "PREVIEW" || (state.batch.automatic_intake && !state.summary.ready_units);
    commit.disabled = !canCommit() || state.busy;
    commit.textContent = "Add recognised cards; review the rest";
    renderCandidates();
  }

  function visibleCandidates() {
    return state.filter === "ALL" ? state.candidates :
      state.candidates.filter(x => x.status === state.filter);
  }

  function renderCandidates() {
    const list = $("owner-import-rows");
    list.replaceChildren();
    const candidates = visibleCandidates();
    const pages = Math.max(1, Math.ceil(candidates.length / PAGE_SIZE));
    state.page = Math.min(state.page, pages - 1);
    const start = state.page * PAGE_SIZE;
    const page = candidates.slice(start, start + PAGE_SIZE);
    setText("owner-import-page",
      candidates.length ? `${start + 1}–${Math.min(start + PAGE_SIZE, candidates.length)} of ${candidates.length}` : "0 rows"
    );
    $("owner-import-prev").disabled = state.page === 0;
    $("owner-import-next").disabled = state.page >= pages - 1;
    if (!page.length) {
      list.append(node("p", "No rows match this filter.", "owner-import-warnings"));
      return;
    }
    for (const candidate of page) {
      const normalized = candidate.normalized_record || {};
      const row = document.createElement("article");
      row.className = "owner-import-row";
      const info = document.createElement("div");
      info.append(node("strong", normalized.name || `Source row ${candidate.source_row}`));
      const delta = normalized.reconciliation === "SNAPSHOT_DELTA"
        ? `Previous ${normalized.previous_quantity ?? 0} · Snapshot ${normalized.snapshot_quantity ?? 0} · Add ${Math.max(0, Number(normalized.delta_quantity || 0))}`
        : `Qty ${candidate.quantity || 0}`;
      info.append(node("small", [
        normalized.game, normalized.set_name, normalized.card_number,
        normalized.language, delta,
      ].filter(Boolean).join(" · ")));
      const side = document.createElement("div");
      const detailsChanged = Array.isArray(normalized.collectr_details_changed)
        ? normalized.collectr_details_changed : [];
      const choseNewCopy = normalized.collectr_details_choice?.choice === "NEW_COPY";
      const probableMatch = detailsChanged.length && !choseNewCopy;
      side.append(node("strong",
        probableMatch ? "Probably the same card, now graded" :
        candidate.status === "READY" ? "Ready" :
        candidate.status === "SKIPPED" ? "Skipped" :
        candidate.status === "COMMITTED" ? "Imported" : "Needs review",
        "owner-import-status"));
      for (const change of detailsChanged) {
        const now = [change?.now?.grading_company, change?.now?.grade].filter(Boolean).join(" ");
        const units = Number(change?.units || 0);
        const copies = units === 1 ? "copy" : "copies";
        side.append(node("small", choseNewCopy
          ? `Treated as a new copy. ${units} held ungraded ${copies} of this card ${units === 1 ? "is" : "are"} no longer in Collectr: if you sold ${units === 1 ? "it" : "them"}, withdraw ${units === 1 ? "it" : "them"} from your inventory.`
          : `${units} held ungraded ${copies} of this card ${units === 1 ? "is" : "are"} gone from Collectr and this ${now} slab appeared, so it is counted as the same card, now graded (not a new copy). If instead you sold the ungraded ${copies} and bought this slab, treat it as a new copy.`));
      }
      if (probableMatch && ["PREVIEW", "COMMITTED"].includes(state.batch.status)) {
        const choice = document.createElement("div");
        choice.className = "owner-import-row-actions";
        const keep = node("button", "Same card, now graded");
        keep.type = "button";
        keep.disabled = true;
        keep.setAttribute("aria-pressed", "true");
        const newCopy = node("button", "Treat as a new copy");
        newCopy.type = "button";
        newCopy.setAttribute("aria-pressed", "false");
        newCopy.addEventListener("click", () => treatAsNewCopy(candidate, newCopy));
        choice.append(keep, newCopy);
        side.append(choice);
      }
      if (Array.isArray(candidate.issues) && candidate.issues.length) {
        side.append(node("small", candidate.issues.join(" · ").replace(/_/g, " ")));
      }
      if (candidate.status === "REVIEW" && state.batch.status === "PREVIEW") {
        const actions = document.createElement("div");
        actions.className = "owner-import-row-actions";
        const resolve = node("button", candidate.catalogue_id ? "Review details" : "Find match");
        resolve.type = "button";
        resolve.addEventListener("click", () => openCatalogueMatch(row, candidate));
        const skip = node("button", "Skip");
        skip.type = "button";
        skip.addEventListener("click", () => skipCandidate(candidate, skip));
        actions.append(resolve, skip);
        side.append(actions);
      }
      row.append(info, side);
      list.append(row);
    }
  }

  async function refreshInventory() {
    await Promise.allSettled([
      typeof loadOwnerInventory === "function" ? loadOwnerInventory() : Promise.resolve(),
      typeof loadOwnerOverview === "function" ? loadOwnerOverview() : Promise.resolve(),
    ]);
  }

  async function updateCandidate(result, generation) {
    if (!current(generation, String(result.batch_id))) return false;
    const stored = await apiRequest(`/api/v1/owner/imports/${encodeURIComponent(result.batch_id)}`);
    if (!current(generation, String(result.batch_id))) return false;
    loadPreview(stored, result);
    await refreshInventory();
    return current(generation, String(result.batch_id));
  }

  async function skipCandidate(candidate, button) {
    if (state.busy || !state.batch || !window.confirm(`Skip source row ${candidate.source_row}? It will not add this physical stock.`)) return;
    const batchId = state.batch.id, generation = state.generation;
    button.disabled = true;
    setBusy(true);
    try {
      const result = await apiRequest(
        `/api/v1/owner/imports/${encodeURIComponent(batchId)}/candidates/${encodeURIComponent(candidate.id)}/skip`,
        {method: "POST", body: JSON.stringify({version: state.batch.version})}
      );
      if (!current(generation, batchId) || !await updateCandidate(result, generation)) return;
      message(`Source row ${candidate.source_row} will not be added.`, "success");
    } catch (_error) {
      if (!current(generation, batchId)) return;
      message("This row could not be skipped. Refresh the import preview and retry.", "error");
    } finally {
      if (current(generation, batchId)) { setBusy(false); button.disabled = false; }
    }
  }

  async function treatAsNewCopy(candidate, button) {
    const units = (candidate.normalized_record?.collectr_details_changed || [])
      .reduce((sum, change) => sum + Number(change?.units || 0), 0);
    if (state.busy || !state.batch || !window.confirm(
      `Treat source row ${candidate.source_row} as a new copy? ${units} new ${units === 1 ? "copy is" : "copies are"} added as ${units === 1 ? "a draft" : "drafts"}. The held ungraded ${units === 1 ? "copy stays" : "copies stay"} in your inventory until you withdraw ${units === 1 ? "it" : "them"}.`
    )) return;
    const batchId = state.batch.id, generation = state.generation;
    button.disabled = true;
    setBusy(true);
    try {
      const result = await apiRequest(
        `/api/v1/owner/imports/${encodeURIComponent(batchId)}/candidates/${encodeURIComponent(candidate.id)}/new-copy`,
        {method: "POST", body: JSON.stringify({version: state.batch.version})}
      );
      if (!current(generation, batchId) || !await updateCandidate(result, generation)) return;
      message(`Source row ${candidate.source_row} is treated as a new copy.`, "success");
    } catch (_error) {
      if (!current(generation, batchId)) return;
      message("This row could not be changed. Refresh the import preview and retry.", "error");
    } finally {
      if (current(generation, batchId)) { setBusy(false); button.disabled = false; }
    }
  }

  function cardDetailReview(candidate) {
    if (candidate.normalized_record?.product_type !== "CARD") return null;
    const normalized = candidate.normalized_record || {};
    const issues = candidate.issues || [];
    const needsCorrection = issues.some(issue => CARD_DETAIL_ISSUES.has(issue));
    const details = document.createElement("details");
    details.className = "owner-import-card-details";
    details.open = needsCorrection;
    details.append(node("summary", needsCorrection ? "Check condition or slab details" : "Condition and slab details"));
    const enabledLabel = node("label", "");
    enabledLabel.className = "owner-import-correction-toggle";
    const enabled = document.createElement("input");
    enabled.type = "checkbox";
    enabled.checked = needsCorrection;
    enabled.setAttribute("aria-label", "Correct card condition or slab details");
    enabledLabel.append(enabled, node("span", "Correct these details"));
    const fields = document.createElement("div");
    fields.className = "owner-import-card-fields";
    const selectField = (title, choices) => {
      const label = node("label", title);
      const control = document.createElement("select");
      control.setAttribute("aria-label", title);
      for (const [value, text] of choices) {
        const option = node("option", text); option.value = value; control.append(option);
      }
      label.append(control); fields.append(label);
      return control;
    };
    const textField = (title, maxLength, value) => {
      const label = node("label", title);
      const control = document.createElement("input");
      control.type = "text"; control.maxLength = maxLength; control.value = value || "";
      control.setAttribute("aria-label", title);
      label.append(control); fields.append(label);
      return control;
    };
    const cardState = selectField("Card format", [["", "Choose ungraded or graded"], ["RAW", "Ungraded card"], ["GRADED", "Graded slab"]]);
    const gradeProblem = issues.some(issue => CARD_DETAIL_ISSUES.has(issue) && issue !== "unrecognised_card_condition");
    cardState.value = gradeProblem ? "" : (normalized.grading_company && normalized.grade ? "GRADED" : "RAW");
    const condition = selectField("Raw card condition", [
      ["", "Choose a condition"], ["UNKNOWN", "Not assessed yet"],
      ...["Near Mint", "Lightly Played", "Moderately Played", "Heavily Played", "Damaged"].map(value => [value, value]),
    ]);
    condition.value = issues.includes("unrecognised_card_condition") ? "" : (normalized.condition || "UNKNOWN");
    const company = textField("Grading company", 40, normalized.grading_company);
    const grade = textField("Grade on slab label", 40, normalized.grade);
    const certificate = textField("Certificate number (optional)", 120, normalized.certificate_number);
    const hint = node("small", "Use the condition of your own card or the details printed on its slab. Leave an unassessed condition as Not assessed yet.");
    const update = () => {
      const active = enabled.checked, graded = cardState.value === "GRADED";
      fields.hidden = !active; hint.hidden = !active;
      cardState.disabled = !active; cardState.required = active;
      condition.parentElement.hidden = graded || !cardState.value;
      condition.disabled = !active || graded || !cardState.value;
      condition.required = active && cardState.value === "RAW";
      for (const control of [company, grade, certificate]) {
        control.parentElement.hidden = !graded; control.disabled = !active || !graded;
      }
      company.required = grade.required = active && graded;
    };
    enabled.addEventListener("change", update); cardState.addEventListener("change", update);
    details.append(enabledLabel, fields, hint); update();
    return {element: details, read() {
      if (!enabled.checked) return {ok: true, value: null};
      for (const control of [cardState, condition, company, grade, certificate]) {
        if (!control.disabled && !control.checkValidity()) {
          details.open = true; control.reportValidity(); return {ok: false};
        }
      }
      const graded = cardState.value === "GRADED";
      if (graded && (!company.value.trim() || !grade.value.trim())) {
        message("Enter the grading company and grade from the slab label.", "error"); return {ok: false};
      }
      if (graded && certificate.value.trim() && Number(candidate.quantity) !== 1) {
        message("A certificate identifies one slab. Split this source row into individual slabs before importing certificates.", "error"); return {ok: false};
      }
      return {ok: true, value: {
        card_state: cardState.value,
        condition: graded || condition.value === "UNKNOWN" ? null : condition.value,
        grading_company: graded ? company.value.trim() : null,
        grade: graded ? grade.value.trim() : null,
        certificate_number: graded ? certificate.value.trim() || null : null,
      }};
    }};
  }

  async function openCatalogueMatch(row, candidate) {
    if (row.querySelector(".owner-import-resolver")) return;
    const section = document.createElement("section");
    section.className = "owner-import-resolver";
    const input = document.createElement("input");
    input.type = "search";
    input.placeholder = "Search existing card name, number or set";
    input.maxLength = 150;
    const normalized = candidate.normalized_record || {};
    input.value = [normalized.card_number || normalized.name, normalized.set_name]
      .filter(Boolean).join(" ").slice(0, 150);
    const search = node("button", "Search Drop Rate catalogue");
    search.type = "button";
    const languageLabel = node("label", "Confirm language only when missing or conflicting");
    const language = document.createElement("select");
    language.setAttribute("aria-label", "Card language confirmation");
    for (const [value, text] of [["", "Use selected card language"], ["English", "English"], ["Japanese", "Japanese"], ["Chinese", "Chinese"], ["Korean", "Korean"], ["French", "French"], ["German", "German"], ["Italian", "Italian"], ["Spanish", "Spanish"], ["Portuguese", "Portuguese"]]) {
      const option = node("option", text); option.value = value; language.append(option);
    }
    languageLabel.append(language);
    const cardDetails = cardDetailReview(candidate);
    const results = document.createElement("div");
    results.className = "owner-import-resolver-results";
    const generation = state.generation, batchId = state.batch?.id;
    let searchRevision = 0;
    const runSearch = async () => {
      const revision = ++searchRevision;
      const term = input.value.trim();
      const relevant = () => current(generation, batchId) && section.isConnected
        && revision === searchRevision && input.value.trim() === term;
      if (!relevant()) return;
      if (term.length < 2) {
        results.replaceChildren(node("p", "Enter at least two characters."));
        return;
      }
      search.disabled = true;
      results.replaceChildren(node("small", "Searching existing catalogue…"));
      try {
        const url = new URLSearchParams({q: term, product_type: normalized.product_type || "CARD"});
        const data = await apiRequest(`/api/v1/owner/imports/catalogue-search?${url.toString()}`);
        if (!relevant()) return;
        results.replaceChildren();
        if (!Array.isArray(data.items) || !data.items.length) {
          results.append(node("small",
            "No existing match. Ask Drop Rate to review the missing catalogue identity, or skip this source row."));
          return;
        }
        for (const item of data.items) {
          const itemRow = document.createElement("div");
          itemRow.className = "owner-import-resolver-result";
          const description = document.createElement("div");
          description.append(node("strong", item.name || "Catalogue item"));
          description.append(node("small", [
            item.game, item.set_name, item.card_number, item.variant, item.language,
          ].filter(Boolean).join(" · ")));
          const choose = node("button", state.batch.automatic_intake ? "Confirm and add" : "Confirm match");
          choose.type = "button";
          choose.addEventListener("click", () => {
            if (!relevant()) return;
            const correction = cardDetails?.read() || {ok: true, value: null};
            if (correction.ok) resolveCandidate(candidate, item.id, choose, language.value || null, correction.value);
          });
          itemRow.append(description, choose);
          results.append(itemRow);
        }
      } catch (_error) {
        if (relevant()) results.replaceChildren(node("small", "Catalogue search unavailable. Try again."));
      } finally {
        if (current(generation, batchId) && revision === searchRevision) search.disabled = false;
      }
    };
    search.addEventListener("click", runSearch);
    input.addEventListener("input", () => {
      searchRevision++;
      search.disabled = false;
      results.replaceChildren(node("small", "Search to see matches for the updated text."));
    });
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {event.preventDefault();runSearch();}
    });
    section.append(input, search, languageLabel);
    if (cardDetails) section.append(cardDetails.element);
    section.append(results);
    row.append(section);
    input.focus();
    await runSearch();
  }

  async function resolveCandidate(candidate, catalogueId, button, language = null, cardDetails = null) {
    if (state.busy || !state.batch) return;
    const batchId = state.batch.id, generation = state.generation;
    button.disabled = true;
    setBusy(true);
    try {
      const result = await apiRequest(
        `/api/v1/owner/imports/${encodeURIComponent(batchId)}/candidates/${encodeURIComponent(candidate.id)}/resolve`,
        {
          method: "POST",
          body: JSON.stringify({version: state.batch.version, catalogue_id: catalogueId, language,
            ...(cardDetails ? {card_details: cardDetails} : {})}),
        }
      );
      if (!current(generation, batchId) || !await updateCandidate(result, generation)) return;
      message(result.candidate?.status === "COMMITTED" ? "Confirmed card added to your collection." : "Match saved. Any remaining missing facts still need confirmation.", "success");
    } catch (error) {
      if (!current(generation, batchId)) return;
      const detail = [409, 422].includes(error.status) && typeof error.message === "string"
        ? error.message.slice(0, 300) : "";
      message(detail || "Confirmation could not finish. Refresh the import to check its current result before retrying.", "error");
    } finally {
      if (current(generation, batchId)) { setBusy(false); button.disabled = false; }
    }
  }

  async function commitDrafts() {
    if (!canCommit() || state.busy) return;
    const batchId = state.batch.id, generation = state.generation;
    setBusy(true);
    message("Creating your Draft physical inventory. Nothing will publish to Shopify.");
    try {
      const result = await apiRequest(
        `/api/v1/owner/imports/${encodeURIComponent(batchId)}/commit`,
        {method: "POST", body: JSON.stringify({version: state.batch.version})}
      );
      if (!current(generation, batchId)) return;
      const stored = await apiRequest(`/api/v1/owner/imports/${encodeURIComponent(batchId)}`);
      if (!current(generation, batchId)) return;
      loadPreview(stored);
      message(`${state.summary.added_units} copies added. ${state.summary.review_rows} rows still need confirmation. Nothing is published.`, "success");
      await loadHistory();
      if (!current(generation, batchId)) return;
      // Account-level inventory is the only affected UI. Avoid new
      // publication/AI enrichment/settlement side effects.
      await Promise.allSettled([
        typeof loadOwnerInventory === "function" ? loadOwnerInventory() : Promise.resolve(),
        typeof loadOwnerOverview === "function" ? loadOwnerOverview() : Promise.resolve(),
      ]);
    } catch (_error) {
      if (current(generation, batchId)) message("Import could not finish. Refresh this batch to check which copies were already added before retrying.", "error");
    } finally {
      if (current(generation, batchId)) setBusy(false);
    }
  }

  function importAge(createdAt) {
    const started = Date.parse(createdAt || "");
    if (!Number.isFinite(started)) return "earlier";
    const days = Math.floor(Math.max(0, Date.now() - started) / 86_400_000);
    if (days === 0) return "today";
    if (days === 1) return "1 day ago";
    if (days < 14) return `${days} days ago`;
    return `${Math.floor(days / 7)} weeks ago`;
  }

  async function cancelImport(entry, button) {
    if (state.busy || !window.confirm(
      `Cancel the import "${entry.filename || "CSV import"}"? Copies it added are withdrawn from your inventory (their history is kept). This cannot be undone.`
    )) return;
    const generation = state.generation;
    button.disabled = true;
    setBusy(true);
    try {
      const result = await apiRequest(
        `/api/v1/owner/imports/${encodeURIComponent(entry.id)}/cancel`, {method: "POST", body: "{}"}
      );
      if (!current(generation)) return;
      if (state.batch?.id === String(entry.id)) resetPreview();
      message(String(result?.message || "Import cancelled."), "success");
      await refreshInventory();
      await loadHistory();
    } catch (error) {
      if (!current(generation)) return;
      const blocking = Array.isArray(error?.detail?.blocking_copies) ? error.detail.blocking_copies : [];
      if (blocking.length) {
        message(`This import cannot be cancelled. These copies have moved on: ${blocking.slice(0, 20)
          .map(item => `${item.inventory_code} (${String(item.status || "").toLowerCase()})`).join(", ")}. Nothing was changed.`, "error");
      } else if (error?.status === 503) {
        message("Cancelling an import is not available yet. Finish it instead, or ask Drop Rate.", "error");
      } else {
        message("This import could not be cancelled. Refresh and try again.", "error");
      }
    } finally {
      if (current(generation)) { setBusy(false); button.disabled = false; }
    }
  }

  async function loadHistory() {
    if (!state.dialog?.open) return;
    const generation = state.generation, revision = ++state.historyRevision;
    const list = $("owner-import-history-list");
    list.replaceChildren(node("small", "Checking previous imports…"));
    try {
      const data = await apiRequest("/api/v1/owner/imports?limit=8");
      if (!current(generation) || revision !== state.historyRevision) return;
      list.replaceChildren();
      const rows = Array.isArray(data.items) ? data.items : [];
      if (!rows.length) {
        list.append(node("small", "No previous collection imports."));
        return;
      }
      for (const entry of rows) {
        const row = document.createElement("div");
        row.className = "owner-import-history-row";
        const copy = document.createElement("div");
        copy.append(node("strong", entry.filename || "CSV import"));
        copy.append(node("small", [
          entry.adapter, entry.source_rows ? `${entry.source_rows} source rows` : "",
          entry.status === "PREVIEW" ? `Unfinished · started ${importAge(entry.created_at)}` :
          entry.status === "CANCELLED" ? "Cancelled" : entry.status,
        ].filter(Boolean).join(" · ")));
        if (entry.status === "PREVIEW") {
          row.classList.add("is-unfinished");
          copy.append(node("small",
            "Finish it to review the remaining rows, or cancel it: copies it added are withdrawn (their history is kept) and your next export can be imported."));
          const cancel = node("button", "Cancel import");
          cancel.type = "button";
          cancel.addEventListener("click", () => cancelImport(entry, cancel));
          const resume = node("button", "Finish import");
          resume.type = "button";
          resume.addEventListener("click", async () => {
            if (state.busy) return;
            const generation = ++state.generation;
            setBusy(true);
            resume.disabled = true;
            try {
              const stored = await apiRequest(
                `/api/v1/owner/imports/${encodeURIComponent(entry.id)}`
              );
              if (!current(generation)) return;
              loadPreview(stored);
              message("Import restored. Added copies stay in your inventory; review only the remaining rows.");
            } catch (_error) {
              if (current(generation)) message("Could not resume this import. Refresh and try again.", "error");
            } finally {
              if (current(generation)) { setBusy(false); resume.disabled = false; }
            }
          });
          const actions = document.createElement("div");
          actions.className = "owner-import-history-actions";
          actions.append(resume, cancel);
          row.append(copy, actions);
        } else {
          row.append(copy, node("small", entry.status === "CANCELLED" ? "Cancelled" : "Completed"));
        }
        list.append(row);
      }
    } catch (_error) {
      if (current(generation) && revision === state.historyRevision) {
        list.replaceChildren(node("small", "Import history unavailable."));
      }
    }
  }

  window.addEventListener("hub-session-cleared", () => { hideMenu(); closeDialog(); });
  document.addEventListener("owner-view-changed", (event) => {
    if (event.detail?.view !== "inventory") {
      hideMenu();
      closeDialog();
    }
  });
  $("owner-logout-button")?.addEventListener("click", () => {
    hideMenu();
    closeDialog();
  }, {capture: true});
})();
