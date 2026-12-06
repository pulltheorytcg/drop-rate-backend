/* Founders page: Japanese One Piece printings from Bandai's Japanese card list (6 Dec 2026).
   Check is the dry run; "Add to library" asks inside the card and saves only the printings
   Punk Records lacks. Library rows only; nothing is published. Values are text, never HTML. */
"use strict";
(() => {
  const groups = () => document.querySelector("#business-content .founder-control-groups");
  if (typeof apiRequest !== "function") return;
  const node = (tag, cls, text) => {
    const el = document.createElement(tag); el.className = cls;
    if (text) el.textContent = text;
    return el;
  };
  const panel = node("section", "founder-control-group");
  panel.setAttribute("aria-label", "Japanese One Piece printings");
  panel.hidden = true;
  panel.append(node("h2", "", "Japanese One Piece printings"),
    node("p", "muted", "Add Japanese OP-16 onwards and the promotion cards from Bandai's Japanese card list, where our library has none. Check first: nothing changes until you add."));
  const controls = node("div", "founder-coverage-actions");
  const check = node("button", "ghost-button", "Check");
  const add = node("button", "ghost-button", "Add to library");
  check.type = add.type = "button"; add.disabled = true;
  controls.append(check, add);
  const confirmBox = node("div", "founder-coverage-actions");
  confirmBox.hidden = true;
  confirmBox.setAttribute("role", "group");
  confirmBox.setAttribute("aria-label", "Confirm adding Japanese printings");
  const confirmText = node("p", "");
  const yes = node("button", "ghost-button", "Yes, add");
  const no = node("button", "ghost-button", "Cancel");
  yes.type = no.type = "button";
  confirmBox.append(confirmText, yes, no);
  const status = node("p", "muted", "Check Bandai's Japanese card list against the library.");
  status.setAttribute("role", "status");
  const results = node("div", "founder-japanese-results");
  panel.append(controls, confirmBox, status, results);
  let epoch = 0, busy = false, toSave = 0, allowed = false;
  function table(sets) {
    const t = document.createElement("table"); t.className = "founder-slab-grader-table";
    const head = t.createTHead().insertRow();
    for (const label of ["Series", "Released", "Read", "Punk Records has", "To save", "New"]) {
      const cell = document.createElement("th"); cell.scope = "col"; cell.textContent = label; head.append(cell);
    }
    const body = t.createTBody();
    for (const set of sets) {
      const row = body.insertRow();
      for (const value of [set.set, set.release_date || "—", set.read, set.punk_records_has, set.to_save, set.new]) {
        row.insertCell().textContent = value == null ? "" : String(value);
      }
    }
    return t;
  }
  async function run(apply) {
    if (!allowed || busy) return;
    const mine = ++epoch;
    busy = true; check.disabled = add.disabled = true; confirmBox.hidden = true;
    status.textContent = apply ? "Adding the Japanese printings to the library…" : "Reading Bandai's Japanese card list…";
    try {
      const data = apply
        ? await apiRequest("/api/v1/founder/library/one-piece-japanese/apply", {method: "POST",
            headers: {"Content-Type": "application/json"}, body: JSON.stringify({confirm: "ADD_ONE_PIECE_JAPANESE"})})
        : await apiRequest("/api/v1/founder/library/one-piece-japanese/report");
      if (mine !== epoch || !allowed) return;
      const sets = Array.isArray(data.per_set) ? data.per_set : Array.isArray(data.after?.per_set) ? data.after.per_set : [];
      results.replaceChildren(table(sets));
      if (apply) {
        toSave = 0;
        status.textContent = `Added: ${Number(data.added) || 0} new printing(s), ${Number(data.saved) || 0} saved. Nothing was published.`;
      } else {
        toSave = Number(data.to_save) || 0;
        status.textContent = `Read ${Number(data.read) || 0} printing(s) in ${Number(data.series) || 0} series; Punk Records already has ${Number(data.punk_records_has) || 0}; ${toSave} to save, ${Number(data.new) || 0} new. Nothing has changed.`;
      }
    } catch (error) {
      if (mine === epoch && allowed) {toSave = 0; status.textContent = `Could not ${apply ? "add" : "check"}: ${error.message}`;}
    } finally {
      if (mine === epoch) {busy = false; check.disabled = false; add.disabled = toSave === 0;}
    }
  }
  function clear() {
    epoch += 1; busy = false; toSave = 0; results.replaceChildren(); confirmBox.hidden = true;
    check.disabled = false; add.disabled = true; status.textContent = "Check Bandai's Japanese card list against the library.";
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) clear();
  }
  check.addEventListener("click", () => run(false));
  add.addEventListener("click", () => {
    if (!allowed || busy || !toSave) return;
    confirmText.textContent = `Add ${toSave} Japanese printing(s) to the card library? Library rows only; nothing is published.`;
    confirmBox.hidden = false; add.disabled = true; yes.focus();
  });
  yes.addEventListener("click", () => run(true));
  no.addEventListener("click", () => {confirmBox.hidden = true; add.disabled = toSave === 0; add.focus();});
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
