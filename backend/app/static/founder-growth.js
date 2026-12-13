/* Founders page: growth towards the sales target (Plan 31, "measurement first"), read only.
   Loaded on request. Shopify's visits, baskets, checkouts and orders; store sales and the ladder;
   live stock by price band; sellers; "Want this card" demand. Values are text, never HTML. */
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
  panel.setAttribute("aria-label", "Growth");
  panel.hidden = true;
  panel.append(node("h2", "", "Growth"),
    node("p", "muted", "Last 30 days: visits to orders, the ladder, stock by price band, sellers and wanted cards. Read only."));
  const show = node("button", "ghost-button", "Show");
  show.type = "button";
  const status = node("p", "muted", "Read only.");
  status.setAttribute("role", "status");
  const body = node("div", "founder-growth");
  panel.append(show, status, body);
  let epoch = 0, busy = false, allowed = false;
  const n = value => Number.isFinite(Number(value)) ? Number(value).toLocaleString("en-GB", {maximumFractionDigits: 0}) : "0";
  const gbp = minor => "£" + (Number(minor || 0) / 100).toLocaleString("en-GB", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const pct = (part, whole) => whole > 0 ? (100 * part / whole).toFixed(1) + "%" : "–";
  const BANDS = {UNDER_2: "Under £2", FROM_2_TO_10: "£2 to £10", FROM_10_TO_50: "£10 to £50", FROM_50: "£50 and over"};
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
    const wrap = node("div", "business-table-wrap");
    wrap.append(t);
    return wrap;
  }
  function render(data) {
    const shop = data.shop || {}, store = data.store || {}, ladder = data.ladder || {}, limit = data.tightest_limit || {};
    const parts = [];
    parts.push(node("h3", "", "Where we are"));
    const steps = data.ladder_steps || [];
    let where = `Store sales, last ${data.days} days: £${n(ladder.monthly_sales_gbp)} a month.`;
    if (ladder.target_gbp) where += ` ${((ladder.share_of_target || 0) * 100).toFixed(1)}% of the £${n(ladder.target_gbp)} target.`;
    if (ladder.rung !== null && ladder.rung !== undefined) where += ` Rung ${ladder.rung} of ${steps.length ? steps.length - 1 : "–"}.`;
    if (ladder.next) where += ` Next: rung ${ladder.next.rung}, £${n(ladder.next.monthly_sales_gbp)} a month (${ladder.next.signs || ""}).`;
    parts.push(node("p", "", where));
    parts.push(node("p", "", `First limit: ${limit.stage || "–"}. ${limit.why || ""}`));
    parts.push(node("h3", "", "Visits to orders"));
    if (shop.status === "OK") {
      const s = Number(shop.sessions || 0);
      parts.push(table(["Step", "Count", "Of visits"], [
        ["Visits", n(s), "100%"],
        ["Added to basket", n(shop.sessions_with_cart_additions), pct(shop.sessions_with_cart_additions, s)],
        ["Reached checkout", n(shop.sessions_that_reached_checkout), pct(shop.sessions_that_reached_checkout, s)],
        ["Completed checkout", n(shop.sessions_that_completed_checkout), pct(shop.sessions_that_completed_checkout, s)],
        ["Orders", n(shop.orders), ""],
        ["Sales", "£" + n(shop.total_sales), ""]]));
    } else if (shop.status === "NEEDS_READ_REPORTS") {
      parts.push(node("p", "muted", "Shopify's visit figures need one more permission on the backend's Shopify app: read_reports (Dev Dashboard, then accept the update in Shopify admin → Settings → Apps → Drop Rate Backend)."));
    } else {
      parts.push(node("p", "muted", "Shopify's visit figures could not be read just now."));
    }
    parts.push(node("h3", "", "Live stock by price band"));
    const bands = (store.stock_bands || []).map(b => [BANDS[b.band] || b.band, n(b.items), gbp(b.value_minor)]);
    bands.push(["All", n(store.stock_items), gbp(store.stock_value_minor)]);
    parts.push(table(["Band", "Items", "Value"], bands));
    parts.push(node("p", "", `Sellers with live stock: ${n(store.sellers_with_stock)}. Sellers who listed in the period: ${n(store.sellers_listed_in_period)}.`));
    parts.push(node("h3", "", "Wanted cards"));
    parts.push(node("p", "", `"Want this card" presses: ${n(store.wants)} on ${n(store.wanted_cards)} cards.`));
    const top = store.top_wanted || [];
    if (top.length) {
      parts.push(table(["Card page", "Wants"], top.map(w => [w.card, n(w.wants)])));
    }
    body.replaceChildren(...parts);
  }
  async function load() {
    if (!allowed || busy) return;
    const mine = ++epoch; busy = true; show.disabled = true; status.textContent = "Loading…";
    try {
      const data = await apiRequest("/api/v1/founder/growth?days=30");
      if (mine !== epoch || !allowed) return;
      render(data);
      status.textContent = "Read only. Last 30 days.";
    } catch (error) {
      if (mine === epoch && allowed) status.textContent = `Could not load: ${error.message}`;
    } finally {
      if (mine === epoch) {busy = false; show.disabled = false;}
    }
  }
  function setAllowed(value) {
    allowed = value === true; panel.hidden = !allowed;
    if (allowed && !panel.isConnected && groups()) groups().prepend(panel);
    if (!allowed) {epoch += 1; busy = false; show.disabled = false; body.replaceChildren(); status.textContent = "Read only.";}
  }
  show.addEventListener("click", load);
  document.addEventListener("hub:founder-access", event => setAllowed(event.detail.allowed));
  document.addEventListener("hub:access-verified", event => setAllowed(event.detail.access.business_allowed));
  window.addEventListener("hub-session-cleared", () => setAllowed(false));
})();
