/* Plan 27 (Fable approved 11 Dec 2026): "Sell for £X" on the phone scanner's result tile.
   Behind TCG_SCAN_SELL_ENABLED, founders and listed test accounts (the server answers "OFF" for everyone else, and
   the tile then shows exactly what it showed before).

   The scanner calls, for a result tile whose card is a catalogue card:
     const answer = await DropRateScanSell.offer({runId, catalogueId, versionTapped, request});
     const block = DropRateScanSell.render(answer, {runId, scanStartedAt, request, add, onState});
     if (block) tile.append(block);   // null: show Add / version tiles as today
   - request(url, options): the page's API call (JSON; throws an Error whose message is the server's detail).
   - add(catalogueId): adds that card to the collection as the scanner's Add does; resolves {inventory_id, version}.
   - onState(state): "GOING", "UNDONE", "LIVE", "NOT_LIVE", "STOPPED", "CANCELLED" (so the tile can hide Add).

   What the seller sees, with nothing missing: "Sell for £X" (the price from the one-price rule) and a
   "Near Mint · Change" line. Tap: "Going on sale at £X · Undo" for 10 s, nothing published yet; then the card is
   added and put on sale through the ordinary Sell (origin SCAN_SELL), and the tile says "On sale at £X · Stop
   selling". Undo inside the 10 s publishes nothing. A missing price, finish or language is asked on the tile; a
   card with no shop picture yet is offered "Sell when ready". Text only, never HTML. */
"use strict";
(function () {
  const CONDITIONS = ["Near Mint", "Lightly Played", "Moderately Played", "Heavily Played", "Damaged"];
  const NO_PICTURE = "No shop picture for this version yet. It goes on sale now and is listed as soon as Drop Rate adds the picture.";
  const pounds = minor => "£" + (minor / 100).toFixed(2);
  // A guide price under the £1 selling minimum is shown, never pre-filled (11 Dec 2026).
  const underGuide = minor => Number.isInteger(minor) && minor > 0 && minor < 100;
  const toMinor = text => {
    // 13 Dec 2026: "12,50" is twelve pounds fifty (a comma keyboard), never £1,250; "1,250" and "1,250.00" stay thousands.
    let raw = String(text || "").replace(/[£\s]/g, "");
    if (/^\d+,\d{1,2}$/.test(raw)) raw = raw.replace(",", ".");
    const number = Number(raw.replace(/,/g, ""));
    return Number.isFinite(number) && number > 0 ? Math.round(number * 100) : null;
  };
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  };
  const button = (text, onClick, className) => {
    const node = el("button", className, text);
    node.type = "button";
    node.addEventListener("click", onClick);
    return node;
  };

  /* 11 Dec 2026: whenever Sell cannot be offered, the tile says why, in one line above Add or the version tiles.
     Nothing is said only while the switch is off for everyone (SWITCHED_OFF): the tile is then exactly as before. */
  const WHY = {
    VERSIONS: "Choose your version to sell.",
    NOT_FOR_THIS_ACCOUNT: "Sell isn't available for this account yet. Use Add.",
    GRADED_SLAB: "Graded slabs can't be sold from the scan yet. Use Add.",
    KOREAN: "Korean cards can be kept but not sold.",
    NOT_FOUND: "This card isn't in our catalogue for selling yet. Use Add.",
    NOT_IN_CATALOGUE: "This card isn't in our catalogue for selling yet. Use Add.",
    // 12 Dec 2026 (library printings, flag TCG_SCAN_SELL_LIBRARY_ENABLED): a card with the same number and language
    // is already in the catalogue, so a new one is not made beside it.
    CHECK_EXISTING_CARD: "This card may already be in our catalogue: search for it and pick it to sell, or use Add.",
    NOT_A_CARD: "Only single cards can be sold from the scan. Use Add.",
    PAID_CHECK_FLAGGED: "We're not sure this match is right. Check it, then use Add.",
    READY_CHECK_FAILED: "Sell couldn't be checked just now. Use Add, or scan again.",
  };
  const ADD_ONLY_DEFAULT = "This card can't be sold from the scan. Use Add.";

  function why(answer) {
    if (!answer) return null;
    const reasons = answer.reasons || [];
    if (answer.offer === "VERSIONS") return WHY.VERSIONS;
    if (answer.offer === "OFF") {
      if (reasons.includes("NOT_FOR_THIS_ACCOUNT")) return WHY.NOT_FOR_THIS_ACCOUNT;
      return reasons.includes("READY_CHECK_FAILED") ? WHY.READY_CHECK_FAILED : null;
    }
    if (answer.offer === "ADD_ONLY") {
      for (const reason of reasons) if (WHY[reason]) return WHY[reason];
      return ADD_ONLY_DEFAULT;
    }
    return null;
  }

  function hint(text, kind) {
    const box = el("div", "dr-scan-sell dr-scan-sell-why");
    box.dataset.scanSellWhy = kind;
    const line = el("p", "dr-scan-sell-hint dr-scan-review-note", text);
    line.setAttribute("role", "status");
    box.append(line);
    return box;
  }

  /* reference (12 Dec 2026, run 78d9d0ae): a library printing with no catalogue id yet ({provider, system_code,
     language, provider_id}); the server answers it as the catalogue card it is verified to, or NOT_IN_CATALOGUE. */
  async function offer({runId, catalogueId, versionTapped = false, finish = null, language = null, request, reference = null}) {
    if (!runId || (!catalogueId && !reference)) return {offer: "ADD_ONLY", reasons: ["NOT_IN_CATALOGUE"], missing: []};
    try {
      return await request("/api/v1/owner/scan-sell/ready", {method: "POST", body: JSON.stringify({
        run_id: runId, version_tapped: Boolean(versionTapped), finish: finish || null, language: language || null,
        ...(catalogueId ? {catalogue_id: catalogueId} : {reference})})});
    } catch {
      return {offer: "OFF", reasons: ["READY_CHECK_FAILED"], missing: []};
    }
  }

  function event(ctx, name, extra = {}) {
    // The trail never blocks selling: a failure is ignored.
    Promise.resolve().then(() => ctx.request("/api/v1/owner/scan-sell/events", {method: "POST", body: JSON.stringify({
      run_id: ctx.runId, event: name, ...extra})})).catch(() => {});
  }

  /* The owner's ruling (11 Dec 2026): on a sellable raw card the Sell button is always there; what a tap does depends
     on what is still unknown. One printing with a price: the 10 s window, then sold. Several printings: the button
     ("Sell for £X" when every printing has that one price, else "Sell · choose version") opens the printings in
     place, each with its own price; tapping one sells that one. None is ever picked silently: only when the picture
     clearly points at one is it shown first as "We think it's this one". No price, finish or language: the button
     ("Sell · set price", "Sell · choose finish", "Sell · choose language") opens what is needed. A card that cannot
     be sold gets one line saying why instead. */
  function render(answer, ctx) {
    if (!answer) return null;
    if (answer.offer !== "SELL" && answer.offer !== "VERSIONS") {
      const text = why(answer);
      return text ? hint(text, answer.offer) : null;
    }
    const wait = ctx.wait || (ms => new Promise(resolve => setTimeout(resolve, ms)));
    const box = el("div", "dr-scan-sell");
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", "Sell this card");
    const versions = answer.offer === "VERSIONS" ? (answer.versions || []) : [];
    let current = answer.offer === "SELL" ? answer : null;      // the SELL answer for the printing being sold
    let chosenId = current ? (answer.catalogue_id || ctx.catalogueId) : null, chosenByTile = false, chosenLabel = null;
    let condition = answer.condition || "Near Mint", typedPrice = null, finish = null, language = null;
    let undone = false, busy = false, sold = null, open = false;
    const status = el("p", "dr-scan-sell-status");
    status.setAttribute("role", "status");

    const priceMinor = () => (current && Number.isInteger(current.price_minor) && current.price_minor >= 100
      ? current.price_minor : typedPrice);
    const missing = name => Boolean(current) && (current.missing || []).includes(name);
    const needs = () => ["finish", "language", "price"].filter(missing);
    const tapped = () => Boolean(ctx.versionTapped) || chosenByTile;
    const ask = () => offer({runId: ctx.runId, catalogueId: chosenId, versionTapped: tapped(), finish, language,
      request: ctx.request, reference: chosenId ? null : ctx.reference || null});
    const sharedPrice = () => {
      const prices = versions.map(v => v.price_minor);
      return prices.length && prices.every(p => Number.isInteger(p) && p >= 100 && p === prices[0]) ? prices[0] : null;
    };

    function chips(label, values, chosen, onPick, kind) {
      const row = el("div", "dr-scan-sell-chips");
      row.dataset.chips = kind;
      row.append(el("span", "dr-scan-sell-chips-label", label));
      for (const value of values) {
        const chip = button(value, () => onPick(value), "dr-scan-sell-chip" + (value === chosen ? " is-chosen" : ""));
        chip.dataset.value = value;
        chip.setAttribute("aria-pressed", String(value === chosen));
        row.append(chip);
      }
      return row;
    }

    async function requery(next) {
      finish = next.finish ?? finish; language = next.language ?? language;
      busy = true; draw();
      const again = await ask();
      busy = false;
      if (again.offer === "SELL") current = again;
      else status.textContent = why(again) || "This version can't be sold from here. Use Add instead.";
      draw();
    }

    async function chooseVersion(version) {
      if (busy) return;
      busy = true; status.textContent = ""; draw();
      const again = await offer({runId: ctx.runId, catalogueId: version.catalogue_id, versionTapped: true,
        request: ctx.request});
      busy = false;
      if (again.offer !== "SELL") {
        status.textContent = why(again) || "This version can't be sold from here. Use Add instead.";
        draw();
        return;
      }
      current = again; chosenId = again.catalogue_id || version.catalogue_id; chosenByTile = true; open = true;
      // The tile above still shows the scanner's suggestion, so the lines below name the printing being sold.
      chosenLabel = version.label || [version.set_name, version.language, version.variant].filter(Boolean).join(" · ") || null;
      if (!needs().length) return tap();                       // the tapped printing sells: the 10 s window
      draw();
    }

    function conditionRow() {
      // A slab's grade is its condition (12 Dec 2026): no raw-card condition line.
      if (answer.graded) return el("p", "dr-scan-sell-hint dr-scan-review-note", "Graded slab · verified by its grader's record when added.");
      const conditionLine = el("p", "dr-scan-sell-condition");
      conditionLine.append(el("span", null, condition + " · "));
      const change = button("Change", () => { conditionLine.replaceWith(chips("Condition", CONDITIONS, condition,
        value => { condition = value; draw(); }, "condition")); }, "dr-scan-sell-text-button");
      change.dataset.changeCondition = "true";
      conditionLine.append(change);
      return conditionLine;
    }

    function drawVersions() {
      box.append(conditionRow());
      if (!open) {
        const shared = sharedPrice();
        const sell = button(shared ? `Sell for ${pounds(shared)}` : "Sell · choose version",
          () => { open = true; draw(); }, "dr-scan-primary dr-scan-sell-button");
        sell.dataset.scanSell = "versions";
        sell.disabled = busy || !versions.length;
        box.append(sell, status);
        if (!versions.length) status.textContent = "Choose your version below to sell.";
        return;
      }
      const likely = answer.likely_catalogue_id || null;
      const ordered = likely ? [...versions].sort((a, b) => (b.catalogue_id === likely) - (a.catalogue_id === likely)) : versions;
      box.append(el("p", "dr-scan-sell-hint dr-scan-review-note", "Which version is yours? Tap it to sell."));
      const list = el("div", "dr-scan-sell-versions");
      for (const version of ordered) {
        const tile = button("", () => chooseVersion(version), "dr-scan-sell-version" + (version.catalogue_id === likely ? " is-likely" : ""));
        tile.dataset.scanSellVersion = version.catalogue_id;
        const text = el("span", "dr-scan-sell-version-text");
        if (version.catalogue_id === likely) text.append(el("span", "dr-scan-sell-version-likely", "We think it's this one"));
        text.append(el("span", "dr-scan-sell-version-label", version.label || [version.set_name, version.language, version.variant].filter(Boolean).join(" · ")));
        tile.append(text, el("span", "dr-scan-sell-version-price", Number.isInteger(version.price_minor) ? pounds(version.price_minor)
          : underGuide(version.guide_minor) ? `Guide ${pounds(version.guide_minor)} (under £1)` : "No price yet"));
        tile.disabled = busy;
        list.append(tile);
      }
      box.append(list, status);
    }

    function draw() {
      box.replaceChildren();
      if (sold) return drawSold();
      if (!current) return drawVersions();
      if (needs().length && !open) {
        const label = missing("finish") ? "Sell · choose finish" : missing("language") ? "Sell · choose language" : "Sell · set price";
        box.append(conditionRow());
        // 12 Dec 2026 (owner): with no value the tile says so, before the tap, never just a different button.
        if (missing("price") && !underGuide(current.guide_minor)) {
          box.append(el("p", "dr-scan-sell-hint dr-scan-review-note dr-scan-sell-no-value", current.creates_catalogue_card
            ? "No value yet for this card (new to our catalogue): you set the price."
            : "No value yet for this card: you set the price."));
        }
        const sell = button(label, () => { open = true; draw(); box.querySelector(".dr-scan-sell-price input")?.focus(); },
          "dr-scan-primary dr-scan-sell-button");
        sell.dataset.scanSell = "open";
        sell.disabled = busy;
        box.append(sell, status);
        return;
      }
      if (missing("finish")) {
        box.append(chips("Which finish is it?", current.options?.finish || [], finish, value => requery({finish: value}), "finish"));
      }
      if (missing("language")) {
        box.append(chips("Which language?", current.options?.language || [], language, value => requery({language: value}), "language"));
      }
      if (missing("price") && !missing("finish")) {
        box.append(el("p", "dr-scan-sell-hint dr-scan-review-note", underGuide(current.guide_minor)
          ? `Guide ${pounds(current.guide_minor)} (under £1 minimum): set your price.` : "No price yet: enter one."));
        const label = el("label", "dr-scan-sell-price", "Your price: ");
        const input = el("input");
        input.type = "text"; input.inputMode = "decimal"; input.placeholder = "£";
        input.value = typedPrice ? (typedPrice / 100).toFixed(2) : "";
        input.addEventListener("input", () => { typedPrice = toMinor(input.value); sell.disabled = !ready(); sell.textContent = sellText(); });
        label.append(input); box.append(label);
      }
      if (chosenLabel) box.append(el("p", "dr-scan-sell-hint dr-scan-review-note", `Version: ${chosenLabel}`));
      box.append(conditionRow());
      if (current.picture === "NONE") box.append(el("p", "dr-scan-sell-note", NO_PICTURE));
      const sell = button(sellText(), tap, "dr-scan-primary dr-scan-sell-button");
      sell.dataset.scanSell = "true";
      sell.disabled = busy || !ready();
      box.append(sell, status);
      function ready() { return !missing("finish") && !missing("language") && Number.isInteger(priceMinor()) && priceMinor() >= 100; }
      function sellText() {
        const amount = priceMinor();
        const verb = current.picture === "NONE" ? "Sell when ready" : "Sell";
        return amount ? `${verb} for ${pounds(amount)}` : verb;
      }
    }

    // 13 Dec 2026 (owner's live test, run 9cc1446a): the add succeeded, then the API restarted and the sale step failed,
    // leaving the card added and unsold. A temporary failure (no answer, or a 5xx) is tried once more; a refusal (4xx)
    // is not. If the sale step still fails after the add, "Try again" reuses the same copy (the add is never repeated:
    // the scanner returns the copy it already added) and sells it without the 10 s window again.
    const once = async fn => {
      try { return await fn(); } catch (error) {
        if (error && Number.isInteger(error.status) && error.status < 500) throw error;
        await wait(1500);
        return fn();
      }
    };
    let added = null;

    async function tap(resume = false) {
      const amount = priceMinor();
      if (!amount || busy) return;
      if (resume && added) return sellAdded(amount, true);
      busy = true; undone = false;
      status.textContent = "";                           // a past "Not put on sale." never sits under the new window
      event(ctx, "TAPPED", {price_minor: amount, offer: "SELL"});
      ctx.onState?.("GOING");
      box.replaceChildren();
      const line = el("p", "dr-scan-sell-going", chosenLabel ? `Going on sale: ${chosenLabel} at ${pounds(amount)}`
        : `Going on sale at ${pounds(amount)}`);
      const undo = button("Undo", () => {
        undone = true; busy = false;
        event(ctx, "UNDONE", {price_minor: amount});
        ctx.onState?.("UNDONE");
        status.textContent = "Not put on sale.";
        draw();
      }, "dr-scan-sell-undo");
      undo.dataset.scanSellUndo = "true";
      line.append(" · ", undo);
      box.append(line, status);
      await wait((current.grace_seconds ?? 10) * 1000);
      if (undone) return;
      undo.disabled = true;
      // Check again just before publishing: the silent paid-answer check may have flagged the answer meanwhile.
      const latest = await ask();
      if (undone) return;
      if (latest.offer !== "SELL") {
        busy = false;
        event(ctx, "FAILED", {price_minor: amount, offer: latest.offer === "OFF" ? null : latest.offer});
        ctx.onState?.("CANCELLED");
        box.replaceChildren(el("p", "dr-scan-sell-status", "Not put on sale: check the version, then use Add."));
        return;
      }
      let target = latest.catalogue_id || chosenId;
      try {
        added = await ctx.add(target);
      } catch (error) {
        busy = false;
        event(ctx, "FAILED", {price_minor: amount});
        ctx.onState?.("NOT_LIVE");
        box.replaceChildren(el("p", "dr-scan-sell-status", error?.message || "This card could not be added. Use Add instead."));
        return;
      }
      added.target = target;
      added.createsCard = Boolean(latest.creates_catalogue_card);
      return sellAdded(amount, false);
    }

    // The sale step for a copy already added (the tap, or "Try again" after a failure): never adds again.
    async function sellAdded(amount, resumed) {
      busy = true;
      if (resumed) {
        event(ctx, "TAPPED", {price_minor: amount, offer: "SELL"});
        ctx.onState?.("GOING");
        box.replaceChildren(el("p", "dr-scan-sell-going", `Putting it on sale at ${pounds(amount)}…`), status);
      }
      let target = added.target;
      try {
        // Sell only the exact version shown: read the saved copy back. A finish chosen on the chips is applied with
        // the ordinary finish route; anything else that differs stays added, unsold, with a plain message.
        const copyPath = `/api/v1/owner/inventory/${encodeURIComponent(added.inventory_id)}`;
        // 13 Dec 2026 (owner's live test, run 89417c8d): the copy route answers {item, copies}. Reading its fields at the
        // top level found no catalogue id, so every raw card stopped at "choose the version there": no Sell had ever
        // gone live. The copy is the answer's item.
        const readCopy = async () => (await ctx.request(copyPath, {method: "GET"}))?.item || null;
        let saved = await once(readCopy);
        // A library printing (no catalogue card before the tap): Add made its catalogue card from that very printing,
        // so the card saved is the one shown.
        if (!target && added.createsCard && saved?.catalogue_id) target = added.target = saved.catalogue_id;
        if (String(saved?.catalogue_id) !== String(target) && finish) {
          await once(() => ctx.request(`/api/v1/inventory/${encodeURIComponent(added.inventory_id)}/finish`,
            {method: "POST", body: JSON.stringify({finish})}));
          saved = await once(readCopy);
        }
        if (answer.graded && saved?.condition_review_status !== "VERIFIED_GRADED") {
          // The grader's record did not verify this slab at Add: it stays added, unsold, for Drop Rate to check.
          busy = false;
          event(ctx, "FAILED", {inventory_id: added.inventory_id, price_minor: amount});
          ctx.onState?.("NOT_LIVE");
          box.replaceChildren(el("p", "dr-scan-sell-status",
            "Added to your collection. Drop Rate checks this slab before it goes on sale."));
          return;
        }
        if (String(saved?.catalogue_id) !== String(target)) {
          busy = false;
          event(ctx, "FAILED", {inventory_id: added.inventory_id, price_minor: amount});
          ctx.onState?.("NOT_LIVE");
          box.replaceChildren(el("p", "dr-scan-sell-status",
            // Owner rule (13 Dec): the recognised version is sold, never chosen after the tap. This only fires if the add
            // saved another catalogue card than the one shown (it never should), and then nothing is sold as the wrong one.
            "Added to your collection, not put on sale: it was saved as a different printing from the one shown."));
          return;
        }
        const result = await once(async () => {
          // A retry re-reads the copy first: if the first attempt did reach the server, its version moved on.
          const fresh = saved && saved.__tried ? await readCopy() : saved;
          if (saved) saved.__tried = true;
          if (fresh && fresh.sale_intent === "FOR_SALE" && fresh.store_price_minor === amount) return {state: "QUEUED", item: fresh};
          return ctx.request(`${copyPath}/sell`, {
            method: "POST", body: JSON.stringify({version: Number.isInteger(fresh?.version) ? fresh.version : added.version,
              store_price_minor: amount, condition, origin: "SCAN_SELL"})});
        });
        sold = {inventory_id: added.inventory_id, version: result?.item?.version ?? added.version + 1, amount,
                state: result?.state, reasons: result?.reasons || []};
        if (result?.state === "LIVE") {
          event(ctx, "LIVE", {inventory_id: added.inventory_id, price_minor: amount,
            seconds: ctx.scanStartedAt ? Math.max(0, Math.round((Date.now() - ctx.scanStartedAt) / 1000)) : null});
          ctx.onState?.("LIVE");
        } else {
          ctx.onState?.("NOT_LIVE");
        }
      } catch (error) {
        busy = false;
        event(ctx, "FAILED", {inventory_id: added.inventory_id, price_minor: amount});
        ctx.onState?.("NOT_LIVE");
        // The copy is in the collection: "Try again" sells that same copy (no second add).
        const again = button("Try again", () => tap(true), "dr-scan-primary dr-scan-sell-button");
        again.dataset.scanSellRetry = "true";
        box.replaceChildren(el("p", "dr-scan-sell-status", (error?.message ? error.message + " " : "")
          + "It's in your collection, not on sale yet."), again);
        return;
      }
      busy = false;
      draw();
    }

    function drawSold() {
      const live = sold.state === "LIVE";
      const line = el("p", "dr-scan-sell-done", live ? `On sale at ${pounds(sold.amount)}` + (chosenLabel ? ` (${chosenLabel})` : "")
        : (sold.reasons[0] || "Added to your collection. Not on sale yet."));
      if (live || sold.state === "QUEUED") {
        const stop = button("Stop selling", async () => {
          stop.disabled = true;
          try {
            await ctx.request(`/api/v1/owner/inventory/${encodeURIComponent(sold.inventory_id)}/stop-selling`,
              {method: "POST", body: JSON.stringify({version: sold.version})});
            event(ctx, "STOPPED", {inventory_id: sold.inventory_id, price_minor: sold.amount});
            ctx.onState?.("STOPPED");
            box.replaceChildren(el("p", "dr-scan-sell-done", "Stopped. It stays in your collection."));
          } catch (error) {
            stop.disabled = false;
            status.textContent = error?.message || "Could not stop selling. Try again from your collection.";
          }
        }, "dr-scan-sell-text-button");
        stop.dataset.scanSellStop = "true";
        line.append(" · ", stop);
      }
      box.append(line, status);
    }

    event(ctx, "OFFERED", {price_minor: current ? priceMinor() : sharedPrice(), offer: answer.offer});
    draw();
    return box;
  }

  window.DropRateScanSell = Object.freeze({offer, render, why, CONDITIONS});
})();
