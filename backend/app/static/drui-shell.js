/* The light app shell (UI-3, 23 Dec 2026). Loaded only when TCG_UI_SHELL_ENABLED is on
 * (backend/app/ui_shell.py). Presentation and navigation only: every destination is opened
 * through the page's own activateOwnerView, and Sign out presses the page's own sign-out
 * button, so no permission, request or handler is new.
 *
 * The old navigation is hidden by drui-shell.css only after this script has drawn the bar
 * and set data-drui-shell-ready, so a failed download leaves the old navigation working. */
"use strict";
(() => {
  const body = document.body;
  if (body.dataset.druiShell !== "on" || body.dataset.druiShellReady === "on") return;
  const app = document.getElementById("owner-portal-view");
  const profile = document.getElementById("owner-view-more");
  const signOut = document.getElementById("owner-logout-button");
  if (!app || !profile || !signOut || typeof activateOwnerView !== "function") return;

  const SVG = "http://www.w3.org/2000/svg";
  const paths = {
    collection: "M6 7h10a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2z M8 4h10a2 2 0 0 1 2 2v11",
    shop: "M5 8h14l-1 12H6z M9 8V6a3 3 0 0 1 6 0v2",
    scan: "M4 8V5a1 1 0 0 1 1-1h3 M16 4h3a1 1 0 0 1 1 1v3 M20 16v3a1 1 0 0 1-1 1h-3 M8 20H5a1 1 0 0 1-1-1v-3 M7 12h10",
    sell: "M4 4h7l9 9-7 7-9-9z M8.5 8.5h.01",
    profile: "M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8z M4 20c1.5-4 4.5-6 8-6s6.5 2 8 6",
    search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-3.5-3.5",
  };
  const icon = key => {
    const svg = document.createElementNS(SVG, "svg");
    for (const [name, value] of Object.entries({
      viewBox: "0 0 24 24", width: "22", height: "22", fill: "none", stroke: "currentColor",
      "stroke-width": "2", "stroke-linecap": "round", "stroke-linejoin": "round",
      "aria-hidden": "true", focusable: "false",
    })) svg.setAttribute(name, value);
    const path = document.createElementNS(SVG, "path");
    path.setAttribute("d", paths[key]);
    svg.append(path);
    return svg;
  };
  const node = (tag, className, text) => {
    const item = document.createElement(tag);
    item.className = className;
    if (text) item.textContent = text;
    return item;
  };

  // Which bar item each existing view belongs to. Search has its own bar item (owner, 23 Dec).
  const home = {
    overview: "collection", inventory: "collection", search: "search",
    scan: "scan",
    selling: "sell", sales: "sell", balance: "sell", channels: "sell", settlements: "sell",
    more: "profile", profile: "profile", settings: "profile", founders: "profile",
  };
  // Shop is drawn only when UI-9's switch has marked the page. Nothing marks it yet.
  const shop = body.dataset.druiShop === "on";
  const items = [
    ["collection", "Collection", () => activateOwnerView("overview")],
    ...(shop ? [["shop", "Shop", () => document.dispatchEvent(new CustomEvent("drui-shop-requested"))]] : []),
    ["search", "Search", () => activateOwnerView("search")],
    ["scan", "Scan", () => activateOwnerView("scan", true, true)],
    // UI-6: once its script has drawn the Selling tabs, Sell opens on Orders, the first tab.
    ["sell", "Sell", () => activateOwnerView(body.dataset.druiSellReady === "on" ? "sales" : "selling")],
    ["profile", "Profile", () => activateOwnerView("more")],
  ];

  const bar = node("nav", "drui-bar");
  bar.id = "drui-bar";
  bar.setAttribute("aria-label", "Main");
  const brand = node("img", "drui-bar-brand");
  brand.alt = "Drop Rate";
  // Reuse the page's own fingerprinted logo link, so it comes from the year-long cache.
  brand.src = document.querySelector('img[src^="/assets/brand-assets/storefront-logo-458.webp"]')?.getAttribute("src")
    || "/assets/brand-assets/storefront-logo-458.webp";
  const list = node("div", "drui-bar-items");
  const buttons = new Map();
  for (const [key, label, open] of items) {
    const item = node("button", "drui-bar-item");
    item.type = "button";
    item.dataset.druiBar = key;
    item.append(icon(key), node("span", "", label));
    item.addEventListener("click", open);
    buttons.set(key, item);
    list.append(item);
  }
  bar.append(brand, list);

  // Profile: who is signed in, the account's existing destinations, then Sign out.
  const who = node("section", "drui-card drui-profile-who");
  who.setAttribute("aria-label", "Signed in as");
  const whoName = node("strong", "drui-heading");
  const whoEmail = node("span", "drui-muted");
  who.append(whoName, whoEmail);
  const mirror = () => {
    whoName.textContent = document.getElementById("owner-portal-name")?.textContent.trim() || "";
    whoEmail.textContent = document.getElementById("owner-portal-email")?.textContent.trim() || "";
  };
  for (const id of ["owner-portal-name", "owner-portal-email"]) {
    const source = document.getElementById(id);
    if (source) new MutationObserver(mirror).observe(source, {childList: true, characterData: true, subtree: true});
  }
  mirror();
  const leave = node("button", "drui-button drui-button--second drui-button--wide drui-profile-signout", "Sign out");
  leave.type = "button";
  leave.id = "drui-sign-out";
  // The page's own sign-out button keeps its handler; this presses it.
  leave.addEventListener("click", () => signOut.click());
  // The storefront link lived only in the old desktop side column (collector-worlds.js).
  const store = node("a", "drui-link drui-profile-store", "Visit the storefront");
  store.href = "https://droprate.co.uk/";
  store.target = "_blank";
  store.rel = "noopener noreferrer";
  store.setAttribute("aria-label", "Visit the Drop Rate storefront (opens in a new tab)");
  profile.prepend(who);
  profile.append(store, leave);

  // Search has no bar item. The summary's own "Search & add" is replaced when the page loads
  // (collector-worlds.js), leaving Search two presses away, so it gets its button back here.
  const heroActions = document.querySelector("#owner-view-overview .collector-hero-actions");
  if (heroActions) {
    const find = node("button", "collector-button collector-secondary", "Search and add");
    find.type = "button";
    find.id = "drui-search-add";
    find.addEventListener("click", () => activateOwnerView("search"));
    heroActions.append(find);
  }

  // "Account & tools" was the old name of this screen on the back buttons that lead to it.
  const renameBack = () => document.querySelectorAll(".workspace-back").forEach(back => {
    const text = [...back.childNodes].find(child => child.nodeType === 3);
    if (text && text.textContent.trim() === "Account & tools") text.textContent = "Profile";
  });
  renameBack();

  const title = document.getElementById("owner-page-title");
  const subtitle = document.getElementById("owner-page-subtitle");
  const show = view => {
    const current = home[view] || "collection";
    for (const [key, item] of buttons) {
      if (key === current) item.setAttribute("aria-current", "page");
      else item.removeAttribute("aria-current");
    }
    if (view === "more") {
      if (title) title.textContent = "Profile";
      if (subtitle) subtitle.textContent = "Your account, settings, orders and payouts.";
    }
    // The account details screen was also titled "Profile"; it takes the name of the row that opens it.
    if (view === "profile" && title) title.textContent = "Your account";
    renameBack();
  };
  document.addEventListener("owner-view-changed", event => show(event.detail?.view));
  show(document.querySelector("[data-owner-view-panel]:not(.hidden)")?.dataset.ownerViewPanel);

  // A sheet that locks the page behind it locks the old navigation (catalogue-browser.js):
  // the bar follows it.
  const oldNav = document.querySelector(".owner-sidebar");
  if (oldNav) {
    const follow = () => { bar.inert = Boolean(oldNav.inert); };
    new MutationObserver(follow).observe(oldNav, {attributes: true, attributeFilter: ["inert"]});
    follow();
  }

  app.append(bar);
  body.dataset.druiShellReady = "on";
})();
