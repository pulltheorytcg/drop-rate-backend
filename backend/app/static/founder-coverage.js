/* Founders page: picture and price coverage by line and language, read only (7 Dec 2026).
   Loaded on request. Held-by-sellers rows first. Values are text, never HTML. */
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
  panel.setAttribute("aria-label", "Picture and price coverage");
  panel.hidden = true;
  panel.append(node("h2", "", "Picture and price coverage"),
    node("p", "muted", "Catalogue items with no picture, no price, or neither, by product line and language. Items sellers hold or list come first."));
  const show = node("button", "ghost-button", "Show");
  show.type = "button";
  const status = node("p", "muted", "Read only.");
  status.setAttribute("role", "status");
  const held = node("ul", "founder-coverage-held");
  const catalogue = node("ul", "founder-coverage-catalogue");
  panel.append(show, status, held, catalogue);
  let epoch = 0, busy = false, allowed = false;
  const n = value => Number.isInteger(value) ? value.toLocaleString("en-GB") : "0";
  const gaps = r => r.no_picture > 0 || r.no_price > 0;
  const line = (label, r) => node("li", "",
    `${label}: ${r.line || "Unknown"} · ${r.language || "Unknown"}: ${n(r.total)} items, ${n(r.no_picture)} no picture, ${n(r.no_price)} no price, ${n(r.neither)} neither`);
  async function load() {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; show.disabled = true; status.textContent = "Loading…";
    try {
      const data = await apiRequest("/api/v1/founder/library/coverage");
      if (mine !== epoch || !allowed) return;
      const rows = (data.rows || []).filter(gaps);
      held.replaceChildren(...rows.filter(r => r.held === true).map(r => line("Held", r)));
      catalogue.replaceChildren(...rows.filter(r => r.held !== true).map(r => line("Catalogue only", r)));
      const h = (data.totals || {}).held || {};
      status.textContent = `Held by sellers: ${n(h.total)} items, ${n(h.no_picture)} with no picture, ${n(h.no_price)} with no price.`;
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not load: ${error.message}`;
    } finally {
      if (mine === epoch) {busy = false; show.disabled = false;}
    }
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) {epoch += 1; busy = false; show.disabled = false; held.replaceChildren(); catalogue.replaceChildren(); status.textContent = "Read only.";}
  }
  show.addEventListener("click", load);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
