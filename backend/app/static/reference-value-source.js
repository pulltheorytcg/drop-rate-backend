"use strict";
// FOUNDER SCREENS ONLY. The value with its source named, for the founder
// dashboard, the founder accounts panel and the founder inventory column.
// Collector and seller screens use reference-value-display.js, which shows the
// figure only (owner decision, 19 Dec 2026; docs/PRICING_RULES.md).
window.DropRateReferenceSource = Object.freeze({
  // Our own modelled figure (owner decisions, 19 Dec 2026): collectors see it as a plain price;
  // founders see that it is a Drop Rate estimate, how it was made and how sure it is.
  methodWords: Object.freeze({COHORT_MEDIAN: "set and rarity median", OWN_GUIDE: "own Cardmarket evidence"}),
  dropRateText(figure, money) {
    if (figure.price_kind === "FOOTBALL_LISTING_PRICE") return this.footballText(figure, money);
    const range = figure.high_minor > figure.low_minor ? " (" + money(figure.low_minor) + "–" + money(figure.high_minor) + ")" : "";
    return "Drop Rate estimate: " + money(figure.estimate_minor) + range + " · "
      + (this.methodWords[figure.method] || figure.method) + " · " + String(figure.confidence || "").toLowerCase() + " confidence";
  },
  // Football (20 Dec 2026): founders see the basis, sellers and date behind the bare figure.
  footballText(figure, money) {
    // Two sellers (24 Dec 2026, TCG_FOOTBALL_MIN_SELLERS=2): the lower of the two asks.
    const rule = figure.seller_count === 2 ? "2 sellers, lower ask" : figure.seller_count + " sellers, median";
    return "UK asking (football, " + rule + "): " + money(figure.estimate_minor) + " · " + figure.seller_count + " sellers";
  },
  dropRateDescription(figure) {
    if (figure.price_kind === "FOOTBALL_LISTING_PRICE") {
      const time = new Date(figure.computed_at);
      return ["Raw, UK eBay asking prices, delivered; not sold prices", figure.seller_count + " sellers",
        "method " + figure.method, Number.isNaN(time.getTime()) ? null : "computed " + time.toLocaleDateString("en-GB"),
        "not counted in totals, never a sell or listing price"].filter(Boolean).join(" · ");
    }
    const time = new Date(figure.computed_at);
    return [figure.label, "method " + figure.method + (figure.evidence_class ? " / " + figure.evidence_class : ""),
      "confidence " + figure.confidence, Number.isSafeInteger(figure.sample_size) ? "sample " + figure.sample_size : null,
      Number.isNaN(time.getTime()) ? null : "computed " + time.toLocaleDateString("en-GB"),
      "not counted in totals, never a sell or listing price"].filter(Boolean).join(" · ");
  },
  estimateText(ref, money) {
    const display = window.DropRateReferenceValue;
    if (display.isAskingAverage(ref)) {
      const sellers = Number.isSafeInteger(ref.seller_count) && ref.seller_count >= 3 ? " · " + ref.seller_count + " sellers" : "";
      return "UK asking average: " + money(ref.market_value_minor) + sellers;
    }
    const low = ref.market_value_minor, high = ref.market_value_high_minor;
    const range = Number.isSafeInteger(high) && high > low ? money(low) + "–" + money(high) : money(low);
    return "Estimate: " + range + " · Cardmarket EU guide";
  },
  text(item, money) {
    const display = window.DropRateReferenceValue, ref = display.displayReference(item), amount = ref.market_value_minor;
    if (ref.status === "AVAILABLE" && Number.isSafeInteger(amount) && amount > 0) return "Value: " + money(amount);
    if (display.isEuGuide(ref) && Number.isSafeInteger(amount) && amount > 0) return this.estimateText(ref, money);
    const figure = display.dropRateShown(item);
    if (figure) return this.dropRateText(figure, money);
    // Collectors see an expired value as the bare figure (owner decision, 19 Dec 2026); founders
    // keep that it is the last known amount and its date, so they can audit it.
    if (ref.status === "STALE" && Number.isSafeInteger(ref.last_known_minor) && ref.last_known_minor > 0) {
      const time = ref.checked_at ? new Date(ref.checked_at) : null;
      const date = time && !Number.isNaN(time.getTime()) ? " · " + time.toLocaleDateString("en-GB") : "";
      return "Last known " + money(ref.last_known_minor) + date;
    }
    return display.text(item, money);
  },
  description(item) {
    // Label, basis, reason and date as the backend sent them.
    const display = window.DropRateReferenceValue, ref = display.displayReference(item);
    if (!ref) return "";
    const time = ref.checked_at ? new Date(ref.checked_at) : null;
    const checked = time && !Number.isNaN(time.getTime()) ? "Evidence checked " + time.toLocaleDateString("en-GB") : null;
    if (display.isEuGuide(ref) && Number.isSafeInteger(ref.market_value_minor))
      return [ref.label || "Estimate · Cardmarket EU guide", ref.basis, ref.reason,
        display.isAskingAverage(ref) && checked ? checked.replace("Evidence checked", "Listings checked") : checked
      ].filter(Boolean).join(" · ");
    if (ref.status === "STALE" && Number.isSafeInteger(ref.last_known_minor))
      return [ref.label, ref.basis, "No current value: evidence has expired", checked].filter(Boolean).join(" · ");
    const figure = display.dropRateShown(item);
    if (figure) return this.dropRateDescription(figure);
    if (ref.status !== "AVAILABLE") return "";
    if (display.ukEuEstimate(ref)) return [ref.reason || "Provisional estimate from eBay UK asking prices and Cardmarket guides.",
      "Item price only; postage excluded", "Evidence checked " + new Date(ref.observed_at).toLocaleDateString("en-GB")].join(" · ");
    return [ref.label, ref.basis, ref.reason, checked].filter(Boolean).join(" · ");
  }
});
