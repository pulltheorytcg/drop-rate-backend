"use strict";
// One-tap selling for the owner portal: Add and sell after a scan, and a
// Sell / Stop button on every collection row. All rules live on the server
// (/api/v1/owner/inventory/{id}/sell); this file only collects the choices
// and shows the answer in plain words.
(function () {
  const STATE_TEXT = {
    LIVE: {title: "On sale", tone: "success", body: "Live on Shopify. eBay picks it up automatically, usually within 15 minutes."},
    QUEUED: {title: "Approved · listing shortly", tone: "info", body: "It goes on sale as soon as Shopify listing runs."},
    // The server says retrying: false when nothing will list it by itself
    // (3 Dec 2026 video review: "Ready to sell" cards that never went live).
    NOT_LISTED: {title: "Approved, but not on sale yet", tone: "warning", body: "Shopify could not list it:"},
    CHECKING: {title: "Checking version", tone: "warning", body: "Drop Rate confirms the exact version, then it goes on sale."},
    SEND_TO_DROP_RATE: {title: "Send it to Drop Rate", tone: "info", body: "It goes on sale when it arrives."},
    BLOCKED: {title: "Can't sell yet", tone: "error", body: ""},
    IN_COLLECTION: {title: "In your collection", tone: "info", body: "Taken off Shopify and eBay."},
  };

  function isFounder() {
    // `state` is the owner portal's shared top-level object (owner-portal.js).
    // Plan 16 account fixes: the same founder test the server uses
    // (access_control.is_founder -> business_allowed from /api/v1/access/me).
    return typeof state !== "undefined" && state?.access?.business_allowed === true;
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

  function stateKey(answer) {
    return answer?.state === "QUEUED" && answer?.retrying === false ? "NOT_LISTED" : answer?.state;
  }

  function priceLine(answer) {
    const minor = answer?.item?.store_price_minor;
    if (!Number.isSafeInteger(minor) || !["LIVE", "QUEUED", "CHECKING", "SEND_TO_DROP_RATE"].includes(answer?.state)) return "";
    return `Selling price £${(minor / 100).toFixed(2)}.`;
  }

  function render(target, answer) {
    if (!target) return;
    const text = STATE_TEXT[stateKey(answer)] || STATE_TEXT.BLOCKED;
    target.replaceChildren();
    target.className = `owner-quick-sell-result is-${text.tone}`;
    const title = document.createElement("strong");
    title.textContent = text.title;
    target.append(title);
    const lines = [text.body, ...(answer?.reasons || []), priceLine(answer)].filter(Boolean);
    for (const line of lines) {
      const p = document.createElement("p");
      p.textContent = line;
      target.append(p);
    }
    target.hidden = false;
  }

  function priceFromValues(item) {
    // Plan 18 WP-B: fall back to the value the tile shows (a labelled guide
    // estimate included) so the seller is not asked to type a price they can
    // already see. Nothing is saved until they press Sell.
    const shown = window.DropRateReferenceValue?.marketMinor?.(item);
    return item?.store_price_minor || item?.recommended_retail_minor || item?.market_value_minor
      || (Number.isSafeInteger(shown) && shown >= 100 ? shown : null);
  }

  // A saved selling price can be months old (3 Dec 2026: Luffy was put up at
  // £5.21 against a £10.66 guide). Ask only when it is far from today's value,
  // so the seller is still not asked to type a price they can already see.
  const PRICE_DRIFT = 0.25;
  function todaysValue(item) {
    const shown = window.DropRateReferenceValue?.marketMinor?.(item);
    const value = item?.market_value_minor || (Number.isSafeInteger(shown) ? shown : null);
    return Number.isSafeInteger(value) && value >= 100 ? value : null;
  }

  function stalePrice(item, price) {
    const today = todaysValue(item);
    return Boolean(item?.store_price_minor && price === item.store_price_minor && today
      && Math.abs(price - today) / today > PRICE_DRIFT);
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

  // The last answer per card, so it survives the collection redrawing right
  // after Sell (it used to vanish at once, leaving only a changed badge).
  const lastAnswers = new Map();
  const ANSWER_SHOWN_MS = 10 * 60 * 1000;

  // Collection rows: a Sell or Stop button next to the price.
  function rowButton(item) {
    // Grouped rows stand for several physical copies; one button would act on
    // only one of them, so grouped rows keep using the item details instead.
    if ((item.grouped_quantity || 1) !== 1) return null;
    const forSale = item.sale_intent === "FOR_SALE" && ["APPROVED", "INSPECTION"].includes(item.status);
    const sellable = ["DRAFT", "INSPECTION", "APPROVED"].includes(item.status);
    if (!sellable && !forSale) return null;
    const button = document.createElement("button");
    button.type = "button";
    button.className = forSale ? "owner-quick-sell-button is-stop" : "owner-quick-sell-button";
    button.textContent = forSale ? "Stop" : "Sell";
    const result = document.createElement("div");
    result.className = "owner-quick-sell-result";
    result.hidden = true;
    const kept = lastAnswers.get(item.id);
    if (kept && Date.now() - kept.at < ANSWER_SHOWN_MS) render(result, kept.answer);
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
        } else if (stalePrice(item, price)) {
          const pounds = minor => (minor / 100).toFixed(2);
          price = poundsToMinor(window.prompt(
            `${item.name || "This card"}: your saved price is £${pounds(price)}, but today's value is about £${pounds(todaysValue(item))}. `
            + "Sell it for how much (£)?", pounds(price)));
          if (!price) { button.disabled = false; return; }
        }
        answer = await sell(item, {store_price_minor: price, condition: item.condition || null});
      }
      render(result, answer);
      lastAnswers.set(item.id, {answer, at: Date.now()});
      button.disabled = false;
      document.dispatchEvent(new CustomEvent("owner-inventory-changed"));
    });
    const wrap = document.createElement("div");
    wrap.className = "owner-quick-sell-row";
    wrap.append(button, result);
    return wrap;
  }

  // Founder only: seller cards waiting for a person (unclear, graded, £50+,
  // or posted by Drop Rate). The server enforces platform-admin access.
  function money(minor) {
    return minor == null ? "—" : `£${(minor / 100).toFixed(2)}`;
  }

  function checkRow(item) {
    const row = document.createElement("div");
    row.className = "owner-seller-check";
    const copy = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = [item.name, item.card_number].filter(Boolean).join(" · ");
    const meta = document.createElement("small");
    meta.textContent = [item.set_name, item.variant, item.language,
      item.grading_company ? `${item.grading_company} ${item.grade || ""}`.trim() : item.condition,
      `Seller: ${item.seller_name || "—"}`].filter(Boolean).join(" · ");
    const values = document.createElement("small");
    values.textContent = `Price ${money(item.store_price_minor)} · market ${money(item.market_value_minor)}` +
      (item.who_posts === "DROP_RATE" ? " · Drop Rate posts it: confirm only once it has arrived" : " · seller posts it") +
      (item.scan_decision ? ` · scan: ${String(item.scan_decision).replaceAll("_", " ").toLowerCase()}` : "");
    copy.append(name, meta, values);
    const actions = document.createElement("div");
    actions.className = "owner-seller-check-actions";
    const result = document.createElement("div");
    result.className = "owner-quick-sell-result";
    result.hidden = true;
    const confirm = document.createElement("button");
    confirm.type = "button";
    confirm.className = "owner-quick-sell-button";
    confirm.textContent = item.who_posts === "DROP_RATE" ? "Arrived and correct" : "Confirm version";
    const reject = document.createElement("button");
    reject.type = "button";
    reject.className = "owner-quick-sell-button is-stop";
    reject.textContent = "Reject";
    const decide = async (path, body) => {
      confirm.disabled = reject.disabled = true;
      let answer;
      try {
        answer = await apiRequest(`/api/v1/seller-checks/${encodeURIComponent(item.id)}/${path}`,
          {method: "POST", body: JSON.stringify(body)});
      } catch (error) {
        answer = errorAnswer(error);
      }
      render(result, answer);
      setTimeout(refreshChecks, 1500);
    };
    confirm.addEventListener("click", () => decide("confirm", {version: item.version}));
    reject.addEventListener("click", () => {
      const reason = window.prompt("Why can't this card be sold? The seller sees this.", "");
      if (reason === null) return;
      decide("reject", {version: item.version, reason});
    });
    actions.append(confirm, reject);
    row.append(copy, actions, result);
    return row;
  }

  let checksBusy = false;
  async function refreshChecks() {
    const panel = document.getElementById("owner-seller-checks");
    if (!panel || !isFounder() || checksBusy) { if (panel && !isFounder()) panel.hidden = true; return; }
    checksBusy = true;
    try {
      const data = await apiRequest("/api/v1/seller-checks");
      const list = document.getElementById("owner-seller-checks-list");
      list.replaceChildren(...(data.items || []).map(checkRow));
      panel.hidden = !(data.items || []).length;
    } catch (error) {
      panel.hidden = true;
    } finally {
      checksBusy = false;
    }
  }

  window.DropRateQuickSell = {sell, stop, render, rowButton, loadLocations, priceFromValues, poundsToMinor, isFounder, refreshChecks, stalePrice};
})();
