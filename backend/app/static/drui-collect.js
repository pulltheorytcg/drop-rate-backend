/* The collect screens in the approved layout (UI-4, 23 Dec 2026). Loaded only when
 * TCG_UI_SHELL_ENABLED and TCG_UI_COLLECT_ENABLED are both on (backend/app/ui_shell.py).
 *
 * Layout and navigation only. Every button here calls something the page already does:
 * activateOwnerView, DropRateCollection.setFilters / clearFilters, DropRateHub.openAdd.
 * It makes no request, stores nothing, and reads no price or owner field.
 *
 * drui-collect.css applies only after this script has set data-drui-collect-ready, so a
 * failed download leaves the screens as the shell alone shows them. */
"use strict";
(() => {
  const body = document.body;
  if (body.dataset.druiCollect !== "on" || body.dataset.druiShellReady !== "on" || body.dataset.druiCollectReady === "on") return;
  const summary = document.getElementById("owner-view-overview");
  const list = document.getElementById("owner-view-inventory");
  const search = document.getElementById("owner-view-search");
  const heroActions = summary?.querySelector(".collector-hero-actions");
  const toolbar = list?.querySelector(".owner-inventory-toolbar");
  if (!summary || !list || !search || !heroActions || !toolbar || typeof activateOwnerView !== "function") return;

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

  // ---- Summary: two ways to add. -------------------------------------------------------------
  const actions = node("div", "drui-collect-actions");
  actions.append(
    press("drui-button drui-button--main", "Scan an item", () => activateOwnerView("scan", true, true)),
    press("drui-button drui-button--second", "Search and add", () => activateOwnerView("search")));
  heroActions.after(actions);

  // The waiting-orders notice the page already draws gets its label. The page redraws it, so watch it.
  const attention = summary.querySelector(".hub-attention");
  const labelAttention = () => {
    if (!attention) return;
    for (const item of attention.querySelectorAll(".hub-attention-item")) {
      if (item.querySelector(".drui-tag")) continue;
      const orders = /\border/.test(item.querySelector("strong")?.textContent || "");
      item.prepend(node("span", orders ? "drui-tag drui-tag--needs" : "drui-tag drui-tag--info", orders ? "To post" : "Being checked"));
    }
  };
  if (attention) {
    new MutationObserver(labelAttention).observe(attention, {childList: true});
    labelAttention();
  }

  // ---- Collection: quick filters over the page's own filter. ---------------------------------
  const collection = () => window.DropRateCollection;
  const gameSelect = () => document.getElementById("owner-collection-game");
  const gradingSelect = () => document.getElementById("owner-collection-grading");
  const quick = node("div", "drui-collect-quick");
  quick.setAttribute("role", "group");
  quick.setAttribute("aria-label", "Quick filters");
  const filter = (text, pressed, action) => {
    const item = press("drui-filter", text, action);
    item.setAttribute("aria-pressed", String(pressed));
    return item;
  };
  // Grid or list, and Refresh, move into the Filter sheet. The same buttons, moved: their handlers come with
  // them. The page builds that sheet when it first draws the list, so this is tried again until it is there.
  let viewMoved = false;
  const moveView = () => {
    if (viewMoved) return;
    const sheetBody = document.querySelector("#owner-collection-filter-dialog .owner-collection-filter-body");
    const layout = toolbar.querySelector(".owner-layout-toggle");
    const refresh = document.getElementById("owner-inventory-refresh");
    if (!sheetBody || !layout || !refresh) return;
    const view = node("section", "owner-collection-filter-section drui-collect-view");
    const row = node("div", "drui-collect-view-row");
    refresh.append(node("span", "drui-collect-refresh-words", "Refresh"));
    row.append(layout, refresh);
    view.append(node("h3", "", "View"), row);
    sheetBody.append(view);
    viewMoved = true;
  };
  const QUICK_GAMES = 4;
  let watching = false;
  const drawQuick = () => {
    moveView();
    if (toolbar.nextElementSibling !== quick) toolbar.after(quick);   // the page adds its own line after the toolbar later
    // The page rewrites this line whenever the list or its filters change. It exists once the list has been drawn.
    const context = document.getElementById("owner-collection-context");
    if (context && !watching) {
      new MutationObserver(drawQuick).observe(context, {childList: true, characterData: true, subtree: true});
      watching = true;
    }
    const games = gameSelect(), grading = gradingSelect();
    if (!games || !grading || !collection()?.setFilters) { quick.hidden = true; return; }
    const game = games.value, graded = grading.value === "GRADED";
    const names = [...games.options].map(option => option.value).filter(Boolean);
    // The chosen game is always shown, even when it is not among the first few.
    const shown = names.slice(0, QUICK_GAMES);
    if (game && !shown.includes(game)) shown.push(game);
    quick.replaceChildren(filter("All", !game && !graded, () => collection().setFilters({game: "", grading: ""})));
    for (const name of shown) quick.append(filter(name, game === name, () => collection().setFilters({game: game === name ? "" : name})));
    if ([...grading.options].some(option => option.value === "GRADED") && !grading.closest("label")?.hidden) {
      quick.append(filter("Graded", graded, () => collection().setFilters({grading: graded ? "" : "GRADED"})));
    }
    quick.hidden = false;
  };
  toolbar.after(quick);
  document.addEventListener("hub:inventory-updated", drawQuick);
  document.addEventListener("owner-view-changed", event => { if (event.detail?.view === "inventory") drawQuick(); });
  drawQuick();

  // ---- Search and add: the routes the old "Add item" menu held that are neither Scan nor Search. ----
  const other = node("p", "drui-collect-other");
  const otherWays = press("drui-button drui-button--quiet", "Other ways to add", () => {
    if (!window.DropRateHub?.openAdd) return;
    window.DropRateHub.openAdd();
    // Scan and Search are already on the summary; in this sheet they would be a third copy.
    for (const choice of document.querySelectorAll("#hub-add-dialog .hub-add-choice")) {
      const name = choice.querySelector("strong")?.textContent || "";
      if (name === "Scan an item" || name === "Search the catalogue") choice.hidden = true;
    }
  });
  other.append(node("span", "", "Comics, manga, sports cards, figures, or a whole collection from a file: "), otherWays);
  // The catalogue is put into this screen after the page loads, so the line is kept last each time the screen opens.
  const placeOther = () => { if (search.lastElementChild !== other) search.append(other); };
  placeOther();
  document.addEventListener("owner-view-changed", event => { if (event.detail?.view === "search") placeOther(); });

  // ---- Item: the close button reads as the way back. -----------------------------------------
  const nameBack = () => {
    const close = body.querySelector(".owner-item-dialog > header > button");
    if (close && !close.querySelector(".drui-collect-back")) {
      close.replaceChildren(node("span", "drui-collect-back", "‹ Collection"));
    }
  };
  // The item sheet is built the first time an item is opened.
  new MutationObserver(nameBack).observe(body, {childList: true});
  nameBack();

  body.dataset.druiCollectReady = "on";
})();
