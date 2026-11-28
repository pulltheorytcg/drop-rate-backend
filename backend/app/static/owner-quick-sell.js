"use strict";
// One-tap selling for the owner portal: Add and sell after a scan, and a
// Sell / Stop button on every collection row. All rules live on the server
// (/api/v1/owner/inventory/{id}/sell); this file only collects the choices
// and shows the answer in plain words.
(function () {
  const STATE_TEXT = {
    LIVE: {title: "On sale", tone: "success", body: "Live on Shopify. eBay picks it up automatically, usually within 15 minutes."},
    QUEUED: {title: "Approved", tone: "info", body: "It goes on sale as soon as Shopify listing runs."},
    CHECKING: {title: "Checking version", tone: "warning", body: "Drop Rate confirms the exact version, then it goes on sale."},
    SEND_TO_DROP_RATE: {title: "Send it to Drop Rate", tone: "info", body: "It goes on sale when it arrives."},
    BLOCKED: {title: "Can't sell yet", tone: "error", body: ""},
    IN_COLLECTION: {title: "In your collection", tone: "info", body: "Taken off Shopify and eBay."},
  };

  function isFounder() {
    // `state` is the owner portal's shared top-level object (owner-portal.js).
    return typeof state !== "undefined" && state?.profile?.owner_type === "FOUNDER";
  }

  async function currentVersion(id) {
    const data = await apiRequest(`/api/v1/owner/inventory/${encodeURIComponent(id)}`);
    return data?.item?.version;
  }

  function errorAnswer(error) {
    const detail = error?.detail;
    if (detail && typeof detail === "object" && detail.state) return detail;
    return {state: "BLOCKED", reasons: [error?.message || "Something went wrong. Try again."]};
  }

  async function postWithRetry(path, id, body) {
    try {
      return await apiRequest(path, {method: "POST", body: JSON.stringify(body)});
    } catch (error) {
      if (error?.status !== 409) throw error;
      const version = await currentVersion(id);
      if (!version || version === body.version) throw error;
      return apiRequest(path, {method: "POST", body: JSON.stringify({...body, version})});
    }
  }

  async function sell(item, choices = {}) {
    const body = {
      version: item.version,
      store_price_minor: choices.store_price_minor,
      condition: choices.condition ?? null,
      who_posts: choices.who_posts || "SELF",
    };
    if (choices.storage_location_id) body.storage_location_id = choices.storage_location_id;
    try {
      return await postWithRetry(`/api/v1/owner/inventory/${encodeURIComponent(item.id)}/sell`, item.id, body);
    } catch (error) {
      return errorAnswer(error);
    }
  }

  async function stop(item) {
    try {
      return await postWithRetry(`/api/v1/owner/inventory/${encodeURIComponent(item.id)}/stop-selling`, item.id,
        {version: item.version});
    } catch (error) {
      return errorAnswer(error);
    }
  }

  function render(target, answer) {
    if (!target) return;
    const text = STATE_TEXT[answer?.state] || STATE_TEXT.BLOCKED;
    target.replaceChildren();
    target.className = `owner-quick-sell-result is-${text.tone}`;
    const title = document.createElement("strong");
    title.textContent = text.title;
    target.append(title);
    const lines = [text.body, ...(answer?.reasons || [])].filter(Boolean);
    for (const line of lines) {
      const p = document.createElement("p");
      p.textContent = line;
      target.append(p);
    }
    target.hidden = false;
  }

  function priceFromValues(item) {
    return item?.store_price_minor || item?.recommended_retail_minor || item?.market_value_minor || null;
  }

  function poundsToMinor(value) {
    const number = Number(String(value || "").replace(/[£,\s]/g, ""));
    return Number.isFinite(number) && number > 0 ? Math.round(number * 100) : null;
  }

  async function loadLocations(select) {
    if (!select || !isFounder()) return;
    try {
      const data = await apiRequest("/api/v1/storage-locations");
      const rows = (data?.locations || data?.items || data || []).filter(row => row.active !== false);
      select.replaceChildren();
      const blank = document.createElement("option");
      blank.value = "";
      blank.textContent = rows.length === 1 ? rows[0].label || rows[0].code : "Choose where it's stored";
      if (rows.length !== 1) select.append(blank);
      for (const row of rows) {
        const option = document.createElement("option");
        option.value = row.id;
        option.textContent = row.label || row.code;
        select.append(option);
      }
    } catch (error) {
      select.replaceChildren();
    }
  }

  // Collection rows: a Sell or Stop button next to the price.
  function rowButton(item) {
    const forSale = item.sale_intent === "FOR_SALE" && ["APPROVED", "INSPECTION"].includes(item.status);
    const sellable = ["DRAFT", "INSPECTION", "APPROVED"].includes(item.status) && (item.grouped_quantity || 1) === 1;
    if (!sellable && !forSale) return null;
    const button = document.createElement("button");
    button.type = "button";
    button.className = forSale ? "owner-quick-sell-button is-stop" : "owner-quick-sell-button";
    button.textContent = forSale ? "Stop" : "Sell";
    const result = document.createElement("div");
    result.className = "owner-quick-sell-result";
    result.hidden = true;
    button.addEventListener("click", async event => {
      event.stopPropagation();
      button.disabled = true;
      let answer;
      if (forSale) {
        answer = await stop(item);
      } else {
        let price = priceFromValues(item);
        if (!price) {
          price = poundsToMinor(window.prompt(`Price for ${item.name || "this card"} in £`, ""));
          if (!price) { button.disabled = false; return; }
        }
        answer = await sell(item, {store_price_minor: price, condition: item.condition || null});
      }
      render(result, answer);
      button.disabled = false;
      document.dispatchEvent(new CustomEvent("owner-inventory-changed"));
    });
    const wrap = document.createElement("div");
    wrap.className = "owner-quick-sell-row";
    wrap.append(button, result);
    return wrap;
  }

  window.DropRateQuickSell = {sell, stop, render, rowButton, loadLocations, priceFromValues, poundsToMinor, isFounder};
})();
