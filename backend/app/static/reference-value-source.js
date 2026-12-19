"use strict";
// FOUNDER SCREENS ONLY. The value with its source named, for the founder
// dashboard, the founder accounts panel and the founder inventory column.
// Collector and seller screens use reference-value-display.js, which shows the
// figure only (owner decision, 19 Dec 2026; docs/PRICING_RULES.md).
window.DropRateReferenceSource = Object.freeze({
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
    if (ref.status !== "AVAILABLE") return "";
    if (display.ukEuEstimate(ref)) return [ref.reason || "Provisional estimate from eBay UK asking prices and Cardmarket guides.",
      "Item price only; postage excluded", "Evidence checked " + new Date(ref.observed_at).toLocaleDateString("en-GB")].join(" · ");
    return [ref.label, ref.basis, ref.reason, checked].filter(Boolean).join(" · ");
  }
});
