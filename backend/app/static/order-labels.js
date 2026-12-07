"use strict";

/* Postage labels for cards sold on eBay (owner decision 2 Dec 2026).
   A founder buys the label in eBay Seller Hub and adds the file here; the
   seller who posts the card opens it from their sold order and prints it, or
   shows the QR code at the Post Office counter.

   The label shows the buyer's name and address. It is fetched with the
   signed-in user's own session, held only in this tab's memory and never
   written to browser storage or to the browser log. */
(() => {
  const MAX_BYTES = 5000000;
  const TRACKING = /^[A-Za-z0-9 -]{6,40}$/;
  const SERVICES = [
    ["ROYAL_MAIL_TRACKED_48", "Royal Mail Tracked 48"],
    ["ROYAL_MAIL_TRACKED_24", "Royal Mail Tracked 24"],
    ["ROYAL_MAIL_SPECIAL_DELIVERY", "Royal Mail Special Delivery"],
    ["OTHER_TRACKED", "Other tracked service"],
  ];
  const openLinks = new Set();

  (function addStyles() {
    if (document.getElementById("order-labels-styles")) return;
    const link = document.createElement("link");
    link.id = "order-labels-styles";
    link.rel = "stylesheet";
    link.href = "/assets/order-labels.css?v=1";
    document.head.append(link);
  })();

  const node = (name, className, text) => {
    const element = document.createElement(name);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = String(text ?? "");
    return element;
  };
  const button = (className, text) => {
    const element = node("button", className, text);
    element.type = "button";
    return element;
  };
  const dayText = (value) => {
    const date = value ? new Date(`${String(value).slice(0, 10)}T12:00:00Z`) : null;
    return date && !Number.isNaN(date.getTime())
      ? date.toLocaleDateString("en-GB", {weekday: "short", day: "numeric", month: "short", timeZone: "UTC"}) : "";
  };
  const labelPath = (orderItemId) => `/api/v1/fulfilment/to-ship/${encodeURIComponent(orderItemId)}/uploaded-label`;
  const adminPath = (orderItemId) => `/api/v1/fulfilment/admin/${encodeURIComponent(orderItemId)}/label`;

  function forgetLinks() {
    for (const url of openLinks) URL.revokeObjectURL(url);
    openLinks.clear();
  }

  /* The label file itself, as a Blob. Uses the page's own session (both the
     seller hub and Founder HQ keep it in `state.session`). */
  async function fetchLabel(orderItemId) {
    const send = (token) => fetch(labelPath(orderItemId), {
      headers: {Authorization: `Bearer ${token}`}, cache: "no-store",
    });
    let response = await send(state.session.access_token);
    if (response.status === 401 && typeof refreshSession === "function") {
      response = await send(await refreshSession());
    }
    if (!response.ok) {
      let detail = "";
      try { detail = String((await response.json()).detail || ""); } catch (_error) { detail = ""; }
      throw new Error(detail || "The label could not be opened. Try again.");
    }
    return response.blob();
  }

  /* Open the label where a phone can print it or show it at the counter: a
     new tab holding the file itself. The tab is opened during the tap (so it
     is not blocked) and pointed at the file once it has arrived. A plain link
     is always left behind in case the tab was blocked. */
  async function printLabel(orderItemId, trigger, message, links) {
    trigger.disabled = true;
    message.textContent = "Opening the label…";
    links.replaceChildren();
    let tab = null;
    try { tab = window.open("", "_blank"); } catch (_error) { tab = null; }
    try {
      const blob = await fetchLabel(orderItemId);
      const url = URL.createObjectURL(blob);
      openLinks.add(url);
      window.setTimeout(() => { URL.revokeObjectURL(url); openLinks.delete(url); links.replaceChildren(); }, 300000);
      if (tab && !tab.closed) tab.location.replace(url);
      const open = node("a", "order-label-link", "Open label");
      open.href = url;
      open.target = "_blank";
      open.rel = "noopener";
      const save = node("a", "order-label-link", "Download label");
      save.href = url;
      save.download = blob.type === "application/pdf" ? "postage-label.pdf"
        : blob.type === "image/png" ? "postage-label.png" : "postage-label.jpg";
      links.append(open, save);
      message.textContent = tab
        ? "The label is open in a new tab. Print it, or show the QR code at the Post Office."
        : "Tap Open label, then print it or show the QR code at the Post Office.";
    } catch (error) {
      if (tab && !tab.closed) tab.close();
      message.textContent = error?.message ? String(error.message) : "The label could not be opened. Try again.";
    } finally {
      trigger.disabled = false;
    }
  }

  function printControls(orderItemId, className) {
    const wrap = node("div", "order-label-print");
    const trigger = button(className, "Print label");
    const message = node("p", "order-label-message", "");
    message.setAttribute("role", "status");
    const links = node("div", "order-label-links");
    trigger.addEventListener("click", () => printLabel(orderItemId, trigger, message, links));
    wrap.append(trigger, message, links);
    return wrap;
  }

  /* Seller hub: one sold eBay card that is not posted yet. */
  function sellerPanel(entry) {
    const label = entry.label || {};
    const ready = label.state === "READY";
    const panel = node("div", `order-label-panel ${ready ? "is-ready" : "is-waiting"}`);
    panel.append(node("p", "order-label-state", ready ? "Label ready" : "Label on its way"));
    const due = dayText(entry.post_by);
    if (due) {
      panel.append(node("p", entry.post_overdue ? "order-label-deadline is-overdue" : "order-label-deadline",
        `${entry.post_overdue ? "Overdue: post by " : "Post by "}${due}`));
    }
    if (ready) {
      panel.append(node("p", "order-label-help",
        [label.service_label, label.tracking_number ? `Tracking ${label.tracking_number}` : ""]
          .filter(Boolean).join(" · ")));
      if (label.can_print !== false) panel.append(printControls(entry.order_item_id, "order-label-print-button"));
      panel.append(node("p", "order-label-help",
        "Print the label (or show its QR code at the Post Office), post the card, then tap Mark as posted."));
    } else {
      panel.append(node("p", "order-label-help",
        "Drop Rate is getting the postage label for this card. It will appear here, ready to print. You do not need to do anything yet."));
    }
    return panel;
  }

  function fileAsBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || "").split(",", 2)[1] || "");
      reader.onerror = () => reject(new Error("The file could not be read. Choose it again."));
      reader.readAsDataURL(file);
    });
  }

  function field(text, control) {
    const wrap = node("label", "order-label-field");
    wrap.append(node("span", "", text), control);
    return wrap;
  }

  /* Founder HQ: the "Add label" form for one sold eBay card. */
  function openUploadDialog(item, onSaved) {
    document.querySelector("dialog.order-label-dialog")?.remove();
    const dialog = node("dialog", "order-label-dialog");
    const form = node("form", "order-label-form");
    form.noValidate = true;
    const replacing = item.label?.state === "READY";
    form.append(node("h3", "", replacing ? "Replace the postage label" : "Add the postage label"));
    form.append(node("p", "order-label-help",
      `${item.card_name || item.inventory_code || "Card"} · eBay order ${item.order_number || ""}`.trim()));
    form.append(node("p", "order-label-help",
      "Buy the label in eBay Seller Hub, then add the file here. The seller prints it from their sold order."));

    const file = document.createElement("input");
    file.type = "file";
    file.accept = "application/pdf,image/png,image/jpeg,.pdf,.png,.jpg,.jpeg";
    file.name = "label-file";
    const tracking = document.createElement("input");
    tracking.type = "text";
    tracking.name = "label-tracking";
    tracking.maxLength = 40;
    tracking.autocomplete = "off";
    const service = document.createElement("select");
    service.name = "label-service";
    for (const [code, text] of SERVICES) {
      const option = node("option", "", text);
      option.value = code;
      service.append(option);
    }
    const carrier = document.createElement("input");
    carrier.type = "text";
    carrier.name = "label-carrier";
    carrier.maxLength = 60;
    carrier.autocomplete = "off";
    const carrierField = field("Carrier (for example Evri)", carrier);
    carrierField.hidden = true;
    service.addEventListener("change", () => { carrierField.hidden = service.value !== "OTHER_TRACKED"; });

    const message = node("p", "order-label-message", "");
    message.setAttribute("role", "alert");
    const save = node("button", "order-label-save", "Save label");
    save.type = "submit";
    const cancel = button("order-label-cancel", "Cancel");
    const actions = node("div", "order-label-actions");
    actions.append(save, cancel);
    form.append(
      field("Label file (PDF, PNG or JPEG – a picture of the QR code is fine)", file),
      field("Tracking number", tracking),
      field("Postage service", service),
      carrierField, message, actions,
    );
    dialog.append(form);
    document.body.append(dialog);
    const close = () => { if (dialog.open) dialog.close(); dialog.remove(); };
    cancel.addEventListener("click", close);
    dialog.addEventListener("cancel", close);

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const chosen = file.files && file.files[0];
      const number = tracking.value.trim();
      const other = service.value === "OTHER_TRACKED";
      if (!chosen) { message.textContent = "Choose the label file."; return; }
      if (chosen.size > MAX_BYTES) { message.textContent = "Choose a label file up to 5 MB."; return; }
      if (!TRACKING.test(number)) {
        message.textContent = "Enter the tracking number from the label: letters, numbers and spaces only.";
        return;
      }
      if (other && !carrier.value.trim()) { message.textContent = "Enter the carrier for this label."; return; }
      save.disabled = true;
      message.textContent = "Saving…";
      try {
        const body = {file_base64: await fileAsBase64(chosen), tracking_number: number, service: service.value};
        if (other) body.carrier = carrier.value.trim();
        const result = await apiRequest(adminPath(item.order_item_id), {method: "PUT", body: JSON.stringify(body)});
        close();
        onSaved(result);
      } catch (error) {
        message.textContent = error?.message ? String(error.message) : "The label could not be saved. Try again.";
        save.disabled = false;
      }
    });
    if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.setAttribute("open", "");
    return dialog;
  }

  /* Founder HQ: label status and buttons for one row of "Orders & delivery".
     `reload` refreshes the list; `notify(text, kind)` shows the page message. */
  function founderControls(item, reload, notify) {
    const nodes = [];
    if (item.channel !== "EBAY" || !item.label) return nodes;
    const ready = item.label.state === "READY";
    const status = node("div", `order-label-status ${ready ? "is-ready" : "is-waiting"}`,
      ready ? `Label ready · ${[item.label.service_label, item.label.tracking_number].filter(Boolean).join(" · ")}`
        : "No label yet");
    nodes.push(status);
    if (ready && item.label.service_warning) {
      nodes.push(node("div", "order-label-warning", item.label.service_warning));
    }
    if (item.can_add_label) {
      const add = button("ghost-button compact order-label-add", ready ? "Replace label" : "Add label");
      add.addEventListener("click", () => openUploadDialog(item, async (result) => {
        await reload();
        if (result?.service_warning) notify(`Label saved. ${result.service_warning}`, "error");
        else notify(result?.state === "UNCHANGED" ? "That label is already attached."
          : "Label saved. The seller can now print it.", "success");
      }));
      nodes.push(add);
    }
    if (ready) nodes.push(printControls(item.order_item_id, "ghost-button compact order-label-print-button"));
    if (ready && item.can_remove_label) {
      const remove = button("ghost-button compact order-label-remove", "Remove label");
      remove.addEventListener("click", async () => {
        if (!window.confirm("Remove this label? The seller will see “Label on its way” until you add another.")) return;
        remove.disabled = true;
        try {
          await apiRequest(adminPath(item.order_item_id), {method: "DELETE"});
          await reload();
          notify("Label removed.", "success");
        } catch (error) {
          notify(error?.message ? String(error.message) : "The label could not be removed.", "error");
          remove.disabled = false;
        }
      });
      nodes.push(remove);
    }
    return nodes;
  }

  // Signing out, or leaving the page, drops any label still held in memory.
  document.getElementById("owner-logout-button")?.addEventListener("click", forgetLinks, {capture: true});
  document.getElementById("logout-button")?.addEventListener("click", forgetLinks, {capture: true});
  window.addEventListener("pagehide", forgetLinks);

  window.DropRateOrderLabels = {sellerPanel, founderControls, openUploadDialog};
})();
