/* UI-9: the in-app Shop, behind TCG_UI_SHOP_ENABLED (default off). Needs the light shell.
 * Lists the store's in-stock items, keeps a basket in this page only, and hands over to
 * Shopify's own checkout. No payment detail is entered or kept here. The server decides what
 * is in stock and builds the checkout link; this script only draws. It marks the page ready
 * last, and drui-shop.css applies only under that mark. */
(() => {
  "use strict";
  const body = document.body;
  if (body.dataset.druiShell !== "on" || body.dataset.druiShop !== "on") return;
  const anchor = document.querySelector("[data-owner-view-panel]");
  if (!anchor || typeof apiRequest !== "function" || typeof activateOwnerView !== "function") return;

  const node = (name, className, text) => {
    const made = document.createElement(name);
    if (className) made.className = className;
    if (text !== undefined) made.textContent = text;
    return made;
  };
  const money = minor => new Intl.NumberFormat("en-GB", {style: "currency", currency: "GBP"}).format(minor / 100);
  const SHORT = {English: "EN", Japanese: "JP", Korean: "KR", Chinese: "CN", German: "DE", French: "FR",
    Italian: "IT", Spanish: "ES", Portuguese: "PT"};

  const panel = node("section", "owner-view hidden drui-page");
  panel.id = "owner-view-shop";
  panel.dataset.ownerViewPanel = "shop";
  panel.setAttribute("aria-labelledby", "drui-shop-title");

  const head = node("div", "drui-shop-head");
  const title = node("h1", "drui-title", "Shop");
  title.id = "drui-shop-title";
  title.append(node("span", "drui-title-dot", "."));
  const count = node("p", "drui-muted drui-shop-count", "");
  head.append(title, count);

  const search = node("input", "drui-field drui-shop-search");
  search.type = "search";
  search.placeholder = "Search a card, set or number";
  search.setAttribute("aria-label", "Search the shop");
  search.autocomplete = "off";

  const filters = node("div", "drui-scroll-x drui-shop-filters");
  filters.setAttribute("role", "group");
  filters.setAttribute("aria-label", "Show");
  const status = node("p", "drui-muted drui-shop-status", "");
  status.setAttribute("role", "status");
  const grid = node("div", "drui-shop-grid");
  const more = node("button", "drui-button drui-button--second drui-button--wide drui-shop-more", "Show more");
  more.type = "button";
  more.hidden = true;

  const foot = node("div", "drui-shop-checkout");
  foot.hidden = true;
  const pay = node("button", "drui-button drui-button--main drui-button--wide", "Checkout");
  pay.type = "button";
  const clear = node("button", "drui-link drui-shop-clear", "Empty basket");
  clear.type = "button";
  foot.append(pay, node("p", "drui-muted drui-shop-note", "Secure checkout by Shopify · postage added at checkout"), clear);

  panel.append(head, search, filters, status, grid, more, foot);
  anchor.parentNode.append(panel);

  const PAGE = 40;
  let items = null, loading = false, filter = "All", shown = PAGE, store = "";
  const basket = new Map();

  const matches = item => {
    if (filter === "Graded" ? !item.grade : filter !== "All" && item.game !== filter) return false;
    const words = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const text = `${item.name} ${item.detail} ${item.game} ${item.grade || ""}`.toLowerCase();
    return words.every(word => text.includes(word));
  };

  const drawFilters = () => {
    const games = [...new Set((items || []).map(item => item.game).filter(Boolean))].sort();
    const names = ["All", ...games, ...((items || []).some(item => item.grade) ? ["Graded"] : [])];
    if (!names.includes(filter)) filter = "All";
    filters.replaceChildren(...names.map(name => {
      const chip = node("button", "drui-filter", name);
      chip.type = "button";
      chip.setAttribute("aria-pressed", String(name === filter));
      chip.addEventListener("click", () => { filter = name; shown = PAGE; drawFilters(); drawGrid(); });
      return chip;
    }));
  };

  const drawFoot = () => {
    const picked = [...basket.values()];
    foot.hidden = picked.length === 0;
    pay.textContent = `Checkout · ${picked.length} ${picked.length === 1 ? "item" : "items"} · ${money(picked.reduce((sum, item) => sum + item.price_minor, 0))}`;
    panel.dataset.druiShopBasket = picked.length ? "on" : "off";
  };

  const card = item => {
    const made = node("article", "drui-card drui-shop-item");
    const art = node("div", "drui-shop-art");
    if (item.image) {
      const picture = node("img");
      picture.src = item.image;
      picture.alt = "";
      picture.loading = "lazy";
      picture.decoding = "async";
      art.append(picture);
    }
    const tags = node("div", "drui-shop-facts");
    for (const text of [SHORT[item.language] || item.language, item.grade || item.condition].filter(Boolean)) {
      tags.append(node("span", "drui-tag drui-tag--detail", text));
    }
    const line = node("div", "drui-shop-buy");
    const add = node("button", "drui-button drui-button--second drui-shop-add");
    add.type = "button";
    const paint = () => {
      const inBasket = basket.has(item.variant_id);
      add.textContent = inBasket ? "Added" : "Add";
      add.setAttribute("aria-pressed", String(inBasket));
      add.setAttribute("aria-label", `${inBasket ? "Remove" : "Add"} ${item.name} ${inBasket ? "from" : "to"} basket`);
    };
    add.addEventListener("click", () => {
      if (basket.has(item.variant_id)) basket.delete(item.variant_id);
      else if (basket.size >= 20) { status.textContent = "A basket holds up to 20 items. Check out, then add more."; return; }
      else basket.set(item.variant_id, item);
      status.textContent = "";
      paint();
      drawFoot();
    });
    paint();
    line.append(node("strong", "drui-value", money(item.price_minor)), add);
    made.append(art, tags, node("strong", "drui-heading drui-shop-name", item.name),
      node("span", "drui-muted drui-shop-detail", item.detail), line);
    return made;
  };

  const drawGrid = () => {
    if (!items) return;
    const found = items.filter(matches);
    count.textContent = `${items.length} ${items.length === 1 ? "item" : "items"} in stock`;
    grid.replaceChildren(...found.slice(0, shown).map(card));
    more.hidden = found.length <= shown;
    if (!found.length) status.textContent = items.length ? "Nothing matches. Try another word or filter." : "Nothing is in stock right now.";
    else if (/^Nothing /.test(status.textContent)) status.textContent = "";
  };

  const load = async () => {
    if (loading) return;
    loading = true;
    if (!items) status.textContent = "Loading the shop…";
    try {
      const result = await apiRequest("/api/v1/shop/listings");
      items = Array.isArray(result?.items) ? result.items.filter(item =>
        item && typeof item.variant_id === "string" && Number.isInteger(item.price_minor) && item.price_minor > 0) : [];
      store = /^https:\/\/[a-z0-9.-]+$/.test(String(result?.store || "")) ? result.store : "";
      // An item that has sold leaves the basket.
      const live = new Set(items.map(item => item.variant_id));
      for (const id of [...basket.keys()]) if (!live.has(id)) basket.delete(id);
      status.textContent = "";
      drawFilters();
      drawGrid();
      drawFoot();
    } catch (error) {
      if (!items) grid.replaceChildren();
      status.textContent = error?.message ? String(error.message) : "The shop can't be reached right now. Try again shortly.";
    } finally {
      loading = false;
    }
  };

  search.addEventListener("input", () => { shown = PAGE; drawGrid(); });
  more.addEventListener("click", () => { shown += PAGE; drawGrid(); });
  clear.addEventListener("click", () => { basket.clear(); drawGrid(); drawFoot(); });
  pay.addEventListener("click", async () => {
    if (!basket.size || pay.disabled) return;
    pay.disabled = true;
    status.textContent = "Checking your basket is still in stock…";
    try {
      const result = await apiRequest("/api/v1/shop/checkout", {
        method: "POST", body: JSON.stringify({variant_ids: [...basket.keys()]}),
      });
      const url = String(result?.checkout_url || "");
      // Only the store's own cart address is ever opened.
      if (!store || !url.startsWith(`${store}/cart/`) || !/^[0-9:,]+$/.test(url.slice(store.length + 6))) {
        throw new Error("Checkout could not be opened. Try again.");
      }
      status.textContent = "Opening Shopify checkout…";
      window.location.assign(url);
    } catch (error) {
      // Whatever went wrong, read the list again: anything that has sold leaves the basket.
      const before = basket.size;
      items = null;
      await load();
      status.textContent = basket.size < before
        ? "Some items in your basket have just sold and were removed. Check your basket, then try again."
        : (error?.message ? String(error.message) : "Checkout could not be opened. Try again.");
    } finally {
      pay.disabled = false;
    }
  });

  const bar = () => document.querySelectorAll("#drui-bar [data-drui-bar]");
  const open = () => {
    document.querySelectorAll("[data-owner-view-panel]").forEach(view => view.classList.toggle("hidden", view !== panel));
    const header = document.querySelector(".owner-page-header");
    if (header) header.hidden = true;
    bar().forEach(item => {
      if (item.dataset.druiBar === "shop") item.setAttribute("aria-current", "page");
      else item.removeAttribute("aria-current");
    });
    window.scrollTo(0, 0);
    load();
  };
  document.addEventListener("drui-shop-requested", open);

  body.dataset.druiShopReady = "on";
})();
