/* Founders page: "Whatnot: make synced listings buy-it-now" (6 Dec 2026).
   Check reads every Whatnot product page by page (read only) and lists the Shopify-synced Auctions
   that can become buy-it-now. "Apply to 1" and "Apply to all" each ask inside the card first; each
   product is checked again on the server, changed and read back, and the first refusal stops the run.
   A SKU on two Auctions, or already live as buy-it-now, is held back. Values are text, never HTML. */
"use strict";
(() => {
  if (typeof apiRequest !== "function") return;
  const BASE = "/api/v1/founder/whatnot/synced-buy-it-now";
  const BATCH = 25;
  const groups = () => document.querySelector("#business-content .founder-control-groups");
  const node = (tag, cls, text) => {
    const el = document.createElement(tag); el.className = cls;
    if (text) el.textContent = text;
    return el;
  };
  const STATES = {READY: "Ready", ALREADY_BUY_IT_NOW: "Already Buy It Now (active or not)", NOT_AN_AUCTION: "Not an auction (left as is)",
    NO_PRICE: "No price", NO_STOCK: "No stock", HELD_BACK: "Held back (same SKU twice)", MERCHANDISING_UNREAD: "Not read"};
  const panel = node("section", "founder-control-group");
  panel.setAttribute("aria-label", "Whatnot synced listings");
  panel.hidden = true;
  panel.append(node("h2", "", "Whatnot: make synced listings buy-it-now"),
    node("p", "muted", "The Shopify-synced Auctions on Whatnot become Buy It Now, not reserved for live, at their current price. Check first: it only reads. Whatnot's API cannot activate listings: after applying, activate them in Seller Hub (Inactive tab)."));
  const controls = node("div", "founder-coverage-actions");
  const check = node("button", "ghost-button", "Check");
  const one = node("button", "ghost-button", "Apply to 1");
  const all = node("button", "ghost-button", "Apply to all");
  check.type = one.type = all.type = "button"; one.disabled = all.disabled = true;
  controls.append(check, one, all);
  const confirmBox = node("div", "founder-coverage-actions");
  confirmBox.hidden = true;
  confirmBox.setAttribute("role", "group");
  confirmBox.setAttribute("aria-label", "Confirm making Whatnot listings buy-it-now");
  const confirmText = node("p", "");
  const yes = node("button", "ghost-button", "Yes, set Buy It Now");
  const no = node("button", "ghost-button", "Cancel");
  yes.type = no.type = "button";
  confirmBox.append(confirmText, yes, no);
  const status = node("p", "muted", "Check reads Whatnot; nothing changes.");
  status.setAttribute("role", "status");
  const results = node("div", "founder-whatnot-results");
  panel.append(controls, confirmBox, status, results);
  let epoch = 0, busy = false, allowed = false, ready = [], pending = null;

  function table(rows, columns) {
    const t = document.createElement("table"); t.className = "founder-slab-grader-table";
    const head = t.createTHead().insertRow();
    for (const [label] of columns) {
      const cell = document.createElement("th"); cell.scope = "col"; cell.textContent = label; head.append(cell);
    }
    const body = t.createTBody();
    for (const row of rows) {
      const tr = body.insertRow();
      for (const [, key] of columns) tr.insertCell().textContent = row[key] == null ? "" : String(row[key]);
    }
    return t;
  }
  function holdBack(rows) {
    const bySku = new Map();
    for (const row of rows) if (row.sku && row.state !== "NOT_A_LIVE_SHOPIFY_SKU") {
      const list = bySku.get(row.sku) || []; list.push(row); bySku.set(row.sku, list);
    }
    for (const list of bySku.values()) {
      const auctions = list.filter(r => r.state === "READY");
      const live = list.some(r => r.state === "ALREADY_BUY_IT_NOW");
      if (auctions.length > 1 || (auctions.length && live)) for (const r of auctions) r.state = "HELD_BACK";
    }
    return rows;
  }
  function setButtons() {
    check.disabled = busy; one.disabled = all.disabled = busy || !ready.length;
  }
  async function runCheck() {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; ready = []; confirmBox.hidden = true; setButtons(); results.replaceChildren();
    const rows = [];
    let cursor = null, pages = 0;
    try {
      do {
        status.textContent = `Reading Whatnot products… ${rows.length} read so far.`;
        const data = await apiRequest(BASE + "/scan" + (cursor ? "?cursor=" + encodeURIComponent(cursor) : ""));
        if (mine !== epoch || !allowed) return;
        if (data.error) throw new Error(`${data.error.reason}${data.error.status_code ? " (" + data.error.status_code + ")" : ""}: ${data.error.detail || ""}`);
        rows.push(...(Array.isArray(data.rows) ? data.rows : []));
        cursor = data.next_cursor || null; pages += 1;
      } while (cursor && pages < 200);
      holdBack(rows);
      const ours = rows.filter(r => r.state !== "NOT_A_LIVE_SHOPIFY_SKU");
      ready = ours.filter(r => r.state === "READY");
      const counts = {};
      for (const r of ours) counts[r.state] = (counts[r.state] || 0) + 1;
      const summary = node("ul", "");
      for (const [state, n] of Object.entries(counts)) summary.append(node("li", "", `${STATES[state] || state}: ${n}`));
      results.replaceChildren(summary, table(ready.slice(0, 10), [["Title", "title"], ["SKU", "sku"], ["Price", "price"], ["Stock", "stock"]]));
      status.textContent = `Read ${rows.length} Whatnot product(s); ${ours.length} carry a SKU live on Shopify; ${ready.length} ready to become buy-it-now. Nothing has changed.`;
    } catch (error) {
      if (mine === epoch && allowed) {ready = []; status.textContent = `Could not check: ${error.message}`;}
    } finally {
      if (mine === epoch) {busy = false; setButtons();}
    }
  }
  function ask(ids) {
    if (!allowed || busy || !ids.length) return;
    pending = ids;
    confirmText.textContent = ids.length === 1
      ? `Set 1 listing to Buy It Now on Whatnot (${ready[0].title || ready[0].sku}, ${ready[0].price || "its price"})? It then still needs activating in Seller Hub.`
      : `Set ${ids.length} listings to Buy It Now on Whatnot at their current prices? They then still need activating in Seller Hub. The run stops at the first refusal.`;
    confirmBox.hidden = false; one.disabled = all.disabled = true; yes.focus();
  }
  async function runApply() {
    const ids = pending; pending = null; confirmBox.hidden = true;
    if (!allowed || busy || !ids || !ids.length) return;
    const mine = ++epoch; busy = true; setButtons();
    const done = [];
    let stopped = null;
    try {
      for (let start = 0; start < ids.length && !stopped; start += BATCH) {
        status.textContent = `Making listings buy-it-now… ${done.length} of ${ids.length} done.`;
        const data = await apiRequest(BASE + "/apply", {method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({confirm: "MAKE_BUY_IT_NOW", product_ids: ids.slice(start, start + BATCH)})});
        if (mine !== epoch || !allowed) return;
        for (const r of Array.isArray(data.results) ? data.results : []) {
          if (r.status === "STOPPED") stopped = r; else done.push(r);
        }
      }
      const set = done.filter(r => r.status === "BUY_IT_NOW_SET");
      const liveIds = new Set(done.map(r => r.product_id));
      ready = ready.filter(r => !liveIds.has(r.product_id));
      results.replaceChildren(table(done, [["Product", "product_id"], ["SKU", "sku"], ["Result", "status"], ["Reason", "reason"], ["Price", "price"]]));
      status.textContent = `${set.length} listing(s) set to Buy It Now; activate them in Seller Hub's Inactive tab. ${done.length - set.length} skipped.` + (stopped
        ? ` Stopped at product ${stopped.product_id}: ${stopped.reason}${stopped.status_code ? " (" + stopped.status_code + ")" : ""}${stopped.problem_type ? " " + stopped.problem_type : ""}${stopped.detail ? " · " + stopped.detail : ""}.`
        : "");
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Stopped: ${error.message}. ${done.length} done before it stopped.`;
    } finally {
      if (mine === epoch) {busy = false; setButtons();}
    }
  }
  function clear() {
    epoch += 1; busy = false; ready = []; pending = null; results.replaceChildren(); confirmBox.hidden = true;
    status.textContent = "Check reads Whatnot; nothing changes."; setButtons();
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) clear();
  }
  check.addEventListener("click", runCheck);
  one.addEventListener("click", () => ask(ready.slice(0, 1).map(r => r.product_id)));
  all.addEventListener("click", () => ask(ready.map(r => r.product_id)));
  yes.addEventListener("click", runApply);
  no.addEventListener("click", () => {pending = null; confirmBox.hidden = true; setButtons();});
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
