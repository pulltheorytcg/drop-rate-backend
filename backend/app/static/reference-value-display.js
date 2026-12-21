"use strict";
// Pricing rules (owner decisions, 27 Nov 2026) — see docs/PRICING_RULES.md:
// 1. Market Value = exact UK sold evidence; otherwise a guide estimate (raw
//    NM/unknown-condition cards only; the backend enforces eligibility).
//    Internal models and US prices never.
// Display (owner decision, 19 Dec 2026): the figure only, with no source named.
// 4. Expired values are never current and never totalled; where shown they
//    are the bare figure "£X" with a "Historical value" tag. No date is shown
//    beside any price (owner decision, 19 Dec 2026).
window.DropRateReferenceValue = Object.freeze({
  // Estimate methods that may display as a labelled, totalled value: the UK
  // eBay asking average checked against Cardmarket (owner rule, 28 Nov 2026)
  // and the Cardmarket EU guide.
  // 21 Dec 2026 (owner decision, slab_display.py): a graded card's own UK asking average for its exact grader and
  // grade (UK_GRADED_ASKING_V1) is its value and is totalled, shown as the figure only like the others.
  euGuideMethods: Object.freeze(["UK_ASKING_AVERAGE_V1", "UK_GRADED_ASKING_V1", "CATALOGUE_CARDMARKET_V1", "CARDMARKET_CATALOGUE_GUIDE"]),
  isAskingAverage(ref) {
    return Boolean(ref) && ["UK_ASKING_AVERAGE_V1", "UK_GRADED_ASKING_V1"].includes(ref.method);
  },
  ukEuEstimate(ref) {
    if (!ref || !["UK_EU_MARKET_ESTIMATE", "CATALOGUE_GUIDE"].includes(ref.status)
      || ref.method !== "DROP_RATE_UK_EU_MARKET_V1" || ref.currency !== "GBP"
      || ref.shipping_basis !== "ITEM_ONLY" || ref.physical_valuation_eligible !== false) return null;
    const amount = ref.estimate_minor ?? ref.market_value_minor;
    if (!Number.isSafeInteger(amount) || amount <= 0
      || !Number.isSafeInteger(ref.estimate_low_minor) || ref.estimate_low_minor <= 0 || ref.estimate_low_minor > amount
      || !Number.isSafeInteger(ref.estimate_high_minor) || ref.estimate_high_minor < amount
      || typeof ref.confidence !== "number" || !Number.isFinite(ref.confidence) || ref.confidence < 0 || ref.confidence > 0.60
      || typeof ref.observed_at !== "string" || typeof ref.expires_at !== "string") return null;
    const observed = Date.parse(ref.observed_at), expires = Date.parse(ref.expires_at), now = Date.now(), maxAge = 7 * 86400000;
    return Number.isFinite(observed) && Number.isFinite(expires) && observed <= now && observed >= now - maxAge
      && expires > now && expires <= observed + maxAge ? ref : null;
  },
  // Owner decisions, 19 Dec 2026 (docs/PRICING_RULES.md): where a card has no value, the
  // drop_rate_estimate object the API sends beside it is shown as a plain figure, exactly like any
  // other price. It is never a total, a Market Value or a sell or listing price: marketMinor and
  // recommendedMinor never read it. Founder screens label it (reference-value-source.js).
  dropRateFigure(source) {
    const figure = source?.drop_rate_estimate;
    // A football copy's own printing figure (football_prices.py, 20 Dec 2026): the same bare figure.
    if (!figure) return this.footballFigure(source);
    if (figure.is_estimate !== true || figure.price_kind !== "DROP_RATE_ESTIMATE"
      || figure.use !== "DISPLAY_ONLY_NOT_A_MARKET_PRICE" || figure.currency !== "GBP") return null;
    const amount = figure.estimate_minor;
    if (!Number.isSafeInteger(amount) || amount <= 0 || amount >= 5000
      || !Number.isSafeInteger(figure.low_minor) || figure.low_minor > amount
      || !Number.isSafeInteger(figure.high_minor) || figure.high_minor < amount) return null;
    return figure;
  },
  // Football (20 Dec 2026): the football_price object the API sends beside a raw football copy or
  // scan suggestion with no value: its exact printing's figure from UK listings, three or more
  // sellers. Display only, like the estimate: marketMinor and recommendedMinor never read it.
  footballFigure(source) {
    const figure = source?.football_price;
    if (!figure || figure.price_kind !== "FOOTBALL_LISTING_PRICE" || figure.use !== "DISPLAY_ONLY_NOT_A_MARKET_PRICE"
      || figure.currency !== "GBP" || !Number.isSafeInteger(figure.estimate_minor) || figure.estimate_minor <= 0
      || !Number.isSafeInteger(figure.seller_count) || figure.seller_count < 3) return null;
    const expires = Date.parse(figure.expires_at);
    if (!Number.isFinite(expires) || expires <= Date.now()) return null;
    return { ...figure, low_minor: figure.estimate_minor, high_minor: figure.estimate_minor };
  },
  // The figure an item shows when its own value shows nothing at all ("Value unavailable").
  dropRateShown(item) {
    const ref = this.displayReference(item), amount = ref.market_value_minor;
    if (ref.status === "AVAILABLE" && Number.isSafeInteger(amount) && amount > 0) return null;
    if (this.isEuGuide(ref) && Number.isSafeInteger(amount) && amount > 0) return null;
    if (["NEEDS_DETAILS", "STALE"].includes(ref.status)) return null;
    return this.dropRateFigure(item);
  },
  isEuGuide(source) {
    return Boolean(source) && ["REFERENCE_ESTIMATE", "CATALOGUE_GUIDE"].includes(source.status)
      && this.euGuideMethods.includes(source.method);
  },
  displayReference(item) {
    const source = item?.reference_value || item?.catalogue_reference;
    if (!source) return { status: "UNAVAILABLE", market_value_minor: null };
    const guideMethods = new Set([
      "CATALOGUE_CARDMARKET_V1", "CARDMARKET_CATALOGUE_GUIDE", "DROP_RATE_UK_EU_MARKET_V1",
      "DROP_RATE_COMPUTED_MARKET_V1"
    ]);
    // Exact UK sold evidence is the current Market Value.
    if (source.status === "AVAILABLE" && !guideMethods.has(source.method)) return source;
    // A Cardmarket EU guide is a labelled estimate, never a retail suggestion.
    if (this.isEuGuide(source)) return { ...source, last_known_minor: null,
      recommended_retail_minor: null, estimate_minor: null };
    // Expired evidence keeps only its dated last-known amount.
    if (source.status === "STALE") return { ...source, market_value_minor: null,
      recommended_retail_minor: null, estimate_minor: null };
    return { ...source, market_value_minor: null, last_known_minor: null,
      recommended_retail_minor: null, estimate_minor: null };
  },
  // Owner decision, 19 Dec 2026 (docs/PRICING_RULES.md): collectors and sellers
  // see the figure only. No source, no brand label and no estimate wording.
  // The source stays in the payload (method, status, label, reason) and is
  // shown only on founder screens, through reference-value-source.js.
  estimateText(ref, money) {
    const low = ref.market_value_minor, high = ref.market_value_high_minor;
    if (this.isAskingAverage(ref)) return money(low);
    return Number.isSafeInteger(high) && high > low ? money(low) + "–" + money(high) : money(low);
  },
  lastKnownText(ref, money) {
    // Owner decision, 19 Dec 2026 (later the same day): a price is the figure only, with no date
    // beside it. An expired value that the screen already shows is shown as the bare figure; the
    // "Historical value" tag stays and it is still never current or totalled.
    const amount = ref.last_known_minor;
    if (!Number.isSafeInteger(amount) || amount <= 0) return null;
    return money(amount);
  },
  text(item, money) {
    const ref = this.displayReference(item);
    const amount = ref.market_value_minor;
    if (ref.status === "AVAILABLE" && Number.isSafeInteger(amount) && amount > 0) return money(amount);
    if (this.isEuGuide(ref) && Number.isSafeInteger(amount) && amount > 0) return this.estimateText(ref, money);
    if (ref.status === "NEEDS_DETAILS") return "Confirm details for value";
    if (ref.status === "STALE") return this.lastKnownText(ref, money) || "Stale evidence — value unavailable";
    const figure = this.dropRateShown(item);
    if (figure) return money(figure.estimate_minor);
    return "Value unavailable";
  },
  isHistorical(item) {
    // A dated last-known amount is history, never the current field.
    const ref = item?.reference_value || item?.catalogue_reference;
    return ref?.status === "STALE" && Number.isSafeInteger(ref.last_known_minor) && ref.last_known_minor > 0;
  },
  label() {
    return "Market value";
  },
  marketMinor(item) {
    // Totals: UK sold values plus snapshot-based Cardmarket estimates (shown
    // separately as "of which estimates"). Catalogue-wide guide ranges and
    // expired values are display-only.
    const ref = this.displayReference(item);
    const amount = ref.market_value_minor;
    const counted = ref.status === "AVAILABLE"
      || (ref.status === "REFERENCE_ESTIMATE" && this.isEuGuide(ref));
    return counted && Number.isSafeInteger(amount) && amount > 0 ? amount : null;
  },
  compactText(item, money) {
    // Small tiles and list cells show only the last-known amount; callers add
    // a "Historical value" tag.
    const ref = this.displayReference(item);
    if (ref.status === "STALE" && Number.isSafeInteger(ref.last_known_minor) && ref.last_known_minor > 0)
      return money(ref.last_known_minor);
    return this.text(item, money);
  },
  recommendedMinor() {
    // A retail or provider guide is not a retail recommendation.
    return null;
  },
  recommendationText() {
    return "Recommendation unavailable";
  },
  description() {
    // Owner decision, 19 Dec 2026: "whenever we've got the price, you're attaching a date to it as
    // well. It doesn't need a date. You just need the price." Collector and seller screens say
    // nothing beside a value: no source and no date. The dates stay in the payload (checked_at,
    // computed_at, observed_at) and on founder screens (reference-value-source.js).
    return "";
  }
});
