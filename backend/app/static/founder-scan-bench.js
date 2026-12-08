/* Founders: the scan bench labelling page (Plan 25 Section D2, 8 Dec 2026; phone fix 9 Dec).
   One kept scan photo at a time, with that scan's candidate cards and their stock pictures, in a
   neutral order. Tapping a picture stores that printing; the bar at the bottom (always visible) has
   "Right card, printing unsure", "Not in our catalogue", "Can't tell" and Search. Shown blind: no
   earlier answer, no engine order or numbers, nothing pre-selected.
   Phone first: the next scans are fetched ahead, a tap moves on at once and is saved in the
   background (retried; Back replaces the last label). All styling lives in founder-scan-bench.css:
   this script never adds a <style> element or a style attribute (the CSP blocks both). Values are
   text, never HTML. */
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
  const httpsUrl = value => typeof value === "string" && /^https:\/\//.test(value) ? value : null;
  const benchUrl = value => typeof value === "string" && value.startsWith(`${API}/`) ? value : null;
  const token = () => (typeof state !== "undefined" ? state.session?.access_token : null);
  const lockPage = locked => document.body.classList.toggle("dr-bench-open", locked);
  const GROUP_NAMES = {UNLABELLED: "never labelled", RANK_BUG_8DEC: "8 Dec rechecks", PRINTING_UNKNOWN: "printing unknown",
    FOUNDER_ADDED: "added by you", CARDSIGHT_ASSISTED: "assisted rechecks", SELLER_RECHECK: "seller rechecks"};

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
  const reviewOpen = button("ghost-button", "Review printing labels", () => openReview());
  const reviewResults = button("ghost-button", "Label review results", () => showReviewResults());
  const reviewStatus = node("p", "muted");
  advanced.append(extraBox, addExtra, extraStatus, reviewOpen, reviewResults, reviewStatus);
  panel.append(node("h2", "", "Train the scanner"),
    node("p", "dr-bench-intro", "Help train the scanner: we show you a photo you scanned, you tap the card it really is."),
    open, advanced);

  // --- the full-screen bench -------------------------------------------------------------
  const bench = node("div", "dr-bench"); bench.hidden = true;
  bench.setAttribute("role", "dialog"); bench.setAttribute("aria-label", "Scan bench");
  const progress = node("span", "dr-bench-progress", "");
  const unsent = node("span", "dr-bench-unsent", "");
  const top = node("div", "dr-bench-top");
  top.append(progress, unsent, button("dr-bench-small", "Back", () => back()), button("dr-bench-small", "Skip", () => skip()),
    button("dr-bench-small", "Close", () => closeBench()));
  const groupLine = node("p", "dr-bench-groups", "");
  const hint = node("p", "dr-bench-hint",
    "Have the card in front of you if you can; choose “printing unsure” rather than guess.");
  const picking = node("p", "dr-bench-picking-line", "Tap any printing of the right card.");
  picking.hidden = true;
  const body = node("div", "dr-bench-body");
  const bar = node("div", "dr-bench-bar");
  bar.append(button("dr-bench-choice", "Right card, printing unsure", () => printingUnsure()),
    button("dr-bench-choice", "Not in our catalogue", () => answer({level: "NOT_IN_CATALOGUE"})),
    button("dr-bench-choice", "Can't tell", () => answer({level: "CANT_TELL"})),
    button("dr-bench-choice", "Search", () => openSearch()));
  const sheet = node("div", "dr-bench-sheet"); sheet.hidden = true;
  const searchInput = node("input", "dr-bench-search"); searchInput.type = "search"; searchInput.placeholder = "Card number or name";
  const searchList = node("ul", "dr-bench-results");
  const searchStatus = node("p", "muted", "");
  sheet.append(searchInput, searchStatus, searchList, button("dr-bench-choice", "Close search", () => { sheet.hidden = true; }));
  const viewer = node("div", "dr-bench-viewer"); viewer.hidden = true;
  viewer.setAttribute("role", "dialog"); viewer.setAttribute("aria-label", "Photo, full size");
  const viewerImg = node("img", "dr-bench-viewer-img"); viewerImg.alt = "Scan photo, full size";
  viewer.append(viewerImg, node("p", "dr-bench-viewer-hint", "Pinch to zoom · tap to close"));
  viewer.addEventListener("click", () => { viewer.hidden = true; });
  bench.append(top, groupLine, hint, picking, body, bar, sheet, viewer);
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

  let allowed = false, current = null, shownAt = 0, loading = false, pickingCard = false;
  // The count shown: the server leaves out every scan this page passes as "skip" (labelled, skipped, or merely
  // held ahead), so the scans held here but not yet answered are added back. "Left" then falls only when a scan
  // is labelled or skipped, never because the next ones were fetched ahead (9 Dec 2026).
  let lastQueue = null, lastSkipped = new Set(), goneSinceFetch = [], answeredTotal = 0, savedTotal = 0, savedAtFetch = 0;
  const ahead = [];            // prefetched items: {item, photo (object URL) | null, pictures: Map}
  const seen = new Set();      // run ids shown, queued or skipped this sitting (never fetched again)
  const history = [];          // [{entry, ref}] most recent last, for Back
  const outbox = [];           // labels waiting to be saved
  let sending = false, replacing = null;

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
  function loadPictures(entry) {
    for (const card of entry.item.cards || []) {
      for (const printing of card.printings || []) {
        if (!printing.image_url || entry.pictures.has(printing.candidate_id)) continue;
        entry.pictures.set(printing.candidate_id, null);
        blobUrl(printing.image_url).then(url => {
          entry.pictures.set(printing.candidate_id, url);
          if (current === entry && url) {
            const img = body.querySelector(`img[data-candidate="${printing.candidate_id}"]`);
            if (img) img.src = url;
          }
        });
      }
    }
  }
  function heldUnanswered() {
    // Only scans that were passed as "skip" in the last queue request are missing from its count.
    return [...(current && !replacing ? [current] : []), ...ahead].filter(entry => lastSkipped.has(entry.item.run_id));
  }
  function updateProgress() {
    if (!lastQueue) return;
    const held = heldUnanswered();
    // Scans labelled or skipped since the last request that it still counted.
    const gone = goneSinceFetch.filter(entry => !lastSkipped.has(entry.item.run_id));
    const groups = {...(lastQueue.remaining_by_group || {})};
    for (const entry of held) groups[entry.item.queue_reason] = (groups[entry.item.queue_reason] || 0) + 1;
    for (const entry of gone) groups[entry.item.queue_reason] = Math.max(0, (groups[entry.item.queue_reason] || 0) - 1);
    const left = Math.max(0, (Number(lastQueue.remaining) || 0) + held.length - gone.length);
    const done = (Number(lastQueue.done) || 0) + Math.max(0, answeredTotal - savedAtFetch);
    progress.textContent = `${done} done · ${left} left` + (lastQueue.disputed ? ` · ${lastQueue.disputed} disputed` : "");
    groupLine.textContent = describeGroups({remaining_by_group: groups});
  }
  function describeGroups(data) {
    const counts = data.remaining_by_group || {};
    const parts = Object.keys(GROUP_NAMES).filter(k => counts[k]).map(k => `${counts[k]} ${GROUP_NAMES[k]}`);
    return parts.length ? `Left: ${parts.join(" · ")}. Never-labelled scans come first.` : "";
  }
  async function fill() {
    if (loading || !allowed || ahead.length >= 3) return;
    loading = true;
    let failed = null;
    try {
      const skipped = [...seen].slice(-200);
      const skipIds = skipped.join(",");
      const savedWhenAsked = savedTotal;
      const data = await apiRequest(`${API}/queue?limit=3&skip=${encodeURIComponent(skipIds)}`);
      lastQueue = data; lastSkipped = new Set(skipped); goneSinceFetch = []; savedAtFetch = savedWhenAsked;
      for (const item of data.items || []) {
        if (seen.has(item.run_id)) continue;
        seen.add(item.run_id);
        const entry = {item, photo: null, pictures: new Map()};
        ahead.push(entry);
        blobUrl(item.photo_url).then(url => { entry.photo = url; if (current === entry) showPhoto(entry); });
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
  function showPhoto(entry) {
    const img = body.querySelector(".dr-bench-photo");
    if (img && entry.photo) img.src = entry.photo;
  }
  function tile(card, printing, index, entry) {
    const el = button("dr-bench-tile", "", () => {
      if (pickingCard) answer({level: "CARD", candidate_id: printing.candidate_id, picked_from: "CANDIDATES"});
      else answer({level: "PRINTING", candidate_id: printing.candidate_id, picked_from: "CANDIDATES"});
    });
    const picture = entry.pictures.get(printing.candidate_id);
    if (printing.image_url) {
      const img = node("img", "dr-bench-pic"); img.alt = `Stock picture: ${card.name || ""} ${printing.set_name || ""}`;
      img.dataset.candidate = printing.candidate_id; img.decoding = "async";
      if (picture) img.src = picture;
      el.append(img);
    } else el.append(node("span", "dr-bench-pic dr-bench-nopic", "No picture"));
    el.append(node("span", "dr-bench-key", `${index + 1}`),
      node("strong", "dr-bench-name", card.name || "No name"),
      node("span", "dr-bench-line", [card.card_number, printing.set_name || printing.set_code].filter(Boolean).join(" · ")));
    if (printing.printing_label) {
      el.append(node("em", `dr-bench-label ${printing.label_class || ""}`, printing.printing_label));
      el.title = (printing.label_evidence || []).join("; ");
    }
    el.append(node("span", "dr-bench-line dr-bench-muted",
      [printing.version || "Base", printing.language, printing.finish || "finish not known"].filter(Boolean).join(" · ")));
    return el;
  }
  function render(entry) {
    current = entry; shownAt = performance.now(); setPicking(false);
    const {item} = entry;
    const photo = node("img", "dr-bench-photo"); photo.alt = "Scan photo (tap to enlarge)";
    if (entry.photo) photo.src = entry.photo;
    photo.addEventListener("click", () => { if (!current?.photo) return; viewerImg.src = current.photo; viewer.hidden = false; });
    const parts = [photo];
    if (item.queue_reason !== "UNLABELLED") parts.push(node("p", "dr-bench-msg", "Recheck (earlier answer hidden)"));
    let index = 0;
    const grid = node("div", "dr-bench-grid");
    for (const card of item.cards || []) for (const printing of card.printings) grid.append(tile(card, printing, index++, entry));
    if (index) parts.push(grid);
    else parts.push(node("p", "dr-bench-msg", "No candidates for this scan: use Search, or Not in our catalogue / Can't tell."));
    body.replaceChildren(...parts); body.scrollTop = 0;
    loadPictures(entry);
  }
  function setPicking(on) {
    pickingCard = on; picking.hidden = !on; bench.classList.toggle("dr-bench-picking", on);
  }
  function printingUnsure() {
    if (!current) return;
    const cards = current.item.cards || [];
    if (cards.length === 1 && cards[0].printings.length) {
      answer({level: "CARD", candidate_id: cards[0].printings[0].candidate_id, picked_from: "CANDIDATES"});
    } else if (cards.length > 1) setPicking(!pickingCard);
  }
  function next() {
    sheet.hidden = true; viewer.hidden = true;
    const entry = ahead.shift();
    if (!entry) {
      current = null;
      body.replaceChildren(node("p", "dr-bench-msg", "Loading…"));
      fill();
      return;
    }
    render(entry); updateProgress(); fill();
    for (const later of ahead) loadPictures(later);
  }
  function answer(choice) {
    if (!current) return;
    const entry = current;
    const label = {run_id: entry.item.run_id, queue_reason: entry.item.queue_reason,
      seconds_on_screen: Math.min(3600, Math.round((performance.now() - shownAt) / 100) / 10), ...choice};
    const ref = {id: null, counted: !replacing};
    if (replacing) { label.supersedes_label_id = replacing; replacing = null; }
    else { answeredTotal += 1; goneSinceFetch.push(entry); }
    outbox.push({label, ref}); history.push({entry, ref});
    if (history.length > 20) forget(history.shift().entry);
    send(); next();
  }
  function skip() { if (!current) return; if (!replacing) goneSinceFetch.push(current); next(); }
  function back() {
    const last = history[history.length - 1];
    if (!last) return;
    if (!last.ref.id) { unsent.textContent = "Saving… try Back again in a moment"; return; }
    history.pop();
    if (current) ahead.unshift(current);
    replacing = last.ref.id;
    render(last.entry); updateProgress();
  }
  async function send() {
    if (sending) return;
    sending = true;
    try {
      while (outbox.length) {
        unsent.textContent = `${outbox.length} saving`;
        const {label, ref} = outbox[0];
        try {
          const data = await apiRequest(`${API}/label`, {method: "POST", body: JSON.stringify(label)});
          ref.id = data.label_id; outbox.shift();
          if (ref.counted) savedTotal += 1;
        } catch (error) {
          if (/422|409|cannot be stored|not one of/.test(String(error.message))) {
            outbox.shift(); unsent.textContent = `One label was refused: ${error.message}`;
            await new Promise(r => setTimeout(r, 1500));
          } else {
            unsent.textContent = `${outbox.length} unsent, retrying`;
            await new Promise(r => setTimeout(r, 3000));
          }
        }
      }
      unsent.textContent = "";
    } finally { sending = false; }
  }
  let searchTimer = null, searchEpoch = 0;
  function openSearch() {
    if (!current) return;
    sheet.hidden = false; searchInput.value = ""; searchList.replaceChildren(); searchStatus.textContent = "";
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
        searchStatus.textContent = (data.items || []).length ? "" : "Nothing found.";
        searchList.replaceChildren(...(data.items || []).map(row => {
          const li = node("li");
          li.append(node("span", "", [row.card_number, row.name, row.set_name, row.variant, row.language].filter(Boolean).join(" · ")),
            button("dr-bench-small", "This printing", () => answer({level: "PRINTING", catalogue_id: row.id, picked_from: "SEARCH"})),
            button("dr-bench-small", "This card", () => answer({level: "CARD", catalogue_id: row.id, picked_from: "SEARCH"})));
          return li;
        }));
      } catch (error) { if (mine === searchEpoch) searchStatus.textContent = `Search failed: ${error.message}`; }
    }, 250);
  });
  document.addEventListener("keydown", event => {
    if (bench.hidden || event.target === searchInput || event.ctrlKey || event.metaKey || event.altKey) return;
    const key = event.key;
    if (/^[1-9]$/.test(key)) {
      const tiles = body.querySelectorAll(".dr-bench-tile");
      const pick = tiles[Number(key) - 1];
      if (pick) { event.preventDefault(); pick.click(); }
    } else if (key === "n" || key === "N") { event.preventDefault(); answer({level: "NOT_IN_CATALOGUE"}); }
    else if (key === "c" || key === "C") { event.preventDefault(); answer({level: "CANT_TELL"}); }
    else if (key === "u" || key === "U") { event.preventDefault(); printingUnsure(); }
    else if (key === "s" || key === "S") { event.preventDefault(); openSearch(); }
    else if (key === " ") { event.preventDefault(); skip(); }
    else if (key === "Backspace") { event.preventDefault(); back(); }
    else if (key === "Escape") {
      if (!viewer.hidden) viewer.hidden = true; else if (!sheet.hidden) sheet.hidden = true; else closeBench();
    }
  });
  function openBench() {
    if (!allowed) return;
    bench.hidden = false; lockPage(true);
    if (!current) { body.replaceChildren(node("p", "dr-bench-msg", "Loading…")); fill(); }
  }
  function closeBench() { bench.hidden = true; viewer.hidden = true; lockPage(false); }
  function reset() {
    review.hidden = true; reviewGroup = null;
    for (const entry of ahead) forget(entry);
    for (const old of history) forget(old.entry);
    ahead.length = 0; seen.clear(); history.length = 0; current = null; replacing = null;
    body.replaceChildren(); closeBench();
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) reset();
  }
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
