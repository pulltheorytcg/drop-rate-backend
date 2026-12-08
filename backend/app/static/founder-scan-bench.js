/* Founders: the scan bench labelling page (Plan 25 Section D2, 8 Dec 2026).
   One kept scan photo at a time, large, with that scan's candidate cards and their stock pictures,
   in a neutral order. One tap stores what the card truly is: the printing, the right card when the
   printing cannot be told, "not in our catalogue" or "can't tell"; Search finds a card that is not
   listed. Shown blind: no earlier answer, rank, score or reader guess, and nothing is pre-selected.
   Phone first: the next scans are fetched ahead, a tap moves on at once and is saved in the
   background (retried; Back replaces the last label). Values are text, never HTML. */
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
  const token = () => (typeof state !== "undefined" ? state.session?.access_token : null);

  const style = node("style");
  style.textContent = `
.dr-bench{position:fixed;inset:0;z-index:9999;background:#111;color:#f4f4f4;display:flex;flex-direction:column;font:15px/1.35 system-ui,sans-serif}
.dr-bench[hidden]{display:none}
.dr-bench-top{display:flex;gap:8px;align-items:center;padding:8px 10px;background:#000}
.dr-bench-top .grow{flex:1;opacity:.85}
.dr-bench-body{flex:1;overflow:auto;-webkit-overflow-scrolling:touch}
.dr-bench-photo{display:block;width:100%;max-height:45vh;object-fit:contain;background:#000;touch-action:pinch-zoom}
.dr-bench-photo.zoomed{max-height:none}
.dr-bench-card{margin:10px 8px 4px}
.dr-bench-card-head{display:flex;justify-content:space-between;gap:8px;align-items:center}
.dr-bench-grid{display:grid;grid-template-columns:repeat(2,minmax(140px,1fr));gap:8px;margin-top:6px}
@media (min-width:760px){.dr-bench-grid{grid-template-columns:repeat(4,minmax(160px,1fr))}}
.dr-bench-hint{margin:0;padding:6px 10px;background:#2b2410;color:#ffe9a8;font-size:13px}
.dr-bench-tile{background:#222;border:2px solid #333;border-radius:8px;color:inherit;padding:4px;text-align:left;font-size:12px;min-height:96px}
.dr-bench-tile img{width:100%;aspect-ratio:63/88;object-fit:contain;background:#000;border-radius:4px}
.dr-bench-tile .no-pic{display:flex;align-items:center;justify-content:center;aspect-ratio:63/88;background:#333;border-radius:4px}
.dr-bench-tile b{display:block;font-size:11px;opacity:.7}
.dr-bench-bar{display:grid;grid-template-columns:repeat(5,1fr);gap:4px;padding:6px;background:#000}
.dr-bench-bar button,.dr-bench-top button,.dr-bench-card-head button{min-height:44px;border-radius:8px;border:1px solid #555;background:#2a2a2a;color:inherit;font-size:13px}
.dr-bench-sheet{position:absolute;inset:15vh 0 0 0;background:#1b1b1b;display:flex;flex-direction:column;padding:10px;gap:8px}
.dr-bench-sheet[hidden]{display:none}
.dr-bench-sheet input{font-size:16px;padding:10px;border-radius:8px;border:1px solid #555;background:#000;color:inherit}
.dr-bench-sheet ul{list-style:none;margin:0;padding:0;overflow:auto;flex:1}
.dr-bench-sheet li{display:flex;gap:6px;align-items:center;padding:6px 0;border-bottom:1px solid #333}
.dr-bench-sheet li span{flex:1}
.dr-bench-sheet li button{min-height:40px}
.dr-bench-compare{position:absolute;inset:0;background:#000d;display:grid;grid-template-columns:1fr 1fr;gap:6px;padding:8px;align-items:center}
.dr-bench-compare img{width:100%;max-height:90vh;object-fit:contain}
.dr-bench-msg{padding:24px 12px;text-align:center;opacity:.85}`;
  document.head.append(style);

  // --- the founders' panel ---------------------------------------------------------------
  const panel = node("section", "founder-control-group");
  panel.setAttribute("aria-label", "Scan bench labelling");
  panel.hidden = true;
  const summary = node("p", "muted", "Label kept scan photos: tap what each card truly is. Shown blind.");
  const open = button("ghost-button", "Open scan bench", () => openBench());
  const extraBox = node("textarea"); extraBox.rows = 2; extraBox.placeholder = "Scan ids to add to the queue (one per line)";
  const extraStatus = node("p", "muted");
  const addExtra = button("ghost-button", "Add to queue", async () => {
    const ids = extraBox.value.split(/[\s,]+/).filter(v => /^[0-9a-f-]{36}$/i.test(v));
    if (!ids.length) { extraStatus.textContent = "No scan ids found."; return; }
    try {
      const data = await apiRequest(`${API}/queue-extra`, {method: "POST", body: JSON.stringify({run_ids: ids})});
      extraStatus.textContent = `Added ${data.added} of ${data.asked}.`; extraBox.value = "";
    } catch (error) { extraStatus.textContent = `Not added: ${error.message}`; }
  });
  panel.append(node("h2", "", "Scan bench labelling"), summary, open, extraBox, addExtra, extraStatus);

  // --- the full-screen bench -------------------------------------------------------------
  const bench = node("div", "dr-bench"); bench.hidden = true;
  bench.setAttribute("role", "dialog"); bench.setAttribute("aria-label", "Scan bench");
  const progress = node("span", "grow", "");
  const unsent = node("span", "", "");
  const top = node("div", "dr-bench-top");
  top.append(progress, unsent, button("", "Close", () => closeBench()));
  const hint = node("p", "dr-bench-hint",
    "Have the card in front of you if you can; choose “printing unsure” rather than guess.");
  const body = node("div", "dr-bench-body");
  const bar = node("div", "dr-bench-bar");
  bar.append(button("", "Not in catalogue", () => answer({level: "NOT_IN_CATALOGUE"})),
    button("", "Can't tell", () => answer({level: "CANT_TELL"})),
    button("", "Search", () => openSearch()),
    button("", "Skip", () => skip()),
    button("", "Back", () => back()));
  const sheet = node("div", "dr-bench-sheet"); sheet.hidden = true;
  const searchInput = node("input"); searchInput.type = "search"; searchInput.placeholder = "Card number or name";
  const searchList = node("ul");
  const searchStatus = node("p", "muted", "");
  sheet.append(searchInput, searchStatus, searchList, button("", "Close search", () => { sheet.hidden = true; }));
  bench.append(top, hint, body, bar, sheet);
  document.body.append(bench);

  let allowed = false, current = null, shownAt = 0, loading = false;
  const ahead = [];            // prefetched items: {item, photo (object URL) | null}
  const seen = new Set();      // run ids shown, queued or skipped this sitting (never fetched again)
  const history = [];          // [{entry, labelRef}] most recent last, for Back
  const outbox = [];           // labels waiting to be saved
  let sending = false, replacing = null;

  async function photoUrl(item) {
    const auth = token();
    if (!auth) return null;
    try {
      const response = await fetch(item.photo_url, {headers: {Authorization: `Bearer ${auth}`}, cache: "no-store"});
      if (!response.ok) return null;
      return URL.createObjectURL(await response.blob());
    } catch { return null; }
  }
  async function fill() {
    if (loading || !allowed || ahead.length >= 3) return;
    loading = true;
    let failed = null;
    try {
      const skipIds = [...seen].slice(-200).join(",");
      const data = await apiRequest(`${API}/queue?limit=3&skip=${encodeURIComponent(skipIds)}`);
      progress.textContent = `${Number(data.done) || 0} done · ${Number(data.remaining) || 0} left` +
        (data.disputed ? ` · ${data.disputed} disputed` : "");
      for (const item of data.items || []) {
        if (seen.has(item.run_id)) continue;
        seen.add(item.run_id);
        const entry = {item, photo: null};
        ahead.push(entry);
        photoUrl(item).then(url => { entry.photo = url; if (current === entry) showPhoto(entry); });
      }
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
  function tile(card, printing, index) {
    const label = [printing.set_code || printing.set_name, printing.version || "base", printing.language,
      printing.finish].filter(Boolean).join(" · ");
    const el = button("dr-bench-tile", "", () => answer({level: "PRINTING", candidate_id: printing.candidate_id,
      picked_from: "CANDIDATES"}));
    const src = httpsUrl(printing.image_url);
    if (src) {
      const img = node("img"); img.src = src; img.alt = `Stock picture: ${card.name} ${label}`;
      img.loading = index < 6 ? "eager" : "lazy"; img.referrerPolicy = "no-referrer"; img.decoding = "async";
      el.append(img);
    } else el.append(node("span", "no-pic", "No picture"));
    el.append(node("b", "", `${index + 1}`), node("span", "", label || "printing"));
    if (printing.set_name && printing.set_code) el.append(node("small", "", printing.set_name));
    // Hold to compare with the photo at the same size.
    let timer = null;
    el.addEventListener("pointerdown", () => { timer = setTimeout(() => compare(src), 450); });
    for (const kind of ["pointerup", "pointerleave", "pointercancel"]) el.addEventListener(kind, () => clearTimeout(timer));
    return el;
  }
  function compare(src) {
    if (!current) return;
    const layer = node("div", "dr-bench-compare");
    const photo = node("img"); photo.src = current.photo || ""; photo.alt = "Scan photo";
    const stock = src ? node("img") : node("span", "", "No stock picture");
    if (src) { stock.src = src; stock.alt = "Stock picture"; stock.referrerPolicy = "no-referrer"; }
    layer.append(photo, stock);
    const close = () => layer.remove();
    layer.addEventListener("pointerup", close); layer.addEventListener("click", close);
    bench.append(layer);
  }
  function render(entry) {
    current = entry; shownAt = performance.now();
    const {item} = entry;
    const photo = node("img", "dr-bench-photo"); photo.alt = "Scan photo";
    if (entry.photo) photo.src = entry.photo;
    photo.addEventListener("dblclick", () => photo.classList.toggle("zoomed"));
    const parts = [photo];
    if (item.queue_reason !== "UNLABELLED") parts.push(node("p", "muted dr-bench-msg", "Recheck (earlier answer hidden)"));
    let index = 0;
    for (const card of item.cards || []) {
      const box = node("div", "dr-bench-card");
      const head = node("div", "dr-bench-card-head");
      head.append(node("strong", "", `${card.card_number || "no number"} · ${card.name || "no name"}`),
        button("", "Right card, printing unsure", () => answer({level: "CARD",
          candidate_id: card.printings[0].candidate_id, picked_from: "CANDIDATES"})));
      const grid = node("div", "dr-bench-grid");
      for (const printing of card.printings) grid.append(tile(card, printing, index++));
      box.append(head, grid); parts.push(box);
    }
    if (!(item.cards || []).length) parts.push(node("p", "dr-bench-msg", "No candidates for this scan: use Search, or Not in catalogue / Can't tell."));
    body.replaceChildren(...parts); body.scrollTop = 0;
  }
  function next() {
    sheet.hidden = true;
    const entry = ahead.shift();
    if (!entry) {
      current = null;
      body.replaceChildren(node("p", "dr-bench-msg", "Loading…"));
      fill();
      return;
    }
    render(entry); fill();
  }
  function answer(choice) {
    if (!current) return;
    const entry = current;
    const label = {run_id: entry.item.run_id, queue_reason: entry.item.queue_reason,
      seconds_on_screen: Math.min(3600, Math.round((performance.now() - shownAt) / 100) / 10), ...choice};
    const ref = {id: null};
    if (replacing) { label.supersedes_label_id = replacing; replacing = null; }
    outbox.push({label, ref}); history.push({entry, ref});
    if (history.length > 20) { const old = history.shift(); if (old.entry.photo) URL.revokeObjectURL(old.entry.photo); }
    send(); next();
  }
  function skip() { if (current) next(); }
  function back() {
    const last = history[history.length - 1];
    if (!last) return;
    if (!last.ref.id) { unsent.textContent = "Saving… try Back again in a moment"; return; }
    history.pop();
    if (current) ahead.unshift(current);
    replacing = last.ref.id;
    render(last.entry);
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
            button("", "This printing", () => answer({level: "PRINTING", catalogue_id: row.id, picked_from: "SEARCH"})),
            button("", "This card", () => answer({level: "CARD", catalogue_id: row.id, picked_from: "SEARCH"})));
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
    else if (key === "s" || key === "S") { event.preventDefault(); openSearch(); }
    else if (key === " ") { event.preventDefault(); skip(); }
    else if (key === "Backspace") { event.preventDefault(); back(); }
    else if (key === "Escape") { if (!sheet.hidden) sheet.hidden = true; else closeBench(); }
  });
  function openBench() {
    if (!allowed) return;
    bench.hidden = false; document.body.style.overflow = "hidden";
    if (!current) { body.replaceChildren(node("p", "dr-bench-msg", "Loading…")); fill(); }
  }
  function closeBench() { bench.hidden = true; document.body.style.overflow = ""; }
  function reset() {
    for (const entry of ahead) if (entry.photo) URL.revokeObjectURL(entry.photo);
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
