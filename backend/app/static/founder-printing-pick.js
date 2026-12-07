/* Founders page: held cards that need a person to pick the exact printing, read only (7 Dec 2026).
   Loaded on request. Values are text, never HTML. */
"use strict";
(() => {
  if (typeof apiRequest !== "function") return;
  const groups = () => document.querySelector("#business-content .founder-control-groups");
  const node = (tag, cls, text) => {
    const el = document.createElement(tag); el.className = cls;
    if (text) el.textContent = text;
    return el;
  };
  const panel = node("section", "founder-control-group");
  panel.setAttribute("aria-label", "Needs a printing pick");
  panel.hidden = true;
  panel.append(node("h2", "", "Needs a printing pick"),
    node("p", "muted", "Held cards linked to a printing that still needs checking. Each gets no price until someone picks the exact printing from the seller's photo."));
  const show = node("button", "ghost-button", "Show");
  show.type = "button";
  const status = node("p", "muted", "Read only.");
  status.setAttribute("role", "status");
  const lines = node("ul", "founder-printing-pick-lines");
  panel.append(show, status, lines);
  let epoch = 0, busy = false, allowed = false;
  function line(item) {
    const options = (item.printings || []).map(p => `${p.printing} (${p.set_name})`).join(", ");
    if (item.reason === "POSSIBLE_DUPLICATE") {
      return node("li", "", `${item.name} ${item.card_number} · ${item.set_name} · ${item.language}: possible duplicate catalogue card; ` +
        `its printing ${item.linked_printing} is already another card's. ${item.held} held. Check before picking; cards are never merged here.`);
    }
    if (item.reason === "NO_PRINTING_LINK") {
      return node("li", "", `${item.name} ${item.card_number || "no number"} · ${item.set_name} · ${item.language}: no printing link; ` +
        `${item.held} held. Choose from: ${options || "no printing of this number in the library"}.`);
    }
    if (item.reason === "LISTED_KEEPS_PRINTING_CODE") {
      const listed = (item.listed_on || []).join(", ") || "a channel";
      return node("li", "", `${item.name} ${item.card_number} · ${item.set_name} · ${item.language}: listed on ${listed}; ` +
        `still shows the printing code ${item.linked_printing}. ${item.held} held. Pick its finish once the listing allows it.`);
    }
    return node("li", "", `${item.name} ${item.card_number} · ${item.set_name} · ${item.language}: linked to ${item.linked_printing}; ` +
      `${item.held} held. Choose from: ${options || "no other printings listed"}.`);
  }
  async function load() {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; show.disabled = true; status.textContent = "Loading…";
    try {
      const data = await apiRequest("/api/v1/founder/library/needs-printing-pick");
      if (mine !== epoch || !allowed) return;
      lines.replaceChildren(...(data.items || []).map(line));
      status.textContent = data.count ? `${data.count} card(s) need a printing pick.` : "Nothing needs a printing pick.";
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not load: ${error.message}`;
    } finally {
      if (mine === epoch) {busy = false; show.disabled = false;}
    }
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) {epoch += 1; busy = false; show.disabled = false; lines.replaceChildren(); status.textContent = "Read only.";}
  }
  show.addEventListener("click", load);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
