/* Founders: the scan bench labelling page (Plan 25 Section D2; mobile redesign 9 Dec 2026).
   One thumb, one glance, one tap per photo, with the cards beside you:
   - header: "12 of 294" and a thin progress bar; Back / Skip / Close; the breakdown behind an info button;
   - the photo as large as the screen allows (tap: full screen, pinch to zoom), with two close-ups cut from it:
     the card-number line and the name line;
   - step A "Which card is it?" (only when the candidates are different cards), then step B "Which version?"
     (only when that card has more than one printing). Step B shows only what tells the printings apart, and
     marks the words that differ;
   - tapping a stock picture opens a side-by-side compare with "This one" and "Back": choosing is always a
     button, never the picture, so a zoom tap cannot label anything;
   - the bottom bar, always visible: "None of these" (search; "Not in our catalogue" is inside the search),
     "Right card, not sure which version" (step B only), "Can't tell from this photo";
   - after a choice a brief "Saved" tick and the next photo; Undo for 10 s (and Back); every label is saved
     at once, so closing and coming back resumes; the next photos are fetched ahead.
   Shown blind: no reader guess, no scores, neutral order (card number, then set code), nothing pre-selected.
   All styling lives in founder-scan-bench.css: this script never adds a <style> element or a style attribute
   (the CSP blocks both). Values are text, never HTML. */
"use strict";
(() => {
  if (typeof apiRequest !== "function") return;
  const API = "/api/v1/founder/scan-bench";
  const groups = () => document.querySelector("#business-content .founder-control-groups");
  const node = (tag, cls, text) => {
    const el = document.createElement(tag); if (cls) el.className = cls;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  };
  const button = (cls, text, onClick) => {
    const el = node("button", cls, text); el.type = "button"; el.addEventListener("click", onClick); return el;
  };
  const iconButton = (icon, text, onClick) => {
    const el = button("dr-bench-icon", "", onClick);
    el.append(node("span", "dr-bench-icon-glyph", icon), node("span", "dr-bench-icon-text", text));
    el.setAttribute("aria-label", text);
    return el;
  };
  const httpsUrl = value => typeof value === "string" && /^https:\/\//.test(value) ? value : null;
  // Our own routes only: the bench's photo and candidate pictures, and (9 Dec) the other versions' pictures through
  // the catalogue's image proxy.
  const benchUrl = value => typeof value === "string"
    && (value.startsWith(`${API}/`) || value.startsWith("/api/v1/catalogue-browser/reference-image?")) ? value : null;
  const token = () => (typeof state !== "undefined" ? state.session?.access_token : null);
  const lockPage = locked => document.body.classList.toggle("dr-bench-open", locked);
  const GROUP_NAMES = {UNLABELLED: "never labelled", SUSPECT_TAP_RECHECK: "to check again", RANK_BUG_8DEC: "8 Dec rechecks", PRINTING_UNKNOWN: "printing unknown",
    FOUNDER_ADDED: "added by you", CARDSIGHT_ASSISTED: "assisted rechecks", SELLER_RECHECK: "seller rechecks"};
  const UNDO_MS = 10000;

  // --- the founders' panel ---------------------------------------------------------------
  const panel = node("section", "founder-control-group dr-bench-panel");
  panel.setAttribute("aria-label", "Scan bench labelling");
  panel.hidden = true;
  const open = button("primary-button dr-bench-start", "Open scan bench", () => openBench());
  const advanced = node("details", "dr-bench-advanced");
  advanced.append(node("summary", "", "Advanced"));
  const extraBox = node("textarea", "dr-bench-ids"); extraBox.rows = 2;
  extraBox.placeholder = "Scan ids to add to the queue (one per line)";
  const extraStatus = node("p", "muted");
  const addExtra = button("ghost-button", "Add to queue", async () => {
    const ids = extraBox.value.split(/[\s,]+/).filter(v => /^[0-9a-f-]{36}$/i.test(v));
    if (!ids.length) { extraStatus.textContent = "No scan ids found."; return; }
    try {
      const data = await apiRequest(`${API}/queue-extra`, {method: "POST", body: JSON.stringify({run_ids: ids})});
      extraStatus.textContent = `Added ${data.added} of ${data.asked}.`; extraBox.value = "";
    } catch (error) { extraStatus.textContent = `Not added: ${error.message}`; }
  });
  // Withdraw one of your own labels by scan id (appends a WITHDRAWN row; nothing is deleted). For a label made
  // by mistake on this account that Undo can no longer reach.
  const withdrawBox = node("input", "dr-bench-withdraw-id"); withdrawBox.type = "text";
  withdrawBox.placeholder = "Scan id of your label to withdraw"; withdrawBox.setAttribute("aria-label", "Scan id of your label to withdraw");
  const withdrawStatus = node("p", "muted");
  const withdrawButton = button("ghost-button", "Withdraw my label", async () => {
    const id = withdrawBox.value.trim();
    if (!/^[0-9a-f-]{36}$/i.test(id)) { withdrawStatus.textContent = "That is not a scan id."; return; }
    try {
      const data = await apiRequest(`${API}/withdraw`, {method: "POST", body: JSON.stringify({run_id: id})});
      withdrawStatus.textContent = `Withdrawn (your ${String(data.withdrawn_level || "").toLowerCase().replace("_", " ")} label). The scan is back in the queue.`;
      withdrawBox.value = "";
    } catch (error) { withdrawStatus.textContent = `Not withdrawn: ${error.message}`; }
  });
  const reviewOpen = button("ghost-button", "Review printing labels", () => openReview());
  const reviewResults = button("ghost-button", "Label review results", () => showReviewResults());
  const reviewStatus = node("p", "muted");
  advanced.append(extraBox, addExtra, extraStatus, withdrawBox, withdrawButton, withdrawStatus,
    reviewOpen, reviewResults, reviewStatus);
  // A direct way in on the phone: a "Founders" group in More (Account & tools) with "Train the scanner",
  // founders only. Built like workspace-shell.js's own tool groups, which replace More's original grid.
  // It is in the page only while founder access is confirmed (never a hidden copy for everyone else).
  const moreEntry = node("section", "workspace-tool-group dr-bench-more-entry");
  const moreGrid = node("div", "workspace-tool-grid");
  const moreButton = button("app-more-link dr-bench-more-button", "", () => openBench());
  const moreIcon = node("span", "workspace-tool-icon"); moreIcon.setAttribute("aria-hidden", "true");
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  for (const [k, v] of Object.entries({viewBox: "0 0 24 24", width: "20", height: "20", fill: "none", stroke: "currentColor",
    "stroke-width": "1.7", "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true", focusable: "false",
    class: "workspace-icon"})) svg.setAttribute(k, v);
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", "M8 3H5a2 2 0 0 0-2 2v3 M16 3h3a2 2 0 0 1 2 2v3 M3 16v3a2 2 0 0 0 2 2h3 M21 16v3a2 2 0 0 1-2 2h-3 M7 12h10");
  svg.append(path); moreIcon.append(svg);
  const moreCopy = node("span");
  moreCopy.append(node("strong", "", "Train the scanner"), node("small", "", "Tap the card each scan photo really is"));
  moreButton.append(moreIcon, moreCopy);
  moreGrid.append(moreButton);
  moreEntry.append(node("h2", "", "Founders"), moreGrid);
  panel.append(node("h2", "", "Train the scanner"),
    node("p", "dr-bench-intro", "Help train the scanner: we show you a photo you scanned, you tap the card it really is."),
    open, advanced);

  // --- the full-screen bench -------------------------------------------------------------
  const bench = node("div", "dr-bench"); bench.hidden = true;
  bench.setAttribute("role", "dialog"); bench.setAttribute("aria-label", "Scan bench");
  const top = node("div", "dr-bench-top");
  const progress = node("span", "dr-bench-progress", "");
  const infoToggle = iconButton("ⓘ", "Info", () => { info.hidden = !info.hidden; });
  top.append(progress, infoToggle, iconButton("↶", "Back", () => back()), iconButton("⏭", "Skip", () => skip()),
    iconButton("✕", "Close", () => closeBench()));
  const meter = node("progress", "dr-bench-meter"); meter.max = 1; meter.value = 0;
  const info = node("div", "dr-bench-info"); info.hidden = true;
  const groupLine = node("p", "dr-bench-groups", "");
  info.append(groupLine, node("p", "dr-bench-hint",
    "Have the card in front of you if you can. If you can't see which version it is, choose “Right card, not sure which version” rather than guess."));
  const unsent = node("p", "dr-bench-unsent", "");
  const body = node("div", "dr-bench-body");
  const bar = node("div", "dr-bench-bar");
  const noneButton = button("dr-bench-choice", "None of these", () => openSearch());
  const unsureButton = button("dr-bench-choice", "Right card, not sure which version", () => notSureWhichVersion());
  const cantTellButton = button("dr-bench-choice", "Can't tell from this photo", () => answer({level: "CANT_TELL", picked_via: "CANT_TELL_BUTTON"}));
  bar.append(noneButton, unsureButton, cantTellButton);
  const toast = node("div", "dr-bench-toast"); toast.hidden = true;
  toast.setAttribute("role", "status");
  const toastText = node("span", "dr-bench-toast-text", "✓ Saved");
  toast.append(toastText, button("dr-bench-toast-undo", "Undo", () => { hideToast(); back(); }));
  // Search: a card that is not among the candidates; "Not in our catalogue" lives here.
  const sheet = node("div", "dr-bench-sheet"); sheet.hidden = true;
  sheet.setAttribute("role", "dialog"); sheet.setAttribute("aria-label", "Search for the card");
  const searchInput = node("input", "dr-bench-search"); searchInput.type = "search";
  searchInput.placeholder = "Card number or name"; searchInput.setAttribute("aria-label", "Card number or name");
  const searchList = node("ul", "dr-bench-results");
  const searchStatus = node("p", "dr-bench-search-status", "");
  const notInCatalogue = button("dr-bench-choice dr-bench-nic", "Not in our catalogue", () => answer({level: "NOT_IN_CATALOGUE", picked_via: "NOT_IN_CATALOGUE_BUTTON"}));
  notInCatalogue.hidden = true;
  sheet.append(node("p", "dr-bench-step-title", "Find the card"), searchInput, searchStatus, searchList, notInCatalogue,
    button("dr-bench-choice dr-bench-secondary", "Back to the photo", () => { sheet.hidden = true; }));
  // Full-size photo (pinch to zoom) and the side-by-side compare.
  const viewer = node("div", "dr-bench-viewer"); viewer.hidden = true;
  viewer.setAttribute("role", "dialog"); viewer.setAttribute("aria-label", "Photo, full size");
  const viewerImg = node("img", "dr-bench-viewer-img"); viewerImg.alt = "Scan photo, full size";
  viewer.append(viewerImg, node("p", "dr-bench-viewer-hint", "Pinch to zoom · tap to close"));
  viewer.addEventListener("click", () => { viewer.hidden = true; });
  const compareView = node("div", "dr-bench-compare"); compareView.hidden = true;
  compareView.setAttribute("role", "dialog"); compareView.setAttribute("aria-label", "Compare your photo with this version");
  const comparePhoto = node("img", "dr-bench-compare-img"); comparePhoto.alt = "Your photo";
  const compareStock = node("img", "dr-bench-compare-img"); compareStock.alt = "Stock picture";
  const compareText = node("div", "dr-bench-compare-text");
  let comparing = null;   // what "This one" chooses in the compare view (a function), or null
  const compareThis = button("dr-bench-choice dr-bench-primary", "This one", () => { if (comparing) comparing(); });
  const comparePanes = node("div", "dr-bench-compare-panes");
  const yours = node("figure", "dr-bench-compare-pane"); yours.append(comparePhoto, node("figcaption", "", "Your photo"));
  const theirsCaption = node("figcaption", "", "This version");
  const theirs = node("figure", "dr-bench-compare-pane"); theirs.append(compareStock, theirsCaption);
  comparePanes.append(yours, theirs);
  const compareBar = node("div", "dr-bench-bar dr-bench-bar-two");
  compareBar.append(button("dr-bench-choice dr-bench-secondary", "Back", () => { compareView.hidden = true; }), compareThis);
  compareView.append(comparePanes, compareText, compareBar);
  bench.append(top, meter, info, unsent, body, bar, toast, sheet, viewer, compareView);
  document.body.append(bench);

  // --- Printing label review: about 50 sample groups, one at a time (labels are worked out on read) ---
  const review = node("div", "dr-bench"); review.hidden = true;
  review.setAttribute("role", "dialog"); review.setAttribute("aria-label", "Printing label review");
  const reviewProgress = node("span", "dr-bench-progress", "");
  const reviewTop = node("div", "dr-bench-top");
  reviewTop.append(reviewProgress, button("dr-bench-small", "Close", () => { review.hidden = true; lockPage(false); }));
  const reviewHint = node("p", "dr-bench-hint",
    "Do these labels say truly what is different between the printings? Wrong if any label is wrong.");
  const reviewBody = node("div", "dr-bench-body");
  const reviewNote = node("input", "dr-bench-review-note"); reviewNote.placeholder = "Note (optional): which label, why";
  const reviewActions = node("div", "dr-bench-bar dr-bench-bar-three");
  let reviewGroup = null, reviewBusy = false;
  reviewActions.append(button("dr-bench-choice", "Labels right", () => saveReview("RIGHT")),
    button("dr-bench-choice", "A label is wrong", () => saveReview("WRONG")),
    button("dr-bench-choice", "Can't tell", () => saveReview("CANT_TELL")));
  review.append(reviewTop, reviewHint, reviewBody, reviewNote, reviewActions);
  document.body.append(review);
  function renderReview(data) {
    reviewGroup = data.group;
    reviewProgress.textContent = `${Number(data.done) || 0} done · ${Number(data.left) || 0} left`;
    reviewNote.value = "";
    if (!reviewGroup) { reviewBody.replaceChildren(node("p", "dr-bench-msg", "All sample groups reviewed. Thank you.")); return; }
    const grid = node("div", "dr-bench-grid");
    for (const printing of reviewGroup.printings || []) {
      const box = node("div", "dr-bench-tile");
      const src = httpsUrl(printing.image_url);
      if (src) {
        const img = node("img", "dr-bench-pic"); img.src = src; img.alt = `Stock picture: ${printing.provider_id}`;
        img.referrerPolicy = "no-referrer"; img.loading = "lazy"; box.append(img);
      } else box.append(node("span", "dr-bench-pic dr-bench-nopic", "No picture"));
      box.append(node("em", `dr-bench-label ${printing.class || ""}`, printing.label),
        node("span", "dr-bench-line", [printing.provider_id, printing.set_name, printing.rarity].filter(Boolean).join(" · ")));
      for (const line of printing.evidence || []) box.append(node("small", "dr-bench-evidence", line));
      grid.append(box);
    }
    reviewBody.replaceChildren(node("p", "dr-bench-msg",
      `${reviewGroup.number_key} · ${reviewGroup.language} · ${reviewGroup.provider}`), grid);
    reviewBody.scrollTop = 0;
  }
  async function loadReview() {
    reviewBody.replaceChildren(node("p", "dr-bench-msg", "Loading…"));
    try { renderReview(await apiRequest(`${API}/label-review`)); }
    catch (error) { reviewBody.replaceChildren(node("p", "dr-bench-msg", `Could not load: ${error.message}`)); }
  }
  async function saveReview(verdict) {
    if (!reviewGroup || reviewBusy) return;
    reviewBusy = true;
    const g = reviewGroup;
    try {
      await apiRequest(`${API}/label-review`, {method: "POST", body: JSON.stringify({
        provider: g.provider, system_code: g.system_code, language: g.language, number_key: g.number_key,
        sample_class: g.sample_class, verdict, note: reviewNote.value.trim() || null})});
      await loadReview();
    } catch (error) { reviewProgress.textContent = `Not saved: ${error.message}`; }
    finally { reviewBusy = false; }
  }
  function openReview() {
    if (!allowed) return;
    review.hidden = false; lockPage(true); loadReview();
  }
  async function showReviewResults() {
    try {
      const data = await apiRequest(`${API}/label-review/results`);
      const all = data.by_class && data.by_class.ALL;
      const rate = value => value === null || value === undefined ? "–" : `${Math.round(value * 1000) / 10}%`;
      reviewStatus.textContent = all ? `Reviewed: ${all.RIGHT} right, ${all.WRONG} wrong, ${all.CANT_TELL} can't tell; ` +
        `error rate ${rate(all.error_rate)} (` + ["TEXT", "PICTURE", "SAME_ART", "UNCLEAR"].map(k =>
          `${k.toLowerCase().replace("_", " ")} ${rate(data.by_class[k].error_rate)}`).join(", ") + ")" : "No reviews yet.";
    } catch (error) { reviewStatus.textContent = `Could not load: ${error.message}`; }
  }

  let allowed = false, current = null, shownAt = 0, loading = false;
  const ahead = [];            // prefetched items: {item, photo (object URL) | null, pictures: Map, crops}
  const seen = new Set();      // run ids shown, queued or skipped this sitting (never fetched again)
  const history = [];          // [{entry, ref}] most recent last, for Back and Undo
  const outbox = [];           // labels and withdrawals waiting to be saved, in order
  // After Back or Undo: the withdrawal's ref, which the next answer for that scan replaces.
  let sending = false, replacing = null, toastTimer = null;
  // The count shown: the server leaves out every scan this page passes as "skip" (labelled, skipped, or merely
  // held ahead), so the scans held here but not yet answered are added back. "Left" then falls only when a scan
  // is labelled or skipped, never because the next ones were fetched ahead.
  // "Done" is the server's count from the first queue answer plus this page's own answers since (Back takes one
  // off). Later queue answers are not used for it: a label saved while a queue request is on its way would be
  // counted twice. "Left" needs no such care: every scan shown here is in the skip list, so labelling one never
  // changes the server's "remaining".
  let lastQueue = null, lastSkipped = new Set(), goneSinceFetch = [], answeredTotal = 0, baseDone = null;

  // Photos and stock pictures come from our own API with the founder's sign-in, kept in memory.
  async function blobUrl(url) {
    const auth = token(), safe = benchUrl(url);
    if (!auth || !safe) return null;
    try {
      const response = await fetch(safe, {headers: {Authorization: `Bearer ${auth}`}, cache: "no-store"});
      if (!response.ok) return null;
      return URL.createObjectURL(await response.blob());
    } catch { return null; }
  }
  function forget(entry) {
    if (entry.photo) URL.revokeObjectURL(entry.photo);
    for (const url of entry.pictures.values()) if (url) URL.revokeObjectURL(url);
  }
  function printingsOf(entry) {
    return (entry.item.cards || []).flatMap(card => (card.printings || []).map(printing => ({card, printing})));
  }
  // 9 Dec 2026 (owner: "some just show up as a black rectangle"): every tile's picture used to be fetched at once,
  // for this photo and every photo fetched ahead, through the API's six shared slots to slow publisher sites; a
  // picture that timed out left an empty black box. Now: one queue, this photo's pictures first, three at a time,
  // two retries, and a picture that still fails says so and can be tapped to try again.
  const keyOf = printing => printing.pkey || printing.candidate_id;
  const pictureQueue = [];
  let picturesRunning = 0;
  const PICTURE_SLOTS = 3, RETRY_MS = [1500, 4000];
  function paint(entry, key) {
    if (current !== entry) return;
    const url = entry.pictures.get(key);
    for (const box of bench.querySelectorAll(`[data-picture="${String(key).replace(/["\\]/g, "\\$&")}"]`)) {
      box.replaceWith(pictureNode(entry, key, box.dataset.alt || "Stock picture"));
    }
    if (url && url !== "failed" && compareStock.dataset.candidate === key) compareStock.src = url;
  }
  function pumpPictures() {
    pictureQueue.sort((a, b) => (b.entry === current) - (a.entry === current));
    while (picturesRunning < PICTURE_SLOTS && pictureQueue.length) {
      const job = pictureQueue.shift();
      picturesRunning++;
      blobUrl(job.url).then(async url => {
        for (let attempt = 0; !url && attempt < RETRY_MS.length; attempt++) {
          await new Promise(resolve => setTimeout(resolve, RETRY_MS[attempt]));
          url = await blobUrl(job.url);
        }
        job.entry.pictures.set(job.key, url || "failed");
        paint(job.entry, job.key);
      }).finally(() => { picturesRunning--; pumpPictures(); });
    }
  }
  function loadPictures(entry, again = null) {
    for (const {printing} of printingsOf(entry)) {
      const key = keyOf(printing);
      if (!printing.image_url || (entry.pictures.has(key) && key !== again)) continue;
      entry.pictures.set(key, null);
      pictureQueue.push({entry, key, url: printing.image_url});
    }
    pumpPictures();
  }
  // Two close-ups cut from the CARD, not from the photo (11 Dec 2026, owner: on a hand-held One Piece card a third
  // of the frame, "Name" showed cardboard and "Number" his fingers). The phone straightens a card only when its own
  // corner finder is sure; hand-held photos arrive as the whole guide crop. So the bench finds the card's outline
  // itself (findCardBox), turns it upright, and cuts the name line and the number from the card at the place each
  // game prints them. No confident outline: no close-ups (an empty or wrong close-up is worse than none), and the
  // photo says it can be tapped to zoom.
  const CARD_ASPECT = 63 / 88;
  // The card inside a bench photo (11 Dec 2026). Hand-held photos are not straightened on the phone when its corner
  // finder gives up, so the card can be a third of the frame with fingers and a sleeve around it. Edge-strength
  // profiles across the photo (only edges running along the line counted), at a few small tilts; the card is the
  // strongest set of four edges whose box is card-shaped. Null unless confident: then the close-ups are hidden.
  function findCardBox(image) {
    const H = 360, scale = H / image.naturalHeight, W = Math.max(40, Math.round(image.naturalWidth * scale));
    const canvas = document.createElement("canvas"); canvas.width = W; canvas.height = H;
    const context = canvas.getContext("2d", {willReadFrequently: true});
    if (!context) return null;
    let best = null;
    for (const degrees of [0, -2, 2, -4, 4]) {
      context.setTransform(1, 0, 0, 1, 0, 0);
      context.fillStyle = "#000"; context.fillRect(0, 0, W, H);
      context.translate(W / 2, H / 2); context.rotate(degrees * Math.PI / 180); context.translate(-W / 2, -H / 2);
      context.drawImage(image, 0, 0, W, H);
      const data = context.getImageData(0, 0, W, H).data;
      const grey = new Float32Array(W * H);
      for (let i = 0; i < W * H; i += 1) grey[i] = data[i * 4] * 0.299 + data[i * 4 + 1] * 0.587 + data[i * 4 + 2] * 0.114;
      const columns = new Float32Array(W), rows = new Float32Array(H);
      for (let y = 1; y < H - 1; y += 1) {
        for (let x = 1; x < W - 1; x += 1) {
          const i = y * W + x;
          const gx = (grey[i - W + 1] + 2 * grey[i + 1] + grey[i + W + 1]) - (grey[i - W - 1] + 2 * grey[i - 1] + grey[i + W - 1]);
          const gy = (grey[i + W - 1] + 2 * grey[i + W] + grey[i + W + 1]) - (grey[i - W - 1] + 2 * grey[i - W] + grey[i - W + 1]);
          if (Math.abs(gx) > Math.abs(gy) * 1.5 && y > H * 0.3 && y < H * 0.7) columns[x] += Math.abs(gx);
          if (Math.abs(gy) > Math.abs(gx) * 1.5 && x > W * 0.3 && x < W * 0.7) rows[y] += Math.abs(gy);
        }
      }
      const peaks = (values, lo, hi) => {
        const sorted = Array.from(values.slice(lo, hi + 1)).sort((a, b) => a - b);
        const median = Math.max(1, sorted[Math.floor(sorted.length / 2)]);
        const found = [];
        for (let i = lo; i <= hi; i += 1) {
          let top = true;
          for (let j = Math.max(lo, i - 5); j <= Math.min(hi, i + 5); j += 1) if (values[j] > values[i]) { top = false; break; }
          if (top) found.push({at: i, strength: values[i] / median});
        }
        return found.sort((a, b) => b.strength - a.strength).slice(0, 4);
      };
      const lefts = peaks(columns, Math.round(W * 0.01), Math.round(W * 0.45));
      const rights = peaks(columns, Math.round(W * 0.55), Math.round(W * 0.99));
      const tops = peaks(rows, Math.round(H * 0.01), Math.round(H * 0.45));
      const bottoms = peaks(rows, Math.round(H * 0.55), Math.round(H * 0.99));
      for (const l of lefts) for (const r of rights) for (const t of tops) for (const b of bottoms) {
        const width = r.at - l.at, height = b.at - t.at;
        if (width < W * 0.3 || height < H * 0.3) continue;
        const aspect = width / height, weakest = Math.min(l.strength, r.strength, t.strength, b.strength);
        const weight = Math.exp(-(((aspect - CARD_ASPECT) / 0.025) ** 2)) * (l.strength + r.strength + t.strength + b.strength)
          * Math.min(1, weakest / 3);
        if (!best || weight > best.weight) {
          best = {weight, aspect, weakest, degrees, x: l.at / W, y: t.at / H, w: width / W, h: height / H};
        }
      }
    }
    // Fable's rule: never a wrong close-up. Measured on 74 kept photos of the four games (11 Dec 2026): with every
    // edge at least 5.5 times the photo's median edge and the box within 0.0105 of the card's shape, 28 were found and
    // all 28 were right; the rest (wrong boxes, slabs, toploaders, weak edges) get no close-ups.
    if (!best || Math.abs(best.aspect - CARD_ASPECT) > 0.0105 || best.weakest < 5.5) return null;
    return best;
  }
  // Where each game prints its name and number: the shared file backend/app/static/card-boxes.json (one place for
  // this page and the reader experiment; the scanner builder owns it). Boxes are [x, y, w, h] fractions of the upright
  // card. Pokemon: the number is bottom left from Sword & Shield on and bottom right before; when the candidates do not
  // say which era, the whole bottom strip (never a guessed corner).
  let cardBoxes = null;
  const loadCardBoxes = () => cardBoxes || (cardBoxes = fetch("/assets/card-boxes.json", {cache: "no-cache"})
    .then(response => (response.ok ? response.json() : null)).catch(() => null));
  const MODERN_POKEMON = /^(sv|swsh|s\d|svp|svi|mew|obf|pal|par|paf|tef|twm|sfa|scr|ssp|pre|jtg|dri|blk|wht|ssh|rcl|daa|viv|bst|cre|evs|fst|brs|asr|pgo|lor|sit|crz|cpa|shf|cel)\b|scarlet|violet|sword|shield|paldea|\b151\b/i;
  const OLD_POKEMON = /^(sm|xy|bw|hgss|hs|dp|pl|ex|ecard|neo|base)\d|sun\s*&\s*moon|^xy\b|black\s*&\s*white|heartgold|diamond|platinum/i;
  function gameKey(entry, boxes) {
    const raw = String((entry.item.cards || [])[0]?.game || "");
    if (boxes.games?.[raw]) return raw;
    const key = raw.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ").trim();
    return boxes.aliases?.[key] || null;
  }
  function placesFor(entry, boxes) {
    const key = boxes && gameKey(entry, boxes), game = key && boxes.games[key];
    if (!game?.name || !game?.number) return null;   // a game whose layout is not measured: no close-ups, never a guess
    if (key !== "POKEMON_TCG") return {name: game.name, number: game.number};
    const sets = (entry.item.cards || []).flatMap(card => (card.printings || [])
      .map(p => `${p.set_code || ""} ${p.set_name || ""}`.trim())).filter(Boolean);
    const era = sets.length && sets.every(set => MODERN_POKEMON.test(set)) ? "number"
      : sets.length && sets.every(set => OLD_POKEMON.test(set)) ? "number_older" : "number_unknown_era";
    return {name: game.name, number: game[era] || game.number_unknown_era};
  }
  // The card, upright, on its own canvas: the phone's own corner finder first (the same rule the scanner uses when
  // it straightens), else findCardBox (hand-held photos, where the corner finder gives up). Null: no card found.
  function uprightCard(img) {
    const w = img.naturalWidth, h = img.naturalHeight;
    const canvasOf = (cw, ch) => { const c = document.createElement("canvas"); c.width = Math.round(cw); c.height = Math.round(ch); return c; };
    const S = window.DropRateScanner;
    if (S?.findCardCorners && S.warpCard && S.cardGeometry) {
      try {
        const k = Math.min(1, 400 / Math.max(w, h)), small = canvasOf(w * k, h * k);
        const sc = small.getContext("2d", {willReadFrequently: true});
        sc.drawImage(img, 0, 0, small.width, small.height);
        const found = S.findCardCorners(sc.getImageData(0, 0, small.width, small.height).data, small.width, small.height);
        if (found && S.cardGeometry(found).straighten) {
          const full = canvasOf(w, h), fc = full.getContext("2d", {willReadFrequently: true});
          fc.drawImage(img, 0, 0);
          const scale = full.width / small.width;
          const corners = found.corners.map(p => ({x: p.x * scale, y: p.y * scale}));
          const outH = Math.round(Math.min(1400, found.height * scale)), outW = Math.round(outH * CARD_ASPECT);
          const pixels = S.warpCard(fc.getImageData(0, 0, w, h).data, w, h, corners, outW, outH);
          if (pixels) {
            const card = canvasOf(outW, outH);
            card.getContext("2d").putImageData(new ImageData(new Uint8ClampedArray(pixels), outW, outH), 0, 0);
            return card;
          }
        }
      } catch { /* fall through to the box finder */ }
    }
    const box = findCardBox(img);
    if (!box) return null;
    const upright = canvasOf(w, h), u = upright.getContext("2d");
    u.translate(w / 2, h / 2); u.rotate(box.degrees * Math.PI / 180); u.translate(-w / 2, -h / 2);
    u.drawImage(img, 0, 0);
    const card = canvasOf(box.w * w, box.h * h);
    card.getContext("2d").drawImage(upright, box.x * w, box.y * h, box.w * w, box.h * h, 0, 0, card.width, card.height);
    return card;
  }
  // entry.crops: {number, name} (data URLs), or {hidden: true} when there is no card or no measured place.
  function makeCrops(entry) {
    if (!entry.photo || entry.crops) return Promise.resolve(entry.crops || null);
    return loadCardBoxes().then(boxes => new Promise(resolve => {
      const img = new Image();
      img.onload = () => {
        try {
          // A graded slab (the scan's own reading): the label and the case are not the card's layout. None.
          const places = !entry.item.graded && placesFor(entry, boxes), card = places && uprightCard(img);
          if (!card) { entry.crops = {hidden: true}; resolve(entry.crops); return; }
          const cut = ([x, y, bw, bh]) => {
            const sw = card.width * bw, sh = card.height * bh, scale = Math.min(3, 900 / sw);
            const canvas = document.createElement("canvas");
            canvas.width = Math.round(sw * scale); canvas.height = Math.round(sh * scale);
            canvas.getContext("2d").drawImage(card, card.width * x, card.height * y, sw, sh, 0, 0, canvas.width, canvas.height);
            return canvas.toDataURL("image/jpeg", 0.9);
          };
          entry.crops = {number: cut(places.number), name: cut(places.name)};
        } catch { entry.crops = {hidden: true}; }
        resolve(entry.crops);
      };
      img.onerror = () => resolve(null);
      img.src = entry.photo;
    }));
  }
  function describeGroups(data) {
    const counts = data.remaining_by_group || {};
    const parts = Object.keys(GROUP_NAMES).filter(k => counts[k]).map(k => `${counts[k]} ${GROUP_NAMES[k]}`);
    return parts.length ? `Left: ${parts.join(" · ")}. Never-labelled scans come first.` : "";
  }
  function heldUnanswered() {
    // Only scans that were passed as "skip" in the last queue request are missing from its count.
    return [...(current ? [current] : []), ...ahead].filter(entry => lastSkipped.has(entry.item.run_id));
  }
  function updateProgress() {
    if (!lastQueue) return;
    const held = heldUnanswered();
    const gone = goneSinceFetch.filter(entry => !lastSkipped.has(entry.item.run_id));
    const counts = {...(lastQueue.remaining_by_group || {})};
    for (const entry of held) counts[entry.item.queue_reason] = (counts[entry.item.queue_reason] || 0) + 1;
    for (const entry of gone) counts[entry.item.queue_reason] = Math.max(0, (counts[entry.item.queue_reason] || 0) - 1);
    const left = Math.max(0, (Number(lastQueue.remaining) || 0) + held.length - gone.length);
    const done = Math.max(0, (baseDone ?? 0) + answeredTotal);
    const total = done + left;
    // Plain words (Sunny, 11 Dec: "202/288" did not say what was left): never-labelled scans are "new", every
    // other scan still in the queue (rechecks, disputes, printing unknown) is "to settle".
    const fresh = Math.min(left, Math.max(0, Number(counts.UNLABELLED) || 0));
    const settle = Math.max(0, left - fresh);
    progress.textContent = left ? `${settle} to settle · ${fresh} new` : "All done";
    meter.max = Math.max(1, total); meter.value = done;
    groupLine.textContent = describeGroups({remaining_by_group: counts}) +
      (lastQueue.disputed ? ` ${lastQueue.disputed} disputed.` : "");
  }
  async function fill() {
    if (loading || !allowed || ahead.length >= 3) return;
    loading = true;
    let failed = null;
    try {
      const skipped = [...seen].slice(-200);
      const answeredWhenAsked = answeredTotal;
      const data = await apiRequest(`${API}/queue?limit=3&skip=${encodeURIComponent(skipped.join(","))}`);
      lastQueue = data; lastSkipped = new Set(skipped); goneSinceFetch = [];
      if (baseDone === null) baseDone = (Number(data.done) || 0) - answeredWhenAsked;
      for (const item of data.items || []) {
        if (seen.has(item.run_id)) continue;
        seen.add(item.run_id);
        const entry = {item, photo: null, pictures: new Map(), crops: null, step: null, card: null};
        ahead.push(entry);
        blobUrl(item.photo_url).then(url => {
          entry.photo = url;
          if (current === entry) showPhoto(entry);
        });
      }
      updateProgress();
    } catch (error) { failed = error; } finally { loading = false; }
    // Shown nothing yet: show the next scan, or say why there is none. Never asks again by itself.
    if (!current && allowed) {
      if (ahead.length) next();
      else body.replaceChildren(node("p", "dr-bench-msg", failed ? `Could not load: ${failed.message}` :
        "Nothing left to label. Thank you."));
    }
  }
  // Close-ups only once they are cut from a found card; otherwise none, and the photo says "Tap to zoom".
  function showCrops(crops) {
    const box = body.querySelector(".dr-bench-crops"), hint = body.querySelector(".dr-bench-zoom-hint");
    const number = body.querySelector(".dr-bench-crop-number"), name = body.querySelector(".dr-bench-crop-name");
    const ok = Boolean(crops && !crops.hidden && number && name);
    if (ok) { number.src = crops.number; name.src = crops.name; }
    if (box) box.hidden = !ok;
    if (hint) hint.hidden = Boolean(ok || !crops);
  }
  function showPhoto(entry) {
    const img = body.querySelector(".dr-bench-photo");
    if (img && entry.photo) img.src = entry.photo;
    makeCrops(entry).then(crops => {
      if (current !== entry || !crops) return;
      showCrops(crops);
    });
  }

  // What tells the printings of one card apart: the words that differ between them are marked.
  const FIELDS = [
    ["version", p => p.printing_label || p.version || "Base"],
    ["set", p => [p.set_code, p.set_name].filter(v => v && !bareId(v)).filter((v, i, a) => a.indexOf(v) === i).join(" · ")
      || "Set not known"],
    ["language", p => p.language || "Language not known"],
    // 9 Dec 2026 (owner: "finishes aren't always correct"): the stored "finish" was mostly empty, and where it was
    // set it was often a version or rarity ("Alternate Art", "Secret Rare", "Pre-Release Stamp"). A line says finish
    // only for a real finish; anything else is shown as what it is (the version line), never as a finish.
    ["finish", p => (isFinish(p.finish) ? p.finish : "")],
  ];
  // 11 Dec 2026 (live check of step B): a set showed as a bare id ("550107"), a version line repeated the set name
  // shown under it ("Alt art – BOOSTER PACK -TWO LEGENDS- [OP-08]"), and two versions read exactly the same. A bare
  // numeric id is never shown; the version line drops a set name the set line already shows (so a promo reads
  // "Promo (stamp not known)"); versions that still read the same show their reference; one printing listed twice
  // is shown once.
  const bareId = value => /^\d{3,}$/.test(String(value || "").trim());
  const escapeRegExp = text => String(text).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  function versionLine(p, version) {
    let text = String(version || "");
    for (const name of [p.set_name, p.set_code].filter(v => v && String(v).trim().length >= 2)) {
      text = text.replace(new RegExp(`\\s*[–-]\\s*${escapeRegExp(String(name).trim())}`, "i"), "");
    }
    text = text.replace(/\s*[–-]\s*\d{3,}\b/g, "").trim();
    return !text || bareId(text) || text === p.set_name ? "Base" : text;
  }
  const printingIdentity = p => p.catalogue_id ? `catalogue:${p.catalogue_id}`
    : p.reference?.provider_id ? `ref:${p.reference.provider}|${p.reference.provider_id}`
      : p.provider_id ? `ref:${p.provider}|${p.provider_id}` : `key:${p.pkey || p.candidate_id}`;
  function isFinish(value) {
    return /^(non[- ]?foil|foil|normal|holo(foil)?|reverse[- ]?holo(foil)?|cosmos[- ]?holo|etched|textured|gold[- ]?foil|silver[- ]?foil|rainbow([- ]?foil)?|full[- ]?art[- ]?foil)$/i
      .test(String(value || "").trim());
  }
  function pictureNode(entry, key, alt) {
    const url = entry.pictures.get(key);
    if (url === "failed") {
      // A span, not a button: it sits inside the tile's compare button.
      const retry = node("span", "dr-bench-pic dr-bench-picfail", "Picture didn't load · tap to retry");
      retry.setAttribute("role", "button"); retry.tabIndex = 0;
      retry.addEventListener("click", event => { event.stopPropagation(); loadPictures(entry, key); paint(entry, key); });
      retry.dataset.picture = key; retry.dataset.alt = alt;
      return retry;
    }
    if (!url) {
      const wait = node("span", "dr-bench-pic dr-bench-picwait", "Loading picture…");
      wait.dataset.picture = key; wait.dataset.alt = alt;
      return wait;
    }
    const img = node("img", "dr-bench-pic"); img.alt = alt; img.decoding = "async"; img.src = url;
    img.dataset.picture = key; img.dataset.alt = alt;
    return img;
  }
  function picture(entry, printing, alt) {
    if (!printing.image_url) return node("span", "dr-bench-pic dr-bench-nopic", "No picture");
    return pictureNode(entry, keyOf(printing), alt);
  }
  function stepA(entry) {
    const cards = entry.item.cards || [];
    const list = node("div", "dr-bench-cards");
    cards.forEach((card, index) => {
      // The picture only opens the compare view; choosing is always the button beside it (never the picture).
      const row = node("div", "dr-bench-card-row");
      row.dataset.index = String(index + 1);
      const first = card.printings[0];
      const facts = [card.printings.length > 1 ? `${card.printings.length} versions` : FIELDS[0][1](first)];
      const zoom = button("dr-bench-card-pic", "", () => compare(entry, card, first, facts,
        () => chooseCard(entry, card, "COMPARE_BUTTON"), card.printings.length > 1 ? "This card" : "This version"));
      zoom.setAttribute("aria-label", `Compare ${card.name || "this card"} with your photo`);
      zoom.append(picture(entry, first, `Stock picture: ${card.name || "card"}`));
      const choose = button("dr-bench-card-choose", "", () => chooseCard(entry, card, "ROW_BUTTON"));
      const text = node("span", "dr-bench-card-text");
      text.append(node("span", "dr-bench-card-name", card.name || "No name"),
        node("span", "dr-bench-card-number", card.card_number || "No number"),
        node("span", "dr-bench-card-count", card.printings.length > 1 ? `${card.printings.length} versions` : "1 version"));
      choose.append(text, node("span", "dr-bench-card-go", card.printings.length > 1 ? "This card ›" : "This one"));
      row.append(zoom, choose);
      list.append(row);
    });
    return [node("p", "dr-bench-step-title", "Which card is it?"), list];
  }
  function stepB(entry, card) {
    const identities = new Set();
    const printings = card.printings.filter(p => {
      const id = printingIdentity(p);
      if (identities.has(id)) return false;
      identities.add(id);
      return true;
    });
    const values = printings.map(p => {
      const [version, set, language, finish] = FIELDS.map(([, get]) => get(p));
      // A stored "finish" that is really a version ("Alternate Art") joins the version line instead.
      const extra = p.finish && !finish && !String(version).toLowerCase().includes(String(p.finish).toLowerCase()) ? ` · ${p.finish}` : "";
      return [versionLine(p, version) + extra, set, language, finish];
    });
    // Versions that still read the same: their reference is the one thing that tells them apart.
    const readAs = values.map(v => v.join("|"));
    const references = printings.map((p, i) => readAs.filter(r => r === readAs[i]).length > 1
      ? `Ref ${p.reference?.provider_id || p.provider_id || p.set_code || String(p.pkey || "").slice(0, 8)}` : "");
    const differs = FIELDS.map((_, i) => new Set(values.map(v => v[i])).size > 1);
    const grid = node("div", printings.length > 1 ? "dr-bench-versions" : "dr-bench-versions dr-bench-versions-one");
    printings.forEach((printing, index) => {
      const tile = node("div", "dr-bench-version");
      tile.dataset.index = String(index + 1);
      const zoom = button("dr-bench-version-pic", "", () => compare(entry, card, printing, values[index],
        () => choosePrinting(printing, "COMPARE_BUTTON"), "This version"));
      zoom.setAttribute("aria-label", "Compare with your photo");
      zoom.append(picture(entry, printing, `Stock picture: ${card.name || ""} ${values[index][0]}`));
      const facts = node("div", "dr-bench-facts");
      FIELDS.forEach(([field], i) => {
        if (!values[index][i]) return;
        const line = node("p", `dr-bench-fact dr-bench-fact-${field}`);
        if (differs[i] && printings.length > 1) line.append(node("mark", "dr-bench-differs", values[index][i]));
        else line.textContent = values[index][i];
        if (field === "version") line.title = values[index][i];
        facts.append(line);
      });
      if (references[index]) {
        const reference = node("p", "dr-bench-fact dr-bench-fact-ref");
        reference.append(node("mark", "dr-bench-differs", references[index]));
        facts.append(reference);
      }
      const choose = button("dr-bench-choice dr-bench-primary dr-bench-this", "This one", () => choosePrinting(printing, "TILE_BUTTON"));
      tile.append(zoom, facts, choose);
      grid.append(tile);
    });
    const head = node("div", "dr-bench-step-head");
    head.append(node("p", "dr-bench-step-title", "Which version?"),
      node("p", "dr-bench-step-card", `${card.name || "No name"} · ${card.card_number || "No number"}`));
    if ((entry.item.cards || []).length > 1) head.append(button("dr-bench-link", "← Other card", () => { entry.card = null; render(entry); }));
    // 11 Dec 2026 (Sunny): the card is right but its language or version is not among these (e.g. a Korean card
    // where only the Japanese printings are listed). A catalogue gap, not doubt; kept off the bar (three buttons).
    const notListed = button("dr-bench-choice dr-bench-secondary dr-bench-not-listed",
      "Right card, but my language/version isn't listed", () => versionNotListed());
    return [head, grid, notListed];
  }
  function render(entry) {
    if (current !== entry) { current = entry; shownAt = performance.now(); }
    compareView.hidden = true; comparing = null;
    const {item} = entry;
    const cards = item.cards || [];
    if (!entry.card && cards.length === 1) entry.card = cards[0];
    entry.step = cards.length === 0 ? "NONE" : entry.card ? "B" : "A";
    const photo = node("img", "dr-bench-photo"); photo.alt = "";
    photo.setAttribute("aria-label", "Your photo (tap to see it full size)");
    if (entry.photo) photo.src = entry.photo;
    photo.addEventListener("click", () => { if (!current?.photo) return; viewerImg.src = current.photo; viewer.hidden = false; });
    const crops = node("div", "dr-bench-crops"); crops.hidden = true;
    const number = node("img", "dr-bench-crop dr-bench-crop-number"); number.alt = "";
    number.setAttribute("aria-label", "Close-up: card number");
    const name = node("img", "dr-bench-crop dr-bench-crop-name"); name.alt = "";
    name.setAttribute("aria-label", "Close-up: name line");
    const numberFig = node("figure", "dr-bench-crop-fig"); numberFig.append(number, node("figcaption", "", "Number"));
    const nameFig = node("figure", "dr-bench-crop-fig"); nameFig.append(name, node("figcaption", "", "Name"));
    crops.append(nameFig, numberFig);
    const zoomHint = node("p", "dr-bench-zoom-hint", "Tap the photo to zoom"); zoomHint.hidden = true;
    const photoBox = node("div", "dr-bench-photo-box"); photoBox.append(photo, zoomHint, crops);
    const parts = [photoBox];
    if (item.queue_reason !== "UNLABELLED") parts.push(node("p", "dr-bench-note", "Recheck: the earlier answer is hidden"));
    if (entry.step === "A") parts.push(...stepA(entry));
    else if (entry.step === "B") parts.push(...stepB(entry, entry.card));
    else parts.push(node("p", "dr-bench-msg", "No suggestions for this photo. Use “None of these” to search, or “Can't tell from this photo”."));
    body.replaceChildren(...parts); body.scrollTop = 0;
    if (entry.crops) showCrops(entry.crops);
    // The bar: never more than three buttons; "not sure which version" only in step B.
    unsureButton.hidden = entry.step !== "B";
    bar.classList.toggle("dr-bench-bar-two", unsureButton.hidden);
    loadPictures(entry);
    showPhoto(entry);
  }
  // Every label records the control that made it (picked_via), so a picture tap can never pass for a choice.
  function chooseCard(entry, card, via) {
    if (card.printings.length === 1) { choosePrinting(card.printings[0], via); return; }
    entry.card = card; render(entry);
  }
  // A scan's own candidate, or one of the card's other versions (9 Dec): a catalogue card or a library printing.
  function named(printing) {
    if (printing.candidate_id) return {candidate_id: printing.candidate_id, picked_from: "CANDIDATES"};
    if (printing.catalogue_id) return {catalogue_id: printing.catalogue_id, picked_from: "VERSIONS"};
    return {reference: printing.reference, picked_from: "VERSIONS"};
  }
  function choosePrinting(printing, via) {
    compareView.hidden = true; comparing = null;
    answer({level: "PRINTING", ...named(printing), picked_via: via});
  }
  function notSureWhichVersion() {
    if (!current || !current.card) return;
    const own = current.card.printings.find(p => p.candidate_id) || current.card.printings[0];
    answer({level: "CARD", ...named(own), picked_via: "NOT_SURE_BUTTON"});
  }
  function versionNotListed() {
    if (!current || !current.card) return;
    const own = current.card.printings.find(p => p.candidate_id) || current.card.printings[0];
    answer({level: "CARD", ...named(own), picked_via: "VERSION_NOT_LISTED_BUTTON"});
  }
  function compare(entry, card, printing, facts, choose, caption) {
    if (entry.photo) comparePhoto.src = entry.photo; else comparePhoto.removeAttribute("src");
    theirsCaption.textContent = caption;
    const url = entry.pictures.get(keyOf(printing));
    compareStock.removeAttribute("src");
    compareStock.dataset.candidate = keyOf(printing);
    if (url && url !== "failed") compareStock.src = url;
    compareText.replaceChildren(node("p", "dr-bench-step-card", `${card.name || ""} · ${card.card_number || ""}`),
      ...facts.map(value => node("p", "dr-bench-fact", value)));
    comparing = choose;
    compareView.hidden = false;
  }
  function next() {
    sheet.hidden = true; viewer.hidden = true; compareView.hidden = true; comparing = null;
    const entry = ahead.shift();
    if (!entry) {
      current = null; unsureButton.hidden = true;
      body.replaceChildren(node("p", "dr-bench-msg", "Loading…"));
      fill();
      return;
    }
    render(entry); updateProgress(); fill();
    for (const later of ahead) { loadPictures(later); }   // queued behind this photo's pictures (pumpPictures)
  }
  function showToast(text) {
    toastText.textContent = text;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(hideToast, UNDO_MS);
  }
  function hideToast() { toast.hidden = true; clearTimeout(toastTimer); }
  function answer(choice) {
    if (!current) return;
    const entry = current;
    const label = {run_id: entry.item.run_id, queue_reason: entry.item.queue_reason,
      seconds_on_screen: Math.min(3600, Math.round((performance.now() - shownAt) / 100) / 10), ...choice};
    const ref = {id: null};
    // After Back/Undo the scan's label was withdrawn: this answer replaces the withdrawal (same chain).
    outbox.push({label, ref, supersedes: replacing && replacing.runId === entry.item.run_id ? replacing : null});
    replacing = null; answeredTotal += 1; goneSinceFetch.push(entry);
    history.push({entry, ref});
    if (history.length > 20) forget(history.shift().entry);
    entry.card = null;
    send(); showToast("✓ Saved"); next();
  }
  function skip() {
    if (!current) return;
    goneSinceFetch.push(current);
    replacing = null; current.card = null; hideToast(); next();
  }
  // Back and Undo withdraw the last label on the server at once (an appended WITHDRAWN row: the bench and every
  // count then treat that scan as not labelled), then show the scan again. The count goes back down too.
  function back() {
    const last = history[history.length - 1];
    if (!last) return;
    history.pop(); hideToast();
    const runId = last.entry.item.run_id;
    const withdrawal = {id: null, runId};
    outbox.push({withdraw: {run_id: runId}, target: last.ref, ref: withdrawal});
    send();
    answeredTotal = Math.max(0, answeredTotal - 1);
    const gone = goneSinceFetch.lastIndexOf(last.entry);
    if (gone >= 0) goneSinceFetch.splice(gone, 1);
    if (current) { current.card = null; ahead.unshift(current); }
    replacing = withdrawal;
    last.entry.card = null;
    current = null;
    render(last.entry); updateProgress();
  }
  async function send() {
    if (sending) return;
    sending = true;
    try {
      while (outbox.length) {
        const {label, ref, supersedes, withdraw, target} = outbox[0];
        try {
          if (withdraw) {
            // The label it withdraws was refused or never saved: nothing to withdraw.
            if (!target.id) { outbox.shift(); continue; }
            const data = await apiRequest(`${API}/withdraw`, {method: "POST",
              body: JSON.stringify({...withdraw, label_id: target.id})});
            ref.id = data.label_id;
          } else {
            const body = supersedes && supersedes.id ? {...label, supersedes_label_id: supersedes.id} : label;
            const data = await apiRequest(`${API}/label`, {method: "POST", body: JSON.stringify(body)});
            ref.id = data.label_id;
          }
          outbox.shift();
          unsent.textContent = "";
        } catch (error) {
          if (/422|409|404|cannot be stored|not one of|already replaced|No label/.test(String(error.message))) {
            outbox.shift(); unsent.textContent = `${withdraw ? "An undo" : "One label"} was refused: ${error.message}`;
            await new Promise(r => setTimeout(r, 1500));
          } else {
            unsent.textContent = `${outbox.length} not saved yet, retrying…`;
            await new Promise(r => setTimeout(r, 3000));
          }
        }
      }
    } finally { sending = false; }
  }
  let searchTimer = null, searchEpoch = 0;
  function openSearch() {
    if (!current) return;
    sheet.hidden = false; searchInput.value = ""; searchList.replaceChildren();
    searchStatus.textContent = "Type the card number or name."; notInCatalogue.hidden = true;
    searchInput.focus();
  }
  searchInput.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(async () => {
      const q = searchInput.value.trim();
      if (q.length < 2) return;
      const mine = ++searchEpoch;
      searchStatus.textContent = "Searching…";
      try {
        const data = await apiRequest(`/api/v1/catalogue/search?q=${encodeURIComponent(q)}&limit=20`);
        if (mine !== searchEpoch) return;
        const items = data.items || [];
        searchStatus.textContent = items.length ? "" : "Nothing matches.";
        notInCatalogue.hidden = items.length > 0;
        searchList.replaceChildren(...items.map(row => {
          const li = node("li", "dr-bench-result");
          li.append(node("span", "dr-bench-result-name", [row.name, row.card_number].filter(Boolean).join(" · ")),
            node("span", "dr-bench-result-set", [row.set_name, row.variant, row.language].filter(Boolean).join(" · ")));
          const choices = node("span", "dr-bench-result-choices");
          choices.append(button("dr-bench-choice dr-bench-primary", "This version", () => answer({level: "PRINTING", catalogue_id: row.id, picked_from: "SEARCH", picked_via: "SEARCH_RESULT"})),
            button("dr-bench-choice", "This card, version not sure", () => answer({level: "CARD", catalogue_id: row.id, picked_from: "SEARCH", picked_via: "SEARCH_RESULT"})));
          li.append(choices);
          return li;
        }));
        if (items.length) {
          const li = node("li", "dr-bench-result dr-bench-result-none");
          li.append(node("span", "dr-bench-result-set", "Not one of these?"),
            button("dr-bench-choice", "Not in our catalogue", () => answer({level: "NOT_IN_CATALOGUE", picked_via: "NOT_IN_CATALOGUE_BUTTON"})));
          searchList.append(li);
        }
      } catch (error) { if (mine === searchEpoch) searchStatus.textContent = `Search failed: ${error.message}`; }
    }, 250);
  });
  document.addEventListener("keydown", event => {
    if (bench.hidden || event.target === searchInput || event.ctrlKey || event.metaKey || event.altKey) return;
    const key = event.key;
    if (/^[1-9]$/.test(key) && current) {
      const index = Number(key);
      if (current.step === "A") {
        const row = body.querySelector(`.dr-bench-card-row[data-index="${index}"] .dr-bench-card-choose`);
        if (row) { event.preventDefault(); row.click(); }
      } else if (current.step === "B") {
        const tile = body.querySelector(`.dr-bench-version[data-index="${index}"] .dr-bench-this`);
        if (tile) { event.preventDefault(); tile.click(); }
      }
    } else if (key === "n" || key === "N") { event.preventDefault(); openSearch(); }
    else if (key === "c" || key === "C") { event.preventDefault(); answer({level: "CANT_TELL", picked_via: "CANT_TELL_BUTTON"}); }
    else if (key === "u" || key === "U") { event.preventDefault(); notSureWhichVersion(); }
    else if (key === " ") { event.preventDefault(); skip(); }
    else if (key === "Backspace") { event.preventDefault(); back(); }
    else if (key === "Escape") {
      if (!viewer.hidden) viewer.hidden = true; else if (!compareView.hidden) compareView.hidden = true;
      else if (!sheet.hidden) sheet.hidden = true; else closeBench();
    }
  });
  function openBench() {
    if (!allowed) return;
    bench.hidden = false; lockPage(true);
    if (!current) { body.replaceChildren(node("p", "dr-bench-msg", "Loading…")); fill(); }
  }
  function closeBench() {
    bench.hidden = true; viewer.hidden = true; compareView.hidden = true; sheet.hidden = true; hideToast(); lockPage(false);
  }
  function reset() {
    review.hidden = true; reviewGroup = null;
    for (const entry of ahead) forget(entry);
    for (const old of history) forget(old.entry);
    ahead.length = 0; seen.clear(); history.length = 0; current = null; replacing = null; lastQueue = null;
    answeredTotal = 0; baseDone = null; goneSinceFetch = []; lastSkipped = new Set();
    body.replaceChildren(); closeBench();
  }
  // founder-dashboard.js (loaded after this script) builds the groups box; access can be verified before it
  // runs, so attach again once every deferred script has run and whenever the founders view opens.
  const mount = () => {
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    const more = document.getElementById("owner-view-more");
    if (allowed && more && !moreEntry.isConnected) more.prepend(moreEntry);
    if (!allowed && moreEntry.isConnected) moreEntry.remove();
  };
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    mount();
    if (!allowed) reset();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mount);
  document.addEventListener("owner-view-changed", mount);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
