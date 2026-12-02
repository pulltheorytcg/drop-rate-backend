"use strict";

/* Founder HQ "Postage labels": every label bought in the app with its cost,
   the labels still to get for cards Drop Rate posts, and the few controls
   Shopify's API does not offer (record the cost from the Shopify bill, record
   a void made in Shopify admin, close an unclear purchase).
   Data: GET /api/v1/fulfilment/admin/labels. Never shows buyer details.
   The section stays hidden while labels are off and nothing has been bought. */

const labelsMoney = (minor) =>
  new Intl.NumberFormat("en-GB", {style: "currency", currency: "GBP"}).format(Number(minor || 0) / 100);
const labelsDay = new Intl.DateTimeFormat("en-GB", {
  day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "Europe/London",
});
const LABEL_STATUS_TEXT = {
  RESERVED: "Getting label", SUBMITTED: "Getting label", PURCHASED: "Bought", FAILED: "Not bought",
  UNKNOWN: "Unclear - check Shopify", VOIDED: "Voided",
};

function labelsEl(type, text, className) {
  const element = document.createElement(type);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = String(text ?? "");
  return element;
}

function ensureFounderLabelsSection() {
  let section = document.getElementById("founder-labels-section");
  if (section) return section;
  const anchor = document.getElementById("founder-orders-section");
  if (!anchor) return null;
  section = labelsEl("section", undefined, "finance-settlement-section hidden");
  section.id = "founder-labels-section";
  const heading = labelsEl("div", undefined, "page-heading");
  const titles = labelsEl("div");
  titles.append(labelsEl("p", "Drop Rate pays", "eyebrow"), labelsEl("h3", "Postage labels"));
  const summary = labelsEl("p", "", "muted");
  summary.id = "founder-labels-summary";
  titles.append(summary);
  heading.append(titles);
  const message = labelsEl("div", "", "message panel-message");
  message.id = "founder-labels-message";
  message.setAttribute("role", "status");
  const waiting = labelsEl("div");
  waiting.id = "founder-labels-waiting";
  const wrap = labelsEl("div", undefined, "table-wrap");
  const table = labelsEl("table");
  const head = labelsEl("thead");
  const row = labelsEl("tr");
  for (const title of ["Order", "Seller", "Service", "Status", "Tracking", "Cost", ""]) row.append(labelsEl("th", title));
  head.append(row);
  const body = labelsEl("tbody");
  body.id = "founder-labels-body";
  table.append(head, body);
  wrap.append(table);
  section.append(heading, message, waiting, wrap);
  anchor.after(section);
  return section;
}

function labelsSay(text) {
  const message = document.getElementById("founder-labels-message");
  if (message) message.textContent = text || "";
}

async function labelsPost(path, body, button, done) {
  if (button) button.disabled = true;
  labelsSay("Saving…");
  try {
    await apiRequest(path, {method: "POST", body: JSON.stringify(body)});
    await loadFounderLabels();
    labelsSay(done);
  } catch (error) {
    const detail = error?.detail;
    labelsSay(typeof detail === "string" ? detail : (detail?.message || error?.message || "Could not save."));
    if (button) button.disabled = false;
  }
}

function labelsButton(text, handler) {
  const button = labelsEl("button", text, "ghost-button compact");
  button.type = "button";
  button.addEventListener("click", () => handler(button));
  return button;
}

function labelsRecordCost(item, button) {
  const typed = window.prompt(
    `What did Shopify charge for this ${item.service_label} label (order ${item.order_number || ""})?\n`
    + "Enter pounds and pence from the Shopify bill, for example 3.45");
  if (typed === null) return;
  const match = /^\s*£?\s*(\d{1,3})(?:\.(\d{2}))?\s*$/.exec(typed);
  const pence = match ? Number(match[1]) * 100 + Number(match[2] || 0) : 0;
  if (!pence) { labelsSay("Enter the cost as pounds and pence, for example 3.45."); return; }
  labelsPost(`/api/v1/fulfilment/admin/labels/${encodeURIComponent(item.id)}/cost`, {amount_minor: pence}, button,
    `Cost ${labelsMoney(pence)} recorded against Drop Rate.`);
}

function labelsVoid(item, button) {
  const reason = window.prompt(
    "First void this label in Shopify admin (open the order, then Void label).\n"
    + "Then say why it was voided:");
  if (reason === null || reason.trim().length < 3) return;
  const path = `/api/v1/fulfilment/admin/labels/${encodeURIComponent(item.id)}/void`;
  const done = "Void recorded and the cost reversed.";
  button.disabled = true;
  labelsSay("Checking Shopify…");
  apiRequest(path, {method: "POST", body: JSON.stringify({reason: reason.trim()})})
    .then(async () => { await loadFounderLabels(); labelsSay(done); })
    .catch((error) => {
      const detail = typeof error?.detail === "string" ? error.detail : (error?.message || "Could not record the void.");
      button.disabled = false;
      // Shopify no longer lists the label at all: the founder confirms it was voided there.
      if (/does not list this label/i.test(detail)
          && window.confirm("Shopify no longer lists this label. Have you voided it in Shopify admin?")) {
        labelsPost(path, {reason: reason.trim(), confirm_not_in_shopify: true}, button, done);
        return;
      }
      labelsSay(detail);
    });
}

function labelsResolve(item, button) {
  const reason = window.prompt(
    "Open this order in Shopify admin and check whether a label was bought.\n"
    + "Only if NO label was bought, say what you checked. The seller can then try again:");
  if (reason === null || reason.trim().length < 3) return;
  // The app reads Shopify first: if Shopify has the label it is kept as bought instead.
  button.disabled = true;
  labelsSay("Checking Shopify…");
  apiRequest(`/api/v1/fulfilment/admin/labels/${encodeURIComponent(item.id)}/resolve`,
    {method: "POST", body: JSON.stringify({outcome: "NOT_BOUGHT", reason: reason.trim()})})
    .then(async (result) => {
      await loadFounderLabels();
      labelsSay(result?.adopted_from_shopify
        ? "Shopify shows a label was bought, so it is kept as bought. The seller can print it."
        : "Shopify shows no label: marked as not bought.");
    })
    .catch((error) => {
      const detail = error?.detail;
      labelsSay(typeof detail === "string" ? detail : (detail?.message || error?.message || "Could not save."));
      button.disabled = false;
    });
}

async function labelsGet(line, button) {
  button.disabled = true;
  labelsSay("Getting label…");
  try {
    await apiRequest(`/api/v1/fulfilment/to-ship/${encodeURIComponent(line.order_item_id)}/label`, {method: "POST"});
    await loadFounderLabels();
    labelsSay("");
  } catch (error) {
    const detail = error?.detail;
    labelsSay(detail?.message ? `${detail.message} ${detail.next_step || ""}` : (error?.message || "Could not get the label."));
    button.disabled = false;
  }
}

async function labelsPrint(line, button) {
  const tab = window.open("", "_blank");
  if (tab) { tab.opener = null; tab.document.body.textContent = "Fetching the label…"; }
  button.disabled = true;
  try {
    const path = `/api/v1/fulfilment/to-ship/${encodeURIComponent(line.order_item_id)}/label`;
    await apiRequest(path);
    const response = await fetch(`${path}/document`, {
      headers: {Authorization: `Bearer ${state.session.access_token}`}, cache: "no-store",
    });
    if (!response.ok) throw new Error("label");
    const url = URL.createObjectURL(await response.blob());
    if (tab) tab.location.replace(url); else window.location.assign(url);
    setTimeout(() => URL.revokeObjectURL(url), 120000);
    labelsSay("");
  } catch (_error) {
    if (tab) tab.close();
    labelsSay("The label could not be opened. Try again in a moment.");
  } finally {
    button.disabled = false;
  }
}

function renderFounderLabels(data) {
  const section = ensureFounderLabelsSection();
  if (!section) return;
  const items = data.items || [];
  const waiting = data.waiting || [];
  // Off and never used: show nothing, exactly as before labels existed.
  section.classList.toggle("hidden", !data.enabled && !items.length);
  const summary = document.getElementById("founder-labels-summary");
  const totals = data.totals || {};
  const today = data.today || {};
  summary.textContent = [
    data.enabled ? "Labels in the app are ON." : "Labels in the app are OFF.",
    `${totals.bought || 0} bought, ${labelsMoney(totals.net_cost_minor || 0)} recorded cost.`,
    totals.cost_missing ? `${totals.cost_missing} still need their cost from the Shopify bill.` : "",
    totals.unclear ? `${totals.unclear} unclear - check Shopify.` : "",
    data.enabled ? `Today: ${today.labels || 0} of ${today.max_labels || 0} labels, `
      + `${labelsMoney(today.spend_minor || 0)} of ${labelsMoney(today.max_spend_minor || 0)}.` : "",
  ].filter(Boolean).join(" ");

  const waitingBox = document.getElementById("founder-labels-waiting");
  waitingBox.replaceChildren();
  if (waiting.length) {
    waitingBox.append(labelsEl("h4", "Cards Drop Rate posts"));
    for (const line of waiting) {
      const row = labelsEl("p", `${line.order_number || "Order"} · ${line.seller} · ${line.card_name} `, "muted");
      const label = line.label || {};
      if (label.state === "GET_LABEL" || (label.state === "PROBLEM" && label.can_get)) {
        row.append(labelsButton(label.state === "PROBLEM" ? "Try again" : "Get label", (button) => labelsGet(line, button)));
      } else if (label.state === "PRINT" && label.can_print) {
        row.append(labelsButton("Print label", (button) => labelsPrint(line, button)));
      } else if (label.state === "GETTING") {
        row.append(labelsEl("span", "Getting label…"));
      }
      if (label.state === "PROBLEM") row.append(labelsEl("span", ` Problem: ${label.reason?.message || ""}`, "orders-problem"));
      waitingBox.append(row);
    }
  }

  const body = document.getElementById("founder-labels-body");
  body.replaceChildren();
  for (const item of items) {
    const row = labelsEl("tr");
    const status = labelsEl("td", LABEL_STATUS_TEXT[item.status] || item.status);
    if (item.status === "UNKNOWN" || item.status === "FAILED") status.className = "orders-problem";
    if (item.failure_code) status.append(labelsEl("div", String(item.failure_code).replaceAll("_", " ").toLowerCase(), "muted"));
    if (item.void_reason) status.append(labelsEl("div", item.void_reason, "muted"));
    const cost = labelsEl("td");
    if (item.cost_recorded) {
      cost.textContent = labelsMoney(item.charged_minor);
      if (item.status === "VOIDED") cost.append(labelsEl("div", "reversed", "muted"));
      if (Number(item.charged_minor) > Number(item.price_ceiling_minor)) cost.append(labelsEl("div", "above estimate", "orders-problem"));
    } else if (item.status === "PURCHASED" || item.status === "VOIDED") {
      cost.textContent = "Not recorded";
      cost.append(labelsEl("div", `estimate ${labelsMoney(item.price_ceiling_minor)}`, "muted"));
    } else {
      cost.textContent = "—";
    }
    const actions = labelsEl("td");
    if (item.can_record_cost) actions.append(labelsButton("Record cost", (button) => labelsRecordCost(item, button)));
    if (item.can_void) actions.append(labelsButton("Record void", (button) => labelsVoid(item, button)));
    if (item.can_resolve) actions.append(labelsButton("Not bought", (button) => labelsResolve(item, button)));
    const order = labelsEl("td", item.order_number || "");
    order.append(labelsEl("div", item.reserved_at ? labelsDay.format(new Date(item.reserved_at)) : "", "muted"));
    row.append(
      order,
      labelsEl("td", item.who_posts === "DROP_RATE" ? `${item.seller} (Drop Rate posts)` : item.seller),
      labelsEl("td", item.service_label),
      status,
      labelsEl("td", item.tracking_number || ""),
      cost,
      actions,
    );
    body.append(row);
  }
}

async function loadFounderLabels() {
  if (!document.getElementById("founder-orders-section") || !state.session?.access_token) return;
  try {
    renderFounderLabels(await apiRequest("/api/v1/fulfilment/admin/labels?limit=100"));
  } catch (_error) {
    // Not a platform admin, or the list is unavailable: keep the section hidden.
    document.getElementById("founder-labels-section")?.classList.add("hidden");
  }
}

const previousReloadDashboardForLabels = reloadDashboard;
reloadDashboard = async function (...args) {
  const result = await previousReloadDashboardForLabels(...args);
  await loadFounderLabels();
  return result;
};
