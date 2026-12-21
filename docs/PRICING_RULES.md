# Pricing rules

These are owner decisions. They are the single reference for which price appears where. Code that shows or totals a price must follow this document.

## Owner decision of 19 Dec 2026: show the figure only, never the source

The owner's words: "I just want the pricing on there. I don't need my users to know that I'm getting the prices from Cardmarket... Nobody needs to know that we're sourcing these prices from Cardmarket or eBay." Asked what a price should look like: "if a card's worth 24.99, it should only say 24.99. It shouldn't say Cardmarket EU guide. It shouldn't say eBay or anything like that." And on scope: "It should be for every product that's on the database, that's on the system."

This replaces every earlier wording rule that named a source on a collector or seller screen: "UK asking average: £X · N sellers · checked against Cardmarket" (28 Nov), "Estimate · Cardmarket EU guide" (rule 1 of 27 Nov), the "all languages" label (decision A1 of 1 Dec) and "of which estimates £X". Which price is chosen, and in what order, is unchanged; only the words shown change.

It applies to every product: all card games (the SQL card library and the file-stored catalogues: Magic, Yu-Gi-Oh!, Lorcana), sealed products, graded cards, sports cards, comics and manga, figures and Funko. And to every screen a collector or seller sees: catalogue browse and card details, the scan result, collection, inventory, seller home, quick sell, books, the worth-grading panel, the wanted list, and the public card pages, set guides, price index and store posts.

- **A price is the figure only**, for example "£24.99", or a range "£9.00–£12.00" where a range was shown before. No source, no "Drop Rate" brand label, no "Estimate" word, and no note saying that it is an estimate or where it came from.
- **No date beside a price** (owner decision later on 19 Dec 2026, below): "£9.00", not "£9.00 · 02/12/2026".
- **No price is still said plainly**: "Value unavailable", "Value pending", "No value yet for this exact card". An expired value that a screen already shows is the bare figure "£X" with its "Historical value" tag (rule 4); a screen that hides an expired value still hides it.
- **Context that is not the value keeps a plain word saying so, with no source**: "Regional context:" for US and other regional sales (a US figure is never shown as the UK value, rule 3), "Asking price" for the comic and manga listing range (not a value until the "not yet" row below is live), and "asking, not sold" on the worth-grading panel.
- **eBay as a place to sell is untouched**: listing to eBay, eBay orders, fees and labels still say eBay.

What does not change:

- **The source stays recorded.** API fields (`market_value_source`, `method`, `status`, `label`, `reason`, `basis_condition`, `price_label`, `raw_value_source`, `guide_estimate_count`), database rows, logs, receipts and audit records keep the source and the estimate/observed distinction exactly as before. The screens stop printing them; a basis text from the API is shown without its source part.
- **Founder and admin screens name the source** as before: the founder dashboard, the founder inventory value column and accounts panel (through `backend/app/static/reference-value-source.js`), pricing health, coverage, the market mapping workbench and price accuracy reports.
- **Credits for other people's data and pictures stay**: the licence texts and picture credits in `backend/app/static/catalogue-source-notices.txt` (its sentences about where prices come from were removed), the "Metadata source" line on file-stored catalogue cards, the Scryfall picture credit, and the link and "listing photo" credit on a third party's listing shown beside a comic.

Enforced by `tests/test_price_source_not_shown.py` (the collector and seller files and the public page texts carry no price-source wording) and `tests/ui/price-source-not-shown.cjs` (the rendered screens, per product type).

## Owner decision of 19 Dec 2026 (later the same day): no date beside a price

The owner's words: "whenever we've got the price, you're attaching a date to it as well. It doesn't need a date. You just need the price. That's literally it."

This replaces "the date stays where it was shown before" above. On every collector and seller screen, and in the public page text, a price is the bare figure, for example "£24.99": no date, no "Checked 18 Dec", no "as of", no "Updated", no "Last known £X · date", no relative time. It applies to observed prices and to Drop Rate estimates, for every product type: catalogue browse tiles and the card details sheet (including the regional sales lines, the price basis line and each finish's figure), the scan result, collection and inventory (the "Checked" note and the "Updated" line are gone), the worth-grading panel, the comic and manga asking-price panel, and the public card page text ("UK price: £24.99.").

What does not change:

- **Display only.** Which price is chosen, expiry and staleness rules and `quote_usable` logic are unchanged. A screen that hid a price because it was too old still hides it; an expired value a screen already showed is now "£X" with its "Historical value" tag instead of "Last known £X · date".
- **The dates stay recorded**: API fields (`checked_at`, `computed_at`, `observed_at`, `pricing_updated_at`), the public card page's structured `price_checked` field, database rows, logs and audit records.
- **Founder and admin screens keep the source, method and date**, including "Last known £X · date" (`backend/app/static/reference-value-source.js`).
- **Dates that are not a price's date stay**: sale, order, listing, scan and release dates, price-history charts, the weekly movers' comparison period ("1 Dec → 8 Dec · 7 days"), the public price index's and movers posts' comparison periods, and the set guide's own updated date.

Enforced by the same two tests, which fail if a date or relative time is shown beside a price on a collector or seller surface, per product type and for an estimate, and check that founder screens still show it.

Further down this document, "labelled", "Label:" and "shown labelled" describe the labels before 19 Dec 2026; read them as the internal classification, not as text on a collector or seller screen.

## Owner decision of 28 Nov 2026: asking average and Cardmarket first

The owner's words: "we have the eBay browse API set up, we need to have the average price of advertised cards, we then compare with cardmarket too, pricing should be logical too, so if 9 sellers are selling a card at £40 but one person is selling for £200 that shouldn't change the average price we sell at which would be £40 too". Asked which evidence comes first: "Average asking + cardmarket first". It applies to every category: cards, comics and manga.

The order this sets, for stock and for the catalogue:

1. **UK eBay asking average, checked against Cardmarket.** The middle price of what UK sellers are asking now. One seller counts once, and a price far from the rest is dropped, so one £200 listing among nine at £40 leaves £40. Where Cardmarket has the product, the two are compared and a large disagreement is held for review instead of shown.
2. **Cardmarket**, downloaded daily, where there is no usable asking average.
3. **UK sold prices**, where neither exists.

Store Price (Shopify) is unchanged: always set by the owner, never automatic.

### What is live, and what is not yet

| Part | State |
|---|---|
| Asking average with outlier removal (`reference_asking_estimator.py`) | Live. Three or more independent UK sellers, raw Near Mint, delivered price, valid three days. |
| Scheduled collection of asking prices (`reference_asking_schedule.py`) | Live from 28 Nov 2026. Every 15 minutes while the day's allowance lasts, approved stock first, then the highest-value catalogue cards. Each listing read and each card's outcome is logged (`EBAY_ASKING_LISTING`, `EBAY_ASKING_CARD`). |
| Asking average shown ahead of a fresh Cardmarket guide | Live from 28 Nov 2026 (#1133). Every raw catalogue card is checked; an average more than double and more than £3 away from the card's Cardmarket guide is held, not shown. Label: "UK asking average: £X · N sellers · checked against Cardmarket". |
| Asking average as stock Market Value | Live from 28 Nov 2026 (#1136) for raw copies whose current Cardmarket estimate names the same reference card and finish, when the two agree. Labelled as an estimate. |
| Japanese One Piece stock | Owner decision 28 Nov 2026: Japanese cards are priced on what they sell for in the UK/EU (Cardmarket or eBay). Live with #1143: a Japanese base copy takes Cardmarket's EU guide for the Japanese printing (Cardmarket lists it as its own product), under the English gates (base printing, same name, booster, rarity and finish, one fresh quote). EB04 Japanese prints are linked through CardTrader's Japanese/Asia-region Cardmarket ID. OP16 still has no Japanese checklist, so those copies stay unvalued. |
| Comics and manga | **Not yet.** They show only UK sold values; the eBay asking range is display context. |
| Cardmarket for Magic, Yu-Gi-Oh! and Lorcana | Live from 28 Nov 2026 (#1138, `r2_first_cardmarket.py`; migration applied the same afternoon through the Supabase migration gate). Daily official Cardmarket files, exact links only: Magic by the Cardmarket ID MTGJSON stores on each printing; Yu-Gi-Oh! and Lorcana when a card's name is unique in both its set and one confirmed Cardmarket expansion of similar size. First run: Magic 146,322 of 153,961 cards, Yu-Gi-Oh! 13,636 of 45,541, Lorcana 2,545 of 3,519. Cards with several rarities of one name in a set stay unpriced. Catalogue display only, never stock Market Value. |
| One Piece bases with parallels, and single alternate arts | Live from 28 Nov 2026 (#1140, `one_piece_cardtrader_market.py`). CardTrader lists each printing's English Cardmarket product ID. Linked only when the checklist, CardTrader and the English Cardmarket expansion agree on one base, and for the parallel exactly one parallel on each side. Two or more parallels (alternate art plus manga) stay unpriced; their base is priced. **Owner decision 30 Nov 2026:** the base printing's price counts as stock Market Value (labelled Cardmarket estimate), as the Japanese bridge already did; parallels and alternate arts stay reference only. |
| One Piece exact-ID bases on card pages and the one market price | Owner via lead, 14 Dec 2026. An English base printing linked to its exact Cardmarket product through CardTrader's Cardmarket ID (`CARDTRADER_ONE_PIECE_BLUEPRINT_ENGLISH_CARDMARKET_ID`, current trend) now counts as its Cardmarket price in `market_price.py` (card pages, set guides, price index, scan and collection values). Parallels and alternate arts, starter and premium release aliases and 30-day fallbacks stay reference-only. Off switch: `TCG_EXACT_ID_CARDMARKET_QUOTES=false`. Store Price is unaffected. |

Until a row above says live, the rules of 27 Nov below are what the code does.

### Limits to know

- eBay allows 5,000 Browse calls a day and the collector caps itself at 2,000. A card costs one search plus up to six listing reads, so about 300 cards a day. That covers stock; it cannot cover a 70,000-card catalogue, which is why Cardmarket is step 2.
- An asking average needs three independent UK sellers. Rare cards with fewer listings fall to step 2.

## Rules of 27 Nov 2026 (still what the code applies where the table above says "not yet")

| # | Surface | Rule |
|---|---|---|
| 1 | **Stock Market Value** (inventory, owner portal, founder portfolio) | See [Rule 1](#rule-1-stock-market-value). |
| 2 | **Catalogue browse value** (all cards) | See [Rule 2](#rule-2-catalogue-browse-value). |
| 3 | **US prices** (TCGplayer, including via TCGCSV) | Never part of any UK value, including as Drop Rate daily-model peers. They may be stored and shown as labelled context. |
| 4 | **Expired values** (sold over 90 days, guides over 7 days) | No current value and never totalled. Shown as **"Last known £X · date"** (collector and seller screens since 19 Dec 2026: the bare figure "£X" with a "Historical value" tag; founder screens keep the date). Stored inventory values past the window are cleared on the next live refresh; snapshots and history are kept. Owner decision 30 Nov 2026: the home page shows them on a separate line, **"Out of date: £X across N cards (last known)"**, never inside the total. |
| — | **Store Price** (Shopify) | Always set by the owner. Never automatic, and never changed by any rule above. |

Rules 3 and 4 are unchanged by the 28 Nov decision.

### Rule 1: stock Market Value
1. **UK sold.** Five exact-printing UK eBay sold prices, all within the last 90 days. For slabs, the sales must also be verified.
2. **Otherwise, a labelled estimate.** If there are not five such sales, use a Cardmarket EU guide converted at the ECB rate, labelled **"Estimate · Cardmarket EU guide"**.
   - It applies only to raw cards in Near Mint or with no recorded condition. Graded, worn and sealed items never get a guide.
   - It counts towards totals, which report it separately as "of which estimates £X".
   - It never produces a retail recommendation.
   - Catalogue-wide guide ranges are shown for display only and do not count in totals.

### Rule 2: catalogue browse value
The first available value is shown:
1. UK sold evidence.
2. The UK asking median: live UK eBay delivered asks from 3 or more independent sellers, exact printing, NM raw, at most 3 days old.
3. Cardmarket EU: the 7-day sales context, or otherwise the guide, labelled as an estimate.
4. Unavailable.

The internal Drop Rate model never supplies a Market Value. Owner decision of 19 Dec 2026 (below): where a card has no Market Value, the app shows its Drop Rate estimate as a plain figure.

## Owner decisions of 19 Dec 2026: Drop Rate estimates, and exact-product parallels

**1. A Drop Rate estimate is shown where a card has no Market Value.** The estimate engine (`backend/app/drop_rate_estimates.py`, `docs/DROP_RATE_ESTIMATE_ENGINE_V1_20261219.md`) never supplies a Market Value. Where a card has no Market Value, collectors and sellers see its Drop Rate estimate as a plain figure, for example "£0.42", exactly like any other price: no word "Estimate", no source, no brand label, no tilde, and no date. Rules:

- Only under £50, only from the methods in the engine document (the card's own Cardmarket evidence that the one-price rule does not accept, or the set-and-rarity median under £1), only while the estimate is current (two-day expiry), never for graded, sealed or other products.
- An observed price always wins: a row with any Market Value, a current guide, or a dated last-known value never shows the estimate.
- Never written to an observed-price table; never counted in collection or portfolio totals, stock Market Value or coverage percentages; never prefills a sell, quick-sell or listing price; never feeds a Store Price, a Shopify, eBay or Whatnot listing, a settlement or a payout; never a peer for another estimate. Value sort order is unchanged by this decision.
- The difference between observed and estimated stays in the API payload (a separate `drop_rate_estimate` object with `is_estimate: true` and `use: DISPLAY_ONLY_NOT_A_MARKET_PRICE`), the database (`tcg.drop_rate_price_estimates`) and founder/admin screens, which label it "Drop Rate estimate" with its method and confidence (`backend/app/static/reference-value-source.js`).
- Where it is shown (`backend/app/drop_rate_estimate_display.py`): catalogue browse and card details, the scan result, the collection and inventory rows' value text. Public card pages and set card lists only with their own switch (below), and there only in the page text and card list: the page's structured price, search visibility and SEO title still follow the observed price.
- Switches, all default off: `TCG_DROP_RATE_ESTIMATES_ENABLED` (computes daily), `TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED` (shows it in the app; off, every response is as before), `TCG_DROP_RATE_ESTIMATES_PUBLIC_PAGES_ENABLED` (also on the public card pages; needs the display switch too).

**2. A One Piece or Fusion World parallel tied to its own exact Cardmarket product shows that product's price** (`TCG_EXACT_PRINTING_PRICE_ENABLED`, `backend/app/exact_printing_guides.py`, `docs/EXACT_PRINTING_GUIDES.md`). This replaces the 30 Nov 2026 "parallels and alternate arts stay reference only" display decision for those exact links only: a parallel, alternate art or Japanese printing tied through CardTrader's Cardmarket ID to its own Cardmarket product in its own language, on the current trend. Every other parallel stays as the 30 Nov decision says; a base printing's price is still never given to its parallel.

## Pooled listings: one shared price (14 Dec 2026)

A pooled listing is one Shopify product shared by several physical copies of the same card (same printing, language, condition and Store Price; listing key `shopify-pool:...`). Shopify holds one price for it, but each copy keeps its own Store Price and its own owner, and the copies can belong to different owners (founders and consignors). The rule:

1. **The shared price is the Store Price of the copy that sells next**, by the owner-approved sale order of 4 Dec 2026 (first listed sells first: allocation priority, then date linked, then inventory ID). Only copies that are live on the listing count (published, not sold, not test).
2. **It is written only when every live copy agrees.** Every copy must be approved for sale, have a Store Price of at least £1.00, and all Store Prices must be the same. Then the copy that sells next and every later copy sell at their own price, so no copy, a consignor's included, is ever sold below its owner's Store Price.
3. **When copies disagree, the listing is held, never guessed.** No average, no lowest or highest pick, no automatic split. The listing keeps its current Shopify price and is reported with each copy's price and owner (founder route `GET /api/v1/founder/pool-prices/report`, status `HELD_PRICES_DISAGREE`). The owner either sets the copies to one price or the listing is split into separate listings. The same hold applies when a copy is no longer for sale, has no Store Price, or the copies point at more than one Shopify variant.
4. **A listing held for a buyer mid-checkout waits** (`WAIT_RESERVED`) and is written on a later pass.
5. **It never computes a price.** The only price it writes is an owner-set Store Price. Market Value, eBay asking and Cardmarket are never read.

How it runs: `tcg.shopify_pool_price_plan` (status per listing), then the Shopify write and read-back, then `tcg.record_shopify_pool_price`, which records on every live copy what Shopify now holds (`SYNCED` when the copies are exactly those planned, `RECORDED` when something changed meanwhile, so the next pass re-plans). It is a step of the automatic Shopify sync behind `TCG_POOL_PRICE_SYNC_ENABLED` (default off), with a founder dry run (`GET .../pool-prices/report`, which also shows each listing's live Shopify price and any listing whose Shopify price differs from the record) and an apply limited to named listings (`POST .../pool-prices/apply`, confirm `SYNC_POOL_PRICES`). Code: `backend/app/shopify_pool_prices.py`, migration `20261214210000_shopify_pool_price_sync.sql`.

## Coverage tiers (owner decision A1 of 1 Dec 2026)

The daily coverage receipt (`CATALOGUE_COVERAGE`, block `summary.by_line`) counts every product line and language in three tiers. A card is in exactly one.

- **Exact.** A dated GBP price for the exact printing and language, or the UK asking-based Market Value (`REFERENCE_AVAILABLE`, `ASKING_BASED_MARKET_VALUE`). Only this tier counts towards the coverage target.
- **Guide.** A fresh Cardmarket guide that covers all languages. Shown labelled "all languages" and counted separately, never as an exact price. This is every Cardmarket guide on Magic, Yu-Gi-Oh! and Lorcana, and the `MIXED_LANGUAGE_GUIDE` status elsewhere.
- **None.** No current value, always with a reason. For Magic, Yu-Gi-Oh!, Lorcana, sports cards and figures: `NO_CARDMARKET_LINK` (no exact Cardmarket match), `FINISH_NOT_PRICED` (a Magic finish other than nonfoil or foil) or `NO_SOURCE` (no price source for the line). For the other lines the reason is the card's coverage status.

A count that could not be measured is reported as not measured, never as zero. The tiers are a count only: they change no displayed price, Market Value, Store Price or total. Enforced in `backend/app/catalogue_coverage.py` (`coverage_by_line`) and `backend/app/catalogue_coverage_context.py`.

## Slab value (owner decision of 21 Dec 2026)
A graded card's value is the UK asking average for its exact printing, grader and grade, and it counts in collection totals. Behind `TCG_SLAB_ASKING_VALUE_ENABLED` (default off).
- Grades: PSA 10, PSA 9, BGS 10, BGS 10 Black Label, CGC 10. Three or more sellers. Check no older than 14 days; older is "Historical value" and not totalled.
- Verified UK sold prices for the exact grade (Rule 1) still come first.
- Never the raw card's figure, another grade's, another language's or another card's.
- It is asking evidence: payload method `UK_GRADED_ASKING_V1`, status `REFERENCE_ESTIMATE`. Totals include it within "of which estimates".
- Code: `backend/app/slab_display.py`. Full note: `docs/SLAB_DISPLAY_20261221.md`.

## Worth grading (owner decision of 29 Nov 2026)

A marker on raw cards, not a price. It never changes Market Value, Store Price, totals or a listing.

- **Source.** UK eBay asking prices for graded copies of the exact printing: PSA 10, PSA 9, BGS 10, BGS 10 Black Label and CGC 10. The owner ruled out other data providers. eBay offers no sold prices and Cardmarket no graded prices, so every graded figure is labelled as asking, not sold.
- **Estimate.** The middle delivered asking price, one seller counted once, far-out prices dropped. Three or more sellers make an average; one or two are used as a very-low-confidence figure. Fewer than five sellers is shown as thin evidence.
- **Sums.** Asking price less 15% (cards sell for less than they are listed at), less 13% selling fees, less £38 grading, compared with the raw value. All four numbers and the £40 minimum profit are settings (`TCG_GRADING_*`).
- **Bands.** Worth grading: a PSA 10 clears the minimum profit and a PSA 9 does not lose money. Only if flawless: a 10 pays, a 9 loses or cannot be judged. Not worth it: otherwise. A check older than 14 days is out of date and gives no band.
- **Printing.** A catalogue card with a bracketed treatment or an unusual finish is never searched as its base card. Candidates whose number also exists as a parallel, alternate art, other language or early-Pokémon version carry "Check the printing".
- **Enforced in** `backend/app/graded_asking.py` (matching, estimate), `graded_asking_schedule.py` (what, when, budget) and `grading_worth.py` (rule, labels). Switch: `TCG_GRADING_CHECK_ENABLED` (off by default).

## How an eBay listing is matched to a card

`reference_asking_estimator._matches` decides. A listing must be a single raw card, fixed price, located in the UK, with a known delivered price, and must match the card's name, collector number, release, finish and Near Mint condition. From 28 Nov 2026:

- **Language.** An English card accepts a listing that names no language, unless the title carries a Japanese release code (sv2a, s12a). Any other language must be named. A listing naming a different language is rejected.
- **Release.** The seller's set specific must contain the release ("SV: Scarlet & Violet 151" for 151). For One Piece and Fusion World, the complete number in the title (OP16-064) names the release when the listing gives no set. A specific naming another release rejects the listing. Dragon Ball Masters keeps whole-name matching.
- **Collector number.** Padding and punctuation are ignored (010/025 is 10/25). A specific giving only the part before the slash ("014" for 014/94) agrees when the title prints the full number. A specific giving a different number rejects the listing.
- **Artwork wording.** "Full Art" and "Special Art" in a listing are ignored. Every other treatment (ex, VMAX, first edition, shadowless, stamped, promo, reprint, alt art, parallel) must still match the card.
- **Grading, bundles and condition** are read from the title, eBay's condition and the specifics that state them, not from every specific joined together. "Not specified" in a grading field is a raw card; a company, grade or certificate number is a slab.

## Where it is enforced
- **Asking collection:** `backend/app/reference_asking_schedule.py` (what and when), `reference_asking_backfill.py` (calls, quota, writes), `reference_asking_estimator.py` (matching, median, outliers).
- **Backend resolver:** `backend/app/inventory_reference_values.py` (`resolve_reference_value`, `reference_totals`).
- **Browse aliases:** `backend/app/catalogue_display_prices.py` (`shared_prices`) and `backend/app/inventory_catalogue_reference.py` (`catalogue_guide`, method `CARDMARKET_CATALOGUE_GUIDE`).
- **Asking display:** `backend/app/reference_asking_display.py` (`add_asking_estimates`).
- **Front-end gate:** `backend/app/static/reference-value-display.js` (figure only); `reference-value-source.js` (founder screens, source named).
- **Browse order:** `backend/app/static/catalogue-browser.js` (`marketPrice`).
- **US exclusion:** `backend/app/drop_rate_daily_model.py` (`_peer`).
- **Stale clearing:** `backend/app/live_market_refresh.py`.
- **Health page wording:** `backend/app/pricing_health.py`.
- **Pooled listing price (Shopify):** `backend/app/shopify_pool_prices.py` with `tcg.shopify_pool_price_plan` / `tcg.record_shopify_pool_price`.

## Known gaps
- The "not yet" rows in the table above.
- **Cardmarket is daily only by accident.** The bulk price job is scheduled weekly and stays current because one release fails its check and the job retries hourly. It needs its own daily schedule.
- **`/pricing/inventory` reads the stored `inventory_items.market_value_minor` column**, not the resolver. Rule 4 clearing keeps that column honest, but a full switch to the resolver is still to do.
- **Switch off:** set `TCG_EBAY_ASKING_SCHEDULE_ENABLED=false` on `drop-rate-api-live` to stop the hourly collection. Stored asking prices then expire within three days.
