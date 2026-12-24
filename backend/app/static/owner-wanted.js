/* Plan 31 engine 2: "Wanted now" on the seller's Home screen.
   Cards buyers are looking for that Drop Rate does not hold, with the current UK price, from GET /api/v1/wanted
   (refreshed nightly). Read only: nothing here adds, lists or sells; a seller who has one scans it as usual.
   Each row carries the exact printing's reference picture when there is one. Values are text, never HTML. */
"use strict";
(() => {
  if (typeof apiRequest !== "function") return;
  const home = document.getElementById("owner-view-overview");
  if (!home) return;
  const FIRST = 8, MORE = 50;
  const node = (tag, cls, text) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  };
  const gbp = minor => "£" + (Number(minor || 0) / 100).toLocaleString("en-GB", {minimumFractionDigits: 2, maximumFractionDigits: 2});

  const panel = node("section", "owner-panel owner-wanted-panel");
  panel.setAttribute("aria-label", "Wanted now");
  panel.hidden = true;
  const heading = node("div", "owner-panel-heading");
  const titles = node("div", "");
  titles.append(node("span", "owner-section-kicker", "Wanted now"),
    node("h3", "", "Cards buyers are looking for"),
    node("p", "", "We don't have these in stock. Got one? Scan it and press Sell."));
  heading.append(titles);
  const list = node("ol", "owner-wanted-list");
  const status = node("p", "owner-wanted-status");
  status.setAttribute("role", "status");
  const more = node("button", "owner-link-button owner-wanted-more", "Show more");
  more.type = "button";
  more.hidden = true;
  panel.append(heading, list, status, more);
  const latest = home.querySelector(".owner-latest-panel");
  home.insertBefore(panel, latest || null);

  // Pictures (owner, 24 Dec): the exact printing's reference picture, through the signed-in catalogue
  // route, which finds it on the server from the card's own key. No address comes from this page, and
  // another printing or language is never shown instead: with no picture the tile stays blank.
  // Asked for when a row nears the screen, four at a time.
  const AT_ONCE = 4, waiting = [];
  let loading = 0;
  function picturePath(card) {
    const parts = String(card.card_key || "").split("|");
    if (parts.length !== 4 || parts.some(part => !part)) return null;
    const [provider, system_code, language, provider_id] = parts;
    return "/api/v1/catalogue-browser/reference-image?" +
      new URLSearchParams({provider, system_code, language, provider_id, size: "grid"});
  }
  async function picture(job) {
    try {
      const token = typeof state === "object" && state && state.session && state.session.access_token;
      if (!token) return;
      const response = await fetch(job.path, {headers: {Authorization: `Bearer ${token}`}});
      if (!response.ok) return;
      const blob = await response.blob();
      if (!/^image\/(png|jpeg|webp)$/.test(blob.type) || !job.box.isConnected) return;
      const url = URL.createObjectURL(blob), image = node("img");
      image.alt = "";
      image.decoding = "async";
      image.addEventListener("load", () => { URL.revokeObjectURL(url); job.box.append(image); }, {once: true});
      image.addEventListener("error", () => URL.revokeObjectURL(url), {once: true});
      image.src = url;
    } catch {
      // A picture is extra: the row reads the same without it.
    }
  }
  function drain() {
    while (loading < AT_ONCE && waiting.length) {
      loading += 1;
      picture(waiting.shift()).finally(() => { loading -= 1; drain(); });
    }
  }
  const ask = job => { waiting.push(job); drain(); };
  const jobs = new WeakMap();
  const seen = typeof IntersectionObserver === "function" ? new IntersectionObserver(entries => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      seen.unobserve(entry.target);
      ask(jobs.get(entry.target));
    }
  }, {rootMargin: "300px"}) : null;
  function thumb(card) {
    const box = node("div", "owner-wanted-thumb");
    box.setAttribute("aria-hidden", "true");
    const path = picturePath(card);
    if (path) {
      const job = {box, path};
      if (seen) { jobs.set(box, job); seen.observe(box); } else ask(job);
    }
    return box;
  }

  function row(card) {
    const item = node("li", "owner-wanted-row");
    item.append(thumb(card));
    const text = node("div", "owner-wanted-text");
    const meta = [card.number, card.set_name, card.language].filter(Boolean).join(" · ");
    text.append(node("strong", "owner-wanted-name", card.name || "Card"), node("span", "owner-wanted-meta", meta));
    const why = (card.reasons || [])[0];
    if (why) text.append(node("span", "owner-wanted-why", why));
    const price = node("span", "owner-wanted-price", card.price_minor ? gbp(card.price_minor) : "");
    item.append(text, price);
    return item;
  }

  let shown = 0, total = 0, busy = false;
  async function load(limit) {
    if (busy) return;
    busy = true;
    try {
      const data = await apiRequest(`/api/v1/wanted?limit=${limit}&offset=${shown}`);
      const cards = (data && data.cards) || [];
      total = Number(data && data.total) || 0;
      cards.forEach(card => list.append(row(card)));
      shown += cards.length;
      panel.hidden = shown === 0;
      status.textContent = shown ? `${shown} of ${total} wanted cards · prices are UK market prices` : "";
      more.hidden = shown >= total;
    } catch {
      // The wanted list is extra: if it can't load, Home shows exactly what it showed before.
    } finally {
      busy = false;
    }
  }
  more.addEventListener("click", () => load(MORE));
  // Home's own data has loaded (so the seller is signed in): ask once.
  let asked = false;
  document.addEventListener("hub:overview-updated", () => {
    if (asked) return;
    asked = true;
    load(FIRST);
  });
})();
