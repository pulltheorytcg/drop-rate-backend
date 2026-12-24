"use strict";

/* Seller Hub postage labels (default OFF on the server).

   The "to ship" list sends a `shopify_label` state for a sold Shopify card
   only while labels are switched on. (`label` on the same item is the eBay
   uploaded label from order-labels.js and is never read here.) Without it this script does nothing at all, so the page is
   exactly what it was. With it, each card gets one clear state:

     Get label  ->  Getting label…  ->  Print label        (or: Problem + what to do)

   "Get label" asks the server once; the server buys at most one label however
   often it is tapped. "Print label" only fetches the document. Buyer details
   are only ever inside that document, never in this page. */
(() => {
  const VALID_ID = /^[0-9a-f-]{36}$/i;
  const POLL_MS = 3000;
  const POLL_LIMIT = 20;
  const boxes = new Map();
  let wizardItem = null;

  const node = (type, className, text) => {
    const result = document.createElement(type);
    if (className) result.className = className;
    if (text !== undefined) result.textContent = String(text ?? "");
    return result;
  };
  const labelPath = (item, suffix = "") =>
    `/api/v1/fulfilment/to-ship/${encodeURIComponent(item.order_item_id)}/label${suffix}`;

  function problemFrom(error) {
    const detail = error && typeof error.detail === "object" ? error.detail : null;
    if (detail && detail.code && detail.message) {
      return {state: "PROBLEM", can_get: detail.code === "SHOPIFY_UNAVAILABLE", can_print: false, reason: detail};
    }
    return null;
  }

  // The request may have reached the server even if the answer was lost, so
  // never say "nothing was bought" from here: ask the server what happened.
  const unreachable = () => ({
    state: "PROBLEM", can_get: false, can_print: false, check_again: true,
    reason: {code: "UNREACHABLE", message: "We could not reach Drop Rate.",
      next_step: "Tap Check again. A label is never bought twice."},
  });

  async function readState(item) {
    try {
      const data = await apiRequest(labelPath(item));
      return data.label;
    } catch (error) {
      return problemFrom(error) || unreachable();
    }
  }

  async function getLabel(item) {
    // A double tap lands here twice before the page redraws: ask the server once.
    if (item.shopify_label?.state === "GETTING") return;
    apply(item, {...(item.shopify_label || {}), state: "GETTING", can_get: false, can_print: false});
    try {
      const data = await apiRequest(labelPath(item), {method: "POST"});
      apply(item, data.label);
    } catch (error) {
      apply(item, problemFrom(error) || await readState(item));
    }
  }

  async function printLabel(item, button, note) {
    // Open the tab inside the tap so pop-up blockers allow it.
    const tab = window.open("", "_blank");
    if (tab) {
      tab.opener = null;
      tab.document.body.textContent = "Fetching your label…";
    }
    button.disabled = true;
    try {
      await apiRequest(labelPath(item));              // also renews the sign-in if it has expired
      const response = await fetch(labelPath(item, "/document"), {
        headers: {Authorization: `Bearer ${state.session.access_token}`},
        cache: "no-store",
      });
      if (!response.ok) throw new Error("label");
      const url = URL.createObjectURL(await response.blob());
      if (tab) {
        tab.location.replace(url);
      } else {
        const link = node("a");
        link.href = url;
        link.download = "drop-rate-label.pdf";
        document.body.append(link);
        link.click();
        link.remove();
      }
      setTimeout(() => URL.revokeObjectURL(url), 120000);
      note.textContent = "Label opened. Print it, stick it on the parcel and post it. Printing again is free.";
    } catch (_error) {
      if (tab) tab.close();
      note.textContent = "The label could not be opened. Try again in a moment.";
    } finally {
      button.disabled = false;
    }
  }

  function addressForm(existing, onSaved) {
    const form = node("form", "owner-label-address");
    form.noValidate = true;
    const fields = [
      ["first_name", "First name", "given-name", 60],
      ["last_name", "Last name", "family-name", 60],
      ["address1", "Address line 1", "address-line1", 120],
      ["address2", "Address line 2 (optional)", "address-line2", 120],
      ["city", "Town or city", "address-level2", 80],
      ["postcode", "Postcode", "postal-code", 10],
    ];
    const inputs = {};
    for (const [name, text, autocomplete, max] of fields) {
      const label = node("label", "", text);
      const input = node("input");
      input.type = "text";
      input.name = name;
      input.maxLength = max;
      input.autocomplete = autocomplete;
      input.required = name !== "address2";
      input.value = String(existing?.[name] || "");
      label.append(input);
      form.append(label);
      inputs[name] = input;
    }
    form.append(node("p", "owner-label-note",
      "UK addresses only. It is printed on the label as the return address and is not shown to anyone else."));
    const save = node("button", "owner-label-button", "Save address");
    save.type = "submit";
    const message = node("p", "owner-label-message", "");
    message.setAttribute("role", "status");
    form.append(save, message);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const body = {};
      for (const [name] of fields) body[name] = inputs[name].value.trim();
      if (fields.some(([name]) => inputs[name].required && !body[name])) {
        message.textContent = "Fill in your name, address, town and postcode.";
        return;
      }
      save.disabled = true;
      message.textContent = "Saving…";
      try {
        const saved = await apiRequest("/api/v1/fulfilment/posting-address", {method: "PUT", body: JSON.stringify(body)});
        await onSaved(saved?.address || body, {save, message});
      } catch (error) {
        const detail = error?.detail;
        message.textContent = Array.isArray(detail) && detail[0]?.msg
          ? String(detail[0].msg).replace(/^Value error, /, "")
          : "Check the address and try again. Use a full UK postcode.";
        save.disabled = false;
      }
    });
    return form;
  }

  async function showAddress(item, box) {
    let existing = null;
    try {
      existing = (await apiRequest("/api/v1/fulfilment/posting-address")).address;
    } catch (_error) { /* start with an empty form */ }
    if (!box.isConnected || box.querySelector(".owner-label-address")) return;
    box.append(addressForm(existing, async () => apply(item, await readState(item))));
  }

  function draw(item, box) {
    const label = item.shopify_label || {};
    box.replaceChildren();
    box.dataset.state = String(label.state || "");
    // While the app's label is the route, the by-hand form stays out of the way.
    const card = box.closest(".owner-dispatch-item");
    if (card) {
      const viaApp = ["GET_LABEL", "GETTING", "PRINT"].includes(label.state) || label.reason?.code === "ADDRESS_MISSING";
      if (viaApp && card.dataset.labelByHand !== "on") card.dataset.labelRoute = "app";
      else delete card.dataset.labelRoute;
    }
    const service = label.service_label ? `${label.service_label} · ` : "";
    const button = node("button", "owner-label-button");
    button.type = "button";
    const note = node("p", "owner-label-note", "");
    note.setAttribute("role", "status");
    if (label.state === "GET_LABEL") {
      button.textContent = "Get label";
      button.addEventListener("click", () => getLabel(item));
      note.textContent = `${service}Drop Rate pays for the label. Tap once, then print it.`;
      const change = node("button", "owner-label-link", "Change posting address");
      change.type = "button";
      change.addEventListener("click", () => { change.remove(); showAddress(item, box); });
      const byHand = node("button", "owner-label-link", "Post without this label");
      byHand.type = "button";
      byHand.addEventListener("click", () => {
        if (!card) return;
        card.dataset.labelByHand = "on";
        delete card.dataset.labelRoute;
        byHand.remove();
      });
      box.append(button, note, change, byHand);
    } else if (label.state === "GETTING") {
      button.textContent = "Getting label…";
      button.disabled = true;
      note.textContent = "This usually takes a few seconds. You can leave this page; the label will be here.";
      box.append(button, note);
      poll(item, box, 0);
    } else if (label.state === "PRINT") {
      button.textContent = "Print label";
      note.textContent = label.tracking_number
        ? `Tracking ${label.tracking_number}. Print the label, stick it on the parcel and post it. `
          + "It is marked as posted for you."
        : "Print the label, stick it on the parcel and post it. It is marked as posted for you.";
      if (label.can_print) {
        button.addEventListener("click", () => printLabel(item, button, note));
        box.append(button, note);
      } else {
        note.textContent = [label.reason?.message, label.reason?.next_step].filter(Boolean).join(" ");
        box.append(node("p", "owner-label-state", "Label bought"), note);
      }
    } else if (label.state === "PROBLEM") {
      box.append(node("p", "owner-label-state is-problem", `Problem: ${label.reason?.message || "Label not available."}`));
      note.textContent = label.reason?.next_step || "";
      box.append(note);
      if (label.reason?.code === "ADDRESS_MISSING") {
        showAddress(item, box);
      } else if (label.check_again) {
        button.textContent = "Check again";
        button.addEventListener("click", async () => {
          button.disabled = true;
          apply(item, await readState(item));
        });
        box.append(button);
      } else if (label.can_get) {
        button.textContent = "Try again";
        button.addEventListener("click", () => getLabel(item));
        box.append(button);
      }
    }
  }

  function poll(item, box, count) {
    if (count >= POLL_LIMIT) {
      apply(item, {...item.shopify_label, state: "PROBLEM", check_again: true,
        reason: {code: "SLOW", message: "The label is taking longer than usual.",
          next_step: "Tap Check again in a minute. A label is never bought twice."}});
      return;
    }
    setTimeout(async () => {
      if (!box.isConnected || item.shopify_label?.state !== "GETTING") return;
      const next = await readState(item);
      if (!box.isConnected || item.shopify_label?.state !== "GETTING") return;
      if (next.state === "GETTING") poll(item, box, count + 1);
      else if (next.check_again) poll(item, box, count + 1);   // a blip: keep waiting quietly
      else apply(item, next);
    }, POLL_MS);
  }

  function apply(item, label) {
    item.shopify_label = label;
    const box = boxes.get(item.order_item_id);
    if (box?.isConnected) draw(item, box);
    if (wizardItem === item) drawWizard(item);
  }

  document.addEventListener("seller-dispatch-item-rendered", (event) => {
    const item = event.detail?.item;
    const card = event.detail?.card;
    if (!item?.shopify_label || item.channel === "EBAY" || !card || !VALID_ID.test(String(item.order_item_id || ""))) return;
    const box = node("div", "owner-label-box");
    boxes.set(item.order_item_id, box);
    // The manual route stays underneath for a label Drop Rate sent by hand.
    const help = card.querySelector(".owner-dispatch-posting-help");
    if (help) help.textContent = "If Drop Rate sent you a label instead, post the card, then tell us here.";
    const posting = card.querySelector(".owner-dispatch-posting");
    if (posting) card.insertBefore(box, posting); else card.append(box);
    draw(item, box);
  });

  /* The "Fulfill" dialog's step 3 button mirrors the same state. */
  function drawWizard(item) {
    const button = document.getElementById("owner-fulfill-print-label");
    const note = document.getElementById("owner-fulfill-label-note");
    if (!button || !note) return;
    const label = item.shopify_label || {};
    const copy = {GET_LABEL: "Get label", GETTING: "Getting label…", PRINT: "Print label", PROBLEM: "Label problem"};
    button.textContent = copy[label.state] || "Print label";
    button.disabled = !(label.state === "GET_LABEL" || (label.state === "PRINT" && label.can_print)
      || (label.state === "PROBLEM" && label.can_get));
    if (label.state === "PROBLEM") {
      note.textContent = [`Problem: ${label.reason?.message || ""}`, label.reason?.next_step].filter(Boolean).join(" ");
    } else if (label.state === "PRINT") {
      note.textContent = "Your label is bought. Print it, stick it on the parcel and post it. Printing again is free.";
    } else if (label.state === "GETTING") {
      note.textContent = "Getting your label. This usually takes a few seconds.";
    } else {
      note.textContent = "Drop Rate pays for the label. Tap once, then print it.";
    }
    if (!button.dataset.labelsBound) {
      button.dataset.labelsBound = "1";
      button.addEventListener("click", () => {
        const current = wizardItem;
        if (!current?.shopify_label) return;
        if (current.shopify_label.state === "PRINT") printLabel(current, button, note);
        else if (current.shopify_label.state === "GET_LABEL" || current.shopify_label.can_get) getLabel(current);
      });
    }
  }

  document.addEventListener("seller-fulfillment-open", (event) => {
    const item = event.detail?.item;
    wizardItem = item?.shopify_label ? item : null;
    // The dialog is created by owner-fulfill-wizard.js in this same event.
    if (wizardItem) Promise.resolve().then(() => { if (wizardItem === item) drawWizard(item); });
  });
  /* The posting address outside an order: asked once at the top of Sell, kept in Profile.
     Both do nothing while labels are switched off (the read is refused). */
  async function readAddress() {
    if (document.body.dataset.postageLabels !== "on") return null;
    try {
      return {address: (await apiRequest("/api/v1/fulfilment/posting-address")).address || null};
    } catch (_error) {
      return null;
    }
  }

  function addressPanel(id, kicker, title, text) {
    const panel = node("section", "owner-panel owner-posting-address");
    panel.id = id;
    const heading = node("div", "owner-panel-heading");
    const inner = node("div");
    inner.append(node("span", "owner-section-kicker", kicker), node("h3", "", title), node("p", "", text));
    heading.append(inner);
    panel.append(heading);
    return panel;
  }

  async function showProfileAddress() {
    const grid = document.querySelector("#owner-view-profile .owner-profile-grid");
    if (!grid) return;
    const found = await readAddress();
    document.getElementById("owner-posting-address-profile")?.remove();
    if (!found) return;
    const panel = addressPanel("owner-posting-address-profile", "Selling", "Posting address",
      "The UK address you post sold cards from. It is printed on postage labels as the return address.");
    panel.append(addressForm(found.address, async (_saved, {save, message}) => {
      save.disabled = false;
      message.textContent = "Saved.";
    }));
    grid.append(panel);
  }

  async function showSellAddressPrompt() {
    const sales = document.getElementById("owner-view-sales");
    if (!sales) return;
    const found = await readAddress();
    document.getElementById("owner-posting-address-prompt")?.remove();
    if (!found || found.address) return;
    const panel = addressPanel("owner-posting-address-prompt", "Before your first sale", "Add the address you post from",
      "Do this once and your postage labels are ready with one tap when a card sells.");
    panel.append(addressForm(null, async () => {
      panel.remove();
      document.getElementById("owner-dispatch-refresh")?.click();
    }));
    sales.prepend(panel);
  }

  document.addEventListener("owner-view-changed", (event) => {
    if (event.detail?.view !== "sales") { wizardItem = null; boxes.clear(); }
    if (event.detail?.view === "sales") showSellAddressPrompt();
    if (event.detail?.view === "profile") showProfileAddress();
  });
})();
