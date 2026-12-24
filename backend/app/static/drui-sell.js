/* Selling as one area with three tabs (UI-6, 23 Dec 2026): Orders, For sale, Payouts. Loaded only
 * when TCG_UI_SHELL_ENABLED and TCG_UI_SELL_ENABLED are both on (backend/app/ui_shell.py).
 *
 * Layout and navigation only. Each tab opens a screen the page already has, through the page's
 * own activateOwnerView. The "Next payout" card is the page's own card, moved, so its date and
 * amount are written by the same code as before. This script makes no request, stores nothing,
 * and works out no amount.
 *
 * drui-sell.css applies only after this script has set data-drui-sell-ready, so a failed
 * download leaves the selling screens as the shell alone shows them. */
"use strict";
(() => {
  const page = document, body = page.body;
  if (body.dataset.druiSell !== "on" || body.dataset.druiShellReady !== "on" || body.dataset.druiSellReady === "on") return;
  const panel = view => document.getElementById("owner-view-" + view);
  const orders = panel("sales"), forSale = panel("selling"), payouts = panel("balance"), breakdowns = panel("settlements");
  const header = document.querySelector(".owner-page-header");
  const title = document.getElementById("owner-page-title");
  const subtitle = document.getElementById("owner-page-subtitle");
  if (!orders || !forSale || !payouts || !breakdowns || !header || !title || typeof activateOwnerView !== "function") return;

  const node = (tag, className, text) => {
    const item = document.createElement(tag);
    if (className) item.className = className;
    if (text) item.textContent = text;
    return item;
  };
  const press = (className, text, action) => {
    const item = node("button", className, text);
    item.type = "button";
    item.addEventListener("click", action);
    return item;
  };

  // Which tab each screen belongs to. Sale breakdowns is reached from Payouts and sits under it.
  const tabOf = {sales: "sales", selling: "selling", balance: "balance", settlements: "balance"};
  const tabs = node("div", "drui-tabs drui-sell-tabs");
  tabs.setAttribute("role", "tablist");
  tabs.setAttribute("aria-label", "Selling");
  tabs.hidden = true;
  for (const [view, label] of [["sales", "Orders"], ["selling", "For sale"], ["balance", "Payouts"]]) {
    const tab = press("drui-tab", label, () => activateOwnerView(view));
    tab.setAttribute("role", "tab");
    tab.dataset.druiSellTab = view;
    tab.setAttribute("aria-selected", "false");
    tabs.append(tab);
  }
  header.after(tabs);

  // The page's own "Next payout" card moves from the old Selling screen to the end of Orders.
  const nextPayout = forSale.querySelector(".owner-payout-tracker");
  if (nextPayout) orders.append(nextPayout);

  // The four totals fold away under the lists: the page's own figures, moved, opened on request.
  const totals = orders.querySelector(":scope > .owner-kpi-grid");
  if (totals) {
    const fold = node("details", "drui-sell-totals");
    fold.append(node("summary", "", "Sales totals"));
    totals.before(fold);
    fold.append(totals);
  }

  // Sale breakdowns: one link from Payouts, and a way back to it.
  const more = node("p", "drui-sell-more");
  more.append(press("drui-button drui-button--quiet", "See how each sale was worked out", () => activateOwnerView("settlements")));
  payouts.append(more);
  const back = node("p", "drui-sell-back");
  back.append(press("drui-button drui-button--quiet", "‹ Payouts", () => activateOwnerView("balance")));
  breakdowns.prepend(back);

  const sync = view => {
    const current = tabOf[view];
    tabs.hidden = !current;
    for (const tab of tabs.children) tab.setAttribute("aria-selected", String(tab.dataset.druiSellTab === current));
    if (!current) return;
    // One name for the whole area. Sale breakdowns keeps its own, under the Payouts tab.
    // The page hides its title on Orders and For sale (each had its own); the area now has one.
    if (view !== "settlements") {
      header.hidden = false;
      title.textContent = "Selling";
    }
    if (subtitle) subtitle.textContent = "";
  };

  // The order's own label ("To post", "Posted", "On hold"...) keeps its words; this only says
  // which colour it takes.
  const stateOf = {"To post": "needs", "On hold": "needs", "Posted": "done"};
  const labelOrders = () => {
    for (const pill of orders.querySelectorAll(".owner-dispatch-pill")) {
      const state = stateOf[pill.textContent.trim()] || "plain";
      if (pill.dataset.druiSellState !== state) pill.dataset.druiSellState = state;
    }
  };
  // Plain words on the Orders screen (owner, 23 Dec: simple, easy to find what a seller needs).
  // Only labels change: each button still does what the page wired it to do.
  const ROUTINE_NOTE = "Each sold card below says what to do next.";
  const ROUTINE_SHOPIFY = "Shopify Shipping verification available.";
  const plainWords = () => {
    // Owner's phone check, 23 Dec: the long stock code is not for reading. It stays as the line's tooltip.
    for (const meta of orders.querySelectorAll(".owner-dispatch-meta")) {
      const parts = meta.textContent.split(" \u00b7 ");
      const kept = parts.filter((part) => !/^INV-[0-9A-F]{8,}$/i.test(part.trim()));
      if (kept.length !== parts.length) {
        meta.title = parts.filter((part) => !kept.includes(part)).join(" ");
        meta.textContent = kept.join(" \u00b7 ");
      }
    }
    // The price sits on the right of the card's name (approved screen). It is the page's own figure, moved.
    for (const meta of orders.querySelectorAll(".owner-dispatch-meta")) {
      const parts = meta.textContent.split(" \u00b7 ");
      const last = parts[parts.length - 1].trim();
      if (!/^-?\u00a3[0-9][0-9,]*\.[0-9]{2}$/.test(last) || !meta.parentElement) continue;
      let price = meta.parentElement.querySelector(":scope > .drui-sell-price");
      if (!price) { price = node("strong", "drui-sell-price"); meta.after(price); }
      price.textContent = last;
      meta.textContent = parts.slice(0, -1).join(" \u00b7 ");
    }
    // A posted or delivered card reads as done, whichever shop it sold in; a held one must not be posted.
    for (const card of orders.querySelectorAll(".owner-dispatch-item")) {
      const posted = card.querySelector(".owner-dispatch-posted");
      const pill = card.querySelector(".owner-dispatch-pill");
      const said = pill ? pill.textContent.trim() : "";
      const state = posted && /^Posted /.test(posted.textContent) ? "posted" : said === "On hold" ? "hold" : "open";
      if (card.dataset.druiSellCard !== state) card.dataset.druiSellCard = state;
      // "#1006" reads "Order #1006"; an eBay order already says what it is.
      const number = card.querySelector(".owner-dispatch-item-head strong");
      const kind = number && /^#/.test(number.textContent.trim()) ? "number" : "named";
      if (number && number.dataset.druiSellOrder !== kind) number.dataset.druiSellOrder = kind;
      // A delivery line that only repeats the card's own label ("Posted" under "Posted") gives way.
      const delivery = card.querySelector(".owner-dispatch-delivery");
      const repeat = String(Boolean(delivery && said && delivery.textContent.trim() === said));
      if (delivery && delivery.dataset.druiSellRepeat !== repeat) delivery.dataset.druiSellRepeat = repeat;
    }
    // An "amount" that is words ("Fees not settled yet") is drawn as a note, not as a figure.
    for (const view of [orders, payouts, breakdowns]) {
      for (const amount of view.querySelectorAll(".hub-transaction-amount")) {
        const words = String(!/^[-~\u2212]?\u00a3/.test(amount.textContent.trim()));
        if (amount.dataset.druiSellWords !== words) amount.dataset.druiSellWords = words;
      }
    }
    for (const button of orders.querySelectorAll(".owner-dispatch-fulfill")) {
      if (button.textContent === "Fulfill") button.textContent = "Post this order";
    }
    // The routine line says nothing a seller needs; anything else in that slot (an error, a hold) stays.
    const note = page.getElementById("owner-dispatch-message");
    if (note) {
      const routine = note.textContent.trim() === ROUTINE_NOTE;
      if (note.dataset.druiSellRoutine !== String(routine)) note.dataset.druiSellRoutine = String(routine);
    }
    // The founders' "verification available" line is the same: routine, so not shown; any other words stay.
    const shopify = page.getElementById("owner-dispatch-shopify-status");
    if (shopify) {
      const routine = String(shopify.textContent.trim() === ROUTINE_SHOPIFY);
      if (shopify.dataset.druiSellRoutine !== routine) shopify.dataset.druiSellRoutine = routine;
    }
  };
  const heading = document.getElementById("owner-dispatch-heading");
  if (heading && heading.firstChild?.nodeType === Node.TEXT_NODE && heading.firstChild.textContent.trim() === "To prepare") {
    heading.firstChild.textContent = "To post ";
  }
  const refresh = () => { labelOrders(); plainWords(); };
  for (const view of [orders, payouts, breakdowns]) {
    new MutationObserver(refresh).observe(view, {childList: true, subtree: true, characterData: true});
  }
  refresh();
  document.addEventListener("owner-view-changed", event => sync(event.detail?.view));
  sync(document.querySelector("[data-owner-view-panel]:not(.hidden)")?.dataset.ownerViewPanel);

  body.dataset.druiSellReady = "on";
})();
