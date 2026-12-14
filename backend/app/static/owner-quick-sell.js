"use strict";
// One-tap selling for the owner portal: Add and sell after a scan, and a
// Sell / Stop button on every collection row. All rules live on the server
// (/api/v1/owner/inventory/{id}/sell); this file only collects the choices
// and shows the answer in plain words.
(function () {
  const STATE_TEXT = {
    LIVE: {title: "On sale", tone: "success", body: "Live on Shopify."},
    QUEUED: {title: "Not on sale yet: it is being listed", tone: "info", body: "Nothing to do. It goes on sale in the next few minutes."},
    // The server says retrying: false when nothing will list it by itself
    // (3 Dec 2026 video review: cards shown as ready that never went live).
    // 14 Dec 2026, "Sell when ready": no shop picture for this printing yet. The card is on sale in Drop Rate
    // and the shop listing is made by itself once the picture exists (the server says waiting_for "PICTURE").
    WAITING_PICTURE: {title: "Not on sale yet: waiting for a shop picture", tone: "info", body: "It lists by itself when the picture is ready."},
    NOT_LISTED: {title: "Not on sale yet: the shop could not list it", tone: "warning", body: "What went wrong:"},
    CHECKING: {title: "Not on sale yet: Drop Rate is checking it", tone: "warning", body: "Drop Rate confirms the exact version, then it goes on sale."},
    SEND_TO_DROP_RATE: {title: "Not on sale yet: send it to Drop Rate", tone: "info", body: "It goes on sale when it arrives."},
    BLOCKED: {title: "Not on sale yet", tone: "error", body: ""},
    IN_COLLECTION: {title: "In collection", tone: "info", body: "Taken off Shopify and eBay."},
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

  async function postWithRetry(path, id, body, method = "POST") {
    try {
      return await apiRequest(path, {method, body: JSON.stringify(body)});
    } catch (error) {
      if (error?.status !== 409) throw error;
      const version = await currentVersion(id);
      if (!version || version === body.version) throw error;
      return apiRequest(path, {method, body: JSON.stringify({...body, version})});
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
    // The language tapped on the sheet, for a card that has none recorded (the server asks: needs "language").
    if (choices.language) body.language = choices.language;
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
    if (answer?.state === "QUEUED" && answer?.waiting_for === "PICTURE") return "WAITING_PICTURE";
    return answer?.state === "QUEUED" && answer?.retrying === false ? "NOT_LISTED" : answer?.state;
  }

  // The same sentence as the scan tile (scan-sell.js NO_PICTURE), word for word: one behaviour, said one way.
  // It never claims the card is on sale already: until it is in the shop its status is "Not on sale yet".
  const NO_PICTURE = "No shop picture for this version yet. Sell it now and it lists by itself when the picture is ready.";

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

  // 24-G: one Sell sheet for cards. Price (today's value filled in), where it
  // will list, List it, and a one-line result; Change price and Stop selling
  // live on the same sheet. This replaces the card branch of "Manage listing".
  const pounds = minor => `£${(minor / 100).toFixed(2)}`;
  const SELLABLE = ["DRAFT", "INSPECTION", "APPROVED"];

  function onSale(item) {
    return item?.sale_intent === "FOR_SALE" && ["APPROVED", "INSPECTION"].includes(item?.status);
  }

  // 14 Dec 2026: Sell on a row that groups several copies of one card. Every copy is still its own listing
  // (its own Inventory ID, version and sale); the sheet only asks how many and sends them one at a time,
  // oldest-added first. A copy can go on sale when a single card in its state could.
  const copyFree = copy => SELLABLE.includes(copy?.status) && !onSale(copy);
  const oldestFirst = copies => [...copies].sort((a, b) =>
    String(a.created_at || "").localeCompare(String(b.created_at || "")) || String(a.id).localeCompare(String(b.id)));
  const copyWord = number => number === 1 ? "copy" : "copies";

  // One copy of a group. A copy that changed since it was read is read again: if it is already on sale
  // (another press, another tab, or an answer that never arrived) it is not sold a second time.
  async function sellCopy(copy, choices) {
    const path = `/api/v1/owner/inventory/${encodeURIComponent(copy.id)}/sell`;
    const body = {version: copy.version, store_price_minor: choices.store_price_minor,
      condition: choices.condition ?? null, who_posts: "SELF"};
    if (choices.storage_location_id) body.storage_location_id = choices.storage_location_id;
    // The language tapped on the sheet, for copies with none recorded; the server uses it only then.
    if (choices.language) body.language = choices.language;
    try {
      return await apiRequest(path, {method: "POST", body: JSON.stringify(body)});
    } catch (error) {
      if (error?.status !== 409) return errorAnswer(error);
      let fresh = null;
      try { fresh = (await apiRequest(`/api/v1/owner/inventory/${encodeURIComponent(copy.id)}`))?.item || null; } catch (_) { fresh = null; }
      if (!fresh?.version || fresh.version === body.version) return errorAnswer(error);
      if (onSale(fresh)) return {state: "ALREADY_ON_SALE", item: fresh};
      try {
        return await apiRequest(path, {method: "POST", body: JSON.stringify({...body, version: fresh.version})});
      } catch (again) {
        return errorAnswer(again);
      }
    }
  }

  function reasonText(answer) {
    // Reasons are full sentences; drop a leading "Not on sale yet:" so the
    // one line does not say it twice.
    return (answer?.reasons || []).map(reason => String(reason).replace(/^Not on sale yet[:.]?\s*/i, "").trim())
      .filter(Boolean).join(" ");
  }

  // One plain line for any answer: "On sale at £X." or
  // "Not on sale yet: <reason>. <what to do>"
  function oneLine(answer, priceMinor) {
    const minor = Number.isSafeInteger(answer?.item?.store_price_minor) ? answer.item.store_price_minor : priceMinor;
    const at = Number.isSafeInteger(minor) ? ` at ${pounds(minor)}` : "";
    const why = reasonText(answer);
    switch (stateKey(answer)) {
      case "LIVE": return {tone: "success", text: `On sale${at}.`};
      case "ALREADY_ON_SALE": return {tone: "success", text: `On sale${at}. It was already on sale, so nothing was changed.`};
      case "QUEUED": return {tone: "info", text: `Not on sale yet: Shopify is listing it now${at}. Nothing to do; check back in a few minutes.`};
      case "WAITING_PICTURE": return {tone: "info", text: "Not on sale yet: waiting for a shop picture. It lists by itself when the picture is ready."};
      case "NOT_LISTED": return {tone: "warning", text: `Not on sale yet: ${why || "Shopify could not list it."} Try List it again in a few minutes; if it keeps happening, tell Drop Rate.`};
      case "CHECKING": return {tone: "warning", text: `Not on sale yet: Drop Rate checks this card first${why ? ` (${why.replace(/\.$/, "")})` : ""}. Nothing to do; it goes on sale${at} after the check.`};
      case "SEND_TO_DROP_RATE": return {tone: "info", text: "Not on sale yet: send the card to Drop Rate. It goes on sale when it arrives."};
      case "IN_COLLECTION": return {tone: "info", text: "Taken off sale. It stays in your collection."};
      default: return {tone: "error", text: `Not on sale yet: ${why || "something went wrong. Try again."}`};
    }
  }

  function renderLine(target, line) {
    if (!target) return;
    target.className = `owner-quick-sell-result is-${line.tone}`;
    target.textContent = line.text;
    target.hidden = false;
  }

  function channelRows() {
    // The channel snapshot the hub already holds for this account, else one
    // small read. Only yes/no facts come back, never a credential.
    const kept = typeof state !== "undefined" && Array.isArray(state?.ownerChannelSummaries)
      && state.ownerChannelSummaries.length ? state.ownerChannelSummaries : null;
    if (kept) return Promise.resolve(kept);
    return apiRequest("/api/v1/owner/channels?limit=1&offset=0")
      .then(data => Array.isArray(data?.channels) ? data.channels : [])
      .catch(() => []);
  }

  // Shopify always; eBay always named, "not available yet" while publishing
  // is off. Whatnot: Sell never uses the direct Whatnot API, so it never says
  // "Lists now". When Whatnot's Shopify sales channel is set up, the card is
  // sent there with the Shopify listing and goes live once activated on Whatnot.
  function whereLines(channels) {
    const find = code => channels.find(row => row.code === code) || {};
    const ebay = find("EBAY"), whatnot = find("WHATNOT");
    const rows = [["Shopify", "Lists now"]];
    rows.push(["eBay", ebay.connected && ebay.sync_enabled ? "Picks it up from Shopify" : "Not available yet"]);
    if (whatnot.via_shopify_sales_channel) rows.push(["Whatnot", "Sent with Shopify · live once activated"]);
    return rows;
  }

  function conditionText(item) {
    if (item?.grading_company || item?.grade) return [item.grading_company, item.grade].filter(Boolean).join(" ");
    return item?.condition || "Near Mint";
  }

  let openSheetNode = null;
  function closeSheet() {
    if (!openSheetNode) return;
    const node = openSheetNode;
    openSheetNode = null;
    if (typeof node.close === "function" && node.open) node.close();
    node.remove();
  }

  function openSheet(item, {onChange} = {}) {
    closeSheet();
    let current = {...item};
    let confirmPrice = null;
    // True once the server says this card has no shop picture yet: the button then reads "Sell when ready".
    let noPicture = false;
    // The last answer on this sheet, so its top line says the same as the answer below it.
    let lastKey = null;
    // A grouped row: the copies of this card, oldest-added first (the server's own order once it answers).
    const group = (item.grouped_quantity || 1) > 1;
    let copies = group ? oldestFirst(item.group_members || []) : [];
    let count = 1;
    let working = false;
    const sheet = document.createElement("dialog");
    sheet.className = "owner-sell-sheet";
    sheet.setAttribute("aria-labelledby", "owner-sell-sheet-title");
    const head = document.createElement("header");
    const title = document.createElement("h2");
    title.id = "owner-sell-sheet-title";
    title.textContent = `Sell ${item.name || "this card"}`;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "owner-sell-sheet-close";
    close.setAttribute("aria-label", "Close");
    close.textContent = "×";
    close.addEventListener("click", closeSheet);
    head.append(title, close);

    const status = document.createElement("p");
    status.className = "owner-sell-sheet-status";
    const priceLabel = document.createElement("label");
    priceLabel.className = "owner-sell-sheet-price";
    priceLabel.textContent = group ? "Price each (£)" : "Price (£)";
    const price = document.createElement("input");
    price.type = "text";
    price.inputMode = "decimal";
    price.autocomplete = "off";
    price.setAttribute("data-sell-price", "");
    priceLabel.append(price);
    const value = document.createElement("p");
    value.className = "owner-sell-sheet-value";
    const confirm = document.createElement("p");
    confirm.className = "owner-sell-sheet-confirm";
    confirm.hidden = true;
    const condition = document.createElement("p");
    condition.className = "owner-sell-sheet-condition";
    const pictureNote = document.createElement("p");
    pictureNote.className = "owner-sell-sheet-note";
    pictureNote.setAttribute("data-sell-no-picture", "");
    pictureNote.textContent = NO_PICTURE;
    pictureNote.hidden = true;
    const where = document.createElement("ul");
    where.className = "owner-sell-sheet-where";
    where.setAttribute("aria-label", "Where it will list");
    let location = null;
    if (isFounder()) {
      const wrap = document.createElement("label");
      wrap.textContent = "Stored at";
      location = document.createElement("select");
      location.setAttribute("data-sell-location", "");
      wrap.append(location);
      loadLocations(location);
      sheet._locationWrap = wrap;
    }
    const countRow = document.createElement("div");
    countRow.className = "owner-sell-sheet-count";
    countRow.setAttribute("role", "group");
    countRow.setAttribute("aria-label", "How many?");
    countRow.hidden = true;
    const copyLines = document.createElement("ul");
    copyLines.className = "owner-sell-sheet-copies";
    copyLines.setAttribute("aria-label", "Each copy");
    copyLines.hidden = true;
    // 14 Dec 2026: a card with no language recorded was refused with nowhere to add it. The server now asks
    // (needs "language" with the choices) and the sheet shows them as chips, as the scan tile does; one tap
    // sends the same sale again with the language. Korean is offered so that it can be answered plainly.
    const languageRow = document.createElement("div");
    languageRow.className = "owner-sell-sheet-chips";
    languageRow.setAttribute("role", "group");
    languageRow.setAttribute("aria-label", "Which language?");
    languageRow.setAttribute("data-sell-languages", "");
    languageRow.hidden = true;
    const actions = document.createElement("div");
    actions.className = "owner-sell-sheet-actions";
    const result = document.createElement("p");
    result.className = "owner-quick-sell-result";
    result.setAttribute("role", "status");
    result.hidden = true;

    const action = (label, handler, extra = "") => {
      const control = document.createElement("button");
      control.type = "button";
      control.className = `owner-quick-sell-button ${extra}`.trim();
      control.textContent = label;
      control.addEventListener("click", handler);
      return control;
    };

    function chosenPrice() {
      const minor = poundsToMinor(price.value);
      if (!minor || minor < 100) {
        renderLine(result, {tone: "error", text: "Not on sale yet: enter a price of at least £1."});
        price.focus();
        return null;
      }
      return minor;
    }

    // #1232 kept: a price far (25%+) from today's value needs a second tap.
    function needsConfirm(minor) {
      const today = todaysValue(current);
      if (!today || Math.abs(minor - today) / today <= PRICE_DRIFT || confirmPrice === minor) return false;
      confirmPrice = minor;
      confirm.textContent = `${pounds(minor)} is far from today's value of about ${pounds(today)}. Tap again to use ${pounds(minor)}, or change the price.`;
      confirm.hidden = false;
      return true;
    }

    async function busy(work) {
      // One job at a time: a second press while the first is being answered does nothing.
      if (working) return undefined;
      working = true;
      const controls = () => [...actions.querySelectorAll("button"), ...countRow.querySelectorAll("button"),
        ...languageRow.querySelectorAll("button")];
      controls().forEach(control => { control.disabled = true; });
      try { return await work(); } finally {
        working = false;
        controls().forEach(control => { control.disabled = false; });
        if (group) drawCount();
      }
    }

    const freeCopies = () => copies.filter(copyFree);

    function drawCount() {
      const free = freeCopies().length;
      count = Math.max(1, Math.min(count, free || 1));
      countRow.hidden = !free;
      if (!free) { countRow.replaceChildren(); return; }
      const label = document.createElement("span");
      label.className = "owner-sell-sheet-count-label";
      label.textContent = "How many?";
      const step = (text, name, by) => {
        const control = action(text, () => { count += by; drawCount(); }, "is-stop owner-sell-sheet-step");
        control.setAttribute("aria-label", name);
        control.disabled = working || count + by < 1 || count + by > free;
        return control;
      };
      const number = document.createElement("strong");
      number.setAttribute("data-sell-count", "");
      number.setAttribute("aria-live", "polite");
      number.textContent = String(count);
      const of = document.createElement("span");
      of.className = "owner-sell-sheet-count-of";
      of.textContent = `of ${free} not on sale`;
      countRow.replaceChildren(label, step("−", "One fewer", -1), number, step("+", "One more", 1), of);
    }

    // Put the chosen number of copies on sale at the shown price, oldest-added first, one request per copy.
    // A copy that is refused is reported on its own line; the copies before and after it are not affected.
    // Copies with no language recorded (item 1's question): the server asks on the first copy, the sheet shows
    // the same chips, and the tapped language is sent with that copy and every copy after it on this sheet.
    let copiesLanguage = null;
    const markLanguage = language => {
      for (const chip of languageRow.querySelectorAll("[data-language]")) {
        const chosen = chip.dataset.language === language;
        chip.setAttribute("aria-pressed", String(chosen));
        chip.classList.toggle("is-stop", !chosen);
      }
    };
    const listCopies = language => busy(async () => {
      if (typeof language === "string" && language) { copiesLanguage = language; markLanguage(language); }
      const minor = chosenPrice();
      if (!minor || needsConfirm(minor)) return;
      const chosen = freeCopies().slice(0, count);
      if (!chosen.length) return;
      const choices = {store_price_minor: minor, condition: current.condition || null};
      if (location?.value) choices.storage_location_id = location.value;
      if (copiesLanguage) choices.language = copiesLanguage;
      let question = null;
      copyLines.hidden = true;
      copyLines.replaceChildren();
      const done = [];
      for (const [index, copy] of chosen.entries()) {
        renderLine(result, {tone: "info", text: chosen.length === 1 ? "Putting it on sale…"
          : `Putting copy ${index + 1} of ${chosen.length} on sale…`});
        const answer = await sellCopy(copy, choices);
        if (answer?.needs === "language" && Array.isArray(answer.languages) && answer.languages.length) {
          // A question, not a refusal: nothing was saved for this copy and no later copy is sent until it
          // is answered. One tap on a chip carries on with the copies still not on sale.
          copiesLanguage = null;
          askLanguage(answer.languages);
          question = {tone: "info", text: `Which language are these cards? Tap one and ${chosen.length === 1 ? "it goes" : "they go"} on sale at ${pounds(minor)}${chosen.length === 1 ? "" : " each"}.`};
          break;
        }
        if (choices.language && /^korean$/i.test(choices.language) && !["LIVE", "QUEUED", "CHECKING", "ALREADY_ON_SALE"].includes(answer?.state)) {
          // Owner rule, 7 Dec 2026 (the server refuses; nothing was saved): kept, never sold. No other copy is sent.
          copiesLanguage = null;
          markLanguage(choices.language);
          question = {tone: "info", text: "In collection. Korean cards can be kept but not sold."};
          break;
        }
        done.push({copy, answer});
        const accepted = ["LIVE", "QUEUED", "CHECKING", "ALREADY_ON_SALE"].includes(answer?.state);
        const next = answer?.item || {};
        copies = copies.map(row => row.id !== copy.id ? row : {...row,
          version: next.version || row.version,
          sale_intent: accepted ? "FOR_SALE" : (next.sale_intent || row.sale_intent),
          status: next.status || (accepted ? "APPROVED" : row.status)});
      }
      if (question && !done.length) {
        renderLine(result, question);
        return;
      }
      if (!question) {
        languageRow.hidden = true;
        languageRow.replaceChildren();
      }
      const onSaleNow = done.filter(({answer}) => ["LIVE", "ALREADY_ON_SALE"].includes(answer?.state)).length;
      const waiting = done.filter(({answer}) => ["QUEUED", "CHECKING"].includes(answer?.state)).length;
      let line;
      if (done.length === 1) {
        line = oneLine(done[0].answer, minor);
      } else {
        const forPicture = done.filter(({answer}) => stateKey(answer) === "WAITING_PICTURE").length;
        line = onSaleNow === done.length
          ? {tone: "success", text: `${done.length} copies on sale at ${pounds(minor)} each.`}
          : forPicture === done.length
          // Sell when ready, for every copy sent: one plain line, then each copy on its own line.
          ? {tone: "info", text: `Not on sale yet: waiting for a shop picture. The ${done.length} copies list by themselves when the picture is ready.`}
          : {tone: onSaleNow || waiting ? "warning" : "error",
            text: `${onSaleNow} of ${done.length} ${copyWord(done.length)} on sale at ${pounds(minor)} each. Each copy is listed below.`};
        copyLines.replaceChildren(...done.map(({copy, answer}, index) => {
          const row = document.createElement("li");
          row.dataset.copy = copy.id;
          row.textContent = `${copy.inventory_code || `Copy ${index + 1}`}: ${oneLine(answer, minor).text}`;
          return row;
        }));
        copyLines.hidden = false;
      }
      renderLine(result, line);
      lastAnswers.set(current.id, {answer: done.at(-1).answer, line, at: Date.now()});
      confirmPrice = null;
      confirm.hidden = true;
      count = 1;
      draw();
      document.dispatchEvent(new CustomEvent("owner-inventory-changed"));
      onChange?.(current, done.at(-1).answer, line);
    });

    function askLanguage(languages, chosen = null) {
      const label = document.createElement("span");
      label.className = "owner-sell-sheet-chips-label";
      label.textContent = "Which language?";
      languageRow.replaceChildren(label, ...languages.map(name => {
        const chip = action(name, () => (group ? listCopies(name) : listIt(name)), name === chosen ? "owner-sell-sheet-chip" : "owner-sell-sheet-chip is-stop");
        chip.setAttribute("data-language", name);
        chip.setAttribute("aria-pressed", String(name === chosen));
        return chip;
      }));
      languageRow.hidden = false;
    }

    function settle(answer, minor) {
      const line = oneLine(answer, minor);
      lastKey = stateKey(answer);
      renderLine(result, line);
      lastAnswers.set(current.id, {answer, line, at: Date.now()});
      const next = answer?.item || {};
      current = {...current, ...next,
        sale_intent: answer?.state === "IN_COLLECTION" ? "PERSONAL_COLLECTION"
          : ["LIVE", "QUEUED", "CHECKING", "SEND_TO_DROP_RATE"].includes(answer?.state) ? "FOR_SALE" : (next.sale_intent || current.sale_intent),
        status: next.status || (["LIVE", "QUEUED"].includes(answer?.state) ? "APPROVED" : current.status)};
      confirmPrice = null;
      confirm.hidden = true;
      draw();
      document.dispatchEvent(new CustomEvent("owner-inventory-changed"));
      onChange?.(current, answer);
    }

    // The language tapped on a chip while a question is still open (a price to enter, or the far-price
    // "tap again"): the next press carries it, so the chips are not asked a second time.
    let heldLanguage = null;
    const listIt = language => busy(async () => {
      if (typeof language === "string" && language) {
        heldLanguage = language;
        // Mark the choice on the chips already shown (they stay off while this press is answered).
        for (const chip of languageRow.querySelectorAll("[data-language]")) {
          const chosen = chip.dataset.language === language;
          chip.setAttribute("aria-pressed", String(chosen));
          chip.classList.toggle("is-stop", !chosen);
        }
      }
      const minor = chosenPrice();
      if (!minor || needsConfirm(minor)) return;
      const choices = {store_price_minor: minor, condition: current.grading_company ? null : (current.condition || null)};
      if (location?.value) choices.storage_location_id = location.value;
      if (heldLanguage) choices.language = heldLanguage;
      const answer = await sell(current, choices);
      if (answer?.needs === "language" && Array.isArray(answer.languages) && answer.languages.length) {
        // A question, not a refusal: nothing was saved, and one tap on a chip carries the sale on.
        heldLanguage = null;
        askLanguage(answer.languages);
        renderLine(result, {tone: "info", text: `Which language is this card? Tap one and it goes on sale at ${pounds(minor)}.`});
        return;
      }
      if (choices.language && /^korean$/i.test(choices.language) && !["LIVE", "QUEUED", "CHECKING"].includes(answer?.state)) {
        // Owner rule, 7 Dec 2026 (the server refuses; nothing was saved): kept, never sold.
        heldLanguage = null;
        askLanguage([...languageRow.querySelectorAll("[data-language]")].map(chip => chip.dataset.language), choices.language);
        renderLine(result, {tone: "info", text: "In collection. Korean cards can be kept but not sold."});
        return;
      }
      if (["LIVE", "QUEUED", "CHECKING", "SEND_TO_DROP_RATE"].includes(answer?.state)) {
        if (choices.language) current = {...current, language: choices.language};
        heldLanguage = null;
        languageRow.hidden = true;
        languageRow.replaceChildren();
      }
      settle(answer, minor);
    });

    const changePrice = () => busy(async () => {
      const minor = chosenPrice();
      if (!minor || minor === current.store_price_minor || needsConfirm(minor)) {
        if (minor === current.store_price_minor) renderLine(result, {tone: "info", text: `On sale at ${pounds(minor)}. The price is unchanged.`});
        return;
      }
      let answer;
      try {
        const saved = await postWithRetry(`/api/v1/owner/inventory/${encodeURIComponent(current.id)}/selling-price`, current.id,
          {version: current.version, store_price_minor: minor}, "PATCH");
        answer = {state: "LIVE", item: saved?.item || {store_price_minor: minor}};
      } catch (error) {
        const why = typeof error?.detail === "string" ? error.detail : error?.message;
        renderLine(result, {tone: "error", text: `Price not changed: ${why || "something went wrong. Try again."}`});
        return;
      }
      settle(answer, minor);
    });

    const stopSelling = () => busy(async () => {
      const answer = await stop(current);
      if (answer?.state !== "IN_COLLECTION") {
        renderLine(result, {tone: "error", text: `Still on sale: ${reasonText(answer) || "it could not be taken off sale. Try again."}`});
        return;
      }
      settle(answer, null);
    });

    function drawGroup() {
      const today = todaysValue(current);
      const selling = copies.filter(onSale).length, free = freeCopies().length;
      status.textContent = `You have ${copies.length} copies. On sale: ${selling}. In collection: ${copies.length - selling}.`;
      if (document.activeElement !== price && !price.value) {
        const start = priceFromValues(current);
        price.value = Number.isSafeInteger(start) ? (start / 100).toFixed(2) : "";
      }
      value.textContent = today ? `Today's value: about ${pounds(today)} each.`
        : "There is no guide value for this card yet. Enter your price.";
      condition.textContent = `Condition: ${conditionText(current)}`;
      // No shop picture for this printing yet (every copy of a group is the same printing): "Sell when ready".
      pictureNote.hidden = !noPicture || !free;
      actions.replaceChildren(free ? action(noPicture ? "Sell when ready" : "List it", () => listCopies(), "is-primary")
        : action("Done", closeSheet, "is-stop"));
      drawCount();
    }

    function draw() {
      if (group) return drawGroup();
      const selling = onSale(current);
      const today = todaysValue(current);
      // A card asked to sell that is not in the shop yet is "Not on sale yet", as on the collection tile.
      const waiting = selling && ["WAITING_PICTURE", "QUEUED", "NOT_LISTED", "CHECKING", "SEND_TO_DROP_RATE"].includes(lastKey);
      status.textContent = waiting ? `${STATE_TEXT[lastKey].title}.` : selling
        ? (Number.isSafeInteger(current.store_price_minor) ? `On sale at ${pounds(current.store_price_minor)}.` : "On sale.")
        : "In collection.";
      pictureNote.hidden = selling || !noPicture;
      if (document.activeElement !== price) {
        const start = selling ? current.store_price_minor : priceFromValues(current);
        price.value = Number.isSafeInteger(start) ? (start / 100).toFixed(2) : "";
      }
      value.textContent = today ? `Today's value: about ${pounds(today)}.`
        : "There is no guide value for this card yet. Enter your price.";
      condition.textContent = `Condition: ${conditionText(current)}`;
      actions.replaceChildren(...(selling
        ? [action("Change price", changePrice, "is-primary"), action("Stop selling", stopSelling, "is-stop")]
        : [action(noPicture ? "Sell when ready" : "List it", () => listIt(), "is-primary")]));
    }

    price.addEventListener("input", () => { confirm.hidden = true; confirmPrice = null; });
    draw();
    sheet.append(head, status, priceLabel, value, confirm, condition, pictureNote,
      ...(sheet._locationWrap ? [sheet._locationWrap] : []), where, languageRow, countRow, actions, result, copyLines);
    if (group) {
      // The server's list of this card's copies: all of them (the page may hold only some), oldest first,
      // with each one's current version. Read only; the group shown is used until it answers.
      apiRequest(`/api/v1/owner/inventory/${encodeURIComponent(item.id)}`).then(data => {
        if (openSheetNode !== sheet || working || !Array.isArray(data?.copies) || !data.copies.length) return;
        copies = data.copies;
        draw();
      }).catch(() => {});
    }
    const written = [["Shopify", "Lists now"], ["eBay", "Not available yet"]];
    const fill = rows => where.replaceChildren(...rows.map(([name, note]) => {
      const row = document.createElement("li");
      row.dataset.channel = name;
      const label = document.createElement("strong");
      label.textContent = name;
      const small = document.createElement("span");
      small.textContent = note;
      row.append(label, " ", small);
      return row;
    }));
    fill(written);
    channelRows().then(rows => { if (openSheetNode === sheet) fill(whereLines(rows)); });
    // For a grouped row the question is asked about a copy that is not on sale (all copies are one printing).
    const pictureOf = group ? freeCopies()[0]?.id : (!onSale(item) && item.id);
    if (pictureOf) {
      // Read only. No answer, or anything but NONE, leaves the ordinary "List it".
      apiRequest(`/api/v1/owner/inventory/${encodeURIComponent(pictureOf)}/sell-picture`).then(data => {
        if (openSheetNode !== sheet || data?.picture !== "NONE" || (!group && onSale(current))) return;
        noPicture = true;
        const primary = actions.querySelector("button.is-primary");
        // Do not swap the button under a press that is already being answered.
        if (primary && !primary.disabled) draw();
        else pictureNote.hidden = false;
      }).catch(() => {});
    }
    sheet.addEventListener("cancel", event => { event.preventDefault(); closeSheet(); });
    sheet.addEventListener("click", event => { if (event.target === sheet) closeSheet(); });
    document.body.append(sheet);
    openSheetNode = sheet;
    if (typeof sheet.showModal === "function") {
      try { sheet.showModal(); } catch (_) { sheet.setAttribute("open", ""); }
    } else {
      sheet.setAttribute("open", "");
    }
    return sheet;
  }

  // Collection tiles: one button. "Sell" when the card is not on sale, "On sale"
  // when it is; both open the same sheet.
  function rowButton(item) {
    // A grouped row stands for several physical copies. It gets Sell while at least one copy is not on
    // sale: the sheet asks how many. Changing a price or stopping is per copy, from the item details.
    const grouped = (item.grouped_quantity || 1) !== 1;
    if (grouped && ((item.product_type && item.product_type !== "CARD")
      || !(item.group_members || []).some(copyFree))) return null;
    const forSale = !grouped && onSale(item);
    if (!grouped && !SELLABLE.includes(item.status) && !forSale) return null;
    const button = document.createElement("button");
    button.type = "button";
    button.className = forSale ? "owner-quick-sell-button is-stop" : "owner-quick-sell-button";
    // The same words as the tile's status (owner-portal.js): a card asked to
    // sell that is not live in the shop is not on sale yet.
    const waiting = forSale && window.DropRateCardStatus?.key(item) === "waiting";
    button.textContent = waiting ? "Not on sale yet" : forSale ? "On sale" : "Sell";
    const result = document.createElement("div");
    result.className = "owner-quick-sell-result";
    result.hidden = true;
    const kept = lastAnswers.get(item.id);
    if (kept && Date.now() - kept.at < ANSWER_SHOWN_MS) renderLine(result, kept.line || oneLine(kept.answer));
    button.addEventListener("click", event => {
      event.stopPropagation();
      openSheet(item, {onChange: (_, answer, line) => renderLine(result, line || oneLine(answer))});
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

  window.DropRateQuickSell = {sell, stop, render, rowButton, openSheet, closeSheet, oneLine, loadLocations, priceFromValues, poundsToMinor, isFounder, refreshChecks, stalePrice};
})();
