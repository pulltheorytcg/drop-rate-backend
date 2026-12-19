/* "Worth grading" marker for raw cards (owner decision 29 Nov 2026).
 *
 * Display only. The band, the numbers and the wording all come from the
 * backend (grading_worth.py); nothing here decides whether a card is worth
 * grading. Graded figures are UK ASKING prices and are labelled as asking, not
 * sold. Owner decision 19 Dec 2026: the screen does not name where they come from.
 */
(function () {
  "use strict";
  const SHOWN_ON_LISTS = { WORTH_GRADING: "is-worth", ONLY_IF_FLAWLESS: "is-borderline" };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function pounds(minor, formatMoney) {
    if (typeof minor !== "number") return "—";
    if (formatMoney) return formatMoney(minor);
    return (minor < 0 ? "-£" : "£") + (Math.abs(minor) / 100).toFixed(2);
  }

  function percent(bps) {
    return (bps / 100).toFixed(bps % 100 ? 1 : 0) + "%";
  }

  /* Small pill for collection rows and tiles; null when there is nothing to flag. */
  function marker(check) {
    if (!check || !SHOWN_ON_LISTS[check.band]) return null;
    const pill = el("small", "owner-grading-marker " + SHOWN_ON_LISTS[check.band], check.label);
    const notes = [];
    if (check.thin) notes.push("thin evidence");
    if (check.check_printing) notes.push("check the printing");
    if (notes.length) pill.textContent += " · " + notes.join(" · ");
    pill.title = (check.reason || "") + " Based on " + (check.basis_label || "asking prices") + ".";
    pill.dataset.band = check.band;
    return pill;
  }

  function sellers(count) {
    return count + (count === 1 ? " seller" : " sellers");
  }

  /* Full evidence for the item page; null when the check does not apply. */
  function panel(check, formatMoney) {
    if (!check) return null;
    const section = el("section", "owner-grading-panel");
    section.dataset.band = check.band;
    const heading = el("div", "owner-grading-heading");
    heading.append(el("span", "", "Worth grading?"),
      el("strong", "owner-grading-band " + (SHOWN_ON_LISTS[check.band] || "is-neutral"), check.label));
    section.append(heading);
    if (check.reason) section.append(el("p", "owner-grading-reason", check.reason));
    if (check.check_printing) {
      const warning = el("p", "owner-grading-printing");
      warning.append(el("strong", "", check.check_printing.label + ": "), check.check_printing.reason);
      section.append(warning);
    }
    const priced = (check.grades || []).filter((grade) => grade.asking_minor != null);
    if (priced.length) {
      const table = el("table", "owner-grading-table");
      const head = el("tr");
      ["Grade", "Asking", "Sellers", "Likely sale", "After fees and grading", "Gain over raw"].forEach(
        (label) => head.append(el("th", "", label)));
      table.append(head);
      (check.grades || []).forEach((grade) => {
        const row = el("tr");
        row.append(el("td", "", grade.key));
        if (grade.asking_minor == null) {
          const none = el("td", "is-empty", "No listings found");
          none.colSpan = 5;
          row.append(none);
        } else {
          row.append(el("td", "", pounds(grade.asking_minor, formatMoney)),
            el("td", grade.thin ? "is-thin" : "", sellers(grade.seller_count) + (grade.thin ? " · thin" : "")),
            el("td", "", pounds(grade.expected_sale_minor, formatMoney)),
            el("td", "", pounds(grade.net_minor, formatMoney)),
            el("td", typeof grade.gain_minor === "number" && grade.gain_minor < 0 ? "is-loss" : "",
              pounds(grade.gain_minor, formatMoney)));
        }
        table.append(row);
      });
      section.append(table);
      const listings = el("details", "owner-grading-listings");
      listings.append(el("summary", "", "Listings used"));
      priced.forEach((grade) => {
        const group = el("div");
        group.append(el("strong", "", grade.key));
        const list = el("ul");
        (grade.listings || []).forEach((listing) => {
          const line = el("li");
          const text = pounds(listing.delivered_minor, formatMoney) + " delivered · " + (listing.title || "");
          if (typeof listing.url === "string" && /^https:\/\/www\.ebay\.co\.uk\/itm\/\d+$/.test(listing.url)) {
            const link = el("a", "", text);
            link.href = listing.url; link.target = "_blank"; link.rel = "noopener noreferrer";
            line.append(link);
          } else {
            line.textContent = text;
          }
          list.append(line);
        });
        group.append(list);
        listings.append(group);
      });
      section.append(listings);
    }
    const a = check.assumptions || {};
    const basis = [];
    if (check.raw_value_minor != null) {
      // Owner decision 19 Dec 2026: the figure only; raw_value_source stays in the API.
      basis.push("Raw value " + pounds(check.raw_value_minor, formatMoney));
    }
    if (typeof a.grading_cost_minor === "number") {
      basis.push("grading " + pounds(a.grading_cost_minor, formatMoney), "selling fees " + percent(a.selling_fee_bps),
        "asking prices reduced by " + percent(a.asking_discount_bps) + " because cards sell for less than they are listed at",
        "minimum profit " + pounds(a.min_profit_minor, formatMoney));
    }
    section.append(el("p", "owner-grading-basis",
      "Based on " + (check.basis_label || "asking prices") + ". " + basis.join(" · ") + "."));
    if (check.checked_at) {
      const checked = new Date(check.checked_at);
      if (!Number.isNaN(checked.getTime())) {
        section.append(el("small", "owner-grading-checked", "Checked " + checked.toLocaleDateString("en-GB")
          + (check.stale ? " · out of date" : "") + " · Nothing is taken off sale automatically."));
      }
    }
    return section;
  }

  window.DropRateGrading = { marker, panel };
})();
