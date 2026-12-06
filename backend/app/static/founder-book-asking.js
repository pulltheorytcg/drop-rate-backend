/* Founders page: "Comic and manga prices (eBay asking)" (6 Dec 2026).
   Check is the dry run: editions with an ISBN, stock first, how many are due, calls left today.
   "Look up next 10" asks inside the card, then looks up the next due editions on eBay UK and keeps
   each result as an asking price (never a sold price). Values are text, never HTML. */
"use strict";
(() => {
  if (typeof apiRequest !== "function") return;
  const BASE = "/api/v1/founder/book-asking";
  const groups = () => document.querySelector("#business-content .founder-control-groups");
  const node = (tag, cls, text) => {
    const el = document.createElement(tag); el.className = cls;
    if (text) el.textContent = text;
    return el;
  };
  const money = minor => Number.isInteger(minor) ? "£" + (minor / 100).toFixed(2) : "—";
  const panel = node("section", "founder-control-group");
  panel.setAttribute("aria-label", "Comic and manga prices");
  panel.hidden = true;
  panel.append(node("h2", "", "Comic and manga prices (eBay asking)"),
    node("p", "muted", "Look up current eBay UK listings for each comic or manga edition's exact ISBN, stock first, and keep the middle price as an asking price (not sold). Uses the new lines' 500 eBay calls a day."));
  const controls = node("div", "founder-coverage-actions");
  const check = node("button", "ghost-button", "Check");
  const run = node("button", "ghost-button", "Look up next 10");
  check.type = run.type = "button"; run.disabled = true;
  controls.append(check, run);
  const confirmBox = node("div", "founder-coverage-actions");
  confirmBox.hidden = true;
  confirmBox.setAttribute("role", "group");
  confirmBox.setAttribute("aria-label", "Confirm looking up comic prices");
  const confirmText = node("p", "");
  const yes = node("button", "ghost-button", "Yes, look up");
  const no = node("button", "ghost-button", "Cancel");
  yes.type = no.type = "button";
  confirmBox.append(confirmText, yes, no);
  const status = node("p", "muted", "Check shows what would be looked up; nothing changes.");
  status.setAttribute("role", "status");
  const results = node("div", "founder-book-asking-results");
  panel.append(controls, confirmBox, status, results);
  let epoch = 0, busy = false, allowed = false, due = 0, possible = 0;

  function list(rows, line) {
    const ul = node("ul", "");
    for (const row of rows) ul.append(node("li", "", line(row)));
    return ul;
  }
  async function go(apply) {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; check.disabled = run.disabled = true; confirmBox.hidden = true;
    status.textContent = apply ? "Looking up eBay UK listings…" : "Checking…";
    try {
      const data = apply
        ? await apiRequest(BASE + "/run", {method: "POST", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({confirm: "RUN_BOOK_ASKING", limit: 10})})
        : await apiRequest(BASE + "/report");
      if (mine !== epoch || !allowed) return;
      if (apply) {
        const rows = Array.isArray(data.results) ? data.results : [];
        results.replaceChildren(list(rows, r => [r.title, r.volume ? "vol. " + r.volume : "",
          r.status === "AVAILABLE" ? `${money(r.asking_median_minor)} asking (${r.listings} listing(s))`
            : r.status === "NO_EXACT_LISTINGS" ? "no exact listing" : `not saved: ${r.reason}`].filter(Boolean).join(" · ")));
        status.textContent = `Saved ${Number(data.saved) || 0}, ${Number(data.found) || 0} with a price.` +
          (data.stopped ? ` Stopped: ${data.stopped}.` : "") + ` eBay calls today: ${Number(data.calls_used_today) || 0} of ${Number(data.daily_cap) || 500}.`;
        due = Math.max(0, due - rows.length);
      } else {
        due = Number(data.due) || 0; possible = Number(data.editions_possible_today) || 0;
        results.replaceChildren(list(Array.isArray(data.next) ? data.next : [],
          r => [r.title, r.volume ? "vol. " + r.volume : "", r.in_stock ? "in stock" : ""].filter(Boolean).join(" · ")));
        status.textContent = `${Number(data.editions_with_isbn) || 0} edition(s) can be looked up (${Number(data.in_stock) || 0} in stock); ${due} due (${Number(data.due_in_stock) || 0} in stock). ${Number(data.calls_left_today) || 0} eBay calls left today, about ${possible} edition(s). Nothing has changed.`;
      }
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not ${apply ? "look up" : "check"}: ${error.message}`;
    } finally {
      if (mine === epoch) {busy = false; check.disabled = false; run.disabled = !(due > 0 && possible > 0);}
    }
  }
  function clear() {
    epoch += 1; busy = false; due = 0; possible = 0; results.replaceChildren(); confirmBox.hidden = true;
    check.disabled = false; run.disabled = true; status.textContent = "Check shows what would be looked up; nothing changes.";
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) clear();
  }
  check.addEventListener("click", () => go(false));
  run.addEventListener("click", () => {
    if (!allowed || busy || !due) return;
    confirmText.textContent = `Look up the next ${Math.min(10, due)} edition(s) on eBay UK? Each uses up to 7 of today's eBay calls; the prices kept are asking prices, not sold.`;
    confirmBox.hidden = false; run.disabled = true; yes.focus();
  });
  yes.addEventListener("click", () => go(true));
  no.addEventListener("click", () => {confirmBox.hidden = true; run.disabled = !(due > 0 && possible > 0);});
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
