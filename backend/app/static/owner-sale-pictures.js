"use strict";

// Selling: a small picture beside each order and each sold card (owner, 24 Dec).
// The picture is asked for by the seller's own item ID from the existing owned-item route
// (/api/v1/inventory/{id}/image), which checks the item is theirs and picks the picture by its own rules:
// the copy's approved photo first, else the exact printing's reference picture, and for a graded card only
// its slab picture. No address comes from this page and no other printing is ever shown instead: with no
// picture the tile stays blank. Only with the reworked Sell screen on; asked for near the screen, four at a time.
(() => {
  const page = document, view = page.getElementById("owner-view-sales");
  if (!view) return;
  const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  const AT_ONCE = 4, waiting = [];
  let loading = 0;
  async function picture(job) {
    try {
      const token = typeof state === "object" && state && state.session && state.session.access_token;
      if (!token) return;
      const response = await fetch(`/api/v1/inventory/${job.id}/image`, {headers: {Authorization: `Bearer ${token}`}});
      if (!response.ok) return;
      const blob = await response.blob();
      if (!/^image\/(png|jpeg|webp)$/.test(blob.type) || !job.box.isConnected) return;
      const url = URL.createObjectURL(blob), image = page.createElement("img");
      image.alt = "";
      image.decoding = "async";
      image.addEventListener("load", () => { URL.revokeObjectURL(url); job.box.append(image); }, {once: true});
      image.addEventListener("error", () => URL.revokeObjectURL(url), {once: true});
      image.src = url;
    } catch {
      // A picture is extra: the order reads the same without it.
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
  function tile(id) {
    const box = page.createElement("div");
    box.className = "owner-sale-thumb";
    box.setAttribute("aria-hidden", "true");
    box.dataset.inventoryId = id;
    const job = {box, id};
    if (seen) { jobs.set(box, job); seen.observe(box); } else ask(job);
    return box;
  }
  // A tile is kept while it is for the same item; a row redrawn for another item gets a new one.
  function place(host, id, before) {
    const old = host.querySelector(":scope > .owner-sale-thumb");
    const valid = ID.test(id || "");
    if (old && (!valid || old.dataset.inventoryId !== id)) old.remove();
    else if (old) return;
    if (valid) host.insertBefore(tile(id), before);
  }
  function refresh() {
    if (page.body.dataset.druiSellReady !== "on") return;
    for (const card of view.querySelectorAll(".owner-dispatch-item")) {
      place(card, card.dataset.inventoryId, card.querySelector(":scope > .owner-dispatch-product"));
    }
    // The phone's sold cards are drawn from the table's rows, in the same order.
    const rows = [...view.querySelectorAll("#owner-sales-body > tr")];
    for (const list of view.querySelectorAll(".hub-transaction-card")) {
      const index = [...list.parentElement.children].indexOf(list);
      place(list, rows[index] && rows[index].dataset.inventoryId, list.firstElementChild);
    }
  }
  new MutationObserver(refresh).observe(view, {childList: true, subtree: true});
  new MutationObserver(refresh).observe(page.body, {attributes: true, attributeFilter: ["data-drui-sell-ready"]});
  refresh();
})();
