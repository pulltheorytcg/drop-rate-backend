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
  const body = document.body;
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
    // A posted or delivered card reads as done, whichever shop it sold in.
    for (const card of orders.querySelectorAll(".owner-dispatch-item")) {
      const state = card.querySelector(".owner-dispatch-posted") && /^Posted /.test(card.querySelector(".owner-dispatch-posted").textContent) ? "posted" : "open";
      if (card.dataset.druiSellCard !== state) card.dataset.druiSellCard = state;
    }
    for (const button of orders.querySelectorAll(".owner-dispatch-fulfill")) {
      if (button.textContent === "Fulfill") button.textContent = "Post this order";
    }
    // The routine line says nothing a seller needs; anything else in that slot (an error, a hold) stays.
    const note = document.getElementById("owner-dispatch-message");
    if (note) {
      const routine = note.textContent.trim() === ROUTINE_NOTE;
      if (note.dataset.druiSellRoutine !== String(routine)) note.dataset.druiSellRoutine = String(routine);
    }
  };
  const heading = document.getElementById("owner-dispatch-heading");
  if (heading && heading.firstChild?.nodeType === Node.TEXT_NODE && heading.firstChild.textContent.trim() === "To prepare") {
    heading.firstChild.textContent = "To post ";
  }
  const refresh = () => { labelOrders(); plainWords(); };
  new MutationObserver(refresh).observe(orders, {childList: true, subtree: true, characterData: true});
  refresh();
  document.addEventListener("owner-view-changed", event => sync(event.detail?.view));
  sync(document.querySelector("[data-owner-view-panel]:not(.hidden)")?.dataset.ownerViewPanel);

  body.dataset.druiSellReady = "on";
})();
