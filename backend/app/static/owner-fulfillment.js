"use strict";

/* Seller Hub Sales → To ship. Every row is a physical owner allocation, not
   the entire Shopify order. Never fetch buyer addresses or imply that a
   carrier label or tracking has been created.

   Wording (cut list 14 Dec 2026, item 2): a seller sees one plain sentence per
   order saying what happened and what to do, and never an internal code. The
   technical reasons and the Shopify checks are shown to founders only. */
(() => {
  const ids = {
    panel: "owner-dispatch-review",
    total: "owner-dispatch-count",
    list: "owner-dispatch-list",
    status: "owner-dispatch-message",
    previous: "owner-dispatch-prev",
    next: "owner-dispatch-next",
    page: "owner-dispatch-page",
    refresh: "owner-dispatch-refresh",
    verifyShopify: "owner-dispatch-shopify-check",
    shopifyStatus: "owner-dispatch-shopify-status",
  };
  // Founders only: one technical line per reason code.
  const reasonLabels = {
    ORDER_REFUND_REVIEW_REQUIRED: "Refund review needed",
    PHYSICAL_INVENTORY_STATE_MISMATCH: "Physical inventory requires review",
    SHOPIFY_ALLOCATION_INCOMPLETE: "Shopify item allocation requires review",
    PHYSICAL_SHIPPER_UNVERIFIED: "Sender / custody not verified",
    CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED: "Label and tracking connection pending",
    SHOPIFY_ORDER_CANCELLED: "Shopify cancelled this order",
    SHOPIFY_ORDER_PAYMENT_NOT_VERIFIED: "Shopify payment is not verified",
    SHOPIFY_ORDER_ALREADY_FULFILLED: "Already fulfilled on Shopify",
    SHOPIFY_LINE_ITEMS_TRUNCATED: "Shopify order details require further review",
    SHOPIFY_FULFILMENT_ORDERS_TRUNCATED: "Shopify fulfilment list requires review",
    LOCAL_OWNER_ALLOCATION_MISMATCH: "Owner's physical allocation mismatch",
    FULFILMENT_ORDER_NOT_UNIQUE: "Shopify fulfilment needs manual review",
    FULFILMENT_ORDER_WRONG_ORDER: "Shopify order reference mismatch",
    FULFILMENT_ORDER_NOT_OPEN: "Shopify fulfilment no longer open",
    FULFILMENT_SHIPPING_ORIGIN_OR_DESTINATION_MISSING: "Shipping origin or destination incomplete",
    FULFILMENT_LINES_TRUNCATED: "Shopify fulfilment line count requires review",
    FULFILMENT_NON_SHIPPING_OR_INVALID_QUANTITY: "Fulfilment quantities require review",
    FULFILMENT_ALREADY_DISPATCHED_OR_RESERVED: "Already dispatched or reserved on Shopify",
    FULFILMENT_MIXED_OWNER_OR_QUANTITY_SPLIT_REQUIRED: "Separate seller parcels need a Shopify fulfilment split",
    INTERNATIONAL_CUSTOMS_AND_INSURANCE_REVIEW: "Customs and insurance review required",
    SHOPIFY_LABEL_QUOTE_AND_PURCHASE_JOURNAL_PENDING: "Carrier cost approval and duplicate-purchase protection pending",
    LOCAL_PARTIAL_REFUND_REVIEW_REQUIRED: "Refund requires manual review",
  };
  /* Reasons that are true of every order while Drop Rate arranges the postage
     label itself. They ask nothing of the seller, so the seller is not told. */
  const standingReasons = new Set([
    "PHYSICAL_SHIPPER_UNVERIFIED",
    "CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED",
    "SHOPIFY_LABEL_QUOTE_AND_PURCHASE_JOURNAL_PENDING",
  ]);
  // Sellers: the first group that matches gives the one sentence shown.
  const sellerSentences = [
    [["ORDER_REFUND_REVIEW_REQUIRED", "SHOPIFY_ORDER_CANCELLED", "LOCAL_PARTIAL_REFUND_REVIEW_REQUIRED"],
      "This order has been cancelled or refunded. Do not post the card. If you have already posted it, contact Drop Rate."],
    [["SHOPIFY_ORDER_ALREADY_FULFILLED", "FULFILMENT_ORDER_NOT_OPEN", "FULFILMENT_ALREADY_DISPATCHED_OR_RESERVED"],
      "This order is already marked as sent. If you have not posted the card, contact Drop Rate."],
    [["SHOPIFY_ORDER_PAYMENT_NOT_VERIFIED"],
      "The buyer's payment has not gone through yet. Do not post the card until this message has gone."],
    [["INTERNATIONAL_CUSTOMS_AND_INSURANCE_REVIEW"],
      "This order is going abroad and Drop Rate has to check customs first. Do not post the card until Drop Rate sends you the label."],
    [["SHOPIFY_CHECK_UNAVAILABLE"],
      "We could not check this order just now. Close this and try again in a few minutes."],
  ];
  const sellerHold = "Drop Rate needs to check this order first. Do not post the card yet. If this message is still here tomorrow, contact Drop Rate.";

  /* `state` is the owner portal's shared top-level object (owner-portal.js).
     The same founder test the server uses (access_control.is_founder ->
     business_allowed from /api/v1/access/me), as in owner-quick-sell.js. */
  const isFounder = () => typeof state !== "undefined" && state?.access?.business_allowed === true;

  // One plain sentence for a seller, or "" when nothing is wrong with the order.
  function sellerSentence(codes) {
    const real = (Array.isArray(codes) ? codes : []).filter((code) => !standingReasons.has(code));
    if (!real.length) return "";
    for (const [group, sentence] of sellerSentences) {
      if (real.some((code) => group.includes(code))) return sentence;
    }
    return sellerHold;
  }
  const founderLabels = (codes) => (Array.isArray(codes) ? codes : [])
    .map((code) => reasonLabels[code] || `Dispatch verification required (${code})`);
  window.DropRateOrderProblems = {sellerSentence, isFounder};

  function showFounderTools() {
    const founder = isFounder();
    element(ids.verifyShopify)?.classList.toggle("hidden", !founder);
    element(ids.shopifyStatus)?.classList.toggle("hidden", !founder);
    return founder;
  }
  const page = {offset: 0, limit: 25, total: 0};
  let authenticated = false;
  let generation = 0;

  const element = (id) => document.getElementById(id);
  const visible = () => {
    const panel = document.getElementById("owner-view-sales");
    return authenticated && panel && !panel.classList.contains("hidden");
  };
  const clear = (node) => { if (node) node.replaceChildren(); };
  const itemText = (node, value) => { node.textContent = String(value ?? ""); return node; };
  const tag = (name, className, value) => {
    const node = document.createElement(name);
    if (className) node.className = className;
    return itemText(node, value);
  };
  const currency = (minor) => new Intl.NumberFormat("en-GB", {
    style: "currency", currency: "GBP",
  }).format((Number(minor) || 0) / 100);
  const heading = (entry) => {
    const value = [entry.card_name, entry.card_number ? "#" + entry.card_number : ""]
      .filter(Boolean).join(" ");
    return value || entry.inventory_code || "Physical item";
  };

  const day = (value) => {
    const parsed = value ? new Date(value) : null;
    return parsed && !Number.isNaN(parsed.getTime())
      ? parsed.toLocaleDateString("en-GB", {day: "numeric", month: "short"}) : "";
  };
  const TRACKING = /^[A-Za-z0-9 -]{6,40}$/;

  /* Plan 16 WP-C1 (owner option b): Drop Rate buys the postage label in Shopify
     and sends it to the seller. The seller posts the card and confirms here.
     Shows only this seller's own posting record; never buyer details. */
  function renderPosting(entry, card) {
    const posting = entry.posting || {};
    const box = document.createElement("div");
    box.className = "owner-dispatch-posting";
    if (posting.posted_at) {
      const line = tag("p", "owner-dispatch-posted", `Posted ${day(posting.posted_at)}`);
      if (posting.tracking_number) {
        line.append(document.createTextNode(" · Tracking "));
        const url = String(posting.tracking_url || "");
        if (url.startsWith("https://")) {
          const link = tag("a", "", posting.tracking_number);
          link.href = url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          line.append(link);
        } else {
          line.append(document.createTextNode(String(posting.tracking_number)));
        }
      }
      box.append(line);
      renderDelivery(entry, box);
    } else if (entry.who_posts === "DROP_RATE") {
      box.append(tag("p", "owner-dispatch-posted", "Drop Rate posts this card for you."));
    } else if (entry.channel === "EBAY" && window.DropRateOrderLabels) {
      // Sold on eBay: "Label ready / Print label" or "Label on its way" (order-labels.js).
      box.append(window.DropRateOrderLabels.sellerPanel(entry));
    } else if (entry.can_mark_posted) {
      // Owner rules 29 Nov 2026: post within 2 working days; tracked always;
      // Special Delivery over £75 (both decided server side).
      const due = entry.post_by ? new Date(`${entry.post_by}T12:00:00Z`) : null;
      const dueText = due && !Number.isNaN(due.getTime())
        ? due.toLocaleDateString("en-GB", {weekday: "short", day: "numeric", month: "short"}) : "";
      if (dueText) {
        box.append(tag("p", entry.post_overdue ? "owner-dispatch-deadline is-overdue" : "owner-dispatch-deadline",
          `${entry.post_overdue ? "Overdue: post by " : "Post by "}${dueText}`
            + (entry.postage_service_label ? ` · ${entry.postage_service_label}` : "")));
      }
      box.append(tag("p", "owner-dispatch-posting-help",
        entry.untracked_postage && entry.posting_instruction ? entry.posting_instruction
          : "Drop Rate emails you the postage label. Post the card, then tell us here."));
    }
    if (entry.can_mark_posted || entry.can_add_tracking) {
      const form = document.createElement("form");
      form.className = "owner-dispatch-posting-form";
      const input = document.createElement("input");
      input.type = "text";
      input.inputMode = "text";
      input.autocomplete = "off";
      input.maxLength = 40;
      input.placeholder = "Tracking number (optional)";
      input.setAttribute("aria-label", "Tracking number");
      // An eBay label already carries its tracking number.
      if (entry.channel === "EBAY" && entry.label?.state === "READY") input.hidden = true;
      // The buyer chose untracked postage (decided server side): there is no number to enter.
      if (entry.untracked_postage) input.hidden = true;
      const submit = tag("button", "owner-dispatch-mark-posted",
        entry.can_mark_posted ? "Mark as posted" : "Add tracking");
      submit.type = "submit";
      const message = tag("p", "owner-dispatch-posting-message", "");
      form.append(input, submit, message);
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!visible()) return;
        const tracking = input.value.trim();
        if (!entry.can_mark_posted && !tracking) {
          itemText(message, "Enter the tracking number from the label.");
          return;
        }
        if (tracking && !TRACKING.test(tracking)) {
          itemText(message, "Check the tracking number: letters, numbers and spaces only.");
          return;
        }
        const sequence = generation;
        submit.disabled = true;
        itemText(message, "Saving…");
        try {
          await apiRequest(`/api/v1/fulfilment/to-ship/${encodeURIComponent(entry.order_item_id)}/posted`, {
            method: "POST",
            body: JSON.stringify(tracking ? {tracking_number: tracking} : {}),
          });
          if (sequence !== generation || !visible()) return;
          refresh();
        } catch (error) {
          if (sequence !== generation || !visible() || !card.isConnected) return;
          itemText(message, error?.message ? String(error.message) : "Could not save. Try again.");
          submit.disabled = false;
        }
      });
      box.append(form);
    }
    // Plan 16 automation: where the seller's money for this card is.
    if (entry.money?.label) {
      box.append(tag("p", `owner-dispatch-money is-${String(entry.money.stage || "").toLowerCase()}`,
        `Your money: ${entry.money.label}`));
    }
    if (box.childNodes.length) card.append(box);
  }

  /* Plan 16 automation: delivery updates come from the Shopify label on their
     own (checked every 15 minutes). One plain stage, the expected date, and
     the carrier's scans (status and time only, never addresses). */
  function renderDelivery(entry, box) {
    const delivery = entry.delivery || {};
    const posting = entry.posting || {};
    let text = delivery.label || (posting.delivered_at ? "Delivered" : "Waiting for delivery");
    if (posting.delivered_at) {
      text = `Delivered ${day(posting.delivered_at)}${delivery.detail ? ` (${delivery.detail})` : ""}`;
    } else if (entry.estimated_delivery_at) {
      text += ` · expected ${day(entry.estimated_delivery_at)}`;
    }
    box.append(tag("p", delivery.problem ? "owner-dispatch-delivery is-problem" : "owner-dispatch-delivery", text));
    if ((delivery.problem || (entry.untracked_postage && !posting.delivered_at)) && delivery.detail) {
      box.append(tag("p", "owner-dispatch-posting-help", delivery.detail));
    }
    const events = Array.isArray(entry.timeline) ? entry.timeline : [];
    if (events.length) {
      const details = document.createElement("details");
      details.className = "owner-dispatch-timeline";
      details.append(tag("summary", "", `Tracking history (${events.length})`));
      const list = document.createElement("ol");
      for (const event of events) {
        const when = event.happened_at ? new Date(event.happened_at) : null;
        const whenText = when && !Number.isNaN(when.getTime())
          ? when.toLocaleString("en-GB", {day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"}) : "";
        list.append(tag("li", "", `${whenText} · ${event.label || event.status || ""}`));
      }
      details.append(list);
      box.append(details);
    }
  }

  function renderPagination() {
    const start = page.total ? page.offset + 1 : 0;
    const end = Math.min(page.offset + page.limit, page.total);
    itemText(element(ids.page), page.total ? `${start}–${end} of ${page.total} items` : "0 items");
    element(ids.previous).disabled = page.offset === 0;
    element(ids.next).disabled = page.offset + page.limit >= page.total;
  }

  function renderResult(result) {
    const rows = Array.isArray(result.items) ? result.items : [];
    const list = element(ids.list);
    clear(list);
    page.total = Math.max(0, Number(result.total || 0));
    const unavailable = [
      result.capabilities?.carrier_label_purchase,
      result.capabilities?.dispatch_confirmation,
      result.capabilities?.shopify_tracking_sync,
    ].some((enabled) => enabled !== false);
    const founder = showFounderTools();
    // Never display a fake operational control if the backend contract changed.
    if (unavailable) {
      itemText(element(ids.status), "Posting has changed. Contact Drop Rate before you post anything.");
      renderPagination();
      return;
    }
    // The heading counts what is still to post, not every paid order (owner, 24 Dec).
    const toPost = Number.isInteger(result.to_post) && result.to_post >= 0 ? Math.min(result.to_post, page.total) : page.total;
    itemText(element(ids.total), String(toPost));
    // Posted orders move out of the way into one closed group below.
    let postedGroup = null;
    const postedList = () => {
      if (!postedGroup) {
        postedGroup = document.createElement("details");
        postedGroup.className = "owner-dispatch-posted-group";
        const count = page.total - toPost;
        postedGroup.append(tag("summary", "", `Posted · ${count} ${count === 1 ? "order" : "orders"}`));
      }
      return postedGroup;
    };
    if (!rows.length) {
      list.append(tag("p", "owner-dispatch-empty", "No orders to post right now."));
      itemText(element(ids.status), "When one of your cards sells, it appears here.");
      renderPagination();
      return;
    }
    itemText(element(ids.status), toPost ? "Each sold card below says what to do next." : "Nothing to post right now.");
    for (const entry of rows) {
      const card = document.createElement("article");
      card.className = "owner-dispatch-item";
      if (entry.inventory_id) card.dataset.inventoryId = String(entry.inventory_id);
      const head = document.createElement("div");
      head.className = "owner-dispatch-item-head";
      const ebay = entry.channel === "EBAY";
      // The Shopify set-up reasons and checks below do not apply to eBay sales.
      const reasons = !ebay && Array.isArray(entry.blockers) ? entry.blockers : [];
      const problem = sellerSentence(reasons);
      head.append(
        tag("strong", "", ebay ? `eBay order ${entry.order_number || ""}`.trim() : (entry.order_number || "Order")),
        tag("span", "owner-dispatch-pill", ebay ? "Sold on eBay"
          : problem ? "On hold"
            : entry.posting?.posted_at ? "Posted"
              : entry.who_posts === "DROP_RATE" ? "Drop Rate posts" : "To post")
      );
      card.append(head);
      card.append(tag("div", "owner-dispatch-product", heading(entry)));
      card.append(tag("div", "owner-dispatch-meta",
        [entry.inventory_code, entry.set_name, currency(entry.net_sale_minor)]
          .filter(Boolean).join(" · ")));
      if (problem) card.append(tag("p", "owner-dispatch-problem", problem));
      if (founder && reasons.length) {
        const detail = document.createElement("ul");
        detail.className = "owner-dispatch-blockers";
        for (const label of founderLabels(reasons)) detail.append(tag("li", "", label));
        card.append(detail);
      }
      renderPosting(entry, card);

      // This is a real Shopify read-only check. No "Buy" or "Dispatch"
      // affordance may be shown before a separately approved cost-backed
      // purchase journal and physical-custody verification exist.
      if (!ebay && /^[0-9a-f-]{36}$/i.test(String(entry.order_item_id || ""))) {
        // Founders only: the live Shopify check answers in technical reasons.
        const button = tag("button", "owner-dispatch-remote-check", "Check Shopify");
        button.type = "button";
        const remote = tag("p", "owner-dispatch-remote-status", "");
        button.addEventListener("click", async () => {
          if (!visible()) return;
          const sequence = generation;
          button.disabled = true;
          itemText(remote, "Checking this exact order and remaining Shopify fulfilment quantity…");
          try {
            const data = await apiRequest(
              `/api/v1/fulfilment/to-ship/${encodeURIComponent(entry.order_item_id)}/shopify`
            );
            if (sequence !== generation || !visible() || !card.isConnected) return;
            const detailReasons = Array.isArray(data.blockers) ? data.blockers : [];
            const summaries = founderLabels(detailReasons);
            itemText(remote,
              data.shopify_connected === true
                ? `Shopify checked · ${summaries.join(" · ") || "Review required"} · No label purchased`
                : "Shopify could not be verified. No label purchased."
            );
          } catch (_error) {
            if (sequence !== generation || !visible() || !card.isConnected) return;
            itemText(remote, "Shopify verification unavailable. No label purchased.");
          } finally {
            button.disabled = false;
          }
        });
        const fulfillButton = tag("button", "owner-dispatch-fulfill", "Fulfill");
        fulfillButton.type = "button";
        fulfillButton.addEventListener("click", () => {
          if (!visible()) return;
          document.dispatchEvent(new CustomEvent("seller-fulfillment-open", {
            detail: {item: entry},
          }));
        });
        const actionRow = document.createElement("div");
        actionRow.className = "owner-dispatch-action-row";
        actionRow.append(fulfillButton);
        card.append(actionRow);
        if (founder) {
          actionRow.append(button);
          card.append(remote);
        }
      }
      if (entry.posting?.posted_at) postedList().append(card); else list.append(card);
      // In-app Shopify labels (owner-labels.js) add their own box, only when
      // the server sent `shopify_label` for this row (labels switched on).
      // `entry.label` is the eBay uploaded label (order-labels.js), not this.
      if (entry.shopify_label && !ebay) {
        document.dispatchEvent(new CustomEvent("seller-dispatch-item-rendered", {
          detail: {item: entry, card},
        }));
      }
    }
    if (postedGroup) {
      if (!list.children.length) list.append(tag("p", "owner-dispatch-empty", "No orders to post right now."));
      list.append(postedGroup);
    }
    renderPagination();
  }

  async function refresh() {
    if (!visible()) return;
    const sequence = ++generation;
    showFounderTools();
    itemText(element(ids.status), "Checking your orders…");
    try {
      if (typeof apiRequest !== "function") throw new Error("Sign in before loading dispatch");
      const params = new URLSearchParams({
        limit: String(page.limit), offset: String(page.offset),
      });
      const result = await apiRequest(`/api/v1/fulfilment/to-ship?${params}`);
      if (sequence !== generation || !visible()) return;
      renderResult(result);
    } catch (error) {
      if (sequence !== generation || !visible()) return;
      clear(element(ids.list));
      page.total = 0;
      itemText(element(ids.total), "—");
      itemText(element(ids.status), "Could not load your orders. Press Refresh, or sign in again.");
      renderPagination();
    }
  }

  // Founders only (the button is hidden for sellers): Drop Rate's Shopify connection.
  element(ids.verifyShopify)?.addEventListener("click", async () => {
    if (!visible() || !isFounder()) return;
    const sequence = generation;
    const button = element(ids.verifyShopify);
    button.disabled = true;
    itemText(element(ids.shopifyStatus), "Verifying Drop Rate's direct Shopify API connection…");
    try {
      const status = await apiRequest("/api/v1/fulfilment/shopify-status");
      if (sequence !== generation || !visible()) return;
      const isConnected = status.store_connected === true
        && status.shopify_fulfilment_read_access === true;
      itemText(element(ids.shopifyStatus),
        isConnected
          ? `Shopify connected · ${status.shop || "Drop Rate"} · Label purchases still require seller and cost verification.`
          : "Shopify API access is incomplete. Orders remain on hold.");
    } catch (_error) {
      if (sequence !== generation || !visible()) return;
      itemText(element(ids.shopifyStatus), "Shopify connection unavailable. Try again later.");
    } finally {
      button.disabled = false;
    }
  });

  element(ids.refresh)?.addEventListener("click", () => refresh());
  element(ids.previous)?.addEventListener("click", () => {
    page.offset = Math.max(0, page.offset - page.limit);
    refresh();
  });
  element(ids.next)?.addEventListener("click", () => {
    if (page.offset + page.limit >= page.total) return;
    page.offset += page.limit;
    refresh();
  });
  element("owner-logout-button")?.addEventListener("click", () => {
    authenticated = false;
    generation++;
    clear(element(ids.list));
    itemText(element(ids.status), "");
    itemText(element(ids.shopifyStatus), "Shopify verification available after sign-in.");
    element(ids.verifyShopify)?.classList.add("hidden");
    element(ids.shopifyStatus)?.classList.add("hidden");
  }, {capture: true});
  document.addEventListener("hub-ready", () => {
    authenticated = true;
    generation++;
    page.offset = 0;
    if (visible()) refresh();
  });
  document.addEventListener("owner-view-changed", (event) => {
    generation++;
    if (event.detail?.view === "sales" && authenticated) refresh();
  });
})();
