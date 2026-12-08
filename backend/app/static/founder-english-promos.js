/* Founders page: English One Piece promotion cards from Bandai's English card list (7 Dec 2026).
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
  panel.setAttribute("aria-label", "English One Piece promos");
  panel.hidden = true;
  panel.append(node("h2", "", "English One Piece promos"),
    node("p", "muted", "Add the English promotion cards from Bandai's English card list that our library lacks. Check first: nothing changes until you add."));
  const controls = node("div", "founder-coverage-actions");
  const check = node("button", "ghost-button", "Check");
  const add = node("button", "ghost-button", "Add to library");
  check.type = add.type = "button"; add.disabled = true;
  controls.append(check, add);
  const confirmBox = node("div", "founder-coverage-actions");
  confirmBox.hidden = true;
  confirmBox.setAttribute("role", "group");
  confirmBox.setAttribute("aria-label", "Confirm adding English promos");
  const confirmText = node("p", "");
  const yes = node("button", "ghost-button", "Yes, add");
  const no = node("button", "ghost-button", "Cancel");
  yes.type = no.type = "button";
  confirmBox.append(confirmText, yes, no);
  const status = node("p", "muted", "Check Bandai's English promotion list against the library.");
  status.setAttribute("role", "status");
  const results = node("div", "founder-english-promos-results");
  panel.append(controls, confirmBox, status, results);
  let epoch = 0, busy = false, toSave = 0, allowed = false;
  async function run(apply) {
    if (!allowed || busy) return;
    const mine = ++epoch;
    busy = true; check.disabled = add.disabled = true; confirmBox.hidden = true;
    status.textContent = apply ? "Adding the English promos to the library…" : "Reading Bandai's English promotion list…";
    try {
      const data = apply
        ? await apiRequest("/api/v1/founder/library/one-piece-english-promos/apply", {method: "POST",
            headers: {"Content-Type": "application/json"}, body: JSON.stringify({confirm: "ADD_ONE_PIECE_ENGLISH_PROMOS"})})
        : await apiRequest("/api/v1/founder/library/one-piece-english-promos/report");
      if (mine !== epoch || !allowed) return;
      const view = apply ? (data.after || {}) : data;
      const numbers = Array.isArray(view.new_numbers) ? view.new_numbers : [];
      const examples = Array.isArray(view.examples) ? view.examples : [];
      const list = node("ul", "");
      if (numbers.length) list.append(node("li", "", `New numbers: ${numbers.join(", ")}`));
      for (const example of examples) list.append(node("li", "", String(example)));
      results.replaceChildren(list);
      if (apply) {
        toSave = 0;
        status.textContent = `Added: ${Number(data.added) || 0} new printing(s), ${Number(data.saved) || 0} saved. Nothing was published.`;
      } else {
        toSave = Number(data.to_save) || 0;
        const kept = Number(data.kept_stronger) || 0;
        status.textContent = `Read ${Number(data.read) || 0} promotion printing(s); Punk Records already has ${Number(data.punk_records_has) || 0}; ` +
          (toSave ? `${toSave} to save (${Number(data.new) || 0} new, ${Number(data.changed) || 0} changed)` : "nothing to add") +
          `; ${Number(data.unchanged) || 0} already up to date` + (kept ? `; ${kept} kept from a stronger source` : "") + ". Nothing has changed.";
      }
    } catch (error) {
      if (mine === epoch && allowed) {toSave = 0; status.textContent = `Could not ${apply ? "add" : "check"}: ${error.message}`;}
    } finally {
      if (mine === epoch) {busy = false; check.disabled = false; setAdd();}
    }
  }
  // Add says what it would do: nothing to add means nothing to press.
  function setAdd(checked = true) {
    add.disabled = toSave === 0;
    add.textContent = checked && toSave === 0 ? "Nothing to add" : "Add to library";
  }
  function clear() {
    epoch += 1; busy = false; toSave = 0; results.replaceChildren(); confirmBox.hidden = true;
    check.disabled = false; setAdd(false); status.textContent = "Check Bandai's English promotion list against the library.";
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) clear();
  }
  check.addEventListener("click", () => run(false));
  add.addEventListener("click", () => {
    if (!allowed || busy || !toSave) return;
    confirmText.textContent = `Add ${toSave} English promo printing(s) to the card library? Library rows only; nothing is published.`;
    confirmBox.hidden = false; add.disabled = true; yes.focus();
  });
  yes.addEventListener("click", () => run(true));
  no.addEventListener("click", () => {confirmBox.hidden = true; setAdd(); add.focus();});
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
