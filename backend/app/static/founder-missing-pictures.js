/* Founders page: cards with no picture, by game and language, read only (7 Dec 2026).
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
  panel.setAttribute("aria-label", "Cards with no picture");
  panel.hidden = true;
  panel.append(node("h2", "", "Cards with no picture"),
    node("p", "muted", "Library printings and catalogue cards that search shows without artwork, by game and language. A card never borrows another language's picture."));
  const show = node("button", "ghost-button", "Show");
  show.type = "button";
  const status = node("p", "muted", "Read only.");
  status.setAttribute("role", "status");
  const lines = node("ul", "founder-missing-picture-lines");
  panel.append(show, status, lines);
  let epoch = 0, busy = false, allowed = false;
  const n = value => Number.isInteger(value) ? value.toLocaleString("en-GB") : "0";
  const rows = (label, list, name) => (list || []).filter(r => r.no_picture > 0)
    .map(r => node("li", "", `${label}: ${r[name] || "Unknown"} · ${r.language || "Unknown"}: ${n(r.no_picture)} of ${n(r.total)} with no picture`));
  async function load() {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; show.disabled = true; status.textContent = "Loading…";
    try {
      const data = await apiRequest("/api/v1/founder/library/missing-pictures");
      if (mine !== epoch || !allowed) return;
      const items = [...rows("Catalogue", data.catalogue, "game"), ...rows("Library", data.library, "system_code")];
      lines.replaceChildren(...items);
      status.textContent = `Catalogue cards with no picture: ${n(data.catalogue_no_picture)}. Library printings with no picture: ${n(data.library_no_picture)}.`;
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
