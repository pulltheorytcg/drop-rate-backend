/* Founders page: picture and price coverage by line and language, read only (7 Dec 2026).
   Loaded on request. Held-by-sellers rows first. Values are text, never HTML.
   Plan 28 stage 0 (11 Dec 2026): below it, the whole-catalogue table from the daily
   LIBRARY_COVERAGE receipt (library printings, sealed, guide-only and catalogue-only lines). */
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
  const wholeTitle = node("h3", "", "Whole catalogue");
  const wholeStatus = node("p", "muted founder-coverage-whole-status", "");
  const wholeWrap = node("div", "business-table-wrap founder-coverage-whole");
  wholeTitle.hidden = true; wholeWrap.hidden = true;
  panel.append(show, status, held, catalogue, wholeTitle, wholeStatus, wholeWrap);
  let epoch = 0, busy = false, allowed = false;
  const n = value => Number.isInteger(value) ? value.toLocaleString("en-GB") : "0";
  const gaps = r => r.no_picture > 0 || r.no_price > 0;
  const yes = value => value === true ? "Yes" : "No";
  const hours = value => typeof value === "number" ? `${(value / 24).toFixed(1)} days` : "–";
  const when = value => {
    const date = value ? new Date(value) : null;
    return date && !Number.isNaN(date.getTime())
      ? date.toLocaleString("en-GB", {day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "UTC"}) + " UTC"
      : "–";
  };
  const LINES = {POKEMON_TCG: "Pokémon", ONE_PIECE_CARD_GAME: "One Piece", DRAGON_BALL_SUPER_MASTERS: "Dragon Ball Super Masters",
    DRAGON_BALL_SUPER_FUSION_WORLD: "Dragon Ball Fusion World", NARUTO_BANDAI_LEGACY: "Naruto (Bandai legacy)",
    NARUTO_KAYOU: "Naruto (Kayou)", MAGIC_THE_GATHERING: "Magic: The Gathering", YUGIOH: "Yu-Gi-Oh!", DISNEY_LORCANA: "Disney Lorcana"};
  const lineName = code => LINES[code] || String(code || "Unknown");
  function table(headings, rows) {
    const t = node("table", "business-table");
    const head = node("tr", "");
    headings.forEach(h => { const th = node("th", "", h); th.scope = "col"; head.append(th); });
    t.append(node("thead", ""), node("tbody", ""));
    t.tHead.append(head);
    rows.forEach(cells => {
      const tr = node("tr", "");
      cells.forEach((text, i) => { const td = node("td", "", String(text)); td.dataset.label = headings[i]; tr.append(td); });
      t.tBodies[0].append(tr);
    });
    return t;
  }
  function renderWhole(data) {
    const report = data && data.report;
    wholeTitle.hidden = false;
    if (!report || data.status !== "COMPLETE") {
      wholeWrap.hidden = true; wholeWrap.replaceChildren();
      wholeStatus.textContent = data && data.status === "FAILED"
        ? `Last measurement failed (${when(data.started_at)}).`
        : (data && data.enabled ? "Not measured yet. It runs once a day." : "Not measured: the daily measurement is switched off.");
      return;
    }
    const cards = (report.cards || []).map(r => [lineName(r.line), r.language || "Unknown", n(r.printings), n(r.with_picture),
      n(r.ebay_3_sellers), n(r.cardmarket), n(r.guide_not_accepted), n(r.no_price), hours(r.cardmarket_median_age_hours),
      `${yes(r.searchable)} / ${yes(r.scannable)} / ${yes(r.sellable)}`]);
    const sealed = (report.sealed || []).map(r => [`${lineName(r.system_code)} sealed`, r.language || "Unknown", n(r.products),
      n(r.with_picture), "0", n(r.priced), "0", n((r.products || 0) - (r.priced || 0)), hours(r.median_age_hours), "Yes / No / Yes"]);
    const guides = (report.guide_only || []).map(r => [lineName(r.system_code), "All", "–", "–", "0", "0", n(r.in_date), "–",
      `file ${when(r.newest_file_at)}`, `${yes(r.searchable)} / ${yes(r.scannable)} / ${yes(r.sellable)}`]);
    const other = (report.catalogue_only || []).map(r => [`${r.game} (${String(r.product_type || "").toLowerCase()})`, "–",
      n(r.products), "see above", "–", "–", "–", "see above", "–", `held ${n(r.held)}`]);
    wholeWrap.replaceChildren(table(["Line", "Language", "Printings", "With picture", "eBay 3+ sellers", "Cardmarket",
      "Guide not accepted", "No price", "Price age", "Search / scan / sell"], [...cards, ...sealed, ...guides, ...other]));
    wholeWrap.hidden = false;
    const t = report.card_totals || {};
    wholeStatus.textContent = `Card library: ${n(t.printings)} printings, ${n(t.with_picture)} with a picture, ` +
      `${n(t.ebay_3_sellers)} priced by eBay, ${n(t.cardmarket)} by Cardmarket, ${n(t.no_price)} with no price. ` +
      `Measured ${when(report.measured_at || data.started_at)}.`;
  }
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
      try {
        const whole = await apiRequest("/api/v1/founder/library/coverage/whole-catalogue");
        if (mine === epoch && allowed) renderWhole(whole);
      } catch (error) {
        if (mine === epoch && allowed) {wholeTitle.hidden = false; wholeWrap.hidden = true; wholeStatus.textContent = `Whole catalogue could not load: ${error.message}`;}
      }
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not load: ${error.message}`;
    } finally {
      if (mine === epoch) {busy = false; show.disabled = false;}
    }
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().append(panel);
    if (!allowed) {epoch += 1; busy = false; show.disabled = false; held.replaceChildren(); catalogue.replaceChildren(); status.textContent = "Read only.";
      wholeTitle.hidden = true; wholeWrap.hidden = true; wholeWrap.replaceChildren(); wholeStatus.textContent = "";}
  }
  show.addEventListener("click", load);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
