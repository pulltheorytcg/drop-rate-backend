"use strict";
// Owner decision 19 Dec 2026 (docs/PRICING_RULES.md): on every collector and seller screen a
// price is the figure only. "If a card's worth 24.99, it should only say 24.99." No source, no
// brand label, no "Estimate", for every product type. The collection, inventory, seller home and
// scan result all print values through reference-value-display.js, checked here with hostile
// payloads; the worth-grading panel and the comic listing panel are checked as rendered.
// Later the same day: "It doesn't need a date. You just need the price." No date, "Checked",
// "Updated", "as of", "Last known" or relative time beside a price either; founder screens keep it.
// The catalogue browser's own per-product check is in catalogue-browser.cjs.
const assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const {JSDOM} = require("jsdom");
const read = name => fs.readFileSync(path.join(__dirname, "../../backend/app/static", name), "utf8");
const SOURCE = /Cardmarket|eBay|TCGplayer|CardTrader|EU guide|all languages|UK sold|UK asking|[Ee]stimate|guide|sellers|Drop Rate/;
const money = amount => "£" + (amount / 100).toFixed(2);
const DATED = /\d{1,2}\/\d{1,2}\/\d{4}|\d{4}-\d\d-\d\d|\b\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b|\b(?:[Cc]hecked|[Uu]pdated|as of|Last known|ago)\b/;
assert.match("£9.00 · 02/12/2026", DATED); assert.match("£4.20 · 3 Dec 2026", DATED); assert.match("Checked 18 Dec", DATED);
assert.match("Last known £3.00", DATED); assert.match("£1.00 · 2 days ago", DATED); assert.doesNotMatch("£24.99", DATED);
let checks = 0;

{
  const context = {window: {}};
  vm.runInNewContext(read("reference-value-display.js"), context);
  vm.runInNewContext(read("reference-value-source.js"), context);
  const shown = context.window.DropRateReferenceValue, founder = context.window.DropRateReferenceSource;
  const when = "2026-12-01T10:00:00Z", date = new Date(when).toLocaleDateString("en-GB");
  // Every payload names its source in label, basis and reason, as the API really does.
  const loud = {label: "Estimate · Cardmarket EU guide", source_label: "eBay asking · 6 sellers",
    basis: "English · Near Mint · Cardmarket EU guide, all languages",
    reason: "Cardmarket EU guide converted to GBP; UK eBay asking prices from 6 sellers.", checked_at: when};
  const products = ["CARD", "SEALED", "COMIC", "FIGURE"];
  const references = [
    ["UK sold", {status: "AVAILABLE", method: "CATALOGUE_EBAY_V4", market_value_minor: 2499}, "£24.99"],
    ["graded sold", {status: "AVAILABLE", method: "CATALOGUE_EBAY_V4", market_value_minor: 2499, grading_company: "PSA", grade: "10"}, "£24.99"],
    ["guide", {status: "REFERENCE_ESTIMATE", method: "CATALOGUE_CARDMARKET_V1", market_value_minor: 2499}, "£24.99"],
    ["asking average", {status: "REFERENCE_ESTIMATE", method: "UK_ASKING_AVERAGE_V1", market_value_minor: 2499, seller_count: 6}, "£24.99"],
    ["catalogue guide range", {status: "CATALOGUE_GUIDE", method: "CARDMARKET_CATALOGUE_GUIDE", market_value_minor: 900, market_value_high_minor: 1200}, "£9.00–£12.00"],
    ["expired", {status: "STALE", market_value_minor: null, last_known_minor: 2499}, "£24.99"],
    ["needs details", {status: "NEEDS_DETAILS", market_value_minor: null}, "Confirm details for value"],
    ["no value", {status: "UNAVAILABLE", market_value_minor: null}, "Value unavailable"],
  ];
  for (const product_type of products) for (const [name, reference, expected] of references) {
    for (const field of ["reference_value", "catalogue_reference"]) {
      const item = {product_type, pricing_method: "CARDMARKET_GUIDE_V1", [field]: {...loud, ...reference}};
      const original = JSON.stringify(item), where = product_type + " · " + name + " · " + field;
      const text = shown.text(item, money), about = shown.description(item);
      assert.equal(text, expected, where);
      assert.doesNotMatch(text + " " + about + " " + shown.compactText(item, money) + " " + shown.label(item), SOURCE, where);
      // Nothing is said beside a value: no source and no date.
      assert.equal(about, "", where);
      assert.doesNotMatch(text + " " + shown.compactText(item, money), DATED, where + ": a date beside a price");
      // Founder screens still show the date.
      if (/^£/.test(text) && reference.status !== "STALE") assert.ok(founder.description(item).includes(date), where + ": founder date");
      if (reference.status === "STALE") assert.equal(founder.text(item, money), "Last known £24.99 · " + date, where);
      assert.equal(JSON.stringify(item), original, where + ": the payload keeps its source fields");
      // Founder screens still say where it came from.
      if (reference.method === "CATALOGUE_CARDMARKET_V1") {
        assert.equal(founder.text(item, money), "Estimate: £24.99 · Cardmarket EU guide", where);
        assert.match(founder.description(item), /Cardmarket EU guide/, where);
      }
      if (reference.method === "UK_ASKING_AVERAGE_V1") assert.equal(founder.text(item, money), "UK asking average: £24.99 · 6 sellers", where);
      checks++;
    }
  }
}

{
  // Owner decisions 19 Dec 2026: a Drop Rate estimate is shown to collectors and sellers as the bare
  // figure where nothing else is shown; founders see it labelled with method and confidence. It is
  // never a total or a sell/listing prefill (marketMinor, recommendedMinor).
  const context = {window: {}};
  vm.runInNewContext(read("reference-value-display.js"), context);
  vm.runInNewContext(read("reference-value-source.js"), context);
  const shown = context.window.DropRateReferenceValue, founder = context.window.DropRateReferenceSource;
  const when = "2026-12-18T07:00:00Z", date = new Date(when).toLocaleDateString("en-GB");
  const figure = {is_estimate: true, price_kind: "DROP_RATE_ESTIMATE", use: "DISPLAY_ONLY_NOT_A_MARKET_PRICE",
    currency: "GBP", label: "Drop Rate estimate · from cards of the same set and rarity", estimate_minor: 42,
    low_minor: 30, high_minor: 55, method: "COHORT_MEDIAN", evidence_class: "SET_RARITY_PEERS", confidence: "MEDIUM",
    sample_size: 6, computed_at: when, model_version: "drop-rate-estimate-v1"};
  const cases = [
    ["estimate only", {drop_rate_estimate: figure}, "£0.42"],
    ["no value + estimate", {reference_value: {status: "UNAVAILABLE", market_value_minor: null}, drop_rate_estimate: figure}, "£0.42"],
    ["observed wins", {reference_value: {status: "AVAILABLE", method: "CATALOGUE_EBAY_V4", market_value_minor: 2499, checked_at: when}, drop_rate_estimate: figure}, "£24.99"],
    ["guide wins", {reference_value: {status: "REFERENCE_ESTIMATE", method: "CATALOGUE_CARDMARKET_V1", market_value_minor: 2499, checked_at: when}, drop_rate_estimate: figure}, "£24.99"],
    ["last known wins", {reference_value: {status: "STALE", market_value_minor: null, last_known_minor: 300, checked_at: when}, drop_rate_estimate: figure}, "£3.00"],
    ["details first", {reference_value: {status: "NEEDS_DETAILS", market_value_minor: null}, drop_rate_estimate: figure}, "Confirm details for value"],
    ["neither", {reference_value: {status: "UNAVAILABLE", market_value_minor: null}}, "Value unavailable"],
    ["not display-only", {drop_rate_estimate: {...figure, use: "MARKET_VALUE"}}, "Value unavailable"],
    ["not flagged", {drop_rate_estimate: {...figure, is_estimate: false}}, "Value unavailable"],
    ["fifty pounds", {drop_rate_estimate: {...figure, estimate_minor: 5000, high_minor: 6000}}, "Value unavailable"],
    ["text amount", {drop_rate_estimate: {...figure, estimate_minor: "42"}}, "Value unavailable"],
  ];
  for (const [name, fields, expected] of cases) {
    const item = {product_type: "CARD", ...fields}, original = JSON.stringify(item);
    const text = shown.text(item, money), about = shown.description(item), compact = shown.compactText(item, money);
    assert.equal(text, expected, name);
    assert.doesNotMatch(text + " " + about + " " + compact + " " + shown.label(item), SOURCE, name);
    assert.doesNotMatch(text + " " + about + " " + compact, DATED, name + ": a date beside a price");
    assert.equal(about, "", name);
    if (expected === "£0.42") {
      assert.equal(compact, "£0.42", name);
      assert.ok(founder.description(item).includes("computed " + date), name + ": founder date");
      assert.match(founder.text(item, money), /^Drop Rate estimate: £0\.42 \(£0\.30–£0\.55\) · set and rarity median · medium confidence$/, name);
      assert.match(founder.description(item), /^Drop Rate estimate · from cards of the same set and rarity · method COHORT_MEDIAN/, name);
      assert.match(founder.description(item), /not counted in totals, never a sell or listing price/, name);
    } else {
      assert.doesNotMatch(founder.text(item, money) + " " + founder.description(item), /Drop Rate estimate/, name);
    }
    assert.equal(shown.marketMinor(item), expected === "£24.99" ? 2499 : null, name + ": never a total");
    assert.equal(shown.recommendedMinor(item), null, name + ": never a prefill");
    assert.equal(JSON.stringify(item), original, name + ": the payload keeps the estimate apart");
    checks++;
  }
}

{
  // Football (20 Dec 2026, football_prices.py): a raw football copy's own printing figure from UK
  // listings, three or more sellers, is the bare figure on collector and seller screens, never a
  // total or a prefill; founders see basis, sellers and date.
  const context = {window: {}};
  vm.runInNewContext(read("reference-value-display.js"), context);
  vm.runInNewContext(read("reference-value-source.js"), context);
  const shown = context.window.DropRateReferenceValue, founder = context.window.DropRateReferenceSource;
  const when = "2026-12-20T12:00:00Z", date = new Date(when).toLocaleDateString("en-GB");
  const later = new Date(Date.now() + 86400000).toISOString();
  const figure = {price_kind: "FOOTBALL_LISTING_PRICE", use: "DISPLAY_ONLY_NOT_A_MARKET_PRICE", is_estimate: false,
    currency: "GBP", estimate_minor: 6499, seller_count: 4, observed_low_minor: 5500, observed_high_minor: 7000,
    basis: "RAW_UK_EBAY_ASKING_DELIVERED", method: "FOOTBALL_EBAY_UK_ASK_V1", computed_at: when,
    evidence_at: when, expires_at: later};
  const cases = [
    ["football only", {football_price: figure}, "£64.99"],
    ["no value + football", {reference_value: {status: "UNAVAILABLE", market_value_minor: null}, football_price: figure}, "£64.99"],
    ["observed wins", {reference_value: {status: "AVAILABLE", method: "CATALOGUE_EBAY_V4", market_value_minor: 2499, checked_at: when}, football_price: figure}, "£24.99"],
    ["details first", {reference_value: {status: "NEEDS_DETAILS", market_value_minor: null}, football_price: figure}, "Confirm details for value"],
    ["expired", {football_price: {...figure, expires_at: "2020-01-01T00:00:00Z"}}, "Value unavailable"],
    // 24 Dec 2026: the server sends a two-seller figure only while TCG_FOOTBALL_MIN_SELLERS=2.
    ["two sellers", {football_price: {...figure, seller_count: 2}}, "£64.99"],
    ["one seller", {football_price: {...figure, seller_count: 1}}, "Value unavailable"],
    ["not display-only", {football_price: {...figure, use: "MARKET_VALUE"}}, "Value unavailable"],
    ["text amount", {football_price: {...figure, estimate_minor: "6499"}}, "Value unavailable"],
  ];
  for (const [name, fields, expected] of cases) {
    const item = {product_type: "CARD", game: "Sports Cards", ...fields}, original = JSON.stringify(item);
    const text = shown.text(item, money), about = shown.description(item), compact = shown.compactText(item, money);
    assert.equal(text, expected, "football " + name);
    assert.doesNotMatch(text + " " + about + " " + compact + " " + shown.label(item), SOURCE, "football " + name);
    assert.doesNotMatch(text + " " + about + " " + compact, DATED, "football " + name + ": a date beside a price");
    assert.equal(about, "", "football " + name);
    if (expected === "£64.99") {
      assert.equal(compact, "£64.99", name);
      const rule = item.football_price.seller_count === 2 ? "2 sellers, lower ask" : "4 sellers, median";
      assert.equal(founder.text(item, money), "UK asking (football, " + rule + "): £64.99 · "
        + item.football_price.seller_count + " sellers", name);
      assert.ok(founder.description(item).includes("computed " + date), name + ": founder date");
      assert.match(founder.description(item), /not counted in totals, never a sell or listing price/, name);
    }
    assert.equal(shown.marketMinor(item), expected === "£24.99" ? 2499 : null, "football " + name + ": never a total");
    assert.equal(shown.recommendedMinor(item), null, "football " + name + ": never a prefill");
    assert.equal(JSON.stringify(item), original, "football " + name + ": the payload is unchanged");
    checks++;
  }
}

{
  // Worth-grading panel (graded asking prices): no source named, the figure for the raw value.
  const dom = new JSDOM("", {runScripts: "outside-only", url: "https://example.test"});
  dom.window.eval(read("grading-marker.js"));
  const grading = dom.window.DropRateGrading || dom.window.DropRateGradingMarker || Object.values(dom.window).find(v => v && typeof v.panel === "function" && typeof v.marker === "function");
  assert.ok(grading, "grading marker module");
  const check = {band: "WORTH_GRADING", label: "Worth grading", reason: "A PSA 10 clears the raw value.",
    raw_value_minor: 400, raw_value_source: "Estimate · Cardmarket EU guide", checked_at: "2026-12-01T10:00:00Z",
    assumptions: {grading_cost_minor: 3800, selling_fee_bps: 1300, asking_discount_bps: 1500, min_profit_minor: 4000},
    grades: [{key: "PSA 10", asking_minor: 46500, seller_count: 6, expected_sale_minor: 39525, net_minor: 30587, gain_minor: 30187,
      listings: [{delivered_minor: 46500, title: "Card PSA 10", url: "https://www.ebay.co.uk/itm/123456789012"}]}]};
  const panel = grading.panel(check, money), pill = grading.marker(check);
  assert.match(panel.textContent, /Raw value £4\.00 · grading £38\.00/);
  assert.match(panel.textContent, /Based on asking prices\./);
  assert.match(panel.textContent, /Listings used/);
  assert.doesNotMatch(panel.textContent + " " + pill.textContent + " " + pill.title, /Cardmarket|eBay|Estimate|EU guide/);
  assert.doesNotMatch(panel.textContent + " " + pill.textContent + " " + pill.title, DATED, "grading panel date");
  assert.match(panel.textContent, /Nothing is taken off sale automatically\./);
  assert.match(grading.panel({...check, stale: true}, money).textContent, /Out of date · Nothing is taken off sale/);
  dom.window.close(); checks++;
}

{
  // Comic and manga listing panel: "Asking price", never the marketplace's name in the price words.
  // The link to the listing and the credit on its photo stay (a third party's listing and picture).
  const dom = new JSDOM("", {runScripts: "outside-only", url: "https://example.test"});
  dom.window.eval(read("book-ebay-context.js"));
  const books = dom.window.DropRateBookEbay, document = dom.window.document;
  const row = {product_type: "COMIC", catalogue_id: "00000000-0000-4000-8000-000000000001", language: "English",
    book_details: {barcode_gtin: "9781598163476", series_title: "Anima", issue_number: "1", book_format: "TRADE_PAPERBACK"}};
  const now = Date.now(), checked = new Date(now - 60000).toISOString();
  const data = {catalogue_id: row.catalogue_id, source: "EBAY_BROWSE", observation_type: "ACTIVE", scope: "EDITION_ACTIVE_LISTINGS",
    currency: "GBP", physical_valuation_eligible: false, status: "AVAILABLE", checked_at: checked,
    expires_at: new Date(now + 1800000).toISOString(), isbn: "9781598163476", edition_digest: "a".repeat(64),
    edition: {title: "Anima", volume: "1", language: "English", binding: "Paperback"}, item_count: 2,
    asking_low_minor: 650, asking_high_minor: 1099, items: [
      {item_id: "v1|1|0", title: "Anima Volume 1", condition: "Very Good", binding: "Paperback", price_minor: 650, shipping_minor: 0,
        url: "https://www.ebay.co.uk/itm/111111111111", checked_at: checked},
      {item_id: "v1|2|0", title: "Anima Vol 1 manga", condition: "Brand new", binding: "Paperback", price_minor: 1099, shipping_minor: null,
        url: "https://www.ebay.co.uk/itm/222222222222", checked_at: checked}]};
  assert.ok(books.validate(row, data), "fixture is a valid listing context");
  for (const detail of [false, true]) {
    const target = document.createElement("div");
    books.render(target, row, data, {detail});
    assert.match(target.textContent, /Asking prices£6\.50–£10\.99/);
    assert.doesNotMatch(target.textContent, /eBay|Cardmarket|Estimate/, detail ? "detail" : "grid");
    assert.doesNotMatch(target.textContent, DATED, (detail ? "detail" : "grid") + ": a date beside the asking price");
    assert.ok([...target.querySelectorAll("a")].every(link => /^https:\/\/www\.ebay\.co\.uk\/itm\/\d+$/.test(link.href)), "listing links kept");
  }
  for (const [options, words] of [[{loading: true}, "Checking asking prices…"], [{expired: true}, "Asking prices have expired."],
      [{detail: true}, "No matching asking prices available right now."], [{}, "Asking prices unavailable"]]) {
    const target = document.createElement("div");
    books.render(target, row, null, options);
    assert.equal(target.querySelector(".book-ebay-empty").textContent, words);
  }
  dom.window.close(); checks++;
}

console.log("Price source not shown: " + checks + " product, status and panel checks passed");
