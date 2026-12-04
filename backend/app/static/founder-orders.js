"use strict";

/* Plan 16 automation: Founder HQ "Orders & delivery" — every seller's sold
   cards with delivery, money and problems, plus the few manual controls the
   automatic jobs still need (mark posted, add tracking, mark delivered, check
   carriers now). Data: GET /api/v1/fulfilment/admin/orders. Never shows buyer
   details. */

const ordersDay = new Intl.DateTimeFormat("en-GB", {day: "numeric", month: "short", timeZone: "Europe/London"});
const ordersTime = new Intl.DateTimeFormat("en-GB", {
  day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "Europe/London",
});
let founderOrdersBound = false;

(function addFounderOrdersStyles() {
  if (document.getElementById("founder-orders-styles")) return;
  const style = document.createElement("style");
  style.id = "founder-orders-styles";
  style.textContent = [
    "#founder-orders-section .orders-stage{font-weight:700;color:var(--text)}",
    "#founder-orders-section .orders-problem{font-weight:700;color:var(--danger)}",
    "#founder-orders-section .muted{font-size:.74rem}",
    "#founder-orders-section details summary{cursor:pointer;color:var(--muted);font-size:.72rem;margin-top:6px}",
    "#founder-orders-section .orders-timeline{margin:6px 0 0;padding-left:18px;font-size:.72rem;color:var(--muted)}",
    "#founder-orders-section select{border:1px solid var(--line);background:#0d1016;color:var(--text);border-radius:9px;padding:9px 10px;font:inherit}",
  ].join("\n");
  document.head.append(style);
})();

function ordersFormatDay(value) {
  if (!value) return "";
  const date = new Date(String(value).length === 10 ? `${value}T12:00:00Z` : value);
  return Number.isNaN(date.getTime()) ? "" : ordersDay.format(date);
}

function ordersFormatTime(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : ordersTime.format(date);
}

function ordersMoney(minor) {
  return new Intl.NumberFormat("en-GB", {style: "currency", currency: "GBP"}).format(Number(minor || 0) / 100);
}

const PROBLEM_LABELS = {
  SHOPIFY_ORDER_PRICE_MISMATCH: "Sold at a different price",
  DELIVERY_PROBLEM: "Delivery problem",
  SELLER_BALANCE_NEGATIVE: "Seller owes money",
  SHOPIFY_ORDER_NOT_RECORDED: "Order not recorded",
};

function ordersLine(text, className = "") {
  const line = document.createElement("div");
  if (className) line.className = className;
  line.textContent = text;
  return line;
}

function ordersTimeline(item) {
  const events = item.timeline || [];
  if (!events.length) return null;
  const details = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = `Tracking history (${events.length})`;
  const list = document.createElement("ol");
  list.className = "orders-timeline";
  for (const event of events) {
    const entry = document.createElement("li");
    entry.textContent = `${ordersFormatTime(event.happened_at)} · ${event.label}`;
    list.append(entry);
  }
  details.append(summary, list);
  return details;
}

function ordersDeliveryCell(item) {
  const cell = document.createElement("td");
  const delivery = item.delivery || {};
  cell.append(ordersLine(delivery.label || "", delivery.problem ? "orders-problem" : "orders-stage"));
  const posting = item.posting || {};
  if (delivery.stage === "DELIVERED" && posting.delivered_at) {
    cell.append(ordersLine(`${ordersFormatDay(posting.delivered_at)} · ${delivery.detail || ""}`, "muted"));
  } else if (delivery.detail) {
    cell.append(ordersLine(delivery.detail, "muted"));
  }
  if (posting.tracking_number) {
    const link = document.createElement(posting.tracking_url ? "a" : "span");
    link.textContent = `${posting.carrier ? `${posting.carrier} ` : ""}${posting.tracking_number}`;
    if (posting.tracking_url) {
      link.href = posting.tracking_url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    }
    const line = document.createElement("div");
    line.className = "muted";
    line.append(link);
    cell.append(line);
  }
  if (item.estimated_delivery_at && delivery.stage !== "DELIVERED") {
    cell.append(ordersLine(`Expected ${ordersFormatDay(item.estimated_delivery_at)}`, "muted"));
  }
  const timeline = ordersTimeline(item);
  if (timeline) cell.append(timeline);
  return cell;
}

function ordersActionButton(label, handler) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "ghost-button compact";
  button.textContent = label;
  button.addEventListener("click", () => handler(button));
  return button;
}

function renderFounderOrders(items) {
  const body = byId("founder-orders-body");
  if (!body) return;
  body.replaceChildren();
  byId("founder-orders-empty").classList.toggle("hidden", items.length > 0);
  for (const item of items) {
    const row = document.createElement("tr");

    const seller = document.createElement("td");
    seller.append(ordersLine(item.seller_name || "Seller"));
    if (item.is_founder_stock) seller.append(ordersLine("Founder stock", "muted"));
    row.append(seller);

    const card = document.createElement("td");
    card.append(ordersLine(item.card_name || item.inventory_code || "Card"));
    card.append(ordersLine([item.inventory_code, item.set_name, item.card_number].filter(Boolean).join(" · "), "muted"));
    row.append(card);

    const sold = document.createElement("td");
    sold.append(ordersLine(`${ordersFormatDay(item.placed_at)} · ${ordersMoney(item.net_sale_minor)}`));
    sold.append(ordersLine(`Order ${item.order_number || ""}`.trim(), "muted"));
    if (!item.posting?.posted_at && item.post_by) {
      sold.append(ordersLine(
        item.post_overdue ? `Overdue – post by was ${ordersFormatDay(item.post_by)}` : `Post by ${ordersFormatDay(item.post_by)}`,
        item.post_overdue ? "orders-problem" : "muted",
      ));
    }
    if (item.who_posts === "DROP_RATE") sold.append(ordersLine("Drop Rate posts this card", "muted"));
    if (item.channel === "EBAY") sold.append(ordersLine("Sold on eBay", "muted"));
    if (item.sales_channel === "WHATNOT") {
      sold.append(ordersLine(item.can_record_whatnot_fee ? "Sold on Whatnot · fee pending" : "Sold on Whatnot",
        item.can_record_whatnot_fee ? "orders-problem" : "muted"));
    }
    row.append(sold);

    row.append(ordersDeliveryCell(item));

    const money = document.createElement("td");
    money.append(ordersLine(item.money?.label || ""));
    row.append(money);

    const problems = document.createElement("td");
    if (item.problems?.length) {
      for (const code of item.problems) problems.append(ordersLine(PROBLEM_LABELS[code] || code, "orders-problem"));
    } else {
      problems.textContent = "None";
    }
    row.append(problems);

    const actions = document.createElement("td");
    const group = document.createElement("div");
    group.className = "topbar-actions";
    if (item.can_mark_posted) group.append(ordersActionButton("Mark posted", (b) => founderMarkPosted(item, b)));
    if (item.can_add_tracking) group.append(ordersActionButton("Add tracking", (b) => founderAddTracking(item, b)));
    if (item.can_mark_delivered) group.append(ordersActionButton("Mark delivered", (b) => founderMarkDelivered(item, b)));
    if (item.can_record_whatnot_fee) group.append(ordersActionButton("Record Whatnot fee", (b) => founderRecordWhatnotFee(item, b)));
    // Sold on eBay: add / print / replace the postage label (order-labels.js).
    if (window.DropRateOrderLabels) {
      group.append(...window.DropRateOrderLabels.founderControls(item, loadFounderOrders,
        (text, kind) => showMessage("founder-orders-message", text, kind)));
    }
    actions.append(group);
    row.append(actions);

    body.append(row);
  }
}

async function loadFounderOrders() {
  if (!byId("founder-orders-section") || !state.session?.access_token) return;
  bindFounderOrders();
  const view = byId("founder-orders-view")?.value || "OPEN";
  try {
    const data = await apiRequest(`/api/v1/fulfilment/admin/orders?view=${encodeURIComponent(view)}&limit=100`);
    renderFounderOrders(data.items || []);
    showMessage("founder-orders-message");
  } catch (error) {
    // Only platform admins can read every seller's orders; hide it for anyone else.
    if (/administrator access required/i.test(String(error?.message || ""))) {
      byId("founder-orders-section").classList.add("hidden");
      return;
    }
    showMessage("founder-orders-message", error.message, "error");
  }
}

async function founderOrdersPost(path, body, button, done) {
  button.disabled = true;
  showMessage("founder-orders-message", "Saving…");
  try {
    await apiRequest(path, {method: "POST", body: JSON.stringify(body)});
    await loadFounderOrders();
    showMessage("founder-orders-message", done, "success");
  } catch (error) {
    showMessage("founder-orders-message", error.message, "error");
    button.disabled = false;
  }
}

function askTracking(optional, item) {
  const value = window.prompt(optional
    ? (item?.channel === "EBAY"
      ? "Tracking number (leave blank to use the number on the label you added):"
      : "Tracking number (leave blank to look it up from the Shopify label):")
    : "Tracking number:");
  if (value === null) return null;
  const tracking = value.trim();
  if (!tracking && !optional) return null;
  return tracking;
}

function founderMarkPosted(item, button) {
  const tracking = askTracking(true, item);
  if (tracking === null) return;
  founderOrdersPost(`/api/v1/fulfilment/admin/${item.order_item_id}/posted`,
    tracking ? {tracking_number: tracking} : {}, button, `${item.inventory_code || "Card"} marked as posted.`);
}

function founderAddTracking(item, button) {
  const tracking = askTracking(false);
  if (!tracking) return;
  founderOrdersPost(`/api/v1/fulfilment/admin/${item.order_item_id}/posted`,
    {tracking_number: tracking}, button, `Tracking added to ${item.inventory_code || "the card"}.`);
}

function founderMarkDelivered(item, button) {
  const today = new Date().toISOString().slice(0, 10);
  const day = window.prompt("Delivered on (YYYY-MM-DD):", today);
  if (day === null) return;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day.trim())) {
    showMessage("founder-orders-message", "Enter the date as YYYY-MM-DD.", "error");
    return;
  }
  const reason = window.prompt("How do you know it arrived? (for example: buyer confirmed by email)");
  if (reason === null) return;
  if (reason.trim().length < 3) {
    showMessage("founder-orders-message", "Add a short reason so the record shows why.", "error");
    return;
  }
  founderOrdersPost(`/api/v1/fulfilment/admin/${item.order_item_id}/delivered`,
    {delivered_on: day.trim(), reason: reason.trim()}, button,
    `${item.inventory_code || "Card"} marked as delivered. The seller's money is released 7 days later.`);
}

// Whatnot's fee is not in the Shopify order: until it is recorded the seller's money is not released.
function founderRecordWhatnotFee(item, button) {
  const value = window.prompt(`Whatnot's total fee for ${item.inventory_code || "this card"} in £ (commission and payment processing):`);
  if (value === null) return;
  const text = value.trim().replace(/^£/, "");
  if (!/^\d+(\.\d{1,2})?$/.test(text) || Number(text) <= 0) {
    showMessage("founder-orders-message", "Enter the fee in pounds, for example 1.25.", "error");
    return;
  }
  const feeMinor = Math.round(Number(text) * 100);
  const note = window.prompt("Where is this figure from? (for example: Whatnot earnings for order 12345)");
  if (note === null) return;
  if (note.trim().length < 3) {
    showMessage("founder-orders-message", "Add where the figure comes from so the record shows it.", "error");
    return;
  }
  founderOrdersPost(`/api/v1/founder/whatnot-shopify/order-items/${item.order_item_id}/fee`,
    {fee_minor: feeMinor, source_note: note.trim()}, button,
    `Whatnot fee recorded for ${item.inventory_code || "the card"}. Its money is released as normal.`);
}

async function founderCheckCarriers() {
  const button = byId("founder-orders-refresh");
  button.disabled = true;
  showMessage("founder-orders-message", "Checking Shopify for tracking updates…");
  try {
    const result = await apiRequest("/api/v1/fulfilment/admin/refresh-deliveries", {method: "POST"});
    await loadFounderOrders();
    const delivered = Number(result?.delivered || 0);
    const updates = Number(result?.status_updates || 0);
    showMessage("founder-orders-message",
      `Checked ${Number(result?.checked || 0)} posted cards: ${updates} tracking updates, ${delivered} newly delivered.`,
      "success");
  } catch (error) {
    showMessage("founder-orders-message", error.message, "error");
  } finally {
    button.disabled = false;
  }
}

function bindFounderOrders() {
  if (founderOrdersBound) return;
  const view = byId("founder-orders-view");
  const refresh = byId("founder-orders-refresh");
  if (!view || !refresh) return;
  founderOrdersBound = true;
  view.addEventListener("change", loadFounderOrders);
  refresh.addEventListener("click", founderCheckCarriers);
}

const previousReloadDashboardForOrders = reloadDashboard;
reloadDashboard = async function (...args) {
  const result = await previousReloadDashboardForOrders(...args);
  await loadFounderOrders();
  return result;
};
