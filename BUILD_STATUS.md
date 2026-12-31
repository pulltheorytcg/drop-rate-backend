## 31 December 2026 — Discounted eBay sales recorded at the price paid (branch `fix/ebay-discounted-sales`; not merged, not deployed; no migration)

- **Why:** the app read eBay's price before discounts, so a multi-buy, coupon or sale-event order would have credited the seller, and charged commission, on money the buyer never paid. Found before any discount was run.
- **Now:** sales use `discountedLineItemCost` when eBay sends it, and postage has `deliveryDiscount` taken off. Postage and eBay's fee are shared over an order by the price paid. Orders without a discount are recorded as before.
- **Limit:** a card sold for £0.00 ("get one free") is still refused by the ledger and alerted. Do not run that kind of offer on Drop Rate listings.
- **Tests:** `tests/test_ebay_mixed_orders.py`; journey on PostgreSQL in `tests/cross_channel_sync_postgres.py` (8), run in CI.
- **Not done:** not merged, not deployed, not seen with a real discounted order.

## 31 December 2026 — eBay orders that mix Drop Rate cards with items listed by hand (branch `fix/ebay-mixed-orders`; not merged, not deployed; no migration)

- **Why:** some listings in the eBay shop were made by hand, not by Drop Rate. One of those in an order (or a quantity above one) made the whole order fail to record, so a Drop Rate card sold in it stayed for sale on Shopify. Free postage on extra items makes mixed orders more likely. Found by reading the code; every eBay order recorded so far had one line.
- **Now:** Drop Rate's cards on the order are recorded and leave Shopify and Whatnot as normal. The rest is reported to the founder, one item per order (`EBAY_UNMANAGED_ORDER_LINES`). An order with nothing of Drop Rate's is accepted, reported and records no sale.
- **Money:** a recorded card gets only its share, by price, of the order's postage and eBay fee. A refund on a by-hand item is not taken from the card. A refund eBay does not place is held for the founder; dismissing it means it was for the other item.
- **Still refused and alerted:** a double sale, a Drop Rate SKU under a listing number we do not hold, and more than one of a single physical card.
- **Also:** a database refusal while recording an eBay order now marks the notification FAILED and alerts the founder. Before, it did neither.
- **Tests:** `tests/test_ebay_mixed_orders.py`; journeys on PostgreSQL in `tests/cross_channel_sync_postgres.py` (8) and `tests/ebay_refunds_postgres.py` (R15), run in CI.
- **Not done:** not merged, not deployed, not seen with a real mixed order. Details: `docs/EBAY_FEES_AND_CHANNEL_SYNC.md`.

## 30 December 2026 — Untracked 2nd Class postage for small UK orders (branch `claude/charming-hamilton-8ccwyv`; built, OFF; not merged, not deployed; no migration)

- **Why:** the owner approved a cheaper UK option at checkout for orders under £10: "Royal Mail 2nd Class Large Letter, untracked (2 to 3 working days)", £1.55. Until now the backend would still buy a tracked label for such an order and tell the seller to post tracked.
- **Switch:** `TCG_UNTRACKED_POSTAGE_ENABLED` (default off). With it off nothing new is read and responses are the same as before.
- **When it applies (`posting_rules.buyer_chose_untracked`), all of:** the order's only shipping line, stored from the paid-order webhook in `tcg.shopify_delivery_accounts`, has exactly the title above; its evidence is verified; the destination is `GB`; goods after discounts, without postage, are under £10; the cards add up to that total and none sold for over £75. Anything else, or a failed read, means tracked or Special Delivery as before.
- **How it is read (`untracked_postage.py`):** that table is private to platform admins, so the read runs as the configured system admin (`TCG_CATALOGUE_MAINTENANCE_ACTOR_USER_ID`; unset means tracked) and returns only a yes or no per card.
- **What changes for those orders:** Get label is refused and nothing is bought; the seller and founder screens name the service and say there is no tracking number; Mark as posted works without a number and records the service on the posting record. Delivery is still assumed 5 days after posting.
- **Tracked orders are unchanged:** Mark as posted without a number is recorded as before, never as untracked, including when the evidence read fails.
- **No migration:** the only database limit on the service is on `tcg.shipping_label_purchases`, the label purchase journal. No row is ever written there for untracked post, so the limit stays as a second guard against buying one.
- **Money (no maths changed). Owner decision 30 Dec: the buyer pays for the stamp.** That is how it already works for Drop Rate's own stock: the buyer's £1.55 is kept by the platform (`CUSTOMER_PAID`, seller postage £0) and Drop Rate buys the stamp. **Gap, not built:** another seller who posts an untracked order buys the stamp themselves and nothing passes the £1.55 on to them. On 30 Dec, 548 of 552 live store listings belonged to one owner, so this touches 4 listings; until a reimbursement entry is designed, settle those by hand or keep that seller's cards at £10 or more.
- **Dispatch email (`untracked_dispatch.py`):** after an untracked line is recorded as posted, the app marks exactly that line fulfilled in Shopify with the customer notified (carrier name only, no tracking number). Only when exactly one unit of that line is open; a line already marked sent is skipped, so a retry writes nothing; Shopify being away never undoes the posting record and the next retry tries again. Not exercised against the live store: the app's Shopify permissions for creating a fulfilment are unconfirmed.
- **Tests:** `tests/test_untracked_postage.py`. The evidence read was also run once on a throwaway local PostgreSQL 16 after two paid-order webhooks (as the database owner, so row-level security was not exercised).
- **Before switching on:** name the Shopify rate exactly as above, turn this switch on first and the rate second. Then post one real untracked order and confirm the buyer received the dispatch email; if the log shows `UNTRACKED_DISPATCH state=REFUSED`, the app lacks the Shopify permission and the order must be marked sent by hand.
- **Not done:** not merged, not deployed, migration not applied (none needed), switch off, Shopify rate off, shipping policy not yet updated.

## 30 December 2026 — Wanted list: may count Google showings of a card's price page (branch `claude/charming-hamilton-8ccwyv`; built, OFF; not merged, not deployed; migration not applied)

- **What:** `card_demand.py` can add one more signal to a card's demand score: how many times Google showed that card's price page in the last 30 days (page totals from `tcg.search_console_rows`; no search terms are read). Only cards we do not hold gain from it. Each showing counts half a page view, capped at 10 points, so it can never outweigh two buyers pressing "Want this card".
- **Why:** Search Console was connected on 30 Dec. A price page Google already shows, with nothing to buy on it, is the clearest sign of what stock to look for.
- **Switch:** `TCG_WANTED_LIST_GOOGLE_ENABLED` (default off). With it off the read is not made and scores are identical to before.
- **Migration:** `20261230210000_wanted_list_google_signal.sql` adds one read-only, founders-only function, `tcg_private.search_console_card_impressions(integer)`, granted to `tcg_api`. No table is created or changed.
- **Fail closed:** the read runs in its own savepoint; a refusal, a missing function or an unreadable answer logs `WANTED_LIST_GOOGLE_SIGNAL_SKIPPED` and the list is built without the signal. Non-integer or negative figures are ignored.
- **Tests:** `tests/test_wanted_list_google_signal.py` (14).
- **Not done:** not merged, not deployed, migration not applied, switch off.

## 30 December 2026 — Page improver: weekly tests of search titles and descriptions with holdout pages (branch `claude/charming-hamilton-8ccwyv`; built, OFF; not merged, not deployed; migration not applied)

- **Why:** changes to card and set page titles could be recorded and applied, but nothing chose pages, compared them with untouched pages, or kept or reverted them.
- **Built (`backend/app/page_improver.py`, `TCG_PAGE_IMPROVER_ENABLED`, default off):** a weekly loop, no AI. It scores due tests, starts new ones on pages Google shows but people rarely click, and gives more pages to wordings that keep winning. 3 card titles, 3 set titles and 2 card descriptions. Founder routes: `GET /api/v1/founder/page-improver` (read only) and `POST …/apply` (confirm `APPLY_PAGE_TESTS`). Rules in plain language: `docs/PAGE_IMPROVER.md`.
- **Fair comparison:** one page in three is never changed (fixed by its address). Equal windows, 28 days before and 28 after, skipping the first 7 days; the result is measured against the holdouts over the same dates.
- **Thresholds:** page: 10+ impressions in 28 days, position 3 to 20, under 3% clicks. Test: 3+ pages and 250+ impressions per side. Keep: click rate up 20%+ against the holdouts at about 90% confidence. Clear loss: revert. Otherwise extend once, then revert. Cap 10 pages a week, up to 50 as wordings win (3+ decided, 60%+ kept); retired at 5+ decided with 20% or fewer kept.
- **Prices (`card_pages.py`):** a stored title holds the token `{price:£0.00}`, filled each night from the page's own price; no price, or older code, means the built text.
- **Migration `20261230200000_page_improver_tests.sql` (additive):** four private tables and five functions for `tcg_api`, platform admin only. No existing table, constraint or function is altered.
- **Tests:** `tests/test_page_improver.py` (47); `tests/page_improver_postgres.py` runs the same journey through the real functions, run by hand on a local PostgreSQL 16 (passes), not in CI.
- **Expect nothing at first:** search data is about 15 impressions a day for the whole site and only began in mid December. No test can start before mid January, and at this traffic none would start then either; the report says so.
- **Not done:** not merged, not deployed, migration not applied, switch off. No live Search Console or Shopify page was read. The hand-run weekly task's functions are unchanged.

## 30 December 2026 — Shopify theme: question-and-answer blocks on card and set price pages (published 30 Dec; no backend change)

- **Why:** niche research (30 Dec) found Google's AI answers cite pages that answer the buyer's question in plain text, per exact printing, in pounds. Card and set pages had no questions and no FAQ data.
- **Built (theme `206863499611`, published 30 Dec after merging in a change made to `snippets/dr-product-structured-data.liquid` outside this session):** snippets `dr-page-faq`, `dr-card-faq`, `dr-set-faq`, rendered by `sections/dr-card-page.liquid` (end of page) and `sections/dr-set-page.liquid` (above the full card list). Visible questions plus `FAQPage` data. Card: worth in the UK, where to buy, which set. Set: most valuable card, how many cards, release date, where to buy singles.
- **Rules:** every answer is filled from that page's own fields and live stock. No price field means no price question. No price source and no price date (owner decision 19 Dec).
- **Looked at:** preview of one One Piece card page (phone) and one set page (desktop). Not validated with Google's rich results test.
- **Found, not changed:** the live card page prints "checked <date>" beside the price and the set page names eBay and Cardmarket as sources, against the 19 Dec owner decision; the 19 Dec entry left this unchecked. The set intro reads "a English set". Product tiles under a One Piece card page show SAMPLE-marked pictures.
- **Checked live after publish:** one card page and one set page return the block and `FAQPage` data with 3 questions each. **Not done:** Research, competitor study and backend audit are in the session, not in `docs/`.

## 30 December 2026 — Card pages: price movement over 30 and 90 days (branch `claude/charming-hamilton-8ccwyv`; built, OFF; not merged, not deployed; no migration)

- **Why:** competitor research found no UK site showing price history in pounds on a public card page. The nightly job already writes one Shopify page per card and stores daily price marks.
- **Built (`backend/app/card_page_movement.py`, used by `card_pages.py`; `TCG_CARD_PAGE_MOVEMENT_ENABLED`, default off):** four new page fields, `change_30d_pct`, `change_90d_pct` ("12.5", "-8.0", "0.0"), `price_30d_ago`, `price_90d_ago` (pounds), and one plain sentence per period after the price ("Up 12.5% over 30 days."). No source, no calendar date; search title and description unchanged.
- **Blank unless all hold:** today's price is observed and firm (`price_quotable`, as in the weekly movers); a stored mark is dated within 3 days of the day 30 days ago (7 days for 90); that price was £1 or more. Nothing is estimated between marks.
- **Switch off:** fields and digest are exactly as before (checked against digests taken from the previous code), so no page is rewritten.
- **Fails closed:** the page type's fields are checked at the start of each pass. If they are missing, of another type or unreadable, pages are written as with the switch off, and the pass report says `movement: DEFINITION_NOT_READY` (or `DEFINITION_UNREADABLE`). Unreadable marks blank the fields. The pass is never stopped. Marks are read twice per game per pass.
- **Limit (marks are stored only when a price changes):** a card whose price has been steady for longer than the window has no mark near the day, so it shows blank, not "No change". Marks began about 14 Dec 2026: the first 30-day figures can appear about 10 Jan 2027 and 90-day ones in early March 2027; around mid January many cards will show a figure from their first mark and then lose it.
- **Limit (source):** the stored-marks read does not return the earlier mark's source, so a move between eBay asking and Cardmarket counts as a price move, as in the weekly movers.
- **Tests:** `tests/test_card_page_movement.py` (34).
- **Not done:** not merged, not deployed; switch off; the theme does not print the new fields yet. **Manual step before switching on:** no code creates the Shopify page types, so in Shopify admin (Settings, Custom data, Metaobjects, `card`) add four fields of type single line text with exactly these keys: `change_30d_pct`, `price_30d_ago`, `change_90d_pct`, `price_90d_ago`. The first pass with the switch on rewrites every card page once. If it is switched off later, the sentence goes at the next pass but the last values stay in the four fields, so the theme must stop printing them too.
## 30 December 2026 — Listing text: ungraded singles no longer say "this exact copy" (branch `fix/listing-picture-note`; not merged, not deployed; no migration)

- **Owner (29 Dec):** "Fix those next" (Google Merchant Center flags the store for misrepresentation).
- **Why:** every card description ended "You are buying one physical card: this exact copy", but ungraded singles are mostly shown with the official reference picture, and a pooled listing can hold several copies.
- **Change (`shopify_completeness.product_description_html`):** an ungraded single now closes with two paragraphs: the picture may be the official reference picture and the copy received is in the condition stated; then "You are buying one physical card in the condition stated, posted from the UK." Graded cards (company and grade both known) keep the old sentence. Sealed products, comics and the Pre-Release / promo image notes are unchanged.
- **Description-only re-sync (`shopify_seo_resync.py`, `shopify_one_off_jobs.py`):** the founder `listing-resync` report and apply routes take `scope=description` (confirm `RESYNC_LISTING_DESCRIPTION`). It sends `descriptionHtml` only and reads back that title, address, SEO text, Google condition, status, price, stock, SKU, tags, pictures and collections did not change; stops at the first difference. The report shows the closing text before and after, and `facts_change` when more than the closing sentences would change. A description pooling still recognises is skipped, not replaced. Without `scope` both routes behave as before. Nothing runs on its own.
- **Tests (re-sync):** `tests/test_listing_description_resync.py` (30).
- **Tests:** `tests/test_shopify_completeness.py`: one pinned sentence updated, nine cases added; the 53 test files touching listing text, pooling and Shopify jobs pass (2,224 passed, 1 skipped).
- **Found, not changed:** `shopify_pooling.pooled_product_description_html` recognises only the wording used before 12 Dec 2026, so it refuses both the 12 Dec text and this one; joining, re-joining or creating a pooled listing whose live description has the newer text is refused.
- **Not done:** not merged, not deployed, live listings not re-synced. They keep the old sentence until the founder route `listing-resync/apply` is run for them with `scope` `description` (`docs/PLAN30_READABLE_LISTINGS.md`).

## 29 December 2026 — Google channel: watermark rule also covers Bandai's Dragon Ball card-list pictures (branch `fix/google-dbs-sample-watermark`)

- **Owner (29 Dec):** any game's cards may be offered to Google "as long as the images don't have a watermark across it"; "remove and fix EVERYTHING that would cause google an issue".
- **Found (live, pictures looked at):** after #1714 the six One Piece singles left Google at the first pass (228 to 222 products on the channel). Of 26 Dragon Ball products still on it, 22 show a diagonal SAMPLE mark; each has a picture record from `dbs-cardgame.com/images/cardlist/`. The four Fusion World promos, the remaining four One Piece products (three slabs, one sealed box) and all 192 Pokémon pictures are clean.
- **Change (`shopify_google_channel.py`):** `SAMPLE_WATERMARK_HOST_PATTERN` also matches `dbs-cardgame.com/images/cardlist/`. Same rule otherwise: our own approved photo keeps a listing on Google. Against live data it withholds 28 Dragon Ball Super listings (22 on Google now, 6 Pre-Release ones already off), no Fusion World, no Pokémon, and the same 263 One Piece as before.
- **Effect once deployed:** the six-hourly watch removes the 22 from the Google & YouTube publication only. Shop, eBay, Whatnot, price, stock and pictures are untouched.
- **Tests:** four host-pattern cases added to `tests/test_plan30_google_sample.py`.
- **Also 29 Dec (settings, not code):** Merchant Center UK Tracked 48 policy set to the checkout price with 0 to 2 days' handling and 2 to 3 days' transit, London cut-off; Shopify's sync has reset this figure before.

## 29 December 2026 — Shopify store: returns and shipping policies rewritten to match checkout (store policies only; no backend code)

- **Why:** Merchant Center still shows Misrepresentation on 687 of 687 product entries; the review requested on 13 Dec failed. Google names no page or product; its list asks for clear policies and for Merchant Center data to match the store.
- **Owner (29 Dec):** "Apply both policies".
- **Returns policy (live):** opens with "14 days to change your mind" for every online order; states who pays return postage and that refunds are made within 14 days; the old "All Sales Are Final" list now sits under "After the 14 days". No other section changed.
- **Shipping policy (live):** states the checkout prices (UK Tracked 48 and Tracked 24, free-postage threshold, Europe and other international rates); names Royal Mail only (DPD and FedEx removed); Special Delivery for a card sold above the `posting_rules.py` threshold; lists the countries served (South America and Africa removed); "within 2 working days" as in `posting_rules.py`.
- **How:** Shopify admin policy editor (the connector has no `write_legal_policies` scope). Both live pages were fetched afterwards and contain the approved text in full.
- **Owner rule (29 Dec):** any game's cards may be offered to Google "as long as the images don't have a watermark across it". A Pokémon-only rule was started and removed the same day; nothing of it is on this branch.
- **Not done:** Merchant Center still holds an out-of-date UK Tracked 48 price (Shopify's sync resets hand edits); `snippets/dr-product-structured-data.liquid` still says 0 to 1 days' handling; the "this exact copy" line (`shopify_completeness.py`, `SINGLE_COPY_NOTE`) is unchanged; the six SAMPLE-picture singles are still on Google until the entry below is merged and deployed; identity verification result not confirmed; no review requested.

## 29 December 2026 — Google channel: SAMPLE-picture rule also counts pictures awaiting review, and is re-checked every six hours (branch `claude/charming-hamilton-8ccwyv`; not merged, not deployed; no migration)

- **Owner (29 Dec):** One Piece cards with the SAMPLE mark must not be on Google Shopping; "I need this process automated".
- **Found (live, read only):** 10 One Piece products were on Google & YouTube. Six ungraded singles show Bandai's SAMPLE picture; their picture record is `PENDING`, and the 13 Dec rule (`SAMPLE_WATERMARK_SQL`) looked only at `APPROVED` ones, so it passed them. The other four (three graded slabs with our own photos, one sealed box) are clean. Of 26 Dragon Ball products on Google, the three pictures looked at had no mark.
- **Rule change (`shopify_google_channel.py`):** a Bandai card-list picture that is `APPROVED` or `PENDING` (not revoked) withholds the listing; our own photo must still be `APPROVED` to keep it on Google. Against live data the rule now names 263 of 488 live products (was 257); the six new ones are exactly those six.
- **New (`shopify_google_watch.py`, `TCG_GOOGLE_WITHHOLD_WATCH_ENABLED`, default on):** every six hours, for live listings the rule withholds that are on Google now: remove from the Google & YouTube publication only, read back, one `SHOPIFY_GOOGLE_CHANNEL_WITHHELD` audit row per copy (`source: SCHEDULED_WATCH`). Never offers a product; never touches the shop, Shop, eBay, Whatnot, price, stock or picture. A failed check changes nothing. At most 50 removals a pass. Needs `TCG_SHOPIFY_GOOGLE_PUBLICATION_GID` and the maintenance actor, both already used by the existing rule and loops.
- **Tests:** `tests/test_google_withhold_watch.py` (10): happy path, second pass does nothing, failed check, Shopify error and read-back mismatch on single listings, missing audit counted, cap, dry run, no publication, switch, no publish call in the module.
- **Not done:** not merged or deployed, so the six singles are still on Google; the first pass has not run against Shopify; whether the maintenance actor may write these audit rows under row security is not checked (a refusal is logged and counted, the removal still stands). Not looked into: why a `PENDING` picture is shown on a live listing at all.

## 29 December 2026 — Shopify store: international postage lowered, footer rebuilt, three storefront fixes (store settings and live theme only; no backend code)

- **Owner (29 Dec):** approved in chat: "Publish theme changes" and "Change postage rates".
- **Postage (live, read back with `draftOrderCalculate`, nothing created):** Royal Mail International Tracked is **£10.95** for the Europe market (was £14.99) and **£13.95** for International (Selected Countries) (was £23.99). UK unchanged: Tracked 48 £2.90, free from £50; Tracked 24 £4.95.
- **Where checkout rates live:** the store uses market-driven shipping, so checkout reads each **market's** shipping options (`marketUpdate` → `delivery.shipping`), not the General delivery profile. The profile is inert at checkout; this is why it showed Tracked 48 at £3.95 while checkout charged £2.90. Its two international rates were set to the same new values; its UK rate was left as found.
- **Basis:** Royal Mail online prices from 5 Oct 2026 for International Tracked Large Letter, 100 g: Europe £9.80, rest of world £10.90 to £11.75.
- **Backend:** no rule holds these amounts; postage is read from the order. `tests/test_seller_shipping_charges.py` and `tests/test_shopify_owner_net_postage_policy.py` use £14.99/£23.99 as sample inputs only and were not changed or run.
- **Theme (live theme 206863499611, published):** new `sections/dr-brand-footer.liquid` replaces the two stock footer sections in `sections/footer-group.json`; `blocks/dr-copy-selector.liquid` hides the copy picker when the only copy is the page's own; `templates/index.json` turns off Shop Pay buttons on homepage tiles and gives the Dragon Ball tile a product.
- **Checked live in a browser, desktop and phone:** footer present, old footer gone, no Shop Pay buttons on homepage tiles, product page shows one stock figure.
- **Not done:** footer newsletter form not submitted; `snippets/dr-product-structured-data.liquid` still states £2.90 UK postage only; the older rate tables in `docs/SELLER_WHATNOT_AND_SHIPPING_FULFILLMENT_PLAN.md` and `docs/PHASE2_SYSTEM_MAP.md` are historical and not edited.

## 29 December 2026 — Football jobs no longer freeze the app; Railway waits for GitHub's checks (branch `fix/football-off-web-thread`; not merged, not deployed)

- **Cause:** the football report and publish step did minutes of work on the web server's event loop, so no request was answered (up to four minutes on 29 Dec; restarts about 12 minutes apart on 24 and 29 Dec).
- **Change:** that work runs in a worker thread (`asyncio.to_thread`). No rule, row or switch changed. On 130,200 made-up cards the longest gap fell from 61.8 s to 0.09 s.
- **Live already (settings, not code):** the log-only dry-run report is off; Railway's pre-deploy asks GitHub whether the commit's push checks passed instead of running pytest again.
- **Tests:** `tests/test_football_off_event_loop.py` (3; fail on the old code).
- **Doc:** `docs/FOOTBALL_OFF_EVENT_LOOP_20261229.md`.

## 29 December 2026 — eBay shop categories and shop branding (branch `claude/sweet-heisenberg-eqrpva`; built, OFF; not merged, not deployed)

- **Owner (29 Dec):** the eBay shop subscription is paid for; "make it look like a shop. Sort out the categories and where each card should go"; "we need our logo/branding on the featured shop".
- **Live before this entry (read only):** 252 live eBay listings, all ungraded single cards: One Piece 154 (80 Japanese, 74 English), Pokémon 93 (92 English, 1 Japanese), Dragon Ball 5. Seller connection READY, without eBay's shop scope.
- **Built (`backend/app/ebay_shop_categories.py`, `TCG_EBAY_SHOP_CATEGORIES_ENABLED`, default off):** a fixed layout (Pokémon and One Piece each split English/Japanese, Dragon Ball, Graded Cards); `setup` adds the missing categories through eBay's Stores API, one at a time, read back; `file-listings` files live listings in batches; new listings are filed when published. Where a card goes comes from its own record (game, language, graded). Both write calls are dry run by default.
- **Fails closed:** an uncovered card is not filed and is reported. A category not on the shop is never named. Nothing on the shop is renamed, moved or deleted. A filed listing is read back: still live, same price and quantity. A publication is never stopped by shop categories.
- **Reconnect needed:** the shop scope (`sell.stores`) is asked for on eBay's consent screen only with the switch on, and on token refresh only for a connection recorded as holding it, so today's connection keeps working unchanged.
- **Branding:** eBay takes the shop logo, billboard and description only through Seller Hub. Files at eBay's sizes in `docs/ebay-shop-branding/` (logo 300 and 600 square, billboard 1280 × 290), made from the existing Drop Rate logo; description text in the doc.
- **Tests:** `tests/test_ebay_shop_categories.py` (26). Two tests that pinned the old scope wording now pin the new rule (`test_ebay_cross_channel.py`, `test_ebay_oauth.py`). Full suite passes. `tests/test_exact_printing_guides.py::test_one_piece_refresh_adds_exact_printings_only_with_the_switch` had been failing on `main` since 26 Dec: its stored copy is dated 19 Dec and it was read against today's clock, so after 7 days it counted as out of date. The test now passes its own fixed date; no application code changed for it.
- **Not done:** not deployed; variable not set; eBay not reconnected; no call made to eBay's Stores API (field names from eBay's documentation, not observed); whether the eBay application is allowed the shop scope is unknown; no Founder HQ button; category creation is logged, not in the audit table (no schema change).
- **Doc:** `docs/EBAY_SHOP_CATEGORIES_20261229.md`.

## 24 December 2026 — Sell: "To post" counts only orders not yet posted (branch `claude/confident-dirac-ig3gmy`; not merged, not deployed)

- **Owner (24 Dec, recording):** eBay sales already posted "still show up as to post… it should move away after it's been posted".
- **Cause:** the heading and the Collection chip showed the count of every paid order line. Posting was already being recorded (all five live lines have a posting record); the list just never moved them.
- **Change:** `GET /api/v1/fulfilment/to-ship` also returns `to_post` (lines with no posting record, same owner-bound rows) and lists unposted lines first. The page shows that number, lists only those, and puts posted orders in one closed "Posted · N orders" group below. The Collection chip follows the same number ("N orders to post") and disappears at 0. Heading in the page source is now "To post". No migration, no switch, nothing written.
- **Not changed:** what counts as posted. A label bought in Shopify, eBay's own shipping record, or the seller's "Mark as posted" each record posting, as before. So an order whose label is bought but whose parcel is not yet handed over shows under Posted (live example: #1006).
- **Already in place for eBay (23 Dec):** every 15 minutes the app reads eBay's shipping record and records posted date and tracking number for the exact line. Delivery for eBay lines is still assumed 5 days after posting; there is no carrier feed for them.
- **Tests:** `tests/ui/owner-fulfillment.cjs` (23 scenarios: one waiting and four posted; all posted; missing or bad `to_post` falls back to the full count; capped at the total), `tests/test_owner_fulfillment.py` (second count is owner-bound; unposted first), `tests/test_to_ship_label_coexistence.py`, `tests/test_order_labels.py`.
- **Picture (example data):** `docs/ui/app-redesign-20261223/sell-posted-group-phone-390.png`.
- **Not verified:** the real app; the owner's iPhone.

## 24 December 2026 — Sell: card pictures on orders and sold cards; item screen tidy (branch `claude/confident-dirac-ig3gmy`; not merged, not deployed)

- **Owner (24 Dec, screen recording and two screenshots):** "the card thumbnails should also show up on the sell section"; of the item screen, "these look like ass too, they need improvement".
- **Sell pictures:** each order card and each sold card (phone list) shows a small picture. `GET /api/v1/fulfilment/to-ship` now returns `inventory_id` for each line: the seller's own item, from the same owner-bound join, no buyer detail. `owner-sale-pictures.js` asks the existing `/api/v1/inventory/{id}/image` route, which checks ownership and picks the picture by its own rules (the copy's approved photo, else the exact printing's reference picture, slab pictures only for graded cards). No picture leaves a blank tile. Only with `TCG_UI_SELL_ENABLED` on; near the screen, four at a time. No migration.
- **Item screen (behind `TCG_UI_COLLECT_ENABLED`, `drui-collect.css`):** the removal question is a light amber box with a red "Confirm removal" and an outline "Cancel change"; selling channels are one row each (logo, then what is happening); "Item details" closed is one row.
- **Quantity is a stepper (owner: "+ or - quantities should be simple enough to remove or add a card"):** minus, the number, plus. They are the page's own "Remove this copy" and "Add another copy" buttons (names kept for screen readers). A tap still only proposes the change; "Confirm" makes it, as before, so stock never changes on a stray tap.
- **Removed from view on the item screen (still in the page):** the sentence explaining the two quantity buttons; the pill under each channel and the eBay footnote, which repeated the channel's own line.
- **Not changed:** the removal question still names the exact copy's stock code. An existing test requires it, so the wrong copy cannot be removed by mistake.
- **Tests:** `tests/ui/owner-sale-pictures.cjs` (new, 6 checks), `tests/ui/drui-collect.cjs` (12), `tests/test_owner_fulfillment.py` (the ID comes from the owner-bound join and is returned). `drui-collect-browser.py` and `drui-sell-browser.py` fixture parts: 0 failures.
- **Pictures (example data):** `docs/ui/app-redesign-20261223/sell-pictures-orders-phone-390.png`, `item-tidy-phone-390-before-after.png`.
- **Seen in the owner's recording, not fixed here:** "To post 5" counts orders already posted or delivered; next payout "~£0.00" beside "Awaiting clearance £72.08"; "Print label" opens a blank page for about four seconds and iOS then says the page did not finish loading; "Loading your account…" covers the two buttons for about five seconds on opening; "Payout account ready" is drawn as a button.
- **Not verified:** the real app with real pictures; the owner's iPhone.

## 24 December 2026 — Pricing round two: football at two sellers, Naruto eBay UK sweep, Japanese-only figures, Dragon Ball feed back (switches off until released)

- **Owner (24 Dec):** football rule "Let's change that rule then to have pricing for football"; Naruto eBay UK sweep "Let's do that then"; mixed-language Japanese guides "Change this to find a better solution that's accurate"; old Dragon Ball feed "Bring those back". Three child sessions, all served on Opus 5.5.
- **Football, `TCG_FOOTBALL_MIN_SELLERS` (3 default, 2 allowed):** with exactly two sellers the figure is the lower ask, only when the higher is within 25% or GBP 1.00. Measured on production observations: 314 base cards priced at three, 612 at two. Migration `20261224180000_football_two_sellers.sql` (seller-count check 3 to 2 only). Lines holding a shown price are re-read inside the three-day life. `docs/FOOTBALL_TWO_SELLERS_NARUTO_20261224.md`.
- **eBay shares, `TCG_EBAY_SHARES_ENABLED` (default off):** `backend/app/ebay_shares.py`, guaranteed shares of eBay's 5,000 Browse calls; needed for the Naruto share. `docs/EBAY_SHARES_20261224.md`.
- **Naruto, `TCG_NARUTO_SET_SWEEP_ENABLED` / `..._APPLY_ENABLED`, share `TCG_EBAY_SHARE_NARUTO` (default 0):** `backend/app/naruto_set_sweep.py`, 88 search units, match by printed code plus name, football price rule. Yield unmeasured until the dry run.
- **Japanese One Piece / Fusion World, `TCG_JAPANESE_LANGUAGE_PRICES_ENABLED` / `..._APPLY_ENABLED` / `TCG_JAPANESE_MIXED_GUIDES_WITHDRAWN`:** the 3,779 mixed rows are on the right Non-English Cardmarket product, but that product mixes Japanese, Chinese and Korean copies. Japanese-only CardTrader offers give 2,196 of them a figure; the mixed guide understates Japanese cards by roughly 30-40%. Showing them needs the owner's go (4 Dec: CardTrader identifies cards only). `docs/PRICING_JAPANESE_ACCURATE_20261224.md`.
- **Dragon Ball PokeWallet feed:** stopped by two settings, not a fault: coverage-first left on since 29 Oct, then the 4 Dec master switch. Returns Cardmarket-only (the old TCGplayer US fallback is removed), refresh-only mode, One Piece on its own switch. Up to 288 Masters cards return; 283 that were US figures stay unpriced. `docs/PRICING_DBS_FEED_20261224.md`.

## 24 December 2026 — Sell screen reworked: orders as clean cards, one main button each (branch `claude/confident-dirac-ig3gmy`; behind `TCG_UI_SELL_ENABLED`; not merged, not deployed)

- **Owner (24 Dec, phone screenshots):** "The 'Sell' page layout is trash to be honest, looks horrible it needs to be cleaner and smoother and simpler."
- **Orders tab, top to bottom:** the orders, next payout on one row, the sold list, then "Sales totals" folded shut. Orders are cards on the page itself, as on the approved `Selling` screen, not boxes inside a box inside a box.
- **One order card:** order number and state; the card's name with its price on the right; one main button; quiet lines; where the money is, as the last line.
- **One main button a card:** the label button ("Get label" / "Print label") when the app has the label; else "Mark as posted"; else "Post this order". Where one of the first two is there, "Post this order" is a text link.
- **Removed from view (still in the page; the switch brings all of it back):** "Post this order" on a card that is posted or on hold (a held card says "do not post"); a delivery line that only repeats the card's label ("Posted" under "Posted"); the founders' routine line "Shopify Shipping verification available." (any other words in that slot stay); the sentence under "Next payout" (the "Estimated" / "Available now" tag stays); the small explanations under three of the four totals (the commission rate stays).
- **Sold cards, payouts and sale breakdowns on a phone:** one card of rows in place of a box per line. An "amount" that is words ("Fees not settled yet") is drawn as a small note, so a figure and a sentence no longer take turns in the same place.
- **How:** `drui-sell.css` and `drui-sell.js` only. The price, the totals and the payout card are the page's own elements, moved; the script makes no request and works out no figure. No server change, no migration, no new switch.
- **Not changed:** every request, figure, rule and route; For sale; the Stripe and payout frequency panels on Payouts; the screen with the switch off.
- **Tests:** `tests/ui/drui-sell.cjs` (11 checks: moved price, states, repeats, totals fold, off and fail-closed). `tests/ui/drui-sell-browser.py` fixture part: 0 failures (contrast, sideways scroll, 44 px controls, script-not-run identical to the shell). Its real-app part was not run.
- **Pictures (example orders, not live data):** `docs/ui/app-redesign-20261223/sell-rework-orders-phone-390-before-after.png`, `sell-rework-payouts-phone-390-before-after.png`, `sell-rework-orders-desktop-after.png`.
- **Not fixed here (figures and states, not layout):** proceeds above revenue at 0% commission; "9 pending" beside "confirmed"; order #1006 listed under "To post" while posted. Each needs its own look at the data.
- **Not verified:** the real app; the owner's iPhone.

## 24 December 2026 — First screen: no coverage box above weekly movers; wanted cards have pictures (branch `claude/confident-dirac-ig3gmy`; not merged, not deployed)

- **Owner (24 Dec, phone screenshots):** "We should remove that information box in the weekly movers" and, of the wanted list, "We need thumbnails of those cards".
- **Weekly movers:** with `TCG_UI_COLLECT_ENABLED` on, the "Weekly comparison coverage" box is hidden when movers are listed (`drui-collect.css`, one rule). With no movers the box is the only thing there and stays, since it says why. The founder dashboard's copy (`dashboard-shell.js`) is unchanged.
- **Wanted list:** each row carries the exact printing's reference picture (`owner-wanted.js`, `owner-wanted.css`). The page sends the card's own key (provider, game, language, printing) to the existing signed-in route `/api/v1/catalogue-browser/reference-image`; the server finds the picture. No address comes from the page, and another printing or language is never shown instead. No picture, a provider failure or a signed-out page leaves a blank tile and the row reads as before. Asked for as a row nears the screen, four at a time. No switch, no server change, no migration.
- **Production (read only, 24 Dec):** all 246 wanted cards have a reference picture address on a host the route accepts (205 Pokémon Japanese, 41 One Piece). Whether each host answers was not tested.
- **Tests:** `tests/ui/owner-wanted-pictures.cjs` (7 checks, added to `npm test`), `tests/ui/drui-collect.cjs` (11 checks). Wanted list drawn at 390 px with example pictures: no sideways scroll, tile 44 by 62 px.
- **Not verified:** the real app with real pictures; the owner's iPhone.
## 24 December 2026 — Pricing: measured coverage, pre-release stamped Dragon Ball prices, Japanese CardTrader asking (switches off until released)

- **Owner (24 Dec):** "Let's get pricing on everything then". Three child sessions (Opus 5.5) measured every gap read-only and built what an existing source can honestly price.
- **Measured (CATALOGUE_COVERAGE 16:14 UTC):** Magic 146,706 of 154,015 (95.3%), Lorcana 3,412 of 3,519 (97.0%), Yu-Gi-Oh! 40,197 of 45,622 (88.1%); Pokémon English 20,716 of 21,440, Japanese 10,227 of 13,361; One Piece English 3,599 of 4,785, Japanese 3,028 of 5,032; Dragon Ball Masters 5,758 of 9,255; Fusion World English 2,296 of 4,636, Japanese 751 of 3,499; Naruto 0 of 7,166; football 314 of 71,912. Full table and reasons: `docs/PRERELEASE_PRINTING_GUIDES_20261224.md`.
- **Corrections to earlier statements:** comics and manga are not starved of eBay calls (the book job spends its own 500 every night; 52 of 374 visible books priced, 98 waiting for eBay US). Football is not call-limited either: all 27 lines were swept by 23 Dec; the limit is the three-UK-seller rule against a thin UK market. eBay's real cap is 5,000 Browse calls a window.
- **Built 1, `TCG_PRERELEASE_PRINTING_GUIDES_ENABLED` (default off):** `backend/app/prerelease_printing_guides.py`. Stamped pre-release Dragon Ball printings priced from their own Cardmarket product, reviewed releases only (Fusion World FB03, FB05; Masters Series 6, 7), every link checked against pictures. Replay: 261 newly priced (Fusion World 103, Masters 158). No display rule changed.
- **Built 2, `TCG_CARDTRADER_JAPANESE_GUIDES_ENABLED` and `..._APPLY_ENABLED` (default off):** `backend/app/cardtrader_japanese_guides.py`. Base Japanese printings of One Piece and Fusion World from CardTrader offers whose own language is Japanese, existing three-seller and spread rule. Replay: 208 would be priced (Fusion World 201, One Piece 7); the limit is how few Japanese copies are offered. Needs the owner's go: the 4 Dec decision was that CardTrader identifies cards only.
- **Not merged:** `claude/pricing-ebay-shares` (`ebay_shares.py`, guaranteed shares of the eBay allowance); it changes neither books nor football coverage today.
- **No route found:** Naruto (only eBay UK, needs a set sweep), football beyond what the UK market lists three-deep, One Piece parallels (needs a source naming each printing), vintage Japanese Pokémon, figures (eBay route built 19 Dec, off by owner decision).
- **Raised for the owner:** 3,779 Japanese One Piece and Fusion World rows show a Cardmarket guide that mixes languages.

## 24 December 2026 — Comics: Marvel/DC crossovers listed under both publishers (switch off until released)

- **Owner (24 Dec):** a comic is filed under whoever published it; a Marvel/DC crossover can sit under both.
- **Data correction (owner approved, 24 Dec, live):** "DEADPOOL BATMAN #1" (catalogue id `185de3d6-93ae-4d45-8efa-b57f44bbb99b`, seller-entered, publisher text "Marvel; DC", one DRAFT stock item) moved from `OTHER_COMICS` to `MARVEL_COMICS` in `tcg.catalogue_product_profiles` and `tcg.comic_printing_details` (two rows, guarded on the old value). Identity status left `NEEDS_REVIEW`; nothing else changed.
- **Live before this entry:** PR #1703 merged (`ed10fd09`), `TCG_COMICS_MARVEL_DC_ONLY_ENABLED=true`, deployed 14:18 UTC, `/health/ready` 200, no 5xx.
- **Built:** `backend/app/comic_crossover.py`, switch `TCG_COMICS_CROSSOVER_BOTH_ENABLED` (default off). On: a `MARVEL_COMICS` comic whose publisher fact also names DC is listed when browsing DC, and the mirror case; it stays under its own publisher with its own label, and the full comics list shows it once. Display grouping only: no row changes, no migration.
- **Match is exact:** publisher text split at `;`, `/`, `&`, `,`, ` and `; a whole name must equal a reviewed alias (`marvel`, `marvel comics`, `dc`, `dc comics`). "DC Thomson", "Marvelous" and non-ASCII text do not match. `OTHER_COMICS` and manga are never crossovers.
- **Production (read only):** the rule matches exactly one comic today, the one above.
- **Known limit:** a direct API call with `system_code=DC_COMICS` and no group shows a crossover's set as its own Marvel tile; the app always sends the group.
- **Tests:** `tests/test_comic_crossover.py`, `tests/comic_crossover_postgres.py` (PGlite as CI runs it and native PostgreSQL 16; 168 lists over three routes, two owners, Marvel/DC-only switch off and on). Full pytest passed. Built by a child session confirmed on Opus 5.5.

## 24 December 2026 — Postage labels: a card Shopify already shows as sent is picked up when the seller taps it

- **Owner request (24 Dec):** the app should know when a label has been bought in Shopify or eBay so sellers can print and finish the order in the app.
- **Already in place:** every 15 minutes the app reads Shopify and eBay and records posted + tracking for the exact order line (`order_posting.detect_posted_from_shopify`, `ebay_posting_detect`); a label bought in Shopify admin prints from the app (PR #1704).
- **New:** when a seller taps Get label on a card Shopify already shows as sent, the same read-only check runs for that one card straight away, records it as posted and shows Print label, instead of "do not post it until Drop Rate has checked" for up to 15 minutes. Nothing is bought; Shopify is not changed.
- **Not possible (eBay):** the label file for a label bought in eBay Seller Hub cannot be fetched. eBay's label API (Logistics) is limited release and only returns labels created through it. eBay labels still reach a seller by the founder upload built 2 Dec (`order_labels.py`).
- **Production settings (24 Dec, owner approved):** `TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS` set to Shopify's label file host; daily limits 25 labels / £125.
- **Files:** `backend/app/shipping_labels.py`, `backend/app/order_posting.py`, `tests/test_label_sent_in_shopify_now.py`.

## 24 December 2026 — Postage labels: Print label for a label bought in Shopify admin

- **Owner request (24 Dec):** the label for order #1006 was bought in Shopify admin; it should still print from the app.
- **What:** when a card is recorded as posted from Shopify's own fulfilment and the app has no bought label of its own, the order shows **Print label**. Printing looks up that exact fulfilment, checks it belongs to the order and contains the card, and serves its label document. Reads only: nothing is bought, no label row is written or counted. Same access rule as before (the card's seller or a founder), same allowed-hosts rule.
- **No switch of its own:** only while `TCG_SHOPIFY_LABELS_ENABLED` is on. No schema change.
- **Files:** `backend/app/shipping_labels.py`, `backend/app/shopify_shipping_labels.py`, `tests/test_label_print_shopify_bought.py`.
- **Not covered by a real-database test:** the two columns added to the parcel read are exercised by the existing journey test, but the "posted from Shopify, then print" path is unit-tested with fakes only.

## 24 December 2026 — Comics: Marvel and DC only in the catalogue (switch off until released)

- **Owner (24 Dec):** "with comics, lets only keep Marvel and DC comics, remove all the other excessive comics". Hidden, never deleted; no migration, no row changed.
- **Already in place:** the 4 Dec hide (migration `20261204210000`, profile status `HIDDEN_OUT_OF_SCOPE`) had hidden 547 of the 548 `OTHER_COMICS` from browse. It kept Image and Dark Horse single issues, anything a seller held and anything added later, and it never covered the seller import search or `/api/v1/catalogue/search`.
- **Built:** `backend/app/comic_scope.py`, switch `TCG_COMICS_MARVEL_DC_ONLY_ENABLED` (default off). On: every `OTHER_COMICS` (and legacy `COMICS`) product is left out of browse, search, set tiles, counts and both plain searches; the Indie and Other tiles are not offered; a direct request for those groups answers an empty page. Off: every query as before (tested).
- **Still visible:** a hidden comic the signed-in owner has in stock, to that owner only; founders in `/api/v1/catalogue/search`. Inventory, orders, listings, settlement, Shopify and manga are not touched.
- **Look-ups:** `book_asking.plan` no longer queues hidden comics for eBay calls. Stored prices are kept.
- **Production effect (read only, 24 Dec):** browse hides 1 more product, "DEADPOOL BATMAN #1", a seller's DRAFT item filed as `OTHER_COMICS` with publisher "Marvel; DC". The two plain searches stop returning all 548.
- **Unchanged, owner decision needed:** an exact barcode scan still identifies a hidden comic as itself and the seller can add it as private stock; refiling Deadpool/Batman as Marvel or DC is a data correction needing approval.
- **Tests:** `tests/test_comic_scope.py` (26), `tests/comic_scope_postgres.py` (paging, counts, set tiles, two owners, both searches), UI category script. Full pytest and `tests/ui` passed.

## 24 December 2026 — Postage labels: first live try, posting address in Sell and Profile, clearer order card

- **First live try (24 Dec, order #1006):** switched on in production (`TCG_SHOPIFY_LABELS_ENABLED`, `TCG_SHOPIFY_LABEL_BUYER_SERVICE_ENABLED`, daily cap 1). Shopify refused with `TERMS_OF_SERVICE_NOT_ACCEPTED`; nothing was bought. The owner then bought that label in Shopify admin (Royal Mail Tracked 48, £2.95 as reported by the owner). **Not yet proven:** a label bought through the app. The next Shopify order is the test.
- **What changed (no switch of its own; all of it only shows while labels are on):**
  - That refusal now has its own plain wording (`SHOPIFY_LABELS_NOT_READY`), and a Shopify refusal no longer says "Drop Rate will send you the label".
  - Posting address: asked once at the top of Sell when none is saved, and kept in Profile to change. Same routes and table as before (`/api/v1/fulfilment/posting-address`); the owner page carries `data-postage-labels="on"` only while labels are on, so nothing is asked while they are off.
  - Order card: the label area sits under the order details; while the app's label is the route the tracking box and "Mark as posted" are hidden behind "Post without this label".
- **Removed from view:** on a card with Get label / Getting label / Print label, the tracking number box, "Mark as posted" and its help line, until "Post without this label" is tapped. They are unchanged on every other card.
- **Files:** `backend/app/shipping_labels.py`, `backend/app/ui_shell.py`, `backend/app/main.py`, `backend/app/static/owner-labels.js`, `owner-labels.css`, `drui-sell.css`, tests `tests/test_label_polish.py`, `tests/ui/owner-labels.cjs`.
- **Not done:** daily limits still at the test setting; `TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS` not set (needs one app-bought label first); address is not asked on the create-account page.

## 23 December 2026 — Postage labels: buy the buyer's chosen service when Shopify's codes are unknown (built, OFF)

- **Why:** the Print label button (built 2 Dec, `TCG_SHOPIFY_LABELS_ENABLED`, off) was blocked on Shopify's carrier and service codes. Shopify publishes no list of them and they cannot be read through the API.
- **What:** `TCG_SHOPIFY_LABEL_BUYER_SERVICE_ENABLED` (default off). With no codes set, the app names no rate, so Shopify buys the delivery method the buyer chose at checkout. The app first checks that method plainly is the required Royal Mail service (Tracked, or Special Delivery over £75) and refuses otherwise. All other label rules unchanged. No migration.
- **Files:** `backend/app/shipping_labels.py`, `backend/app/shopify_shipping_labels.py`, tests in `tests/test_shipping_labels.py`, `tests/test_shopify_shipping_labels.py`, `tests/shipping_labels_postgres.py`. Doc: `docs/SHOPIFY_SHIPPING_LABELS_20261202.md`.
- **Checked live, read-only (23 Dec):** label tables exist in production (0 rows, 0 posting addresses); order #1006's fulfilment order is OPEN, method "Royal Mail Tracked 48", GB.
- **Not done (each needs the owner's yes):** switching on; the first real paid label; setting `TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS` after it. Not checked: the Drop Rate Shopify app's label scopes; Shopify Shipping terms accepted.

## 23 December 2026 — Public pages in the light look, behind `TCG_UI_PUBLIC_ENABLED` (built, OFF)

- **Owner request (23 Dec):** landing page (app.droprate.co.uk) and sign-in page to match the new look. The brief had no approved design for these; this applies the approved colours and type to the existing pages.
- **Pages:** landing (`seller-hub-launch.html`), sign in (`#auth-view` on `/app`), create account (`/owner/join`).
- **How:** `stamp_public` in `backend/app/ui_shell.py` adds a body mark and two stylesheets (`dr-ui.css`, `drui-public.css`). No script. No markup, wording, link or form change. The founder dashboard behind sign-in on `/app` is not restyled (rules apply only to `#auth-view`).
- **Kept dark on purpose:** photo tiles, slab cards, the auction preview mock, app-store badges.
- **Tests:** `tests/test_ui_public.py`. Pictures: `docs/ui/app-redesign-20261223/public-light-phone-390.png`, `public-light-landing-desktop.png`, `public-light-signin-desktop.png`.
- **Not done:** `/join` (founder invite page) and the password-reset forms were not pictured; variable not set in Railway.

## 23 December 2026 — UI-9: the in-app Shop, behind `TCG_UI_SHOP_ENABLED` (built, OFF)

- **Owner go-ahead (23 Dec):** a built-in Shop in the app, connected to Shopify.
- **What it is:** Shop on the bar (Collection / Shop / Search / Scan / Sell / Profile). Lists the store's in-stock items with search and filters; Add builds a basket (up to 20); Checkout hands over to Shopify's own checkout.
- **How listings are read:** `backend/app/ui_shop.py` reads the store's public product list (`<store>/products.json`) server side, kept 5 minutes. No Shopify key, nothing written to Shopify. Only single-variant, in-stock, priced products are listed.
- **How checkout is made:** a Shopify cart link (`<store>/cart/<variant>:1,...`). No payment detail, address or order exists in the app; no new order path. Before the link is given the list is read again (at most 30 seconds old) and a sold item is refused and removed from the basket. The page opens only the store's own cart address.
- **Fails closed:** store unreachable or unreadable = message, no list, no checkout link. Switch off = routes answer 404 and the page is unchanged.
- **Tests:** `tests/test_ui_shop.py`, `tests/ui/drui-shop.cjs` (8 checks). Pictures: `docs/ui/app-redesign-20261223/ui-9-shop-phone-390.png`, `ui-9-shop-desktop.png` (real store products; the first card is an example).
- **Checked live, read-only:** the store list returns 489 in-stock items through this code.
- **Not done:** no test purchase (the brief's acceptance asks for one: it spends money and is the owner's to make); variable not set in Railway; nothing tells the buyer which account bought, so an order is matched by the email typed at Shopify's checkout, as on the website.

## 23 December 2026 — Orders screen tidied (behind `TCG_UI_SELL_ENABLED`)

- **Why (owner's phone check):** the order cards looked messy: two blue buttons, a long stock code, technical notes.
- **Change (`drui-sell.js`, `drui-sell.css`, sell switch only):** card name is the title, order number beneath it; "Post this order" is the one main action, "Mark as posted" is an outline button beside the tracking field, "Check Shopify" is a text link; the eBay label note sits flat on the card.
- **Removed from view:** the `INV-…` stock code on the card line (kept as the line's tooltip) and the founder-only technical reasons list under a held order (the plain sentence stays; "Check Shopify" still gives the reasons). No action is hidden; every button does what it did.
- **Tests:** `tests/ui/drui-sell.cjs` (9 checks); pictures `docs/ui/app-redesign-20261223/orders-tidy-phone-390.png` and `orders-tidy-desktop.png`, drawn with example orders, not live data.

## 23 December 2026 — Owner's phone check: greeting line removed, Search on the bar (branch `claude/admiring-cannon-4so2nn`; not merged, not deployed)

- **Owner (23 Dec, on his phone, test account):** "There's a message at the top that says 'Welcome back, drop rate dash test account'. I think we can remove that." and "the search ... it's not on the bar anymore. I think it should still be on the bar."
- **Greeting:** with `TCG_UI_COLLECT_ENABLED` on, the line above "Your collection." is hidden (`drui-collect.css`, one rule). The account name is still on Profile.
- **Bar:** with `TCG_UI_SHELL_ENABLED` on, the bar is Collection / Search / Scan / Sell / Profile (`drui-shell.js`). Search opens the page's own search screen and is marked while it is open. This changes the approved bar, at the owner's request. "Search and add" on the first screen stays.
- **Sold cards (owner's screenshots, founder account):** every sold card read "Fees not settled yet". Production records (read-only, 23 Dec): the four eBay sales have their eBay fee recorded; only their postage cost is not. UI-6's rule had treated "fees and postage both recorded" as one test. Now: with the fee recorded the amount shows and the status reads "Postage cost not recorded yet"; "Fees not settled yet" is kept for a sale with no fee recorded (Shopify #1006 today). `owner-portal.js`, behind the sell mark; uses the server's own `fees_reconciled`.
- **Shop on the bar:** asked for in the same check. Not added: Shop is UI-9, which is not built, and a bar item needs somewhere to go. Waiting on the owner's choice.
- **Tests:** `tests/ui/drui-shell.cjs` (bar order with and without Shop; Search marked on the search screen), `tests/ui/drui-collect.cjs` (greeting rule; name on Profile), `tests/test_ui_shell.py`. `drui-collect-browser.py` fixture part: 0 failures after the greeting change.
- **Not verified:** a real iPhone. Both switches are on in production, so these show as soon as this is merged and deployed.

## 23 December 2026 — Selling screens simplified on top of UI-6 (branch `claude/app-rework-simplify`; behind `TCG_UI_SELL_ENABLED`, default off)

- **Owner (23 Dec, morning):** the Claude Code session's screens did not read as the approved design; finish it. Reviewed PRs #1690, #1691 and #1692: the shell and collect screens match the design; the selling screens had the right tabs but kept the old interiors (small capital labels, lines repeating the heading, grids of boxes showing a dash, the proceeds figures twice).
- **Changed, under the sell switch only (`drui-sell.css`, `drui-sell.js`):** the small capital labels and repeated description lines give way; each totals grid becomes one card of rows (label left, figure right); "To prepare" reads "To post"; the order button reads "Post this order" (same action as "Fulfill"); the routine line "Each sold card below says what to do next." is hidden while any other message in that slot still shows; Previous/Next show only when there is another page; For sale no longer repeats the proceeds figures that Payouts shows.
- **Not changed:** no request, figure, rule or route. Nothing is removed from the page; with the switch off the app is exactly as before.
- **Looked at:** `tests/ui/drui-sell-browser.py`, `drui-shell-browser.py` and `drui-collect-browser.py` fixture parts at 390 px and 1,440 px in headless Chrome: no failures (contrast, sideways scroll, one main button, 44 px controls). Picture: `docs/ui/app-redesign-20261223/before-after-phone-390.png`. The real-app parts and the pytest and jsdom suites were not run locally; CI runs them.
- **This branch carries PRs #1690 to #1692 unchanged underneath**, so the three switches can merge as one pull request.
- **Outstanding:** Search and add, the scan sheet (UI-5) and Shop (UI-9) are not restyled. No real-phone check.


## 23 December 2026 — Sold eBay cards marked posted from eBay's shipping record (built, OFF)

- **Why (owner, 23 Dec):** four eBay orders that were sent and delivered weeks ago still showed as waiting to post. Production had no posting record, tracking event or label for any of them; nothing in the app read eBay's shipment.
- **Built:** `backend/app/ebay_posting_detect.py`. Every 15 minutes (and on the founder's "check deliveries" action) it reads eBay's shipping record for each sold eBay order line that has no posting record. A shipment naming the exact line, with a shipped date, writes the same posting row a hand confirmation would (shipped date, carrier, tracking number). One row per order item; a retry writes nothing. The existing rule then applies: delivered is assumed 5 days after posting unless a founder records it.
- **Fails closed:** eBay unreadable, line not named, or no shipped date = left waiting. Reads eBay only; never writes to eBay. Tracking the table would refuse is dropped, the posting still recorded. Tracking source is stored as `SELLER` (the table has no `EBAY` value; no schema change).
- **Switch:** `TCG_EBAY_POSTED_DETECT_ENABLED` (default off).
- **Tests:** `tests/test_ebay_posting_detect.py` (exact line, another line of the same order, no date, bad data, provider failure, retry, clamped dates, DROP_RATE poster, switch off or unreadable, wiring).
- **Not done:** variable not set in Railway; no live eBay read made yet, so the field names of a real eBay shipment are from eBay's documentation, not observed. Carrier "delivered" for eBay parcels is still the 5-day rule: no carrier feed.
## 23 December 2026 — Weekly movers can count Cardmarket guide changes (built, OFF)

- **Why:** weekly movers always said "No current values to compare". They count UK-sold values only, and the newest eBay sold-price snapshot in production is dated 1 Nov 2026, so no item qualified. Why eBay sold prices stopped is a separate open fault.
- **Owner decision (23 Dec):** do both: count Cardmarket guide changes, and get eBay sold prices flowing again.
- **Change:** `backend/app/inventory_market_movers.py`. With `TCG_WEEKLY_MOVERS_GUIDES_ENABLED=true` an item whose Market Value is a current Cardmarket guide estimate (pricing rule 1) is eligible. It is compared only with an earlier guide for the same reference and quote (the history query already required this) and is marked `GUIDE_ESTIMATE`, never a sold-price movement. Off or unreadable = UK-sold only, as before. No price is chosen, stored or changed; read-only.
- **Tests:** `tests/test_inventory_market_movers.py` (on, off, unreadable value, stale, wrong state, value mismatch, sold item never borrows a guide), `tests/inventory_market_movers_postgres.py` (real database: guide change shown with the switch, other owner sees nothing, no snapshot written).
- **Production, read-only check:** 333 held guide series are current; all 333 have a guide 6 to 8 days older and 216 differ. 263 pass the "reference still current" rule.
- **Not done:** variable not set in Railway; eBay sold-price stoppage not yet diagnosed.

## 23 December 2026 — UI-6: Selling as one area with three tabs, behind `TCG_UI_SELL_ENABLED` (branch `claude/ui-6-selling`, on top of UI-4; default off; no migration; not deployed, switch not turned on)

- **Owner (23 Dec):** after the collect screens, build UI-6: Sales, Payouts, Settlements and Balance become one Selling area with three tabs, Orders, For sale, Payouts (approved screen `Selling`, PR #1689).
- **Switch:** `TCG_UI_SELL_ENABLED`, default off, and it does nothing unless `TCG_UI_SHELL_ENABLED` is also on. It is independent of `TCG_UI_COLLECT_ENABLED`. On, `/owner` gains one more marker, `drui-sell.css` and `drui-sell.js`.
- **Fail closed:** every rule in `drui-sell.css` waits for the mark `drui-sell.js` sets as its last step. If that script does not run, the selling screens are the shell's (browser check: 0 pixels differ) and the bar's Sell opens the screen it opens today.
- **Tabs:** one title, "Selling", and three tabs. Each tab opens a screen the page already has, through the page's own navigation: Orders is the old Orders screen, For sale is the old Selling screen, Payouts is the old Payouts screen. The bar's Sell opens Orders. The tabs are `drui-tabs`, a new shared part in `dr-ui.css` (reference page and style-set note updated).
- **Orders:** orders to post come first, each with its own label ("To post", amber) and one main button. The page's "Next payout" card is moved here from the old Selling screen, the same element, so its date and amount are written by the same code. Totals and "Your sold cards" follow.
- **"You receive":** a sold card shows what you receive only when its fees and postage are recorded (the server's own `financials_complete`, the test behind the Status column). Until then the cell reads "Fees not settled yet", on the desktop table and the phone cards. The sale price, commission and deductions columns are unchanged.
- **Payouts:** unchanged content. Sale breakdowns is reached from a link at the end of Payouts ("See how each sale was worked out") and has "‹ Payouts" to return; the Payouts tab stays marked while it is open.
- **Removed when on:** the three link cards at the top of the old Selling screen (Your listings, Orders, Payouts) and its "View orders" button: the tabs replace them. The old Selling screen's "Ready to be paid" box with "Payout settings": the same figure is on the Payouts tab. Its "Payouts →" link beside "Your proceeds". The "← Selling" back buttons on Orders, Payouts and Sale breakdowns. On Profile, the "Orders" and "Sale breakdowns" rows: one "Payouts" row remains, and "Sales channels" stays.
- **Not built, and why:** the approved screen's order card has "Mark as posted" and "Print label" as two buttons. Today both live inside the page's four-step "Fulfill" sheet (check, packing slip, label, confirm posted). Splitting them changes the posting flow, not its look, so the button still reads "Fulfill" and opens the same sheet. The approved card also shows each order's picture and one "You receive after fees" line per order; the page's order cards and sold list are kept as they are and only restyled. Sale breakdowns keeps its own table.
- **Page script touched:** `owner-portal.js`, one statement behind the mark only `drui-sell.js` sets (the "Fees not settled yet" words). `drui-shell.js`: Sell opens Orders once the sell script has run. `owner.html`, `owner-fulfillment.js`, `owner-quick-sell.js`, `owner-imports.js`, `owner-labels.js` and `hub-experience.js` are not edited.
- **Tests:** `tests/test_ui_shell.py` now 22 test functions (sell needs the shell and is apart from collect; switch by environment; page byte-identical when off; stylesheet waits for its script; script makes no request and reads no amount; the page script's one statement). `tests/ui/drui-sell.cjs`, 8 jsdom checks, added to the CI list: tabs and titles, no request, the moved payout card still written by the page, breakdowns there and back, settled and unsettled rows, order label colours, Profile rows, loaded twice, three switch-off cases, five fail-closed cases. Full `tests/ui` list and the full pytest suite pass locally.
- **Looked at:** `tests/ui/drui-sell-browser.py` (a tool, not in CI): the four screens at 390 and 1,440 px, before and after, on the offline fixture with two synthetic sold cards; then the real app locally with both switches on (no security-policy block, no page error). 0 failures. Pictures: `docs/ui/app-redesign-20261223/ui-6/`.
- **Not verified:** a real iPhone. An account with real orders, payouts and a connected Stripe account (the fixture has one order to post and no payout history). An eBay order card and an order on hold. The four-step Fulfill sheet is not restyled by this task and was not re-checked beyond the shell's own check.
- **Open fault this touches:** Shopify order #1006 has no postage or payment fee recorded (listed in the brief, 22 Dec). With the switch on its row would read "Fees not settled yet", which is the truth; the fault itself is a separate task.
- **Unchanged:** every route, permission, fee, commission, payout rule and piece of data. No amount is worked out in the page.

## 23 December 2026 — UI-4: collect screens in the approved layout, behind `TCG_UI_COLLECT_ENABLED` (branch `claude/ui-4-collect`, on top of UI-3; default off; no migration; not deployed, switch not turned on)

- **Owner (23 Dec):** after the shell, build UI-4: summary, Collection list, Item, Search and add, to the approved screens (`Main`, `Collection`, `Item` in `docs/ui/app-redesign-20261223/`, PR #1689). Scan and Search are the two ways to add.
- **Switch:** `TCG_UI_COLLECT_ENABLED`, default off, and it does nothing unless `TCG_UI_SHELL_ENABLED` is also on. On, `/owner` gains one more marker, `drui-collect.css` and `drui-collect.js`.
- **Fail closed:** every rule in `drui-collect.css` waits for the mark `drui-collect.js` sets when it finishes. If that script does not run, the screens are the shell's (browser check: at most 26 pixels of 1,296,000 differ).
- **Summary:** one main button, "Scan an item", and "Search and add" beside it, replacing "Add item" and "Scan". Two figures (items, market value) with the page's own wording, including "x of y valued". The page's waiting-orders notice is one row with a "To post" label and still opens Orders. Recently added is a list of rows, each with its value; a card with no value says "No price yet". "Top valued items" and "Weekly top movers" are not on the approved screen and are kept below.
- **Collection:** title and count, search field, Filter, then quick filters (All, the first four games the account has, Graded) that set the page's own filter (`DropRateCollection.setFilters`). Cards show picture, labels, name, set and number, value.
- **Item:** on a phone it fills the screen, with "‹ Collection" as the way back. Order: card, market value, Sell, copies, full details, selling channels. "Remove this copy" is the red link.
- **Search and add:** an "Other ways to add" link at the end opens the page's own Add sheet without its Scan and Search rows, leaving comics and manga, sports cards and figures, and import.
- **Moved, not removed:** grid/list switch and Refresh are now inside the Filter sheet (the same buttons, moved with their handlers). The Add menu's three other routes are behind "Other ways to add". An empty collection's "Add an item" still opens the whole Add sheet.
- **Removed when on:** "Add item" and "Scan" at the top of the Collection list (both are on the summary; Scan is on the bar). The "Sell" button on each collection card (Sell is on the item). "View collection" and "Collection →" on the summary (duplicates of "View all"). The "At a glance" heading and the line under the title. The "In collection" label where it would be on every card; "Not on sale yet", "On sale" and other states still show.
- **Not built, and why:** the approved Item screen has "Edit details" and "Add a photo". For an ordinary card neither exists today, and editing a card's identity is not a look change (CLAUDE.md section 9). They need their own task and an owner decision. "You paid" and "Your selling price" rows are likewise not added: the item's own Sell step still shows the price.
- **Page script touched:** `owner-portal.js`, two places, each behind a mark only this switch sets: the value on a Recently added row (added hidden, shown by the stylesheet), and "No price yet" in place of "Value pending" on a collection card. `owner.html`, `owner-inventory.js`, `hub-experience.js`, `catalogue-browser.js` and the scanner are not edited.
- **Tests:** `tests/test_ui_shell.py` now 17 tests (collect needs the shell; both switches by environment; page byte-identical when off; stylesheet waits for its script and names no shared button or tag; script makes no request; the page script changes only behind the marks). `tests/ui/drui-collect.cjs`, 10 jsdom checks, added to the CI list: the two add buttons and one main button, row values and "No price yet" never £0, "Not on sale yet" not hidden, To post row, quick filters drive the page's filter with no write, grid/list and Refresh moved once and still there, other ways to add, loaded twice, three switch-off cases, three fail-closed cases. Full `tests/ui` list and the full pytest suite pass locally.
- **Looked at:** `tests/ui/drui-collect-browser.py` (a tool, not in CI): summary, collection, search, Filter sheet, other-ways sheet, item and its Sell step at 390 and 1,440 px, before and after, on the offline fixture; then the real app locally with both switches on (no security-policy block, no page error). 0 failures. Pictures: `docs/ui/app-redesign-20261223/ui-4/`.
- **Not verified:** a real iPhone, and the owner's timed search-to-collection run the brief asks for. A collection with graded slabs, comics or figures (the fixture has cards and one sealed product). Game quick filters with real data (the fixture account has no game list, so only All and Graded show there; the jsdom check covers games).
- **Overlap:** PR #1686 edits `owner-inventory.js` and `scanner-flow.js`; this task edits neither. Its `tests/ui/package.json` line conflict noted under UI-3 applies here too.
- **Unchanged:** every route, permission, price, owner rule and piece of data. Adding an item does not offer it for sale: the Add sheet's own note and the separate Sell step are as before.
## 23 December 2026 — UI-3: the light app shell, behind `TCG_UI_SHELL_ENABLED` (branch `claude/admiring-cannon-4so2nn`; default off; no migration; not deployed, switch not turned on)

- **Owner (23 Dec):** build the approved app rework one task per pull request, starting with the shell: light look, no top logo bar on a phone, bottom bar Collection / Scan / Sell / Profile, Shop only when UI-9's switch is on. Brief: `docs/ui/app-redesign-20261223/README.md` (PR #1689).
- **Switch:** `TCG_UI_SHELL_ENABLED`, read once at start; unset or any value but true is off. Off, `/owner` is served byte for byte as before. On, the server adds one marker to `<body>`, two stylesheet links and one script (`backend/app/ui_shell.py`); nothing is removed from the page.
- **Seller page only.** `/app` (founder), `/founders`, the join pages and the storage notice are not stamped.
- **Added:** `drui-shell.js` draws the bar (a `drui-bar` in `dr-ui.css`: bottom bar on a phone, side column with the logo from 1,001 px) and calls the page's own `activateOwnerView`. `drui-shell.css` gives the older stylesheets' colour names the store's light values. `owner.html`, `workspace-shell.*`, `hub-experience.*`, `premium-hub.css` and the scanner files are not edited.
- **Fail closed:** every rule in `drui-shell.css` waits for the mark the script sets after it has drawn the bar. A stamped page whose script did not run keeps the old look and old navigation whole (checked in a browser: 0 pixels differ from switch off at 390 and 1,440 px).
- **Where each old destination went:** Home and Collection → Collection (the summary; its "View collection" opens the list). Scan → Scan. Selling → Sell. Search → "Search and add" on the summary (new button, because the page's own was already replaced at load by `collector-worlds.js`), plus "Search catalogue" on Scan and Add item. Orders, Payouts, Sales channels, Sale breakdowns, Your account, Settings → rows on Profile (the old "Account & tools" screen, renamed). Sign out → button at the foot of Profile (presses the page's own sign-out). "Visit the storefront" → link on Profile. Founders dashboard → unchanged, inside Settings, for accounts the server already allows.
- **Removed when on:** the top bar (logo, "Seller Hub", name and email: the name and email move to a card on Profile); the side navigation and phone tab bar; the "Selling" row on Profile (it is a bar item); the accent chooser in Settings (Default / Ocean / Gold / Ember / Violet were tints for the dark page; the saved choice is kept and returns when the switch is off). The "More" title becomes "Profile" and the account details screen "Your account".
- **Scanner unchanged (UI-5 owns it):** it keeps the dark theme's own values inside its dialog. Real app, switch off against on: camera view and result sheet at 390 and 1,280 px differ by at most 4 pixels of 329,160, each by 1 level in 255.
- **Game logo tiles** in Search keep a navy tile: several logos are white artwork.
- **Tests:** `tests/test_ui_shell.py` (12 tests: off is byte-identical, on adds exactly three things in the right places, Shop marker only when asked and nothing asks, odd pages never half-stamped, bad switch value is off, only `/owner` is stamped, assets fingerprinted, page policy still `style-src 'self'`, scanner values equal the dark theme's, every rule waits for the ready mark, script makes no request and stores nothing). `tests/ui/drui-shell.cjs` (13 jsdom checks, added to the CI list: bar order, current item for each view, every old destination still reachable, sign-out, deep link, catalogue sheet makes the bar inert, loaded twice, switch off, three fail-closed cases). Full `tests/ui` list and the related pytest files pass locally; the full pytest suite ran to 97% clean and the remainder was rerun clean.
- **Looked at:** `tests/ui/drui-shell-browser.py` (kept as a tool, not in CI): 12 views and 4 dialogs at 390 and 1,440 px, switch off and on, against the offline fixture; fails on text under 4.5:1 (it counts gradient stops, which the older sweep skipped), sideways scroll, old navigation still showing, bar item under 44 px, content hidden under the bar. 0 failures. Before and after pictures: `docs/ui/app-redesign-20261223/ui-3/`.
- **Not verified:** a real iPhone (emulated width only; owner's check outstanding). The Founders dashboard under the light shell (the fixture cannot open it without server-verified founder access). Widths other than 390 and 1,440 px. Hover and pressed states were fixed where found (table rows, catalogue filter) but not swept.
- **Known debt:** `drui-shell.css` has 6 `!important`, all layout, because the older sheets set layout that way. The file goes when those sheets do (UI-8).
- **Overlap:** Plan 32 (PR #1669) touches `settings.py` near the new line; PR #1686 changes the same `tests/ui/package.json` line. Whichever merges second needs a one-line merge. No account or admin separation was built here.
- **Unchanged:** every route, permission, price, owner rule and piece of data. The script makes no request and stores nothing.
- **Not done:** UI-4 (collect screens) and UI-6 (selling) follow in their own pull requests; UI-5 and UI-9 wait for the owner.
## 23 December 2026 — Shared style set for the app: one file for buttons, tags and fields (branch `claude/dr-ui-foundation`; no migration, no switch, no screen changed)

- **Owner (23 Dec):** rework the app's look to match the Shopify store; a lot of buttons, signs and tags look bad and out of place. Design approved the same day: https://claude.ai/artifact/2iTay43c6a2YWYRBqUVWfv
- **Found (`main` at `5d42920`):** 40 stylesheets, 518 KB, 1,211 different hex colours, 970 `!important`, 61 button or tag class names spread over the feature stylesheets; `owner.html` loads 30 stylesheets.
- **Added:** `backend/app/static/dr-ui.css`: the store's colours as tokens, 4 buttons (main, second, quiet, danger), 5 tags (detail, info, done, needs you, problem), fields, filters, cards, bottom sheet, values, table. Every class starts `drui-`, so no existing screen changes.
- **Added:** `backend/app/static/dr-ui-reference.html` (`/assets/dr-ui-reference.html`): every part on one page; no script, no inline styles (the page policy is `style-src 'self'`), no account data, `noindex`.
- **Colour note:** buttons use `#1565d8`, not the store's `#1f7bf2`: white text on `#1f7bf2` is about 4:1 and fails WCAG AA. `#1f7bf2` stays as an accent.
- **Guard:** `tests/test_dr_ui_foundation.py` (8 tests): classes and tokens namespaced, no `!important`, tokens defined, text contrast at least 4.5:1, exactly 4 buttons and 5 tags, controls at least 44 px, reference page uses only the shared classes, and no new button or tag class name in any other stylesheet (`tests/fixtures/dr_ui_legacy_classes.json` lists today's 61; it may only get shorter).
- **Tests:** the 8 new tests, `tests/test_static_files_are_text.py` and `tests/test_static_no_injected_styles.py` pass locally. The full pytest suite was NOT run locally (no `fastapi` in the session that wrote this); it runs in CI.
- **Looked at:** the reference page rendered at 420 px and 1,100 px wide in headless Chrome, from a local copy. Not checked on a real phone.
- **Unchanged:** every screen, route, rule and piece of data. Nothing uses the new classes yet.
- **Not done:** moving any screen onto the style set. The account and admin separation stays with Plan 32 (PR #1669); this is only the shared look.
- **Docs:** `docs/ui/DR_UI_STYLE_SET.md`.
## 23 December 2026 — iPhone home screen shows the Drop Rate logo, not a letter "D" (branch `claude/iphone-home-screen-icon`; no migration, no switch)

- **Owner (23 Dec, with a screenshot of his iPhone):** Drop Rate was added to the Home Screen from Safari and shows a plain "D" tile; make it show the logo like a real app.
- **Fault:** no page had an `apple-touch-icon` link. Safari's "Add to Home Screen" does not read the web manifest's icons, so iOS drew a letter tile. The manifest icons (192 and 512) were already correct and are unchanged.
- **Fix:** `brand-assets/apple-touch-icon.png`, 180 x 180, no transparency, made from the existing `app-icon-512.png` cropped closer so the logo fills the tile. Linked from `index.html`, `owner.html`, `owner-join.html`, `join.html`, `storage-notice.html` and `seller-hub-launch.html`, with `apple-mobile-web-app-title` "Drop Rate".
- **Tests:** `tests/test_home_screen_icon.py` (every page names it once; 180 square, opaque, brand navy corners). Passes locally with the static text and inline-style checks. Full pytest suite not run locally; it runs in CI.
- **Not verified:** on a real iPhone. iOS keeps the icon it took when the shortcut was made, so after deploy the owner must remove the Home Screen icon and add it again from Safari.
- **Unchanged:** every screen, route, rule and piece of data.

## 20 December 2026 — Scan versions: every version of the suggested number is offered, with bigger pictures (branch `claude/cool-davinci-te9axd`; no migration, no switch)

- **Live before this entry:** PR #1682 merged (`0f338929`), deployed 21:12 UTC; `/health/live` and `/health/ready` answer 200 and the served `scanner-flow.js` carries the guessed-read rule. No scan has run on it yet, so the busy retry is not yet seen working live.
- **Owner's test again, by his own Right/Wrong taps (65 One Piece scans, read only):** 42 Right, 22 Wrong, 1 not tapped. This replaces the earlier "36 exact, 10 other row" count, which only looked at catalogue rows.
- **The 22 Wrong:** 19 had the suggested number on more than one candidate. 11 ended on a card with the suggested number (another version); 2 were another card (Luffy OP05-119 for P-041, a Japanese Garp); 9 have no confirmed card.
- **Fault:** versions of the suggested number were only offered when their score was within 0.06 of the first (unless the engine raised its tie flag). In 8 of the 22 that left a version out: Kaido OP17-063 Alternate Art was 13th at 0.69 and he searched for it; the P-104 and OP07-119 parallels likewise. The scores do not separate versions of one number (seven Teach OP09-093 printings all at 0.95).
- **Fix:** `scanner-flow.js` `tiedPrintings` no longer drops a version for its score: every candidate with the suggested number is a tile (still at most 12, still the engine's order, still nothing chosen for the seller). Sheet tiles are 96 x 134 (were 70 x 98).
- **Effect on right answers:** 16 of the 42 Right scans also had a version left out, so those will show more tiles and, on the save list, version tiles in place of the single Add.
- **Checked and not changed:**
  - The "comes from our card library" line stays: it was on 16 of 22 Wrong and 10 of 42 Right.
  - No rule to prefer the plain version over a stamped or event one. The earlier note was wrong on its examples: for Sabo OP09-027 the owner confirmed the 3rd Anniversary printing (the plain one was suggested), and the reader saw a REGIONALS logo on Kid P-003. The engine has nothing that tells these apart yet (its picture index signal reads `available: false` on these runs).
  - Blank version pictures: 126 of 127 candidate picture requests in the session answered 200 and the phone recorded no failed picture. Not reproduced; not changed.
- **Unchanged:** every scan answer, score, decision and auto-accept rule; what is stored.
- **Tests:** `tests/ui/scan-no-forced-details.cjs` (a far-scoring version of the number is a tile; another number is not). `tests/ui` passes locally.
- **Not done:** telling versions apart by our own picture match (R7c, still in shadow: 17 of 188); `GAME_UNCERTAIN` silences; stamp and language checks in our own reader.

## 20 December 2026 — Pictures: missing Pokémon pictures matched, blurry CardTrader thumbnails replaced (two switches, off until released)

- **Owner (20 Dec):** find the missing pictures; pictures look pixelated.
- **Found:** all 1,475 CardTrader Pokémon pictures we store point at CardTrader's `preview_` thumbnail (180 px wide). The same blueprint's full upload is 313 to 870 px (150 sampled, all usable, median 570).
- **Fix, new pictures (no switch):** both CardTrader fills take the full upload first, thumbnail only if it fails.
- **Fix, stored thumbnails:** `TCG_CARDTRADER_PICTURE_FULL_SIZE_ENABLED` (default off). Daily pass swaps 300 rows a day, only where the stored thumbnail is still exactly there; old address and checksum kept in `evidence.image_reference`; unusable full file keeps the thumbnail; honours the bulk hold.
- **Missing pictures:** `TCG_CARDTRADER_POKEMON_PICTURES_V2_ENABLED` (default off) adds four exact-match rules (same reviewed expansion, same language, exactly one candidate on both sides): verified numbering for uncheckable Japanese trainer names, five reviewed Japanese-only expansions (refused if any blueprint offers English), two sets whose printed totals our source gets wrong, EX trainer kit halves by printed total. Replay against production rows (read only): 116 matched (Japanese 96, English 20), every pair checked by eye.
- **Still blank after this:** English 61 (holo pairs, stamped-only at source, no source expansion), Japanese 620 (PMCG1-6 277, neo1-4 323: no reachable source carries their numbers), Naruto Kayou sealed 4 (15 Oct decision: rights not established), figures 6 (no licensed picture route), baseball checklists 1,822 (no picture field). One data fault seen: an `exu` card number stored as `%3F/28`.
- **Tests:** `tests/test_cardtrader_pokemon_pictures_v2.py` (switch off, exact match, wrong language, totals, shared expansion, invalid addresses, failed download, retry, partial failure, cursor, bulk hold) and updated fill tests. Full pytest passed.
- **Not done at this entry:** switches off; no deployed run.

## 20 December 2026 — Browse: products with a picture come first in the default order (switch off until released)

- **Owner (20 Dec):** products without a picture are not hidden; find their pictures, and lead the default order with what people want to see.
- **Built:** `backend/app/browse_pictures.py`, switch `TCG_BROWSE_PICTURE_FIRST_ENABLED` (default off). When nobody chose an order and the default is the value order, rows that show a picture come first, then rows not yet measured, then rows with none; inside each group the order is as before (value, then unpriced by name).
- **Untouched:** a chosen order, typed search, "in my collection", saved keys, set tiles, counts, direct links, add-to-collection, scan results. Nothing is removed or hidden.
- **Stored state:** `tcg.catalogue_shown_prices.picture_rank` (migration `20261220200000`, column with default plus two indexes, RLS unchanged), filled by the shown-price sweep from the row the browser shows. The order stays as today until one complete sweep has recorded it.
- **File catalogues:** Magic and Lorcana by stored picture id, Yu-Gi-Oh! by our stored copy list. Football counts as "not known" unless a verified checklist copy is held (0 today); the CardSight cache is not used for ordering (its table is marked never evidence).
- **Known limits:** a whole-game file list orders its priced rows picture-first, its unpriced tail stays in name order; past 20,000 guides read without filling a page the page keeps today's order (`BROWSE_PICTURE_FIRST_WALK_LIMIT`); the SQL fallback order is not picture-first.
- **Tests:** `tests/test_browse_pictures.py` (27; off is identical, grouping, paging without gaps or repeats, unknown never ranked as none, fail-open). Full pytest passed.
- **Not done at this entry:** migration not applied, switch off. A demand ("most chased") score is proposed only: `tcg.card_demand_scores` exists but is thin (123 rows with views, 0 wants).

## 20 December 2026 — R7c shadow waits for a busy reader; a guessed number read is no longer stated as fact (branch `claude/cool-davinci-te9axd`; no migration, no switch)

- **Owner's test (20 Dec, 19:13 to 19:23 UTC, test account, 65 One Piece scans, read only):** shadow answered 19 (17 by today's reader, 2 by R7c); 17 have a confirmation and all 17 agree (gate: 17 answered, 0 wrong, 188 needed). 35 were `READER_BUSY`, 10 `GAME_UNCERTAIN`, 1 has no record.
- **Fault 1:** the reader log shows a `/v1/read` about every 0.4 s while the scan camera is open (live pre-read frames). The shadow asked once and gave up.
- **Fix 1:** `r7c_shadow.reader_call` tries a busy reader again for at most 60 s per shadow, at most 6 shadows waiting (`docs/R7C_LIVE.md`). Reader service unchanged. Stored as `busy` on the shadow record.
- **Fault 2 (owner, and the owner's screen recording of the test):** rightly chosen cards carried "its number (X) is not the number read from your card (Y)". That read is the paid reader's. The 11 Dec one-character rule only covers a number the engine settled from the listing; the recording's Trafalgar Law (OP12-106, read OP12-107 at 0.48) was a library card and still got the line. Others were reads rated 0.35 to 0.55 (OP06-023 for OP13-023, OP14-044 for OP10-058).
- **Measured since 20 Nov (One Piece, confirmed scans):** a number read rated under 0.60 was not the confirmed card's number in 18 of 38; rated 0.80 or more, 2 of 79.
- **Fix 2:** `scanner-flow.js`: when the reader rated its number read under 0.60 and it differs from the card's number, the sheet says "the number on your card was hard to read, so check it says X" (still a doubt; nothing is accepted that was not before) and the raw read moves under "Details". Rated 0.60 or more, or unrated: as before (the recording's true warning, read P-041 at 0.80 against a suggested OP05-119, is unchanged).
- **Unchanged:** every scan answer, score, decision and auto-accept rule; what is stored apart from `busy`.
- **Tests:** `tests/test_r7c_shadow.py` (busy then answer; picture step; one budget; waiting limit; only busy is retried; count given back on failure; shadow stays the last background task), `tests/ui/scan-read-misread.cjs` (guessed read, rated/unrated, unsettled, one-character rule kept). Full pytest and `tests/ui` pass locally.
- **Also measured, not changed:** a scan takes about 20 s on the server (median 20.2 s today, 19 to 21 s every week since 23 Nov); about 16 s is the paid vision call. Our reader got no number on 147 of 245 confirmed scans since 5 Dec.
- **Seen in the recording (24 min: 10 min scanning, 13 min checking 54 cards), not changed here:**
  - Cards were in toploaders with price stickers, some signed across the art, with glare and movement.
  - "It comes from our card library, not a checked catalogue card" was on many rightly suggested cards.
  - "Which version is it?" offers two small pictures with cut-off labels; several were blank. The owner searched by number instead (P-104, OP17-063, ST15-002, P-041).
  - A plain card was suggested as a stamped or event version (Kid P-003 as "Online Regional 2024 Vol. 2 [Participant]", Sabo OP09-027 as "3rd Anniversary Tournament"), and the plain version was often not among the choices.
- **Not done (deployed since, see the entry above):** `GAME_UNCERTAIN` silences; version, stamp and language checks; the version row; the library-card line; the trained number reader (off).

## 20 December 2026 — Football pictures: a page of tiles waits its turn

- **Live before this entry:** PR #1680 merged (`578272c8`), live 17:33 UTC. Owner's test account, 18:27 UTC: of 23 tile picture requests 5 answered 200, 3 answered 404 (no CardSight match) and 15 answered 502.
- **Fault:** the 15 were refused by our own pacing (2 requests a second, at most 1.5 s wait); the app does not ask again.
- **Fix:** requests queue up to 25 s (`TCG_FOOTBALL_CARDSIGHT_MAX_PACING_WAIT_SECONDS`, at most 40) at 3 a second. Allowance caps unchanged.

## 20 December 2026 — Football pictures: the old picture route falls back to CardSight

- **Live before this entry:** PR #1676 merged (`09c964d7`), migration `20261220130000` applied, hides recorded (20 lines, 12,049 rows) and parallel linking on; football republished 16:18 UTC as generation 3 with 71,912 records (was 130,378). CardSight US-based prices stay off (owner, 20 Dec).
- **Fault (owner report, test account, 17:00 UTC):** football tiles showed no pictures. 23 requests to `/catalogue-browser/reference-image` answered 404 and CardSight was never asked: a row whose checklist names a picture kept the old path, and that picture cannot be copied (source blocked), so the CardSight path was never offered.
- **Fix:** `football_checklist_api.reference_picture_response` asks CardSight for exactly that card when no checklist copy can be served, under the same switches (tiles need the grid switch). Three tests.
- **Not done:** the same gap on the owner inventory list for linked copies whose checklist picture is named but not copied.

## 20 December 2026 — R7c shadow for every account's scans, behind its own switch (branch `claude/cool-davinci-te9axd`; no migration)
## 20 December 2026 — R7c shadow for every account's scans, behind its own switch, now ON (PR #1678, merged and deployed; no migration)

- **Owner (20 Dec):** "every seller account should be there, whatever information we're able to get to build our own scanner out and improve it helps".
- **Why not the test list:** `TCG_LIVE_PRE_READ_OWNER_IDS` also gives an account free-first answers, the live pre-read, kept scan photos, the paid check and the stream probe. Listing every seller there would change what sellers see and keep their photos.
- **Change:** `TCG_R7C_SHADOW_ALL_ACCOUNTS` (default off; needs `TCG_R7C_SHADOW`). On, `r7c_shadow.py` runs after every account's scan and records `account` (`listed` / `seller`). `r7c_health.py` adds `by_account`; the founders card shows the two groups once a seller scan is answered. Nothing else reads the switch (test).
- **Unchanged:** every scan answer, what a seller sees, what is stored (no photo, no read text), the founder/test rule for every other feature.
- **Live on 20 Dec (read only):** 4 seller accounts and 3 founder accounts; since 20 Nov only "Drop Rate - TEST ACCOUNT" and two founder accounts have scans with our reader's record.
- **Tests:** `tests/test_r7c_shadow.py` (off: a seller gets nothing; on: recorded as `seller`; a founder stays `listed`; only two modules read the switch), `tests/test_r7c_health.py` (the split; the gate counts every account), `tests/ui/founder-r7c-health.cjs`.
- **Found by CI on this branch, fixed here:**
  - Founders page: founder access could be announced before `founder-dashboard.js` had built the card area, and every separate founder card (scan bench, R7c health, picture indexes and the rest) then never appeared until a reload. The dashboard now says the access once more when its area exists (`tests/ui/founder-cards-late-dashboard.cjs`).
  - `tests/ui/collection-book-library.py` checked "Use this cover" when the picture had decoded, a moment before the page's load handler enables it; it now waits for the picture to be shown. The assertion is unchanged.
- **Released and switched on (20 Dec):** PR #1678 merged as `e30be89`; `TCG_R7C_SHADOW_ALL_ACCOUNTS=true` set on `drop-rate-api-live` (owner: "Merge and switch on"); Railway deployment `d415aa04` succeeded; `/health/live` and `/health/ready` 200; the new founders page scripts are served.
- **Not done:** no seller has scanned since the switch-on, so no shadow with `account: seller` has been seen yet. Keeping every seller's scan photos is a separate decision (`docs/RECOGNITION_ENGINE_V1.md`, source-image retention) and is not part of this.

## 20 December 2026 — Football: duplicate parallel pages, line names, non-UK hide (all behind switches)

- **Live before this entry:** PR #1674 merged (`96f7e247`), migration `20261220120000` applied through the gate, CardSight football pictures switched on 15:09 UTC (tiles and details); football prices displayed since 14:40 UTC (260 printings, at least three UK sellers each).
- **Owner (20 Dec):** "fix duplicates and hide non-UK product".
- **Duplicates (`football_parallel_links.py`, `TCG_FOOTBALL_CHECKLIST_PARALLEL_LINKING_ENABLED`):** parallel pages that the import left as separate rows attach to their parent card as parallel entries; unsure pages stay as rows; no card is lost; observations are mapped at read time, never rewritten. Read-only replay on 59 lines: 63,009 rows to 38,941.
- **Line names (`TCG_FOOTBALL_SWEEP_LINE_ALIASES_ENABLED`):** source misspellings corrected for the eBay search and line check; "Panini Prizm World Cup" titles now match the FIFA Prizm World Cup line. Card number, player, parallel, print run, season and sticker rules unchanged.
- **Non-UK hide (migration `20261220130000_football_line_hides.sql`, `football_line_hides.py`, `TCG_FOOTBALL_CHECKLIST_LINE_HIDES_ENABLED`):** MLS, K League, NWSL, Copa America and Panini Instant (20 lines, 12,049 rows). Nothing deleted; restore per line. Hidden lines leave publishing, the sweep, the price job and the coverage denominator.
- **Job-side path (no login needed):** `TCG_FOOTBALL_CHECKLIST_DRY_RUN_LOG_ENABLED` logs both dry runs; `TCG_FOOTBALL_CHECKLIST_LINE_HIDES_APPLY_ENABLED` records the approved hide list as the maintenance actor.
- **Default change:** seasons held over budget stay held when space frees up unless `TCG_FOOTBALL_CHECKLIST_HELD_SEASONS_REENTRY_ENABLED` is on (owner decision pending).
- **Not done:** migration not applied and no switch on at merge; dry run on the full staged data not yet read.

## 20 December 2026 — R7c switched on in shadow; picture indexes built and restored after a reader restart; founders page button (PR #1675, merged and deployed; no migration)

- **Owner (20 Dec):** "turn on the R7c switches and build the picture indexes", then "Add index button".
- **Switched on (production, `drop-rate-api-live`):** `TCG_R7C_READER_INDEXES=true` and `TCG_R7C_SHADOW=true`. Redeploy `a4f383bb` succeeded; `/health/live` and `/health/ready` 200; the founder routes answer 401 without a login.
- **Left off:** `TCG_R7C_TRAINED_STRIP` (its offline replay has not run and the model is not on the reader's volume; `docs/R7C_LIVE.md` part 5).
- **Indexes built (20 Dec, owner, from the founders page):** all six games READY. Pictures in the index / library: Dragon Ball Fusion World 8,084 / 8,135 (51 not fetched), Dragon Ball Masters 9,255, Naruto Bandai 4,352, Naruto Kayou 2,678, One Piece 10,115, Pokémon 33,747 / 36,325 (2,578 not fetched). 68,231 of 70,860 in all. Reader limits are 6 games and 160,000 rows; a seventh game with pictures would be refused whole.
- **Restart check:** `ocr-reader` restarted once; it queued all six games from its saved lists (`NEAREST_INDEXES_RESTORE status=202`) and the card then showed every game READY and "restored after a restart".
- **Change:** `backend/app/static/founder-reader-indexes.js`, a founders page card "Scanner picture indexes" over the existing routes (`reader_indexes.py`, unchanged): Check (GET) lists each game's state; Build picture indexes (POST) is offered only after a check that shows the switch on, the reader answering, nothing queued or building, and a game not READY. Text only.
- **Tests:** `tests/ui/founder-reader-indexes.cjs` (hidden before access, loads only on request, double tap posts once, building/ready/switch off/reader down/refused build, signed out), one registration test in `tests/test_reader_indexes_persist.py`.
- **Released:** PR #1675 merged as `2a6c7e3`; Railway deployment `7e59f3bd` succeeded; `/health/live` and `/health/ready` 200; the card seen on the live founders page.
- **Not done:** the shadow has no answered scans yet (the 98% gate needs 188 with none wrong); the unfetched pictures (2,578 Pokémon, 51 Fusion World) have no cause confirmed; no index or verified scans for Magic, Yu-Gi-Oh! or Lorcana; `TCG_R7C_TRAINED_STRIP` off. Build again after the library changes (the card shows a game as out of date).

## 20 December 2026 — Football pictures from CardSight for the card being viewed, behind switches

- **Owner (20 Dec):** "We're not going to use eBay listings as photos... We're going to be using the official photos that CardSight provide us." The eBay-photo branch is shelved (not merged).
- **What (`football_cardsight_live.py`, `football_cardsight_api.py`, migration `20261220120000_football_cardsight_cache.sql`, `docs/FOOTBALL_CARDSIGHT_LIVE_20261220.md`):** a checklist row is matched to exactly one CardSight card (season, line, subset, number and player all agree; two or zero fits = nothing); its picture is fetched through our server when a person views the card. Parallels never borrow the base picture.
- **Cache, inside CardSight's terms 3(c):** viewed cards only, 7 days (pictures, matches) / 24 h (our computed figure only), never half or more of a subset, caps 5,000 pictures / 100 MB, purge every 30 minutes, founder purge-all (`DELETE_ALL_CARDSIGHT_CACHE`) for subscription end. No prefetch or bulk path (a test fails if one appears). Never recognition, training, coverage or export.
- **Allowance:** football share 2,000 billed calls a month inside the plan's 5,000 (one per newly viewed card for the match, one per price); picture calls were not billed when measured.
- **Switches (default off):** `TCG_FOOTBALL_CARDSIGHT_PICTURES_ENABLED`, `TCG_FOOTBALL_CARDSIGHT_GRID_PICTURES_ENABLED`, `TCG_FOOTBALL_CARDSIGHT_PRICES_ENABLED`. Boot log `FOOTBALL_CARDSIGHT_LIVE` shows the switches and whether the key is set.
- **Measured live (87 calls):** 27 of 42 sampled rows matched (64%); 8 of 9 matched base cards had a picture.
- **Not done / owner decisions open:** CardSight prices are documented as US dollars, so the price switch stays off until the owner rules on wording; written confirmation from CardSight on caching and on "no competing product" not requested yet; scan-result screen not checked.

## 20 December 2026 — Football prices from matched UK listings (three sellers), behind switches

- **Owner (20 Dec):** "with football, lets get the prices. we need pictures for football too." Also decided the same day: eBay listing photos are not to be shown as football pictures; CardSight's pictures are the football picture source (separate work, in progress; bulk storage of CardSight pictures is outside its terms and is not built).
- **Live before this entry:** PR #1672 merged (`3f7ca745`), deploy healthy 03:47 UTC. 13:00 UTC read-only check: shown-price sweep has run 10 times since the fix; trading cards with a price 240,317 of 279,221; football sweep paced with no 429 since eBay's 08:00 reset; book look-ups wait for the UTC-day ledger cap (first US look-ups after 00:00 UTC 21 Dec).
- **Prices (`football_prices.py`, migration `20261220100000_football_listing_prices.sql`, `docs/FOOTBALL_PRICES_20261220.md`):** one price per exact printing (checklist card + parallel + print run, raw only) by the existing card rule `reference_asking_estimator.aggregate_comparables` unchanged: one listing per seller, outlier cut, at least three sellers left, spread limits; listings seen in the last 3 days. Tables `tcg.football_listing_prices`, `tcg.football_price_runs` (RLS forced, writes only through three platform-admin functions, no delete). Shown as a bare figure through the one-price rule; never in totals, prefill, listings, settlement or payout (tests assert). Value order includes football figures. Coverage receipt reports `FOOTBALL_UK_ASKING_3_SELLERS`.
- **Switches (default off):** `TCG_FOOTBALL_PRICES_ENABLED`, `TCG_FOOTBALL_PRICES_DISPLAY_ENABLED`, `TCG_FOOTBALL_SWEEP_KEEP_PRICED_FRESH` (re-reads the productive lines every 60 h so a 3-day price stays alive).
- **Replay on 20 Dec data (SQL equivalent of the rule):** 237 printings on 231 cards, 227 of them a card's own row (0.17% of 130,378); median £2.41.
- **Condition rule differs from cards on purpose:** a listing counts when eBay marks it Ungraded or New and the title names no worse condition (football titles rarely say "Near Mint").
- **Not done:** parallel prices are stored but not shown in browse; no graded football prices; two-seller tier not built (owner rule is three sellers); listings alone will not take football near 90%.

## 20 December 2026 — Comics and manga look-ups count eBay's own day, cards first

- **Live before this entry:** PR #1671 merged (`750f1773`), deploy healthy 03:24 UTC; the shown-price sweep ran at 03:27 UTC after boot (76,191 rows, 47,502 with a figure, the same count as 19 Dec 19:20).
- **Why:** the book job spent its 500 calls twice inside one eBay window (18:54 and 00:06 UTC) because the ledger counts per UTC day and eBay resets at 08:00 UTC; the card collector stopped on `BROWSE_QUOTA_HEADROOM` from 00:15.
- **Change (`ebay_window.py` new and shared with football, `book_asking.py`, `book_ebay_context.py`):** each pass reads eBay's allowance (no call if unreadable), counts book calls reset to reset, never takes the remainder below max(500, 4,500 × share of window left), paces the share (at most 35 calls a pass, about 21 an hour), and after a 429 waits for Retry-After or eBay's reset; the wait is stored as a receipt row on `tcg.reference_asking_runs` so it survives a restart. Founder `/run` and `/us-run` obey the same window, floor and wait. No cap raised, no rule changed, no migration.
- **Tests:** `tests/test_book_ebay_window_and_backoff.py` (27), book and football files, full suite.
- **Not done:** `BOOK_LISTING_CONTEXT_V1`, `GRADED_ASKING_V1` and `FIGURE_MARKET_V1` still count the UTC day; 24 figure calls at 19:00 UTC on 19 Dec are from the owner-approved first run. Reading eBay's allowance every pass adds about 240 analytics calls a day, unmeasured against eBay's limits.

## 20 December 2026 — Overnight fixes: shown-price sweep schedule, comics eBay US turn, football and eBay's real day, missing pictures answered as 404

- **Why:** read-only check at 02:45 UTC found (1) `tcg.catalogue_shown_prices` swept once only (19 Dec 19:17), (2) the football sweep stopped twice by eBay 429 and the checklist crawl blocked again, (3) zero eBay US rows in `tcg.book_asking_prices` (204 `NO_EXACT_LISTINGS`, 35 priced), (4) seven 502s on `/api/v1/catalogue-browser/reference-image` at 21:05 UTC.
- **Shown-price sweep (`catalogue_shown_prices.py`, `catalogue_maintenance.py`, `docs/BROWSE_VALUE_ORDER.md`):** it was not due (12 h, or after four named jobs; estimates, CardTrader guides and asking runs did not count). Now due every 3 h at the latest and within an hour of any price feed finishing (job runs, `drop_rate_estimate_runs`, `reference_asking_runs`); runs once after boot and after every daily pass whether that pass succeeded or not; in-process lock plus advisory lock 847220141; a failed pass keeps every previous row. Optional settings `TCG_SQL_VALUE_SORT_REFRESH_MINUTES`, `TCG_SQL_VALUE_SORT_MIN_GAP_MINUTES`, `TCG_SQL_VALUE_SORT_BATCH_PAUSE_MS`. Cost under the new schedule is an estimate (about 3 min per sweep, about 76k rows rewritten each time), not measured.
- **Comics and manga (`book_asking.py`, `book_ebay_context.py`, `docs/BOOK_COVERAGE_AND_ASKING_AUTO_20261219.md`):** the US look-up was never called: the UK part took the whole 60-look-up pass and the US step logged `NOTHING_DUE` with 159 due. One pass now serves both markets: a book with no exact UK listing is asked on eBay US in the same pass, and older UK-empty books take turns. A provider error or missing ECB rate is never stored as "no listings". Rules unchanged (exact ISBN and edition, three sellers, item price, ECB rate). US hit rate unmeasured.
- **Football (`football_listing_sweep.py`, `football_checklist.py`, `docs/FOOTBALL_LISTING_SWEEP_20261219.md`):** eBay's allowance is 5,000 per window resetting 08:00 UTC; our ledger counts per UTC day, so book (500 twice in one window) and football spent after midnight and the card collector stopped on `BROWSE_QUOTA_HEADROOM` from 00:15. The sweep now reads eBay's own allowance, counts its share inside eBay's window, paces, never takes the remainder below the cards' stop line (`CARDS_FIRST`), and after a 429 waits for Retry-After or the reset (`COOLING_DOWN`). Lines with fewer than 1 match in 200 after 1,000+ listings rest seven days. The crawl doubles its rest after each block in a row (1 to 30 days); no evasion. Matching rules unchanged.
- **Pictures (`catalogue_artwork.py`, `recognition_images.py`, `catalogue_browser.py`, `owner_inventory.py`):** the seven 502s were three Pokémon printings (30th Celebration Mew B/G/R) whose TCGdex file does not exist. A missing or unusable picture is now a 404 remembered for 30 min; provider 5xx is retried once; 403/429/timeouts answer 502 with Retry-After; each failure logs `CATALOGUE_REFERENCE_IMAGE_UNAVAILABLE` without the address. Host list and limits unchanged; no other printing's picture is substituted.
- **No migration, no new switch.** Tests: `tests/test_book_asking_us_turns.py`, `tests/test_catalogue_shown_prices.py`, `tests/test_reference_image_upstream_failures.py`, `tests/test_football_ebay_window_and_backoff.py`.
- **Not done:** the book job still counts its 500 calls per UTC day (follow-up in progress); football prices on cards (117 printings pass the estimator rule on replay; no price store or display path yet); pictures for the three Mew printings; an alternative football checklist source.

## 19 December 2026 — Prices with no date; Funko reader v2 after the first real run

- **Prices with no date (owner decision 19 Dec, `docs/PRICING_RULES.md`):** collector and seller screens and public card page text show the figure only, no "Checked" date or "Updated" line (`reference-value-display.js`, `catalogue-browser.js`, `scanner-flow.js`, `owner-inventory.js`, worth-grading and book asking panels, `card_pages.py`). Founder screens keep source, method and date. Dates stay in the API and database. Left as they are: weekly movers and price index comparison periods. The next card-pages pass rewrites every priced Shopify card page's text. Not checked: whether the Shopify theme prints `price_checked`.
- **Funko first real run (19 Dec, 19:22–19:51 UTC):** `TCG_FIGURE_MARKET_ENABLED` on for three runs: box numbers 1–9, 1,800 listings read, 81 observations kept, 0 products admitted, 0 priced. The reader took any number in a title as the box number (bundle counts, sizes, age ratings, film titles). The three-seller gate held. Switch turned back off the same hour.
- **Funko reader v2 (`figure_identity.py`, `figure_market.py`, `tests/test_figure_reader_v2.py`):** box number only from the item specific or an explicit marker ("#7", "Pop No. 7", "POP 07", number after a Pop! line name); title and specific disagreeing holds the listing; counts, bundles, Five Star, Movie Posters and Pop! Tees refused; each seller's title must name the character its item specific states; query `Funko Pop #{number}`; `READER_CUTOFF` 2026-12-19T20:30Z keeps the first-pass rows out of admission and prices. Replay of the 81 real titles: 21 kept, 60 refused, none admitted. Not measured: whether eBay honours "#" in the query.
- **Also live since the entry below:** `TCG_SQL_VALUE_SORT_ENABLED` on (first complete sweep 19:20 UTC: 76,191 rows, 47,502 with a shown figure), `TCG_BROWSE_DEFAULT_VALUE_ORDER=all`; migrations `20261219220000`, `20261219233000`, `20261219235500` applied through the migration gate (`pg_trgm` added); PR #1667 and #1668 merged.

## 19 December 2026 — Coverage push, second batch: estimates on screens, English names complete, value order for the SQL library, recognition branches combined (every new behaviour behind a switch, default off)

- **First batch is live:** PR #1666 merged (`a4f9c72a`), migrations `20261219130000`–`20261219210000` applied through the Supabase migration gate (dry run, then apply), deploy healthy. Switched on in production on `drop-rate-api-live` (19 Dec, about 18:43 UTC): the Yu-Gi-Oh! edition and shared-print links, exact printing guides and price, sealed daily, exact-ID quotes (Masters, Pokémon, Pokémon JP), estimates compute and display, guide archive, price history reader, book asking auto and US, football sweep, picture coverage, Yu-Gi-Oh! pictures auto, CardTrader Pokémon pictures, book cover check, live plan guard, paged collectible browse, job silence watch, English display fill and display, file value sort, `TCG_BROWSE_DEFAULT_VALUE_ORDER=files`. Left off on purpose: the three `TCG_FIGURE_MARKET_*` switches (never run on real eBay data; needs `TCG_ASKING_NO_CARDMARKET_FEED_ENABLED`), `TCG_R2_FIRST_SORT_INDEXES_ENABLED` (file catalogues at 242 MB of the 256 MB cap, memory cost unmeasured), `TCG_DROP_RATE_ESTIMATES_TREND_ENABLED` (needs loaded history).
- **Estimates drawn (`drop_rate_estimate_display.py`):** scan result, collection, inventory, catalogue tile and details sheet show the estimate as a bare figure where there is no observed price; founder screens label it "Drop Rate estimate" with method and confidence. Behind the existing `TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED`. Public Shopify pages only behind the new `TCG_DROP_RATE_ESTIMATES_PUBLIC_PAGES_ENABLED`. Never in totals, coverage, prefill, listings, store price, settlement or payout (tests assert each). `docs/PRICING_RULES.md` records both 19 Dec owner decisions (estimates as plain prices; parallels priced from their own exact product).
- **Value order for the SQL library (`catalogue_shown_prices.py`, migration `20261219220000`):** `tcg.catalogue_shown_prices` stores the figure each browse row shows, filled by a sweep after the daily price jobs; a value page is one indexed read. `TCG_SQL_VALUE_SORT_ENABLED`. Measured: One Piece value page 4.8 s on production today; page key query under 1 ms locally at production counts. Release order: apply, switch on, wait for a complete sweep receipt, then `TCG_BROWSE_DEFAULT_VALUE_ORDER=all`.
- **English names complete (`english_display.py`, `backend/data/english_display_translations.json`, migration `20261219233000`):** reviewed translations for 676 printings and 10 sets after the exact sources, then a set-and-number fallback listed in the receipt; English-name search across catalogue, library, scanner correction, seller and mobile search, collection, inventory and channels; scanner tiles, search results and inventory show English; Shopify and eBay listing text reads the display text (nothing published or re-synced). The migration adds a trigram index and needs the `pg_trgm` extension.
- **Recognition (`r7c.py`, `scan_bench.py`, `tools/ocr_reader/`, migration `20261219235500`, `docs/R7C_LIVE.md`):** the six stalled PRs (#1596, #1597, #1599, #1600, #1518, #1598) and the replay branch combined; trained number reader added behind `TCG_R7C_TRAINED_STRIP` (loads only with a model path and matching SHA-256). Not measured: scans and model are in private storage. `TCG_R7C_SHADOW` and `TCG_R7C_READER_INDEXES` stay off. Evidence on 19 Dec: 411 verified scans, none for Magic, Yu-Gi-Oh! or Lorcana.
- **Tests:** full `tests/` and `npm test` in `tests/ui` pass on the combined tree. `tests/test_reference_fingerprint_index.py` no longer sleeps 25 s (Railway pre-deploy has 300 s; main was at 296 s in the parity job).
- **To do (owner request 19 Dec):** plan a separate internal admin area so the seller app behaves the same for every account and founder tools live apart; start after this release is verified live.

## 19 December 2026 — Coverage push: prices, pictures, speed, labels, sorting, English text (owner: "90% of pricing on everything and images too... it needs to load up in seconds"; ten workstreams combined on `claude/focused-keller-iojws8`; every new behaviour is behind a switch that is off by default; nine migrations written, none applied by this entry)

- **Fixed with no switch:** five Korean Pokémon rows the published-list index kept and SQL excludes stopped the shared catalogue list republishing from 6 Dec (`catalogue_r2_browse.py`, `catalogue_r2_navigation.py`); hidden out-of-scope books no longer count as gaps in the founder library report (`coverage.py`).
- **Labels (owner decision, `docs/PRICING_RULES.md`):** collector and seller screens and public pages show the figure only: no price source, no "Estimate". Source stays in the API, the database and founder screens (`reference-value-source.js`). Deploying re-syncs every Shopify card page. Test `tests/test_price_source_not_shown.py`, UI `price-source-not-shown.cjs`.
- **Yu-Gi-Oh! (`r2_first_cardtrader_links.py`):** `TCG_R2_CARDTRADER_EDITION_LINKS_ENABLED` ties a set by its own code, keeps a same-code reprint apart from its original, and removes about 236 guides of the 19 Dec rule that point at a product with an unlisted sibling version; `TCG_R2_CARDTRADER_SHARED_PRINT_LINKS_ENABLED` (migration `20261219160000`) adds regional prints that share one product. Replay 85.2% → 88.1%. About 2,800 printings in twelve early sets stay blank: Cardmarket keeps a product per print version and no file says which is which.
- **One Piece and Fusion World (`exact_printing_guides.py`):** `TCG_EXACT_PRINTING_GUIDES_ENABLED` (store) and `TCG_EXACT_PRINTING_PRICE_ENABLED` (count in the price rule; shows single-parallel printings, reversing the 30 Nov display decision). Replay: One Piece EN 57.5% → 73.7%, JP 0.1% → 59.4%; Fusion World EN 16.3% → 45.6%, JP 0% → 20.9%.
- **Pokémon, Masters, sealed (`market_price.py`, `sealed_market.py`, `pokemon_japanese_exact.py`):** `TCG_SEALED_PRICES_DAILY_ENABLED` (sealed guides were shown one day in seven: weekly run, one-day expiry; replay 0 → 2,806 of 3,995); `TCG_EXACT_ID_QUOTES_POKEMON` (EN 52.8% → 82.0%), `TCG_EXACT_ID_QUOTES_MASTERS` (37.8% → 46.0%), `TCG_EXACT_ID_QUOTES_POKEMON_JP` (453 printings in three sets; up to 348 new). Found, not changed: 173 priced Japanese 30th Celebration printings take their figure from Simplified Chinese Cardmarket products through TCGdex. Naruto has no source.
- **Estimate engine v1 (`drop_rate_estimates.py`, migration `20261219150000`, `docs/DROP_RATE_ESTIMATE_ENGINE_V1_20261219.md`):** `TCG_DROP_RATE_ESTIMATES_ENABLED` (compute), `TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED` (show). Under £50 only, own unaccepted evidence or a tight cohort median under £1, never in totals, stock values, listing prefill, settlements. Backtest and projection (card library 40.2% → 60.1%) in the doc. Showing estimates reverses "the internal model never supplies a displayed value" and needs the owner's yes. `TCG_CARDMARKET_GUIDE_ARCHIVE_ENABLED` keeps each day's Cardmarket guide file (`cardmarket_guide_archive.py`).
- **Pictures:** `TCG_CATALOGUE_PICTURE_COVERAGE_ENABLED` (picture counts for file-stored lines in the coverage receipt), `TCG_YUGIOH_PICTURES_AUTO_ENABLED` (the copy starts, retries and re-checks itself), `TCG_CARDTRADER_POKEMON_PICTURES_ENABLED` (327 of the 1,283 blank Pokémon pictures by number, name and print language). `docs/TCG_PICTURE_COVERAGE_20261219.md`.
- **Speed and job watch:** `TCG_CATALOGUE_LIVE_PLAN_GUARD_ENABLED` (games directory 6.2 s → 0.8 s measured on production SQL), `TCG_COLLECTIBLE_PAGED_BROWSE_ENABLED` (football list timed out on 5 of 5 requests), `TCG_R2_FIRST_SORT_INDEXES_ENABLED`, `TCG_READY_WAITS_FOR_CATALOGUE_SECONDS`, `TCG_JOB_SILENCE_WATCH_ENABLED` (`job_silence.py`), migration `20261219180000` (guide date indexes).
- **Highest value first (`r2_first_value_sort.py`, `browse_order.py`, migration `20261219200000`, `docs/BROWSE_VALUE_ORDER.md`):** `TCG_R2_VALUE_SORT_ENABLED` and `TCG_BROWSE_DEFAULT_VALUE_ORDER` = `off`/`files`/`all`. Ready for file-stored lines; the database library's value order is slow (4.5 s One Piece) and not always the shown figure, so `all` waits. A whole-line sports list with no set stays paged in name order.
- **English text for Japanese printings (`english_display.py`, migration `20261219190000`, `docs/ENGLISH_DISPLAY_TEXT.md`):** `TCG_ENGLISH_DISPLAY_FILL_ENABLED`, `TCG_ENGLISH_DISPLAY_ENABLED`. Exact sources only in this change; browser, library and collection list wired.
- **Comics and manga (`book_coverage.py`, `book_asking.py`, migration `20261219170000`, `docs/BOOK_COVERAGE_AND_ASKING_AUTO_20261219.md`):** 387 visible books, 384 with a cover rule, 0 priced. `TCG_BOOK_ASKING_AUTO_ENABLED` (daily eBay UK look-up), `TCG_BOOK_ASKING_US_ENABLED` (eBay US where UK has nothing, three sellers, item price, ECB rate), `TCG_BOOK_COVER_SOURCE_CHECK_ENABLED`. Hit rates unmeasured.
- **Funko Pop! (`figure_market.py`, `figure_identity.py`, migration `20261219130000`, `docs/FIGURE_MARKET_20261219.md`):** product list, asking price and picture from UK listings, a product admitted when three sellers agree; `TCG_FIGURE_MARKET_ENABLED`, `..._DISPLAY_ENABLED`, `..._PICTURES_ENABLED`. Not run on real listings.
- **Football (`football_listing_sweep.py`, migration `20261219140000`, `docs/FOOTBALL_LISTING_SWEEP_20261219.md`):** `TCG_FOOTBALL_LISTING_SWEEP_ENABLED` reads a product line's UK listings 200 a call into `tcg.football_listing_observations` for the estimate engine. Pictures 21,046 of 130,378 (16.1%), the ceiling of the checklist source; that crawl has been refused nightly since 17 Dec.
- **Price history reader (`price_history_reader.py`, migration `20261219210000`, `docs/PRICE_HISTORY_READER_20261219.md`):** `TCG_PRICE_HISTORY_READER_ENABLED` reads the archived history files (about 1.26M rows since 26 Oct, never read back before) and the daily guide archive into `tcg.price_history_points`, eight hash-checked files a pass; `TCG_DROP_RATE_ESTIMATES_TREND_ENABLED` moves a stale estimate with its set-and-rarity group. Not verified against the real archive files.
- **Not done:** value order for the database library, English names to 100% with English-name search, free recognition restart (all in progress on separate branches); Magic remainder (source host not reachable from the build container); Naruto, Japanese Fusion World beyond 23%, football pictures and comic prices need a source.
- **Tests:** full `tests/` run exits 0 on the combined branch (36 skipped for optional runtimes); `npm test` in `tests/ui` exits 0. Grants snapshot carries the new tables ahead of their migrations, as before.
## 19 December 2026 — Yu-Gi-Oh! and Lorcana prices by exact printing, through CardTrader's Cardmarket IDs (owner: "get pictures and pricing closer to 90%"; PR #1665 merged 19 Dec as `fea08cd`; migration `20261219120000_r2_guides_cardtrader_basis.sql` applied to production 19 Dec; switch `TCG_R2_CARDTRADER_LINKS_ENABLED` on in production since 19 Dec)

- **Measured live, 19 Dec (read only):** catalogue guides priced Magic 146,606 of 154,008 (95.2%), Yu-Gi-Oh! 23,894 of 45,605 (52.4%), Lorcana 2,546 of 3,519 (72.3%). Football 130,378 cards, baseball 1,822 and the four Funko references have no price source. Football loading has been stopped by the source site's block page on 17, 18 and 19 Dec.
- **Why the gap:** Cardmarket's files have no number or rarity, so the name-only rule prices a card only when its name is unique in its set. Rarity versions, enchanted and alternate printings are all left out.
- **Change (`r2_first_cardtrader_links.py`):** CardTrader's product export gives each printing its number, rarity and Cardmarket product ID. A catalogue printing links when exactly one of ours and exactly one of CardTrader's share number + name + rarity (Yu-Gi-Oh! also name + rarity) inside a set tied to one expansion, the CardTrader printing carries exactly one Cardmarket ID, and that product is a single of the same game with the same name in Cardmarket's own file. A product claimed by two printings prices neither. A set whose anniversary reprint repeats its numbers (LOB, MRD, PSV, ...) is tied to neither. Where this rule and the name-only rule name different products, the card is not priced. A printing that exists only in foil takes the foil figure, and the quote says "Foil". No CardTrader price, offer or picture is read. Still catalogue display only.
- **Replay on 19 Dec's real files (this code, nothing written):** Lorcana 3,412 of 3,519 (97.0%); Yu-Gi-Oh! 38,834 of 45,605 (85.2%). The name-only rule inside the replay gave 2,546 and 23,895, the production figures. Where both rules link a card they name the same product in all 2,555 and 21,536 cases.
- **Cost:** the export is one request per expansion (about 700 for Yu-Gi-Oh!, 30 for Lorcana), paced. The reduced list is kept in private storage (`job-state/cardtrader-links-<game>`) and read again weekly; a failed refresh keeps it for 30 days.
- **Order of release:** code may deploy first. Switch off: nothing changes and CardTrader is not asked. Switch on before the migration: the job reports `MIGRATION_MISSING` and keeps the name-only rule. The migration only adds `CARDTRADER_CARDMARKET_ID` to `match_basis`; no row changes.
- **Not done here:** Yu-Gi-Oh! reprint-twin sets and Duel Terminal (about 5,200 printings) stay unpriced; picture counts for Magic, Yu-Gi-Oh! and Lorcana are still not in the coverage receipt; sports cards and Funko need a price source and a decision.
- **Tests:** `tests/test_r2_first_cardtrader_links.py` (30: rarity versions, reprint twin, reprint pack, two sets on one expansion, each fail-closed reason, rule disagreement, stored export fresh / stale / damaged / failed, switch off, migration missing, export failure, foil-only figure, migration text); `tests/test_r2_first_cardmarket.py` unchanged and passing.
## 15 December 2026 — Listing text in English (owner: "Yes, English titles"; migration `20261215150000_listing_english_names.sql`, not applied)

- **Rule (`listing_names.py`):** Shopify title, handle, description, tags, SEO text and metafields (`shopify_completeness`, via `listing_view`), and the eBay and Whatnot titles/descriptions/aspects use the English card name and a readable English set name when an exact one exists; the language is still stated. Sources in order: the row's own English text; its verified library printing (One Piece / Fusion World: same printing id in English, else the English twin by number as `reference_asking_estimator.english_twin`; Japanese Pokémon: `card_pages.japanese_pokemon_name`, `JP_POKEMON_SET_NAMES`, `printed_number`); otherwise unchanged. Official shouted titles ("BOOSTER PACK -WISH FOR SHENRON- [FB07]") read by `card_pages.set_title` without the code. Parallel / reprint printings say "(Parallel)", "(Parallel N)", "(Reprint)" when the name does not.
- **Scope:** no live listing changes by itself; text changes on the next publish, relist or deliberate re-sync. The migration adds `library` to `tcg.shopify_publication_context` (publish/relist path); other paths read `LIBRARY_SQL` directly. Relist also looks for the product under its old-rule address.
- **Report:** `GET /api/v1/founder/shopify/listing-names/report` (read only): live listings whose text would change and catalogue rows with stock that read differently.
- **Repoint:** the duplicate-row check now compares today's listing with the English-rule rebuild; wording-only differences with the same picture move, listed; fills the linked row's 'Unknown' rarity from the duplicate.
- **Tests:** `tests/test_listing_names.py`; repoint tests updated.
## 15 December 2026 — Move held copies off a duplicate catalogue row onto the printing's linked row (migration `20261215140000_repoint_duplicate_row_stock.sql`, not applied; founder routes, explicit codes + confirm)

- **Why:** some held copies sit on an unlinked catalogue row whose printing another row already holds (`unlinked_stock_links` verdict `PRINTING_LINKED_TO_ANOTHER_ROW`); a plain `catalogue_id` update clears `identity_confirmed` (trigger) and can later rewrite a live Shopify listing from the other row.
- **Database:** `tcg.repoint_copy_to_linked_row(...)` (founder only, `security definer`, execute for `tcg_api`): one copy, refuses sold/reserved/withdrawn, pooled, eBay/Whatnot-linked, reserved/sold/test Shopify links, a source row with a link, a target without exactly one VERIFIED printing link, another language or finish (never onto `Unknown`), and any change to either row or its catalogue pictures since the check (40001). Keeps `identity_confirmed` with a `SAME_PRINTING_REPOINT` identity event (new allowed method; evidence = the library link, no claim of a new physical review) and an `INVENTORY_REPOINTED_TO_LINKED_ROW` audit row. Replays answer `ALREADY_REPOINTED`. Price, link, snapshots and pictures untouched.
- **App:** `duplicate_row_repoint.py`; `GET /api/v1/founder/catalogue/library-links/duplicate-row-stock/report` (dry run), `POST .../apply` (`inventory_codes` + `confirm: REPOINT_HELD_COPIES_TO_LINKED_ROW`). A copy moves only if every field a later Shopify rebuild writes (title, handle, description, tags, SEO, metafields except `catalogue_id`, picture) is the same on both rows. No Shopify call.
- **15 Dec dry run (with the English-name rule):** Eevee PSA 10 would move with no listing change (fills rarity 'Art Rare'); OP10-111 parallel refused (different stored picture file); FB07-010 and Mega Zygarde ex refused (`Unknown` finish on the linked rows).
- **Tests:** `tests/test_duplicate_row_repoint.py`, `tests/duplicate_row_repoint_postgres.py` (workflow `duplicate-row-repoint.yml`).
## 15 December 2026 — Football card library from Sports Card Checklist (migration `20261215100000_football_checklist_staging.sql`, not applied; switch `TCG_FOOTBALL_CHECKLIST_LOAD_ENABLED`, default off)

- **What:** `football_checklist.py` politely crawls Soccer checklists (2018 on, Topps and Panini lines, newest season first). It keeps robots.txt, waits 2.5 s per request and stops for the day on any block. Base and insert cards become the R2-first partition `sportscardchecklist`, which search, browse, add and scan lookup read. Parallels are kept as a list per subset, not as rows.
- **Job:** started from `main.py`; runs hourly with a daily request ceiling (`TCG_FOOTBALL_CHECKLIST_DAILY_REQUESTS`, default 6000). Publishes a season when it is complete and valid, re-checks finished seasons weekly, honours the bulk hold, uses one advisory lock and writes receipts to `reference_sync_runs`.
- **Seller:** the add form offers the card's parallels (fills Parallel and Number produced). Adding or opening a card copies that one card's front picture into our storage (`reference-image?reference_kind=r2`). Grid tiles never fetch.
- **Tests:** `tests/test_football_checklist.py`.
## 14 December 2026 — Blank Pokémon pictures: TCGCSV fill + Japanese CardTrader path (branch `feat/pokemon-picture-fill`; migration `20261214220000_r2_tcgplayer_reference_images.sql`, not applied; flag off)

- **Why:** 2,947 Japanese and 582 English TCGdex Pokémon printings have no `image_url`.
- **TCGCSV (`tcgcsv_pokemon_artwork.py`, script `backend/scripts/tcgcsv_pokemon_artwork.py`):** reviewed one-set-to-one-group table (`SET_GROUPS`, checked 14 Dec against the live TCGCSV groups and `tcg.reference_sets`; a changed group name/date or set name/date skips the set). A card matches only on an exact printed number that is the single candidate on both sides (every product, pictured or not, counts), and its name must agree where it can be checked (English names; Japanese Pokémon names via the PokeAPI species table). Vintage PMCG1-6 and the English classic collections/My First Battle, whose source has no or different numbers, match only on a unique exact name. neo1-4 stay blank (no source numbers, our names are machine translations). Blank rows only (SQL guard), picture verified by download first, `evidence.image_reference` provenance (scope `REFERENCE_ONLY_NOT_APPROVED_MEDIA`, source `TCGCSV_TCGPLAYER_CATALOGUE`, product/group ids, fetched_at, sha256), `tcg.reference_sync_runs` receipt `tcgcsv_pokemon_artwork`, one pass per 24 h, ~100 requests. Writes need `TCG_TCGCSV_POKEMON_ARTWORK_ENABLED=true` (default off). Owner decision 14 Dec 2026: TCGCSV picture fill approved for Pokémon reference pictures; flag stays the off switch (the TCGCSV Dragon Ball price adapter stays held). Dry run is the default for the script and writes nothing.
- **Daily pass (no shell on Railway):** `catalogue_maintenance.daily_pass` calls `tcgcsv_pokemon_artwork.daily_fill` after the TCGCSV block. Flag off: nothing. Flag on: apply, once per 24 h by its receipt, at most 1,500 pictures, 30-minute cap; skipped under `DROP_RATE_CATALOGUE_BULK_HOLD`; skipped with receipt reason `MIRROR_POLICY_MIGRATION_MISSING` until the migration is applied (checked in `pg_policies`), so nothing is hotlinked; any failure is logged and recorded in a FAILED receipt, and the rest of the pass carries on.
- **Serving our copy:** the exact TCGplayer product-picture path is accepted for TCGdex Pokémon only (`catalogue_browser.provider_reference_artwork_url`, `recognition_images`), and the R2 reference mirror queues it; the migration adds that one path to the mirror RLS policies. It is not added to listing/Shopify image hosts or the browser CSP.
- **CardTrader:** `cardtrader_reference_artwork` and `cardtrader_bulk_guides` accept Japanese Pokémon art only from a reviewed, explicitly Japanese CardTrader expansion (`JAPANESE_CARDTRADER_EXPANSIONS`, empty until reviewed with the production token); Japanese printings are never priced and no offers are requested for them.
- **Tests:** `tests/test_tcgcsv_pokemon_artwork.py` (new), `tests/test_cardtrader_bulk_guides.py` (+2), `tests/test_cardtrader_reference_artwork.py` (+1, language bound in the write).
## 14 December 2026 — Pooled listings carry their copies' agreed Store Price to Shopify (migration `20261214210000_shopify_pool_price_sync.sql`; switch `TCG_POOL_PRICE_SYNC_ENABLED`, default off)

- **Why:** a pooled listing (one Shopify product shared by several copies, `shopify-pool:...`) never received a changed Store Price: every per-copy price path skips pools on purpose, and the listing-level sync they refer to did not exist. An owner-approved price change on pooled copies stayed off the store.
- **Rule** (`docs/PRICING_RULES.md`, "Pooled listings: one shared price"): the shared price is the Store Price of the copy that sells next (first listed sells first), written only when every live copy is for sale and all agree; copies that disagree are held and reported, never averaged or split; nothing is ever computed from market data.
- **Database:** `tcg.shopify_pool_price_plan(listing_keys)` (read only: status per live pool: `READY`, `IN_STEP`, `WAIT_RESERVED`, `HELD_*`) and `tcg.record_shopify_pool_price(...)` (locks the pool, records on every live copy what Shopify now holds; `SYNCED` only for the exact planned copies and versions, else `RECORDED`; audit row). Both `security definer`, execute for `tcg_api` only. No table change.
- **App:** `backend/app/shopify_pool_prices.py`: re-checks the pool right before each write, writes the variant price, checks the echoed variant and price, then records. A step of the automatic Shopify sync (`catalogue_maintenance.shopify_pass`, after single-listing prices; counts in the `SHOPIFY_SYNC` receipt as `pool_prices`) when the switch is on. Founder routes: `GET /api/v1/founder/pool-prices/report` (dry run with each pool's live Shopify price and any drift) and `POST /api/v1/founder/pool-prices/apply` (`confirm: SYNC_POOL_PRICES`, named listings only).
- **Tests:** `tests/test_shopify_pool_prices.py` (stand-in database and Shopify: ready, idempotent, held, waiting, four kinds of change before the write, Shopify error, wrong variant, read-back differs, named only, dry run and drift, switch, routes, no market data), `tests/shopify_pool_price_postgres.py` (real PostgreSQL via workflow `shopify-pool-price-sync.yml`: statuses incl. founder/consignor disagreement, sold and test copies excluded, floor, wrong variant, SYNCED/RECORDED, idempotency, audit, grants).
## 14 December 2026 — Blog "most wanted": real demand only, no counts in public (lead decision; no migration)

- **Which cards qualify:** at least two kinds of signal (want, search, sell-out, page view, plus a 10%+ price rise counted only beside real demand), or repeated demand (2+ wants, page views or sell-outs). A single page view never qualifies and is never written as demand.
- **When the post publishes:** only with 8 or more qualifying cards; otherwise the week is skipped.
- **Reasons:** written from the counts in fixed count-free words.
- **Sell line:** matches /wanted.
- **Tests:** `tests/test_plan31_store_blog.py`.
## 14 December 2026 — Blog price guard: only firm prices are named (lead decision; no migration)

- **Why:** the first OP-17 post headlined Luffy EB04-061 (Parallel 2) at £3,515.39: one Cardmarket trend value matched by name and number only, about 150 times its sibling printing.
- **Change:**
  - `card_pages.price_printings` adds `match_basis` to Cardmarket decisions (TCGdex quotes count as the card's own product).
  - `card_pages.price_quotable(price)` is True only for eBay UK asking from 3+ sellers, or a Cardmarket price whose every match basis is an exact-product basis (`market_price.VERIFIED_PARALLEL_BASES` or TCGdex).
  - `store_blog` names, ranks, averages and pictures only quotable prices. New-set posts need 5+ quotable cards at £1+. Movers skip unquotable cards. The wanted post names a price only for eBay from 3+ sellers. An unquotable card is never headlined (`outlier()` reports the 20× ratio).
  - Stored prices are unchanged; page digests are unaffected.
- **Tests:** `tests/test_plan31_store_blog.py` (+6 groups).
## 14 December 2026 — Card-pages pass resumes after a deploy; blog posts may carry an official picture (migration `20261214190000_card_pages_progress.sql`)

- **Why:** on 14 Dec deploys landed every 10–15 minutes and each restarted the nightly card-pages pass, which prices ~10,000 printings (~7 s per 100) before writing; no pass finished, so pages, set guides and the price index went stale.
- **Change (`card_pages.py`, `card_pages_progress.py`):** the pass loads the batch without prices, then works in slices of whole sets (~600 cards): price, write cards and set (with guide), record the sets done in `tcg.card_pages_progress` (one row per UTC day; private, three fixed `tcg_private` functions). After a restart it skips the sets done today; once today's pass has finished a new run starts over. The loop starts 5 min after boot and checks hourly whether today's pass has finished. Set coverage for the monthly index is kept per day so a resumed pass still has every set's.
- **Blog picture (lead decision 14 Dec):** a post carries the top card's stored official picture, unaltered, only from an allowed source (`assets.tcgdex.net`); Bandai's SAMPLE-marked pictures and pokemon-card.com (personal use only) never. `CARDS_SQL` now also reads `image_url`.
- **Tests:** `tests/test_card_pages_resume.py`, `tests/test_plan31_store_blog.py` (+2), fixtures in `test_plan30_card_pages.py` / `test_plan31_jp_pokemon_pages.py`.
## 14 December 2026 — Sell sheet, item 3 of 3: "Sell when ready" when the shop picture is missing (branch `claude/sell-sheet-3-sell-when-ready`; no migration, no new flag)

- **Why:** for a card whose exact printing has no stock picture yet, the collection Sell answered "Not on sale yet: There is no stock picture for this exact printing yet, so it cannot be listed. Try List it again in a few minutes; if it keeps happening, tell Drop Rate." Pressing again could not help. The scan tile offers "Sell when ready" for the same card.
- **What was already true:** both doors use the same route (`quick_sell.sell`). The card is approved and for sale either way, and the background pass (`catalogue_maintenance.shopify_pass`) asks for the picture again and lists the card once it exists (each such card is looked at again every six hours). Only the collection sheet's words and button were wrong.
- **Now, server (`quick_sell.py`):** for a raw card whose **only** missing thing is the stock picture, the sale answers `waiting_for: "PICTURE"` with one reason: "Waiting for a shop picture. It lists by itself when the picture is ready." The scan tile shows this same reason after its tap. If the shop gave any other reason as well, those are said instead ("…Still needed: registered storage location." then "There is also no shop picture for this version yet.") and it is not called Sell when ready. A slab keeps the publisher's own reason (it also needs its own photos).
- **New read-only route:** `GET /api/v1/owner/inventory/{id}/sell-picture` answers `READY`, `NONE` or `UNKNOWN` for the owner's own card, from `stock_listing_image.stock_picture_outlook`: the same steps Sell takes up to its first write, in a read-only transaction. It creates, approves and uploads nothing.
- **Now, sheet (`owner-quick-sell.js`):** when the answer is `NONE` the button reads **"Sell when ready"** with the note "No shop picture for this version yet. Sell it now and it lists by itself when the picture is ready." After the tap: "Not on sale yet: waiting for a shop picture. It lists by itself when the picture is ready.", with Change price and Stop selling. The sheet's top line now gives the status with its reason for any card asked to sell that is not in the shop yet (it said "On sale at £X.").
- **One wording (review fix):** the scan tile's note said "It goes on sale now" while the card's status reads "Not on sale yet". The note is now the sentence above in both places (`scan-sell.js`, one constant changed; no scan rule or flag touched).
- **Grouped rows (after item 2 merged):** a grouped row whose printing has no shop picture also reads "Sell when ready" with the same note; the check is asked about the oldest copy not on sale. Each copy answers on its own line, and a copy stopped by something else says that instead.
- **Flags:** none needed, none changed. `TCG_SCAN_SELL_PICTURE_AS_AT_SELL` only decides how the scan tile checks for a picture before the tap; the collection sheet does not read it and always asks the question Sell itself asks.
- **Unchanged:** what is listed and when; stock pictures only (never the scan photo); no founder step, nothing sent to INSPECTION; the 25% price check; wrong-owner and stale-version answers; the founder confirm route's wording (`seller_checks.py`).
- **Taps:** before: Sell, List it, then nothing the seller could do. After: Sell, Sell when ready (2); nothing more to do.
- **Tests:** `tests/test_quick_sell_endpoint.py` (+23: another blocker beside the picture, on sale and waiting from both doors, pressed twice, wrong owner, slab, other picture states, the route, no flag), `tests/test_stock_listing_image.py` (+12: the outlook agrees with Sell on ten cases and writes nothing), `tests/test_catalogue_maintenance.py` (+1: a later pass lists the card once the picture exists), `tests/ui/owner-quick-sell.cjs` (40 groups, 7 new, one for grouped rows).
## 14 December 2026 — Sell sheet, item 2 of 3: Sell on a row that groups several copies (branch `claude/sell-sheet-2-grouped-copies`; no migration)

- **Why:** a collection row that stands for several copies of one card had no Sell button; each copy had to be opened from the item details and sold one at a time. Live check 14 Dec: 92 such groups hold more than one copy that is not on sale.
- **Now (`owner-quick-sell.js`, `owner-quick-sell.css`):** a grouped row of single cards gets **Sell** while at least one copy is not on sale. The sheet says how many copies there are and how many are on sale, asks **"How many?"** (default 1, − and + up to the copies not on sale) and "Price each", and puts that many on sale at the shown price, oldest-added first.
- **Each copy is its own sale:** one request per copy to the existing `POST /api/v1/owner/inventory/{id}/sell`, with that copy's own Inventory ID and version. No server change, no bulk route. The order and the versions come from the existing copies read (`GET /api/v1/owner/inventory/{id}`, oldest first); if it does not answer, the copies on the page are used, oldest first.
- **Refusals:** a copy that is refused is reported on its own line ("INV-…: Not on sale yet: <reason>"); the copies before and after it still go on sale. The summary says how many went on sale.
- **No language recorded (review fix, after item 1 merged):** when the server asks which language on the first copy, the sheet shows item 1's "Which language?" chips, sends no further copy until one is tapped, then sends that language with every copy on this sheet. Korean is answered "In collection. Korean cards can be kept but not sold." and no copy is sent after it.
- **Pressing twice:** every control is off while copies are going on sale. If a copy changed since it was read it is read again: one that is already on sale is not sold a second time and no other copy is sold in its place; one that only changed is sent once more with its new version.
- **Unchanged:** the 25% price check (asked once, before any copy is sent), every listing check, stock pictures, wrong-owner and stale-version answers, the single-card sheet. Changing a price or stopping a sale stays per copy, from the item details. A group whose copies are all on sale has no button, as before.
- **Taps for 3 copies:** before: 12 or more (open details, choose the copy, Sell, List it, for each). After: Sell, +, +, List it (4).
- **Tests:** `tests/ui/owner-quick-sell.cjs` (33 groups, 8 new: copies with no language, happy path with order and versions, default one, refusal per copy and wrong owner, pressed twice, lost answer, price check, 48 px), `tests/collection_selling_postgres.py` (real PostgreSQL: two of three copies sold as separate units, a repeat with the old version changes nothing, another owner's copy is not found).
## 14 December 2026 — Sell sheet, item 1 of 3: the card's language is asked on the sheet, not refused (branch `claude/sell-sheet-1-language`; no migration)

- **Why:** selling a collection card with no language recorded answered "Add the card's language." and the Sell sheet had nowhere to add it. Live check 14 Dec: 3 collection cards are in that state (their catalogue card has no language either).
- **Now (`quick_sell.py`):** for such a card `POST /api/v1/owner/inventory/{id}/sell` answers with a question, not a refusal: `needs: "language"` and the choices. `SellRequest` takes an optional `language`; the tapped one is saved with the sale in the same statement (`language=coalesce($11,language)`, same owner and version guard). A language already recorded is never changed from here.
- **The catalogue's language wins (review fix, same day):** a copy marked blank or "Unknown" on a catalogue card whose language is known is not asked: that language is used and written to the copy, whatever was tapped, so a listing can never say one language on a product of another. A Korean catalogue card is refused as before. The question is asked only when the catalogue card has no language either.
- **Choices:** the languages this game's catalogue cards are held in (English, Japanese, …; English and Japanese if none are held), then **Korean**, always. Choosing Korean is answered by the server with the existing Korean rule (`korean_collection.py`: kept, never sold): nothing is listed and nothing is written.
- **Sheet (`owner-quick-sell.js`, `owner-quick-sell.css`):** "Which language?" chips appear above List it, as on the scan tile; one tap sends the same sale again with the language. Korean shows "In collection. Korean cards can be kept but not sold." The chips and List it are off while a sale is being answered, so a second press sends nothing. Chips are 44 px.
- **Unchanged:** the 25% price check (asked before the question, not again for the language tap), wrong-owner (404) and stale-version (409) answers, every listing check, stock pictures, no INSPECTION step added. `sell_blockers` keeps its language line for any other caller.
- **Taps:** before: impossible from the sheet. After: Sell, List it, language (3).
- **Tests:** `tests/test_quick_sell_endpoint.py` (+35 cases: asked, saved, aliases, Korean, not one of the choices, recorded language untouched, the catalogue's language wins over the tap, another owner's card, stale version, pressed twice), `tests/collection_selling_postgres.py` (real PostgreSQL with the restricted role: asked, Korean, another owner, saved, second press; its column grant now includes `language`, which production already grants), `tests/ui/owner-quick-sell.cjs` (25 groups, 7 new; the chosen language is carried through the far-price "tap again").
## 14 December 2026 — A changed price reaches the shop straight away (branch `claude/price-reaches-shop-now`; migration `20261214160000_shopify_price_single_listing.sql`, functions only)

- **Why:** when a seller changed the price of a card that was on sale, the new price was saved and the page said so, but Shopify was only told on the next background pass. A buyer could pay the old price in between.
- **Now (`owner_inventory.save_selling_price`):** after the price is saved and committed, that one listing's price is sent to Shopify in the same request (`shopify_pipeline.push_listing_price_now`). It uses the background pass's own write, read-back and record step (`_push_candidate_price`, now shared by both), so there is one Shopify write path and no second client.
- **The answer says what happened** in a new field `shop_price`, with the sentence in `message`: `UPDATED` "Price saved. The shop shows the new price now." · `PENDING` "Price saved. The shop will show it within a few minutes." (Shopify was slow, throttled or failed, or the card is held for a buyer; the background pass is woken and sends it) · `NOT_UPDATED` "Price saved. The shop still shows the old price." (only a card on a listing shared with other copies). The saved price is never undone, and the request waits at most 4 seconds for Shopify.
- **Switches:** only when `TCG_SHOPIFY_PUBLISH_ENABLED`, `TCG_SHOPIFY_SELLER_SYNC_ENABLED` and `TCG_SHOPIFY_AUTO_SYNC_ENABLED` are all on, and only for a card that was already Approved and For sale. Otherwise the answer is exactly what it was.
- **Migration (two functions, no table or row changes):** `tcg.shopify_price_sync_candidate(inventory_id)` reads one listing with the batch function's conditions, so a long queue cannot hide the listing that was just changed; `tcg.record_shopify_price_written(...)` see next point. Until the migration is applied the seller's answer and the background pass are exactly as before this change.
- **An older price can no longer stay in the shop:** every Shopify price write (pass or seller) now looks at the listing again immediately before writing and does nothing if the price or either version changed. If an older price still reaches Shopify after a newer one was recorded, the link is set to the price Shopify really holds (audit action `SHOPIFY_PRICE_WRITE_RECORDED`), so the next pass sends the current price.
- **No double write:** a recorded price is no longer a candidate, so the pass that follows writes nothing.
- **Not covered, as before:** a card on a shared (pooled) Shopify listing has no price path at all, here or in the background pass; the seller is told the shop still shows the old price. eBay has no single-listing price path and no automatic price pass (only the founder route `POST /api/v1/ebay/reprice`), so eBay is unchanged.
- **Sell sheet:** `owner-quick-sell.js` (owned by another session) still shows "On sale at £X" after a price change and ignores `message`; the one-line page change is described in the PR. The item page (`owner-inventory.js`) already shows `message`.
- **Tests:** `tests/test_price_reaches_shop.py` (same-request write, each switch off, Shopify error/timeout/wrong read-back, no double write, long queue, the pass holding an older price in both timings, wrong owner, stale version); `tests/catalogue_maintenance_postgres.py` runs both new functions on real PostgreSQL.
## 14 December 2026 — Two leftover payout wordings (branch `claude/payout-wordings`; display text only, no migration)

- **Founder finance, Approval queue (`founder-finance.js`):** it still said larger payouts "wait here for you". Since payouts above the limit became automatic it now says: seller payouts are sent automatically 7 days after delivery; a payout above the limit is paid automatically too and a notice appears on Action Required; only a payout a seller asked for needs the Approve button; a payout that could not be sent stays listed.
- **Seller hub (`owner.html`):** the money card on Home and on Payouts said "Available to withdraw" although there is no Withdraw button. Both now say **"Ready to be paid"**.
- **Not changed:** no number, route, field name (`available_to_withdraw_minor`) or rule. The founders' own balance tile in `founder-finance.js` and the unreleased phone prototype (`mobile/prototype-routes`) still say "Available to withdraw".
- **Tests:** `tests/test_owner_finance_dashboard.py`, `tests/test_stripe_connect.py`.
## 14 December 2026 — Seller app cut list, item 6: the old desktop scan panel is removed; one scanner everywhere (branch `cut/6-desktop-scan`; no migration)

- **Why:** on screens wider than 900 px the Scan screen still carried an older scanner beside the real one: photo upload with "Recognise card", a results panel, a batch sheet and review with "Sell all", a slab certificate tool, and a form with its own required Condition list, typed Language box, Price box, "Who posts it? Drop Rate" (which sent cards to an INSPECTION queue nobody watches), "Add and sell", and a note that cards of £50 or more are checked by Drop Rate (no longer true).
- **Removed:** that whole page from `owner.html` (251 lines, 90 element ids), `owner-recognition.js` (2,464 lines), and its style rules: 266 rules that named only its elements are deleted, and its class names are taken out of the selector lists of 10 shared rules, which stay (`owner-portal.css`, `premium-hub.css`, `owner-quick-sell.css`). A first version of this change deleted six shared dark-theme rules outright because each also listed a scan-only class; review caught it before merge, the rules are restored, and `tests/ui/owner-scan-launch.cjs` now fails if a still-used class loses its dark-theme rule.
- **Kept, moved first:** the launcher that opens the one scanner (`scanner-flow.js`) is now `owner-scan-launch.js` (about 115 lines): the shared scanner's options, open-from-the-click, leave, and the status check.
- **Now:** Scan is one card with "Open scanner" at every width. A computer with no camera, or with camera access refused, gets the scanner's own "choose a photo"; nothing else uploads. A phone is unchanged.
- **No server route removed:** every route the old panel called is also called by `scanner-flow.js`, the founder scanner or the phone app, except `GET /api/v1/grading-certificates/status`, which is a founder-guarded status route with its own tests.
- **Proof nothing depends on it:** none of the 90 removed ids, the removed classes or the removed functions appears in any remaining script or page (checked by script; `tests/ui/owner-scan-launch.cjs` keeps checking). `catalogue-browser-entry.js` called `ownerScanStopCamera()` for sellers; that call is removed with the camera it stopped.
- **Tests:** new `tests/ui/owner-scan-launch.cjs`; `owner-scan-instant.cjs` and five other UI tests re-pointed; `tests/ui/scan-early-e2e.py` (the two cases for the old doors replaced by one for the single door); Python source tests of the old panel removed or re-pointed.
## 14 December 2026 — Seller app cut list, item 5: front page says Sign in and Create account, not "Coming soon" (branch `cut/5-front-page`; no migration)

- **Why:** `https://app.droprate.co.uk/` (`seller-hub-launch.html`) said "Seller Hub / Coming soon", its main buttons were "Join the launch list" and "Explore the features", and it had no sign-in link in the header. Registration is open and the hub is live.
- **Now:** the two hero buttons are **Sign in** (`/app`) and **Create account** (`/owner/join`); the header button is Sign in; the tag reads "Seller Hub / Open now"; the title and share text no longer say "Coming soon"; the three "how it works" steps are create an account, add your collection, sell when you choose.
- **Kept:** the page's look; the App Store and Google Play "coming soon" badges (the phone apps are not released); the launch-news form, lower on the page and introduced by the phone apps. Its route (`POST /api/v1/public/seller-hub/waitlist`), fields, consent sentence and storage are unchanged.
- **Left for the owner to decide:** the six feature cards still carry "In development" / "Planned" labels and "working towards" wording. They are product claims, so they were not rewritten here.
- **Tests:** `tests/ui/seller-hub-launch.cjs`, `tests/test_seller_hub_launch.py`.
## 14 December 2026 — Seller app cut list, item 4: the hub no longer repeats the sign-up question "Open faster on this device?" (branch `cut/4-first-visit`; no migration)

- **Why:** sign-up (`owner-join.html`) asks with a tick box whether to keep the collection on the device. The hub asked the same thing again on the first visit from any device that had no answer of its own.
- **Change (`owner-portal.js`):** a device with no answer of its own reads `GET /api/v1/owner/device-storage-consent` (an existing owner-guarded route) once. If the account has a recorded answer for the current notice, the hub does not ask; that fact is remembered on the device (user id and notice number only). If the check fails, the hub does not ask.
- **Still asked:** an account with no recorded answer at all (accounts older than the tick box), and everyone again when the storage notice changes.
- **Unchanged:** nothing is kept on a device without that device's own recorded yes (a yes given elsewhere does not switch this device on); the setting in Settings; the sign-up tick; the server routes and table.
- **Tests:** `tests/ui/device-storage.cjs` (26 groups, 5 new), `tests/ui/hub-load-on-demand.cjs`, `tests/test_device_storage.py`.
## 14 December 2026 — Seller app cut list, item 3: one set of status words: In collection · On sale · Sold (branch `cut/3-status-words`; no migration)

- **Why:** the same card states were worded seven ways: the collection tile ("Not listed / Listing review / Not on sale yet / Mixed availability"), Home's progress rows ("Preparing to sell / Listing review / Ready to sell / Listed on Drop Rate"), the status filter ("Not listed / Listing review / Approved"), the selling filter ("Preparing to sell / Under review / Ready to publish / Live on Drop Rate"), the sell sheet ("Approved · listing shortly / Checking version / Can't sell yet"), the card detail screen ("Awaiting approval / In review / Preparation needed") and the tile's button ("On sale" for a card that was not live).
- **Now:** exactly **In collection · On sale · Sold**. A card the seller asked to sell that is not live says **"Not on sale yet: <reason>"**: the listing is not finished / Drop Rate is checking it / it is being listed. One helper in `owner-portal.js` (`CARD_STATUS`, `cardStatusKey`, `collectionStatus`, exposed as `window.DropRateCardStatus`) is used by the tile, the list, the detail screen, the tile's button, both filters and the channels table. Copies of one card in different states show their words joined ("On sale · In collection"). A collection tile is narrow, so it shows the word alone ("Not on sale yet", or "On sale +2" for mixed copies) with the full line as its tooltip and spoken label; the list on a wide screen, the card's own screen and the sell sheet show the full line (a narrow list shows the word alone, like a tile).
- **Fixed on the way:** the card detail screen and the tile's button said "On sale" for a card that was being checked; they now say what the tile says.
- **Status filter:** its three options that filtered by saved status (Not listed, Listing review, Approved) are removed; "Selling status" just above offers the same choices in the one set of words. A saved choice of one of them is cleared.
- **Not changed:** no database status value, API field or filter value; pill colours; founder dashboard (`index.html`, `app.js`). A reserved copy shows "On sale" ("On sale: held for a buyer" in Home's rows and the filter). A removed copy still says "Removed".
- **Tests:** `tests/ui/owner-inventory.cjs` (94 scenarios; every status, intent and shop state gives only the four allowed wordings; the old words are gone from the four files), `owner-quick-sell.cjs`, `hub-experience.cjs`.
## 14 December 2026 — Seller app cut list, item 2: orders page in plain words; Shopify checks for founders only (branch `cut/2-orders-text`; no migration)

- **Why:** the orders panel told sellers "Shipping-label purchase and dispatch confirmation are not available in the app yet", showed a "Verify Shopify" button, and listed up to 22 technical reasons per order. Two of those reasons are set on every order (`owner_fulfillment.evaluate_dispatch_review`), so every order read "Requires review".
- **Sellers now see:** one plain sentence per order, only when something is wrong, saying what happened and what to do (6 sentences replace the 22 lines; the most serious reason wins; reasons true of every order are not shown). The order tag reads To post / Posted / Drop Rate posts / On hold. Page, list and order-dialog wording rewritten (`owner.html`, `owner-fulfillment.js`, `owner-fulfill-wizard.js`).
- **Founders keep** (same test as the server: `business_allowed` from `/api/v1/access/me`): "Verify Shopify", the per-order "Check Shopify", and the technical reason lines, in the list and in the order dialog.
- **Not changed:** no route removed (`/api/v1/fulfilment/shopify-status` and `/to-ship/{id}/shopify` are still used by the founder buttons and the order dialog), no reason code or API value, no posting rule. Left for a later pass: steps 3 and 4 of the order dialog ("Royal Mail shipping label", "Confirm dispatched") still describe label printing that is switched off.
- **Tests:** `tests/ui/owner-fulfillment.cjs` (22 scenarios, 4 new: seller view, every reason code gives one plain sentence, refunded order as seller and founder, order dialog), `order-labels.cjs`, `owner-labels.cjs`, `tests/test_owner_fulfillment_ui.py`.
## 14 December 2026 — Seller app cut list, item 1: no "Withdraw" button beside automatic payouts (branch `cut/1-withdraw-button`; no migration)

- **Why:** sellers are paid automatically after delivery (`auto_payouts.py`, unchanged). The Payouts page still showed "Withdraw £X" with "Tap again to confirm", a second way to do the same job.
- **Removed:** the button, its confirm step and its message (`owner.html`, `owner-portal.js`: `renderWithdrawButton`, `withdrawAvailable`), and the seller route `POST /api/v1/owner/finance/payouts`, which only that button called. The seller finance surface is read-only again.
- **Kept:** `GET /api/v1/owner/finance/payouts` (history), the founder routes `POST /api/v1/finance/payouts` and `/cancel`, and the Stripe approval routes.
- **Now:** the available-money card says when it is paid: automatically 7 days after the buyer receives each card, the date of a scheduled payout, or that no date is set.
- **Tests:** `tests/ui/owner-payout-when.cjs` (replaces `owner-withdraw.cjs`); `tests/test_owner_portal_finance.py` (no seller write route; founder routes still there).
## 14 December 2026 — Payouts above the limit are automatic; founders get a notice, not a task (no migration)

- **Owner decision 14 Dec:** no founder check on payouts. Before, an automatic payout above `TCG_AUTO_PAYOUT_MAX_MINOR` (default £250) was created and then waited for a founder to approve it (`PAYOUT_WAITING_APPROVAL`).
- **Now (`auto_payouts.py`):** a payout above the limit is created, approved by the shared checks (`stripe_connect.approve_payout_request`) and sent exactly like one below it. Every other rule is unchanged: delivered + 7 days, confirmed fees and postage, Stripe account ready, open problem alerts, the switches `TCG_AUTO_PAYOUTS_ENABLED` and `TCG_STRIPE_PAYOUT_EXECUTION_ENABLED`, one fixed Stripe idempotency key per payout.
- **Notice:** one Action Required item per payout above the limit, code `PAYOUT_OVER_LIMIT_NOTICE` (category SETTLEMENT, severity LOW): the seller, the amount, the payout code and the orders released since that seller's last payout. Information only: it holds nothing, is written in its own savepoint so a failure cannot stop the payout, and the job closes it when the payout is paid, rejected or cancelled, or after 3 days. Action Required is the only founder-notification mechanism in the app (no email or push sender).
- **Old waiting requests:** a REQUESTED request made by this job under the old rule goes through the same approval on the next run and is sent once; every open `PAYOUT_WAITING_APPROVAL` item is closed. Live check 14 Dec: no such request or item exists (no payout requests at all), so there is no data migration.
- **Not changed:** the founders' Approve/Reject routes and buttons stay: seller-requested (manual) payouts use them. `backend/app/static/founder-finance.js` still says larger payouts "wait here for you"; that file belongs to another session, so the wording change is listed in the PR.
- **Tests:** `tests/test_auto_payouts_over_limit.py` (new), `tests/auto_payouts_postgres.py` (real PostgreSQL, in `shopify-order-journey.yml`).
## 14 December 2026 — Plan 31: store blog from our own data, one post per real event (no migration; switch `TCG_STORE_BLOG_ENABLED`, default off)

- **What:** `store_blog.py` writes templated posts to the Shopify blog `/blogs/uk-card-prices` from its own daily loop (5 min after each start; reads the card batch, never waits on the hour-long card-pages pass, which frequent deploys cut short): a **new-set** post (set released in the last 120 days, ≥20 priced cards, ≥5 at £1+, set page exists), a weekly **UK price movers** post per game (needs 7+ days of `card_price_marks`, ≥100 cards compared, ≥6 moves of 5%+ and 25p+ on £1+ cards with card pages), and **most wanted this week** (≥8 wanted cards with card pages and ≥2 kinds of signal). Links to card pages, the set guide, the monthly price index and live products in stock.
- **Rules:** each post is written once (handle per set / per ISO week; an existing handle is never rewritten); at most 3 posts a night; first run records every existing set as known and posts only the newest new set per game; set list kept in blog metafield `drop_rate.blog_known_sets`; never deletes. Article structured data comes from the theme (`main-blog-post`: `article | structured_data`).
- **Founder routes:** `POST /api/v1/founder/blog/run` (`{"apply": false}` dry run; apply needs the switch) and `GET /api/v1/founder/blog/status`.
- **Tests:** `tests/test_plan31_store_blog.py`.
## 13 December 2026 — Plan 30 part 2: card and set pages (Shopify metaobject pages), nightly job, switched off (no migration)

- **What:** `card_pages.py` builds one page per card printing (`/pages/card/<handle>`) and per set (`/pages/set/<handle>`) from our own data: the sets we stock, the existing price rule (`market_price`: eBay UK asking from 3+ sellers, else Cardmarket, else none, with seller count and date), our live copies (product references), related cards and set top 10. No pictures, no paid calls.
- **First batch:** One Piece, English and Japanese (Japanese with English names): 4,878 printings in 33 sets on 13 Dec. Japanese Pokémon waits for an English name source.
- **Rules:** a new card page is made only with a UK price or our stock; an existing one losing both is kept and marked `noindex`. Idempotent: a page is written only when its `data_digest` changes; every write is read back; one failure never stops the pass; never deletes.
- **Switches:** nightly loop (`card_pages.run_loop`) runs only with `TCG_CARD_PAGES_ENABLED` and only when the Shopify page types `card` and `card_set` exist. Founder routes: `GET /api/v1/shopify/card-pages/report` (dry run), `POST /api/v1/shopify/card-pages/run` (`WRITE_CARD_PAGES`, optional `limit`, background).
- **Not done:** the Shopify page types (owner, spec in `PLAN30-PENDING-ACTIONS-2026-12-13.md`), the two theme templates, the switch.
- **Tests:** `tests/test_plan30_card_pages.py`.
## 13 December 2026 — Plan 30: SAMPLE-picture One Piece listings kept off Google (standing rule + founder route; no migration)

- **Owner decision 13 Dec:** listings whose picture is Bandai's card-list image (large "SAMPLE" mark, rejected by Google as a promotional overlay) stay on the shop, eBay and Whatnot but are not offered to the Google & YouTube channel until the card has our own photo.
- **Rule (`shopify_google_channel.py`):** `google_withhold_reason(connection, inventory_ids)` reads our own picture records (approved image from `*.onepiece-cardgame.com`, no approved first-party inventory photo) and `sync_google_channel(..., withhold_reason=)` unpublishes from the Google publication only, read back. Used at all three publish points (`shopify_pipeline` publish and pool re-join, `shopify_pooling`). A failed check withholds (`WITHHOLD_CHECK_FAILED`), never fails the shop publication.
- **Live listings:** `GET /api/v1/shopify/google-sample/report` (count, how many still on Google) and `POST /google-sample/apply` (`WITHHOLD_SAMPLE_PICTURES_FROM_GOOGLE`, ≤50, read back, one audit row per copy). Live count 13 Dec: 258 listings.
- **Tests:** `tests/test_plan30_google_sample.py`.
## 12 December 2026 — Plan 30 B: readable product addresses (old ones redirect), full headings, clean descriptions, Google condition (branch `feat/plan30-readable-listings`; no migration)

- **Problem:** Merchant Center suspended the store for "Misrepresentation" (3 Dec). Addresses were `drop-rate-inv-<hex>`, the theme's H1 showed only the card name (text before the first ` · `), and descriptions ended in "Inventory ID" and a media-policy sentence.
- **Change (`shopify_completeness.py`, `shopify_pipeline.py`, `shopify_client.py`, `shopify_copy_groups.py`, `shopify_seo_resync.py`, `shopify_one_off_jobs.py`):** readable handle `name-number-set-language[-grade]-shortid`; publish finds a listing by readable address, old address, then linked product id, checks its inventory id, and sends `redirectNewHandle` when the address changes; heading `Name Number – Set – Language – Condition`; description in plain words with no internal text (id kept in `drop_rate.inventory_id`); `mm-google-shopping.condition` new (factory-sealed) / used; copy groups list live handles; founder routes `listing-resync/report|apply` and `copy-groups/refresh`. Doc: [docs/PLAN30_READABLE_LISTINGS.md](docs/PLAN30_READABLE_LISTINGS.md).
- **Tests:** `tests/test_plan30_readable_listings.py` (31), updated `test_shopify_completeness.py`, `test_shopify_pipeline.py`, `test_shopify_copy_groups.py` (+1), `test_shopify_orphan_draft.py` (+2), `test_shopify_pool_rejoin.py` (+1).
- **After deploy:** run the listing re-sync for all live products, then the copy-group refresh; spot-check 20 products and 10 old addresses.
## 4 December 2026 — Scanner: "busy" instead of "No match found" when the AI service refuses; camera telemetry; chip text wraps (video review 4 Dec, item F; branch `feat/scanner-client-events`; migration `20261204230000_scanner_client_events.sql`, NOT applied)

- **Busy, not "No match found":** a FAILED run whose AI call was refused (rate limit or quota) now reads "Scanning busy · photo kept", says to retry or search, and keeps the photo.
  - The server-side wording and quota/rate-limit classification are cloud 24-D part 3's (`recognition_vision_limits.SELLER_BUSY`). When that lands, its seller message is shown as is.
  - Every PSA Eevee run on 4 Dec was VISION_PROVIDER_ERROR in 0.3–0.7 s, and the screen called it "No match found".
- **Camera stopped by the phone:** when the phone takes the camera away (the track ends), the scanner now stops the camera and offers Start camera. Before, it left a black view with no message.
- **Telemetry:** we kept no client events, so the 26 s black view and "Start camera" could not be traced. The scanner now sends a fixed list of events per session, in batches of 20, on page hide and when closing:
  - `CAMERA_STARTED` and `CAMERA_STOPPED`, with a reason;
  - `CAMERA_NO_FRAMES` after 5 s without a new frame, and `CAMERA_FRAMES_RESUMED` with its duration;
  - `THUMB_BLANK` (photo or reference).

  No images and no user or owner id: only a random session key, device class and app version. They go into `tcg.scanner_client_events` (insert for any signed-in user, read for founders only), which is purged after 30 days. The founder summary is `GET /api/v1/founder/scanner/events?hours=24`.
- **Chip text:** the strip tile title wraps to two lines, so "Photo captured · identifying…" is no longer cut off.
- **Tests:** `tests/test_scanner_events.py`; `tests/ui/scanner-events.cjs` (CI). The router and UI test are at the end of their lists.
## 4 December 2026 — Scan value figures agree: one count for rows, footer and strip; an out-of-date price is named, as on Home (video review 4 Dec, item C; branch `fix/scan-value-counts`; no migration)

- **Cause:** two code paths. Review rows (and, since #1262, tiles) show the suggestion's value. `totals()` priced only confirmed cards, counted every unconfirmed scan as "without a market value" (in copies, compared against the number of scans), and showed "Market value unavailable" whenever nothing was confirmed. Home values added copies and shows an out-of-date price as "Out of date: £2.32". The scan sheet ignored out-of-date catalogue prices and said "No value yet".
- **Fix:**
  - `totals()` is the one count. Money is shown for confirmed cards only. Scans still to check are counted apart, with how many show a value.
  - The footer reads "No confirmed value yet" or "Known/Total value", then "N identified · M to review · K identified without a market value · J to check show a value".
  - A suggestion with only an out-of-date catalogue price (eBay sold, or Cardmarket, older than 7 days) says so by source and date. It is never shown as a value.
- **On the 4 Dec scans:** 3 of the 13 unpriced catalogue suggestions now name "the last eBay sold price … 1 Nov 2026", matching Home.
- **Tests:** `tests/ui/scan-result-add.cjs` (footer); `tests/test_scan_value_shown_20261204.py`.
## 4 December 2026 — Founder tool: link legacy catalogue cards to exactly one card-library printing (video review 4 Dec, item B; branch `feat/catalogue-library-links`; no migration)

- **Cause of "Value unavailable" on scanned stock cards:** 524 of the 576 catalogue cards have no VERIFIED link to a card-library printing, so they can only show their old eBay snapshot. Examples: Marco PRB02-008 and Luffy OP16-015, whose eBay prices are from 1 Nov. The library's Cardmarket guide for the same printing is never reached.
- **Not duplicates:** the "8 near-identical rows" in search are library printings. The base and the `_p1` parallel are genuinely different printings.
- **Dry run:** `GET /api/v1/founder/catalogue/library-links/report`. Per game it counts:
  - exactly one printing;
  - several;
  - none;
  - language unknown (listed for a person, with the languages that would match);
  - blocked;
  - duplicates of another row;
  - printing already linked elsewhere;
  - how many of the linkable rows would gain a current value.

  It uses the identity rules the display prices already trust (`inventory_catalogue_reference.reference_candidates`): One Piece base only, so a "(Parallel)" row never takes the base. Price is reported, never used to choose.
- **Apply:** `POST .../apply` with `{"confirm":"LINK_LIBRARY_PRINTINGS","catalogue_ids":[…≤50]}`. It inserts VERIFIED `DETERMINISTIC_EXACT` links only for rows still linkable to exactly one printing. No deletes, no updates. Each link is logged.
- **Tests:** `tests/test_catalogue_library_links.py`.
## 4 December 2026 — One display formatter: no internal codes in card names or subtitles (video review 4 Dec, item E; branch `fix/display-names`; no migration)

- **Cause:** each leak came from showing a stored field as is.
  - The catalogue browser selects a card-library row's `provider_id as variant` (needed for identity matching) and printed it as the subtitle: "428031:BT31-077.png", "kayou-t4-w8:nrz08-se-001-naruto-uzumaki".
  - Bandai checklist names carry "(Duplicate)".
  - Legacy catalogue names repeat the collector number: "Monkey.D.Luffy (109)", "Sabo - OP04-083 (Reprint)".
  - Magic rarity is lowercase ("mythic").
  - Kayou rows show the placeholder language "Unknown".
- **Fix:** `static/display-names.js` (`window.DropRateDisplay`) formats name, variant, rarity and language for display only, and the catalogue browser and the scanner use it. Stored identity fields are unchanged, so matching and pricing are not affected.
- **Deliberately kept:** "Printing details need review", an honest status for metadata-only rows (tested), and "Sabo (Parallel)", a real printing difference.
- **Tests:** `tests/ui/display-names.cjs` (19 cases, no browser needed).
## 4 December 2026 — Bulk review button never says "Review book details" while cards are waiting (video review 4 Dec, item D; branch `fix/scan-bulk-review-label`; no migration)

- **Cause:** the bulk button adds only confirmed scans. When none was ready and any book scan existed, it switched to "Review book details", so in the 4 Dec test one comic scan relabelled it for 55 waiting cards.
- **Fix:**
  - The book prompt appears only when the list holds books alone.
  - With cards waiting and none ready, the button reads "Choose each card above" (disabled). Each row has its own one-tap Add (#1268), and a failed scan can be added from search (#1282).
- **Tests:** `tests/ui/scan-bulk-review-label.cjs` (CI).

## 4 December 2026 — Shopify shipping weights: the September listings had none; bootstrap fixed, founder dry run and confirmed backfill (branch `fix/shopify-shipping-weight`; no migration)

- **Why:** Whatnot's Shopify channel refuses products without a weight.
- **Cause, read on the live store:**
  - Every listing created 24–30 Sep has weight 0 lb. These came from the catalogue bootstrap (`shopify_catalogue_bootstrap`), whose `productSet` sent no measurement, and from the shared (pooled) listings later built on those products, whose pooling step deliberately leaves measurements alone.
  - Listings from the publisher since then carry the seller's profile weight. All 39 from 29–30 Nov are 40 g, and the 10 Oct sealed listing is 15 g.
  - The publisher's own weight write (`productVariantsBulkUpdate` with `inventoryItem.measurement.weight`) matches Shopify's documented input and works. Its read-back blocker only runs on that path.
- **Fix:**
  - The bootstrap sends `requiresShipping` and the weight from the seller's own active shipping profile.
  - An item without a profile is skipped (`NO_SHIPPING_PROFILE`), never listed weightless.
- **Founder routes:**
  - `GET /api/v1/founder/shopify/shipping-weights/report` is a dry run: live linked variants counted by profile key and reason (`OK`, `ZERO_OR_MISSING`, `DIFFERS_FROM_PROFILE`, `NO_ACTIVE_SHIPPING_PROFILE`, `MEMBERS_DISAGREE_ON_WEIGHT`, …). It writes nothing.
  - `POST .../apply` with `{"confirm":"SET_SHIPPING_WEIGHTS","limit":25,"after":null}` changes only the inventory item's weight and unit (`inventoryItemUpdate` measurement). It runs at most 50 per call, paced, within a 45-second budget, re-reading each item first and reading it back after. It resumes from `next_after` and logs every change.
  - The weight comes only from the seller's own active shipping profile (the publisher's source). There is no second table, and nothing in `postage_profiles.py`.
- **Tests:** `tests/test_shopify_weight_backfill.py`.
## 4 December 2026 — A failed scan is no longer a dead end: a card found by search can be added (video review 4 Dec, item A; branch `fix/scan-failed-search-add`; no migration)

- **Cause:** when recognition failed (26 scans in the 4 Dec test, the AI service limit), the sheet said "Search for it". Two checks then blocked the seller:
  - the scanner refused to search because the run was not a completed recognition ("Retry the scan first so the correction has completed recognition evidence."), so Add stayed greyed out;
  - the seller intake also refused FAILED runs.

  The feedback route already accepted a search correction on a FAILED run.
- **Fix:**
  - On a failed scan, search works, and a card found by search can be added; the photo is kept.
  - The answer is a search correction whose note starts `RECOGNITION_INCOMPLETE`.
  - The intake accepts a FAILED run only with that search correction.
  - Picture learning is skipped (`RECOGNITION_INCOMPLETE`), and a FAILED scan is never frozen into the fixed test set, so it never counts as a recognition success.
  - A photo that never reached the server still says to retry it.
- **Tests:** `tests/ui/scan-failed-search-add.cjs` (runs in CI); `tests/test_scan_failed_search_add_20261204.py`.

## 4 December 2026 — Scan auto-accept: rule revised from the replay evidence (stacked on #1270; no new migration; still OFF)

- **Why:** as first built, the rule accepted 0 of 158 scans. Several blockers were structural rather than doubt about the photo:
  - the number reader's confidence was set at 0.95, while 0.80 already separates right from wrong (67/67 right);
  - library suggestions keep their name check in `identity_matches`, not in the name signal;
  - two flags only mean "a library printing is involved";
  - correctness was counted against catalogue rows only.
- **Revised rule:**
  - the read number must be the printing's own number at ≥ 0.80;
  - names are checked per kind of suggestion;
  - library printings are allowed, linked on Add, with the server re-checking the printing;
  - structural flags are exempt;
  - ties still never accepted;
  - parallels and special printings need a picture match ≥ 0.90;
  - unpriced common or uncommon cards are allowed.
- **Replay (read-only):** 27 of 110 labelled scans accepted, all 27 correct (25 Pokémon, 2 One Piece), plus 3 of this morning's 46. Details are in `docs/RECOGNITION_AUTO_ACCEPT.md`.
- **Tests:** `tests/test_recognition_auto_accept.py` and `tests/ui/scan-auto-accept.cjs` (library printing scenarios).

## 4 December 2026 — Strict scan auto-accept, OFF by default, with a founder replay report (owner phone test 4 Dec, part C; branch `feat/scan-auto-accept`, stacked on #1268; migration `20261204190000_recognition_auto_accept_provenance.sql`, NOT applied)

- **Owner:** "we need to be able to auto confirm cards for them, this depends on our recognition system".
- **Rule:** `backend/app/recognition_auto_accept.py`, explained in `docs/RECOGNITION_AUTO_ACCEPT.md`. A scan is accepted without a tap only when all of these hold:
  - our own engine's first suggestion is a catalogue printing (never CardSight's);
  - the number was read and matches at ≥ 0.95, with no OCR conflict;
  - the name and language agree at ≥ 0.95;
  - exactly one printing fits, or the pictures separate the tie (≥ 0.90 and a 0.08 gap);
  - the photo is not POOR, with no counterfeit concern and no other risk flag;
  - the known value is under £20.

  Every threshold is a setting. `TCG_RECOGNITION_AUTO_ACCEPT_ENABLED` defaults to false.
- **Seller:** sees "Added automatically · tap to change". One-tap Undo withdraws the copy, keeping its history.
- **Recording:** the answer is stored as `OUR_AUTO_ACCEPT`. The label policy keeps it out of training, evaluation, the scoreboard and the shadow report. The feedback route re-checks the rule.
- **Safe before the migration:** nothing is auto-accepted until the provenance constraint allows `OUR_AUTO_ACCEPT`.
- **Founder report:** `GET /api/v1/founder/recognition/auto-accept-replay` compares what would have been auto-accepted with what the seller kept, for labelled and recent scans, with what-if thresholds.
- **First replay (read-only, production):**
  - 112 labelled scans and 46 from the 4 Dec test: the strict rule accepts 0, so it has made 0 mistakes.
  - Loosened (other flags ignored, number ≥ 0.80, unknown value allowed): 3 accepted, 3 correct.
  - Ignoring printing ties (unsafe): 8 accepted, 8 correct, plus 19 on 4 Dec.
  - The engine's first suggestion was the kept card on only 22 of 112.
- **Tests:** `tests/test_recognition_auto_accept.py`; `tests/ui/scan-auto-accept.cjs` (9 scenarios); `tests/test_cardsight_label_policy.py` covers the new class and the new guarded export.

## 4 December 2026 — Scan to add without forced details: one tap adds the card, filled in from the scan; asked only when two printings tie (owner phone test 4 Dec, part B; branch `feat/scan-add-one-tap`, stacked on #1262, not merged; no migration)

- **Owner:** "we shouldn't prompt users to review the card details and input those details, this should be automated; it should remain available if they choose, but we shouldn't force them".
- **Where the flow made the seller review or enter details before Add worked:**
  - A scan needing review (all 49 on 4 Dec) could only be added by opening its sheet ("Confirm match", then Add). The bulk Add skipped it.
  - The sheet opened with "Quantity & condition" expanded.
  - A finish a photo cannot show (storage-catalogue printings) sat inside that section.
- **Already filled from the scan:**
  - condition: Near Mint for a raw card;
  - language: from the matched printing, or else the language read from the card;
  - finish: from the matched printing;
  - grade and grader: from the slab label hints.
- **Changes:**
  - **Review row:** a scan with a suggestion to check has a one-tap **Add**. It links a card-library printing if needed, then saves with the filled details. The seller's tap is recorded as their answer, as before. **Edit details** opens the sheet.
  - **Sheet:** the details are folded behind "Edit details · Near Mint · English · Foil · 1 copy". Add is primary and works without opening them.
  - **Finish choice:** a finish a photo cannot show stays in view as the one question.
- **Still asked, one tap:**
  - when the engine flags printings it cannot tell apart (`AMBIGUOUS_PRINTING`, `STORAGE_REFERENCE_AMBIGUOUS_PRINTING`): "Which printing is it?", one button per tied printing (at most 3). That printing is added, never the other.
  - a finish a photo cannot show.

  Slabs (certificate and grade against the label), sealed items (identity review), books and failed readings keep their existing flow.
- **Tests:** `tests/ui/scan-no-forced-details.cjs` (6 scenarios); `tests/ui/scanner-flow.cjs` now expects the folded details.

## 4 December 2026 — New listings reach Whatnot's Shopify sales channel; founder dry run and confirmed catch-up (branch `feat/whatnot-shopify-publication`; no migration)

- **Why:** the owner connected Whatnot's Shopify app. Its publication holds only the 463 of 548 products that existed at install (`autoPublish` false), and the publisher published new listings to the shop only.
- **Setting:** `TCG_SHOPIFY_WHATNOT_PUBLICATION_ID`, unset by default (no change).
- **When set:**
  - after the shop publication, each new, relisted or joined listing is also put on the Whatnot publication (idempotent, read back);
  - a failure never fails or undoes the listing: it is recorded with our reason code and a founder Action Required item (`WHATNOT_PUBLICATION_FAILED`);
  - stop selling and sold already take a product off every channel through its Draft or Archived status.
- **Founder routes** (`/api/v1/founder/shopify/whatnot-channel/report` and `/apply`): a dry run of the live products missing from Whatnot, and a confirmed, named batch of at most 50. No product, price or stock changes.
- **Tests:** `tests/test_shopify_whatnot_channel.py`.
## 4 December 2026 — A recognised card shows its value with source and date, or one plain sentence saying why there is none (owner phone test 4 Dec, part A; branch `fix/scan-value-shown`, not merged; no migration)

- **Evidence: owner test 4 Dec, 11:33–11:50 UTC, 49 answered One Piece scans.**
  - **Answers:** every scan ended `NEEDS_REVIEW`, so nothing was pre-selected. The scan tile showed only "Check match" and never a value: 0 of 49.
  - **Priced suggestions:** 28 of the 49 first suggestions already carried a current Cardmarket guide, dated 2 Dec:
    - 23 from the catalogue's Cardmarket snapshot;
    - 5 from the reference library's guide.

    They showed only on the result sheet, labelled "Cardmarket price guide" without saying the guide covers all languages.
  - **Unpriced suggestions: 21.** None of these has a current guide for that exact printing:
    - 8 English catalogue printings (starter decks, Premium Booster reprints, one parallel) have no Cardmarket snapshot.
    - 5 Japanese catalogue printings are waiting for a catalogue check, or have no guide.
    - 5 CardTrader card-library printings are not linked to a price.
    - 2 are Japanese printings whose only guide is a PokéWallet guide from 29 Oct, which is out of date.
    - 1 is a Japanese promo with no guide.

    #1258's guard changed none of them (it acts on price writes, and none has happened since 2 Dec). The PokéWallet switch-off changed none either: that 29 Oct guide was already out of date.
- **Fix:**
  - **Scan tile:** a suggestion still to be checked shows its value ("Value: £0.35 · Check match"). It is not counted in any total until the seller chooses it.
  - **Result sheet:** all-language Cardmarket guides read "Cardmarket guide, all languages", with the guide's date (owner decision A1). TCGdex printing-language guides keep "Cardmarket price guide".
  - **Plain reason:** each suggestion without a value carries one sentence in `value_note`, chosen in this order:
    - an out-of-date guide for the same exact printing, named by its date and never shown as a value;
    - a card-library printing not linked to a price;
    - otherwise, "no price yet for this exact printing", never another printing or language instead.
- **After, on the same 49 scans:**
  - The tile shows a value for 28 of 49 (was 0).
  - The result sheet shows the value with source and date for 28 of 49, and a specific reason for the other 21.
- **Not changed:** which printing is suggested, what is saved, totals, and any price source or window.
- **Tests:** `tests/test_scan_value_shown_20261204.py`; `tests/ui/scan-result-add.cjs` (two new scenarios).
## 4 December 2026 — Postage for sports cards, comics, manga and Funko Pops: packaging standards, switched off until a founder confirms each kind (owner decision of 4 Dec; branch, not merged; no migration)

- **Owner decision (4 Dec 2026):** sports cards use exactly the trading-card packaging; comics and figures (Funko Pops first) need a postage option so people can list them.
- **Sports cards:** already product type `CARD`, so they resolve to `RAW_CARD` / `GRADED_CARD` through the same function as trading cards. No new branch; tests now pin it.
- **One list of standards:** new `backend/app/postage_profiles.py`. The two card standards moved there unchanged (`quick_sell.DEFAULT_SHIPPING_PROFILES` is the same object). New: `COMIC_BOOK` (rigid mailer, Large Letter), `GRADED_COMIC` (boxed slab, Small Parcel), `MANGA_BOOK` (book wrap, Small Parcel), `FUNKO_POP_BOX` (8 x 6 x 6 inch box, Small Parcel), all Royal Mail Tracked 48, each with plain packing words shown on the item page.
- **Keys:** a slabbed comic or manga now resolves to `GRADED_COMIC` (was `COMIC_BOOK` / `MANGA_BOOK`); a figure recorded as a standard Funko Pop resolves to `FUNKO_POP_BOX`; any other figure stays `UNSUPPORTED_FIGURE`.
- **Switch:** `TCG_POSTAGE_SHOPIFY_READY_KEYS` (comma list, empty by default). A kind not named is refused at listing: "Drop Rate hasn't set up postage for comics on Shopify yet…". A kind named gets the standard copied to the seller's own profile once, in the listing or approval transaction; an existing row is never changed.
- **Research:** [docs/POSTAGE_PROFILES_20261204.md](docs/POSTAGE_PROFILES_20261204.md). **Every price and size in it is UNVERIFIED:** Royal Mail's site refuses automated readers and no other source page could be opened on 4 Dec; figures are from search results. The lead must check the two Royal Mail guides and weigh one packed parcel per kind before naming it in the switch.
- **Not built:** Shopify cannot publish figures yet (no category, collection or product type for them); eBay lists cards only; several items in one parcel; labels for boxes. Listed in the document.
- **Tests:** `tests/test_listing_shipping.py` (card values pinned, card row written as before, sports equals cards for raw / toploader / slab, each kind's key, standards fit their Royal Mail format, the switch), `tests/test_owner_inventory_controls.py` (each kind refused until confirmed, reaches listing review once confirmed, retry copies once, switched-off profile, rollback, non-standard Funko), `tests/test_seller_checks.py` (founder queue).
## 4 December 2026 — Scanner: an instant guess from the whole stored picture index, shown as "Looks like … · checking…" (package 24-D part 1; branch `claude/funny-ride-3al5ci`, not merged; migration `20261204200000_recognition_quick_index.sql` NOT applied)

- **Problem (owner's phone test, 4 Dec):** nothing appears on the scan strip until the whole reading returns. The quick pre-check (`POST /api/v1/recognition/quick-match`) compared a photo with the newest 10,000 VERIFIED reference rows only, while the stored picture index (`tcg.recognition_provider_reference_fingerprints`) now covers most reference pictures.
- **Change:** the quick match searches the whole stored index, every game and language it holds.
  - **Why not a query per photo:** the comparison is a Hamming distance between 256-bit fingerprints; no ordinary index answers it, so a query per photo would read the whole table each time. Each API process instead keeps one compact copy (`recognition_quick_index.py`, numpy):
    - built lazily by the first quick match after a start, in keyset pages of at most 2,000 rows through a new index on `(fingerprint_version, updated_at, id)`;
    - refreshed on a version stamp (the newest `(updated_at, id)` seen): at most one page query a minute reads only rows after the stamp;
    - memory-bounded by `TCG_RECOGNITION_QUICK_INDEX_MAX_ROWS` (ceiling 568 bytes a card; about 312 with the usual 8 fingerprints). Above the cap the answer says it searched part of the index;
    - per process: several workers each hold their own copy; a worker still building answers "warming" and the scan carries on.
  - **Per request, warm:** no fingerprint query; one primary-key lookup of at most 3 cards (the guess and two runners-up).
  - **Migration (additive):** one index and two read-only functions (`recognition_quick_index_page`, `recognition_quick_index_cards`), `tcg_api` only. The planner is left only index paths; the PostgreSQL test shows zero sequential scans.
  - **Not applied / old database:** the quick match falls back to the verified rows exactly as before, and does not ask again for five minutes.
- **Rule for a guess:** similarity at least 0.94 and at least 0.10 ahead of every *other card* (today's thresholds, now also settings). Rows that are the same card (same game and collector number: another language, provider or parallel) do not count as each other's rival; the same picture under another number (a reprint) means no guess. A changed picture, an unreleased set and TCG Pocket rows are never shown.
- **Scanner (`scanner-instant.js`, small edits in `scanner-flow.js`):** the strip shows "Looks like <card> · checking…" with the reference picture labelled "Checking" on a dashed tile that cannot be opened. Nothing is selected, priced or added from it. The full reading confirms it (it simply becomes the result) or replaces it ("Corrected after full check").
- **Record:** each scan's `provider_evidence.instant_guess` says whether a guess was shown and whether the first candidate was the same card and the same printing. Our own reference data only.
- **Decisions unchanged:** a scan with and without a guess stores the same decision, flags and candidates (test).
- **Settings (defaults):** `TCG_RECOGNITION_QUICK_INDEX_ENABLED` (true), `TCG_RECOGNITION_QUICK_INDEX_MAX_ROWS` (100000), `TCG_RECOGNITION_QUICK_MATCH_MIN_SIMILARITY_BPS` (9400), `TCG_RECOGNITION_QUICK_MATCH_MIN_MARGIN_BPS` (1000). New dependency: `numpy`.
- **Tests:** `tests/test_recognition_quick_index.py` (40: exact search against the scan's own measure, both thresholds at their boundary, same-card grouping, page bound, warm request reads nothing, one refresh a minute, row cap, shared build, slow build, missing function, stale and digital rows, the record, unchanged decision, the migration); `tests/recognition_quick_index_postgres.py` on PostgreSQL (new workflow `recognition-quick-index.yml`); `tests/ui/scanner-instant.cjs`.
- **Not measured:** how often a real phone photo reaches 0.94 against a reference picture, and how far the same card's other-language picture sits from it. Both need production photos; `instant_guess` records them from the first day.

## 4 December 2026 — One Cardmarket product never prices different printings: write-time guard and an audited repair pass (plan 24-F F1 step 2; branch `fix/cardmarket-shared-products`, not merged; migration `20261204150000_cardmarket_shared_product_blocks.sql`; repair NOT run)

- **Cause (read-only recount of the 2 Dec report, same method, same totals):**
  - **Pokémon, 506 products:**
    - **TCGdex gives one Cardmarket product id to a run of different cards.** Examples: Arceus AR1–AR9 all carry 278861; Brock and every "Brock's" Pokémon of Gym Heroes carry 274151; five Eevee GX promos carry 369353.
    - **434 of these products** are also linked by the CardTrader-based catalogue link, which names exactly one card by number. The two linkers disagree, and that one card is proven by exact number and name.
    - **72 are TCGdex-only**, with no proof for any card.
    - **10 involve a name-only catalogue link**, which proves nothing.
  - **Magic, 50 products:** MTGJSON gives two printings with the same name in one set the same mcmId. `mtg_links` refused only a product claimed by different names or sets. The storage rows tell nothing apart.
  - **Dragon Ball Masters, 253 products:** every group is the front and back face of one leader card (`…BT1-084.png` and `…BT1-084_b.png`; same set, number, rarity and finish). That is one printing, so it is counted as an expected kind, not a wrong share.
- **Rule** (exact version or no price, `CLAUDE.md` §9): a product field may price several cards only when they are:
  - the same printing in several languages, or
  - the two faces of one card (exactly one id carries the back-face `_b` suffix), or
  - different finish fields (normal and foil), which are never one group.

  Otherwise no card shows that price, except a single card whose own link names it by exact number and name.
- **Write-time guard (migration):**
  - `tcg.cardmarket_product_blocks` holds the blocked product fields. Founder insert only. Each block is an audit event (`CARDMARKET_SHARED_PRODUCT_BLOCKED`), and its `cards` keeps what was withheld.
  - A BEFORE trigger on `reference_market_prices` and `reference_catalogue_prices`:
    - withholds a row that carries a blocked product (quotes `[]`, no price: the existing "no price" state);
    - detects a new wrong share at write time, including within one batch, so no linker can write one again;
    - never touches the proven card's row.
  - A trigger on `r2_first_cardmarket_guides` stores a blocked row already expired.
  - GIN indexes on `quotes` keep the holder lookup cheap.
  - Nothing is deleted. `record_reference_market_history` keeps the old prices.
  - Expiry and `checked_at` are untouched, so the daily job does not re-ask withheld cards.
- **Magic linker:** `mtg_links` now drops a product field held by two printings.
- **Repair pass (founder, dry run by default):** `POST /api/v1/founder/catalogue/cardmarket-shared-products/repair`.
  - The default request body `{}` is a dry run. It lists every product, the card that keeps the price, and the cards that lose it.
  - `{"dry_run": false, "confirm": "CLEAR WRONG SHARED PRICES"}` applies it in one transaction.
  - Re-running finds nothing left to do.
- **Report:** `price_accuracy` counts the faces of one card as `FACES_OF_ONE_CARD` (expected). `docs/PRICE_ACCURACY_EXAMPLE.json` is regenerated.
- **Expected dry run on production (4 Dec):**
  - Pokémon: 506 products; 434 cards keep a corrected price; 495 cards lose the shared price.
  - Magic: about 50 products / 107 rows lose it.
  - Dragon Ball Masters: 0.
- **Merging matters on its own:** after merge the trigger applies the same rule as rows are rewritten. TCGdex rewrites Pokémon daily, so the Pokémon groups are corrected by the next price run even before the repair pass. Magic waits for the repair pass or the next storage refresh.
- **Tests:**
  - `tests/test_cardmarket_product_sharing.py` (18): the Arceus, Brock and Eevee groups; faces, languages and finish fields; name-only and double proof; invalid provider data; Magic storage rows; `mtg_links`; the confirm word; retry idempotency; the grants snapshot.
  - `tests/cardmarket_shared_products_postgres.py`, real migration on PostgreSQL 17 (new workflow `cardmarket-shared-products.yml`): the batch guard, the proven card kept, rewrite idempotency, expected shares priced, founder-only blocks, the repair pass and its re-run, Magic expiry.

## 4 December 2026 — Whatnot sales through Whatnot's Shopify app: recorded as Whatnot, money waits for Whatnot's fee (owner decision of 4 Dec; branch, not merged; migration 20261204170000)

- **Owner decision (4 Dec 2026):** Whatnot is connected through Whatnot's own Shopify sales-channel app, not our Whatnot API channel (#1248 stays in the code, switched off, as a fallback). A Whatnot sale then arrives as an ordinary Shopify order, so the existing order webhook marks the card sold and ends the eBay listing.
- **Channel:** the order keeps `orders.source='SHOPIFY'` (the integration the refund, cancel, fulfilment and label paths use) and the new `orders.sales_channel='WHATNOT'` records where the buyer bought. The rule is the new table `tcg.sales_channel_identifiers` of exact Shopify order identifiers (`app_id`, documented as the ID of the app that created the order, or `source_name`), added by a founder (`POST /api/v1/founder/whatnot-shopify/identifiers`), never guessed from a title or tag. It starts empty: Shopify does not document Whatnot's values. Every order's `source_name` and `app_id` are stored (`origin_source_name`, `origin_app_id`) and logged (`SHOPIFY_ORDER_ORIGIN`), and `GET /api/v1/founder/whatnot-shopify/recent-origins` lists them, so the first real Whatnot order can be read off. Adding an identifier also marks earlier orders from it as Whatnot while none of their lines has a fee recorded; others are listed for review.
- **Fee and payout:** Whatnot's fee is not in the Shopify order. A Whatnot line is skipped by the automatic Shopify fee import and refused by the manual one, so the 7-day release waits (as for an eBay fee). A founder records the fee (`POST /api/v1/founder/whatnot-shopify/order-items/{id}/fee`, or "Record Whatnot fee" in Founder HQ orders and finance): one `PLATFORM_FEE` row keyed `whatnot-shopify-fee:<order item>` plus `fees_reconciled_at`, audited by the finance triggers; the same amount again is a no-op, a different amount is refused. A full refund gives the fee back once; a part refund keeps it. The seller sees "Sold on Whatnot · fee pending" until then.
- **Unchanged:** ordinary Shopify orders (no matching identifier) behave exactly as before: same rows, same fee import, same refund result.
- **Tests:** `tests/test_whatnot_shopify_channel.py` (origin parsing, logging, exact-identifier rule, fee validation, screens, grants) and `tests/whatnot_shopify_channel_postgres.py` on PostgreSQL 17 (shopify-order-journey workflow): ordinary order unchanged; unknown origin logged and Shopify; identifier founder-only, audited, idempotent; Whatnot order held, fee once (403/404/409/422 cases, two racing entries one row), released; full refund reverses the fee once; refunded-before-fee and part refund; cancelled pending order.

## 4 December 2026 — PokeWallet switched off by a master switch (owner decision of 4 Dec; branch, not merged; no migration)

- **Owner decision (4 Dec 2026):** prices come from eBay, then Cardmarket, and nothing else; PokeWallet is a third-party feed and is switched off.
- **Problem:** the hourly `POKEWALLET_PRICES` job ran as a dry run whenever `TCG_POKEWALLET_API_KEY` was set, whatever its apply switch said, so it kept calling PokeWallet and writing receipts.
- **Change:** new master switch `TCG_POKEWALLET_ENABLED` (default off). With it off, none of the three jobs (`POKEWALLET_PRICES`, `POKEWALLET_DBS_PRICES`, `POKEWALLET_POKEMON_PRICES`) calls PokeWallet or writes a receipt, key or not; the manual scripts (`refresh_fusion_special_prices.py`, `refresh_op16_prices.py`, `pokewallet_jp_source_probe.py`) refuse to run. Code and history tables stay; expired PokeWallet rows stay as history and are not shown.
- **What changes for sellers:** the 55 Japanese Pokémon prices PokeWallet refreshed daily lapse and show as no price until eBay or Cardmarket covers those cards.
- **Tests:** `tests/test_catalogue_maintenance.py`: with the default settings (and with the switch false) no PokeWallet job is called and no PokeWallet receipt is written even with the key and every per-job switch on; every entry point checks the switch. Tests of the jobs themselves now switch PokeWallet on explicitly.

## 4 December 2026 — Japanese DON!! cards are never read as English, and a scan's translation no longer titles a different card (plan 24-F, F5 item 2; branch, not merged; no migration)

- **Cause (read-only, production):** on 2 Dec seven DON!! scans were confirmed as the English "DON!! Card (Egghead)" row. The reader said "English" at 0.99 on all of them, although on three its own OCR lines held the katakana ドン!!; Japanese DON!! cards also print "DON!! CARD" and the turn bonus in English and have no card number. Only one scan showed the printed "EN" mark.
- **Change (`recognition_vision.py`):** for a One Piece DON!! card only, the language comes from the print: Japanese script means Japanese, the "EN" mark means English, neither (or both) means Unknown. The existing language gate then rejects the English row. Other cards are untouched (their effect text can say ドン!! in Japanese).
- **The "DON!! Card" with a Thousand Sunny picture:** no such stored row exists. `scanner-flow.js` titled any Japanese suggestion with the scan's English translation, so the Japanese Thousand Sunny ST01-017 suggestion showed as "DON!! Card". The translation now titles a suggestion only when its printed name is the scanned name.
- **Tests:** `tests/test_one_piece_don_card_language.py` (8 near misses), a case in `tests/ui/scanner-flow.cjs`.

## 4 December 2026 — Cards have one sell path: the old listing form's card branch is removed, and the old route answers 410 "Please refresh" (package 24-G part 3; branch `feat/24g-card-removals`, stacked on part 2, not merged; no migration)

- **Removed, with proof nothing else needs it:**
  - **The listing wizard's card branch** (`owner-inventory.js`):
    - "Sell this card", the Near Mint default for card conditions and the card condition list are gone.
    - The "Sell this card puts it on sale straight away" note and the "press Sell this card" footer are gone.
    - A card's item page always shows the Selling section and the sheet. "Prepare for eBay" now opens its checklist inside that section.
    - Callers: the item page only. Every other path into the wizard (comics, figures, sealed) is unchanged.
  - **`POST /api/v1/owner/inventory/{id}/approval-request` for cards** (`owner_inventory.py`): it now returns **410 "Please refresh the page. Cards are now sold with the Sell button."** and saves nothing.
    - Proof: after part 2 no script sends a card there (grep of `backend/app/static`).
    - Comics, figures and sealed keep the route.
    - The card path's `SELL_MESSAGES` text went with it.
  - **INSPECTION as a seller-visible state for cards.**
    - A card for sale that isn't live says "Not on sale yet", never "Listing review" or "In review".
    - Live says "On sale" (was "Listed").
    - Comics keep "Listing review".
    - Words for cards: In collection · On sale · Sold.
- **Kept, with the reason:**
  - **Seller-checks panel (`seller_checks.py`):**
    - The flag `TCG_SELLER_LISTING_CHECK_ENABLED` is not set on the live API, so it is off, and the queue is empty today.
    - Founders still use it to confirm a "Drop Rate posts it" card has arrived, so it is a founder tool.
  - **`POST /api/v1/inventory/{id}/sale-intent`:** the channel page's "Retry removal" uses it to take a stuck personal copy off Shopify or eBay. Sell / Stop selling do not cover that case.
  - **Desktop scan panel and its half of `owner-recognition.js`:** removing it needs a desktop upload path inside `scanner-flow.js` capture code, which this package must not touch. It stays until that is allowed.
  - **`media-review-queue.js`:** it is on the founder page, and founder tools stay. Comic photo review is an owner decision.
- **Database (read-only, nothing moved):**
  - 1 founder card is in INSPECTION.
  - 2 founder cards are DRAFT but marked for sale at a £1 placeholder.
  - 4 seller cards and 96 founder cards are DRAFT in personal collections.
  - The owner has the list, with what each card needs, in the private documents folder.
- **Tests:**
  - `tests/test_seller_auto_approve.py`: the old form refuses cards with 410 for sellers and founders, and saves or sells nothing. Comics, sealed and unknown items keep the old path.
  - `tests/collection_selling_postgres.py`: the card cases now go through `quick_sell.sell`, and the old form answers 410 without changing the row.
  - `tests/ui/owner-inventory.cjs`:
    - The wizard tests moved from cards to figures.
    - A card's eBay checklist sits in the Selling section.
    - Status words for cards.
  - The Playwright `collection-selling.py` and `journey-regressions.py` wizard checks now use a figure.
  - A comic still lists through the wizard: `comic-listing-recovery.py`, plus the comic cases in `test_owner_inventory_controls.py` and `test_seller_auto_approve.py`.
- **Sell sheet text was invisible on the live site (found by the lead at 375×812 after #1254):** the hub's dark theme sets light headings with `!important` (`premium-hub.css`), so "Sell <card>" showed as #f7f9fc on the white sheet. The sheet's own dark text colours are now in `owner-sell-sheet.css`, linked last in `owner.html` with selectors that outrank the hub's. This covers the title, × button, labels, value and condition lines, channel names, the price question, the one-line result in every tone, and the buttons. The new `tests/ui/sell-sheet-contrast.cjs` loads every stylesheet `owner.html` links, in page order, opens the real sheet, and asserts at least 4.5:1 contrast for 19 text elements. Without the fix it fails with exactly the live colour (1.05:1). The same test confirms that a saved £8.76 against today's £5.44 asks before listing.
- **Size:** `owner-inventory.js` −0.5 KB, `owner_inventory.py` −1.2 KB, `owner-portal.js` +0.2 KB. The large removals (desktop scan panel, about 98 KB) wait for the scanner-flow decision above.

## 4 December 2026 — One Sell sheet for cards: price, where it lists, List it, one-line result, Change price and Stop selling (package 24-G part 2; branch `feat/24g-sell-sheet`, not merged; no migration, no server change)

- **Problem:** a card had two ways to sell. The collection tile's Sell went on sale at once (asking for a price in a browser prompt when none was known), while the item page opened a 4-step wizard (Item, Preparation, Price, Review) with "Manage listing" for live cards. The tile's result also said "eBay picks it up automatically" while eBay publishing is off.
- **Sell sheet (`owner-quick-sell.js`, `owner-quick-sell.css`):** one bottom sheet on phones (centred on desktop). It shows the card name, whether it is on sale, the price (filled in with the saved price or today's value, or "There is no guide value for this card yet. Enter your price."), the condition, where it will list (Shopify: lists now; eBay: "Not available yet" while seller publishing is off; Whatnot only when Drop Rate's account is connected and publishing), and one primary button. A card not on sale shows **List it**; a card on sale shows **Change price** and **Stop selling** on the same sheet. Buttons are at least 44 px and full width.
- **One line for every answer:** "On sale at £X." or "Not on sale yet: <reason>. <what to do>" (Shopify listing now, Shopify could not list it, Drop Rate checks first, send it to Drop Rate, or the server's own reason). Stop selling says "Taken off sale. It stays in your collection." A refused price change says "Price not changed: <reason>". The line stays on the collection tile after the list redraws.
- **Kept:** the 25% price check of #1232 (a price far from today's value needs a second tap, now inside the sheet instead of a browser prompt); version retry on 409; server rules unchanged (`/sell`, `/stop-selling`, `PATCH /selling-price`); founders still choose the storage location.
- **Where it opens:** the collection tile button ("Sell", or "On sale" for a card on sale) and the item page, which for cards now shows a "Selling" section with one button instead of "Sell this item" / "Manage listing". The "Selling channels" block (Shopify and eBay state, sync buttons, listing picture) stays right after it. Comics, figures and sealed keep the listing steps; "Prepare for eBay" still opens them for cards. Removing the now-unused card wizard code is part 3.
- **Left out on purpose (owner decision):** selling a raw card in a condition other than Near Mint. `quick_sell.py` refuses it ("Only Near Mint raw cards can be listed right now"), and the publisher would then need the seller's own photos, which conflicts with "listings use stock images". The sheet shows the condition; a non-Near-Mint card gets the server's reason in the one line.
- **Tests:** `tests/ui/owner-quick-sell.cjs` (17 groups: sheet opens without saving, List it, one-line answers, no-value price, 25% check and second tap, Change price via PATCH with version retry and refusal, Stop selling, where it lists for each channel state, one sheet at a time) and `tests/ui/owner-inventory.cjs` (card item page has one Sell button and no wizard; live card says "On sale at £8.76" and opens the sheet; a comic still gets the listing steps).
- **Not proven without a real phone:** thumb reach and the bottom sheet over the on-screen keyboard; iOS Safari's `<dialog>` stacking above the item page.
## 4 December 2026 — Scan result asks one question, "Is this your card?"; the card just added is first in the collection and on Home (package 24-G part 1; branch `feat/24g-scan-result-add`, not merged; no migration)

- **Problem (3 Dec phone video):** the scan sheet ("Scan Details") showed up to five suggestions, a search tile and several notes at once; no suggestion was reported as "This item does not match RAW. Choose the correct scan type and scan it again"; the outside suggestion was labelled by the service's name; the value had no source or date. After adding, Home's "Recently added" said "No cards yet" because it was drawn only when the collection happened to be sorted by recent change, and the collection opens sorted by value; the new cards were at the bottom of the collection.
- **Scan result (`scanner-flow.js`, review sheet only; capture code unchanged):** title "Is this your card?" (cards) / "Is this your item?" (slabs, sealed, books); the card picture, its name, set and number in plain words ("Royal Blood · No. OP10-046"), and its value with source and date ("£4.20 · Cardmarket price guide · 3 Dec 2026") or the plain reason ("No value yet for this exact card"). **Add to collection** stays the primary button; **Not this card** opens the closest three, then search. With nothing chosen the choices show at once. No suggestion: "We couldn't recognise this card. Search for it", and Search opens pre-filled with the name and number the scan read (slabs keep their label seed). The outside suggestion is labelled "Suggested · check it". The Scryfall image credit stays (pinned by an attribution test).
- **After Add (`owner-portal.js`, `owner-recognition.js`):** Home's "Recently added" is its own read of the four newest items (`/api/v1/owner/inventory?sort=newest&limit=4`), whatever the collection's sort; Add switches the collection to newest first with no filters, so the card just added is first.
- **Already fixed on main before this (3 Dec video fix list):** 1 search-picked saves (#1232); 3 Sell says what it did (#1232); 7 a search pick is kept and saved at once (#1243); 9 slab label suggestions and search seed (#1238); 10 blank candidate pictures fall back (#1238). **Built here:** 10 the "does not match RAW" message and internal wording; 12 Home "Recently added" and newest first after an add; 14 wording on the result sheet. **Still open:** 2 (relisting is #1232/#1235's), 8 name scoring, 11 catalogue rows, 13 speed.
- **Tests:** `tests/ui/scan-result-add.cjs` (8: one question, plain words and no codes, value with source and date, no value, no suggestion and pre-filled search, ruled-out rows, choosing another card, newest-first collection and Home after Add); `scanner-flow.cjs`, `hub-load-on-demand.cjs`, `device-storage.cjs` and `test_scan_phone_test_20261203.py` updated for the new wording and Home's extra four-item read. Whole `tests/ui` npm list passes locally.
- **Not proven without a real phone:** layout and thumb reach on a phone; the Playwright browser checks run in CI only.

## 4 December 2026 — Stored picture index for the scanner: founder-run job, coverage route, import hook (plan 24-C step 3 parts 1–2; branch, not merged; no migration)

- **Why:** only 4,506 reference cards had a stored picture fingerprint, so most scans download candidate pictures while the seller waits.
- **Change:** `reference_fingerprint_index.py` fills `tcg.recognition_provider_reference_fingerprints` with the scan's own fingerprint (same version and code) for every reference card with a picture on a trusted host: resumable keyset batches of 200 (cursor in `tcg.reference_sync_runs`), skips current rows and TCG Pocket, paced per host with a pause for a host that keeps failing, our own reason codes, row cap, time budget and a 100 MB size guard. Founder routes `POST /api/v1/recognition/reference-fingerprints/index` (confirm `INDEX_REFERENCE_PICTURES`) and `GET .../status` (coverage per game and language, failures by reason); script `backend/scripts/reference_fingerprint_index.py`. The daily source sync fingerprints up to 100 new cards of that game after a source loads. Runbook: [docs/REFERENCE_FINGERPRINT_INDEX_20261204.md](docs/REFERENCE_FINGERPRINT_INDEX_20261204.md).
- **Unchanged:** the scan path (downloads and the 8-candidate comparison stay until the coverage read-back), grants (existing writes only).
- **Tests:** `tests/test_reference_fingerprint_index.py` (13): idempotent second run, resume after a cut, host down, bad picture, wrong role and one run at a time, size guard, row cap and time budget, Pocket and untrusted host never requested, import hook bounded and never raising, job fingerprint equals the scan's.
- **Not done (owner/lead):** merge and deploy; first run and coverage read-back.

## 3 December 2026 — Comics, manga, sealed and figures refused at listing when they have no postage profile (branch, not merged; no migration)

- **Problem:** a seller's APPROVED comic could never publish. The publisher needs an active owner shipping profile for the item's key (`COMIC_BOOK` for comics), but the founder check queue (`seller_checks.confirm`) gave every confirmed item the card default (`RAW_CARD`, or `GRADED_CARD`), whatever it was. The comic sat APPROVED and failed every six-hour sync. Read-only check: it is the only stuck item; no COMIC_BOOK or MANGA_BOOK profile exists for any owner yet.
- **Decision:** no default for books, sealed or figures. Weights and parcel sizes vary too much (and books do not fit the card Large Letter), and a guess would charge wrong postage; the repo rule for books is "never a guessed profile or parcel weight". So the item is refused when it is listed, with a plain reason. Cards keep their Drop Rate default, created on approval exactly as before.
- **Change:** new `backend/app/listing_shipping.py` (`missing_shipping_profile`): cards pass; `UNSUPPORTED_*` (figures, bad sealed ids) always refused; comics/manga/sealed need an active profile with the exact key. Used by the seller listing request (`owner_inventory.save_selling_price`, items not already APPROVED, including the seller-held sealed self-approval: 422 with "Drop Rate hasn't set up postage for comics on your account yet... It is still saved") and by `seller_checks.confirm` (409 naming the missing key; the card default is now created only for cards; the lock query reads the type via a join, `for update of i` unchanged). Price changes on APPROVED items are not blocked. No migration, no flag, no new write (one SELECT).
- **Behaviour change:** figures can no longer be sent for review (they could never publish anywhere: Shopify has no figure profile and eBay is cards only). The old test that expected INSPECTION now expects the refusal.
- **Tests:** `tests/test_listing_shipping.py` (every type, wrong book type, inactive/unsupported keys, card defaults match one-tap), new cases in `tests/test_seller_checks.py` (comic/manga refused without inventing a card profile, comic approved with COMIC_BOOK, figure, sealed) and `tests/test_owner_inventory_controls.py` (comic refused and unchanged, comic with profile goes to review, manga needs MANGA_BOOK, sealed self-approval refused, APPROVED price change allowed, stale version first).
- **Not done (owner):** the one stuck comic needs either a measured COMIC_BOOK profile for its seller (no screen for seller profiles yet; the create route is founder-only) plus an approved front photo, or to be taken off sale. Runbook: [docs/LISTING_POSTAGE_CHECK_20261203.md](docs/LISTING_POSTAGE_CHECK_20261203.md).

## 3 December 2026 — Scan answers are kept the moment the seller chooses; unsaved scans come back; founder scoreboard and fixed test set (package 24-B; branch `claude/clever-goldberg-d914z1`, not merged; migration NOT applied)

- **Problem:** a scan's answer (`tcg.recognition_feedback`) was written only by "Add to collection". Choosing a suggestion or a search result changed the screen only, so a session that ended without Add left no record of what any card was; graded slabs wrote no scan row at all. Without answers no scanner change can be proven.
- **Pick saved at once (`scanner-flow.js` review/pick/save code only, `recognition.py`):** choosing a card posts the existing feedback route immediately (`notes`: `chosen from scan suggestions` / `chosen from search`); Add then only does the intake. The same answer twice is one row (the scan row is locked, so two at once is also one); a different choice supersedes (`supersedes_feedback_id`). If the save fails the card shows "Couldn't save your choice: <reason>." with Retry, keeps the choice, and cannot be added until it is saved. Removing a scan with nothing chosen records `REJECTED_ALL`. Capture code is untouched.
- **Waiting list (`recognition_picks.py`):** `GET /api/v1/recognition/waiting` = the caller's own card scans whose current answer names a card and that have no inventory item; shown in the scanner as "N cards waiting to be added" with Add all and Discard. Read from the database every time (nothing in browser storage); nothing joins a collection without Add. `POST /api/v1/recognition/runs/{id}/discard` hides a scan and keeps its answer; another seller's scan is a 404.
- **Slabs:** `grading-certificates/scan` also writes a `recognition_runs` row (`ai_observation.object_type` `GRADED_CARD`, the label reading, always `NEEDS_REVIEW` with `SLAB_REVIEW_REQUIRED`) and returns its id; the label suggestions shown are stored as its candidates; the slab's choice is recorded like a raw card's and never becomes picture training. No schema change was needed for slabs (proven on the real table checks before this package's migration).
- **Scoreboard (`recognition_scoreboard.py`):** `GET /api/v1/recognition/scoreboard?from=&to=`, platform admins, read-only: per game, raw/slab and sleeved-or-not: answered scans, first suggestion kept, kept in the first three, kept but not offered, card number confident/blank, whole-scan and AI-reading p50/p90, photo-check refusals and "Use anyway". Counts only answers allowed by `TRAINING_ALLOWED_LABEL_SOURCES`; no figure of any kind about the outside recognition helper.
- **Fixed test set:** `POST /api/v1/recognition/test-set/freeze` (`{"confirm":"FREEZE_TEST_SET"}`, platform admins) fixes test set `v1` once: confirmed, policy-allowed answers whose photo is kept. The benchmark accepts `"test_set": "v1"` and then reads up to 200 photos (20 otherwise); still one run at a time, the confirm word and the same time budget per run.
- **Migration `20261204130000_recognition_pick_capture.sql` (additive, not applied):** `recognition_runs.intake_dismissed_at`; table `recognition_test_set_runs` (ids only, RLS on, SELECT/INSERT for `tcg_api`, platform admins only, immutable, audited). Until applied: picks, waiting list (without Discard), slab rows and scoreboard work; Discard, freeze and `test_set` answer 409.
- **Tests:** `tests/recognition_pick_capture_postgres.py` (new workflow; real routes as `tcg_api` on the repo's own recognition migrations: duplicate and simultaneous picks, supersede, wrong owner, pick-leave-return, discard, slab row, scoreboard equal to the reference SQL, outside-helper answers left out, freeze once, RLS/immutability, benchmark reads exactly the set), `tests/test_recognition_pick_capture.py`, `tests/test_cardsight_label_policy.py` (tripwire extended to the scoreboard and test set), `tests/test_recognition_benchmark_api.py` (cap), `tests/ui/scanner-picks.cjs`. Doc: [docs/RECOGNITION_PICK_CAPTURE_20261203.md](docs/RECOGNITION_PICK_CAPTURE_20261203.md).
- **Limits:** a platform admin sees their own owner account's scans only (RLS), so the scoreboard, test set and benchmark cover the founder account. Slab photos are not kept, so slabs are not in `v1`. **Not verified:** production, a real phone, a paid 200-photo benchmark run. **Not done (lead/owner):** merge; apply the migration through the gate; scan and add the test cards; freeze `v1`.

## 4 December 2026 — Whatnot sales channel built, switched off (branch `claude/eloquent-davinci-bmqml9`, not merged; migration NOT applied)

- **What:** Drop Rate's own Whatnot account as a third sales channel, modelled on eBay. Everything is off by default; with the switches off there is no Whatnot call and no query of the new tables, so the code is safe to deploy before the migration. Doc: [docs/WHATNOT_CHANNEL.md](docs/WHATNOT_CHANNEL.md) (what Whatnot's Seller API documentation says and does not say, Railway variable names, ordered switch-on steps).
- **Client (`whatnot_client.py`):** Whatnot Seller API REST v2, personal access token from settings (names only, never logged), 15 s timeout, at most 4 attempts on 429/5xx honouring `Retry-After`, paced to half the documented 10 requests a second, our own reason codes. Every request cites its documentation page; a test fails if an undocumented operation is called.
- **Migration `20261204120000_whatnot_channel_v1.sql` (file only):** `tcg.whatnot_inventory_links`, `tcg.whatnot_order_item_links`, `tcg.whatnot_webhook_events` (RLS forced, grants as the eBay tables); `tcg.orders.source` accepts `WHATNOT`; `tcg.record_whatnot_order`, `tcg.record_whatnot_channel_result`, `tcg.shopify_stock_after_whatnot_sale`, `tcg.whatnot_links_needing_withdrawal`, `tcg.whatnot_listing_price`; `tcg.record_ebay_channel_result` gains the `WHATNOT_SOLD` reason.
- **Publish (`whatnot_sales.py`, `TCG_WHATNOT_PUBLISH_ENABLED`):** one approved for-sale raw Near Mint card → one product, quantity 1, `external_id` and SKU = inventory code, stock artwork only, founder-only one card per call, read back and verified, quantity set back to 0 on any failure. Graded cards refused.
- **Shared stock (`TCG_WHATNOT_SELLER_SYNC_ENABLED`):** a sale or hold elsewhere sets Whatnot to 0 (hooks in `shopify.py`, `ebay_sales.py`, `inventory_sale_intent.py`); a Whatnot sale takes Shopify and eBay down through the existing eBay-sale functions; the five-minute reconciliation pass retries any failed take-down and closes its alert.
- **Orders:** `POST /api/v1/whatnot/webhooks` (Standard Webhooks signature checked on the raw body; 401 otherwise; idempotent on `webhook-id`), order re-read from Whatnot, owner from the exact product/variant/SKU link, never a title. A late order for a card already sold is refused with a critical action-required item. Joins posting, delivery and funds release as source `WHATNOT`.
- **Fees (`whatnot_fees.py`, `TCG_WHATNOT_FEE_RECORDING_ENABLED`):** Whatnot orders carry no fee; fees come from its financial report (up to a day late), matched by order and exact SKU, written once; a mismatch writes nothing and alerts. Funds wait for the fee.
- **Channel list:** `/api/v1/owner/channels` reports Whatnot as `NOT_CONNECTED` / `PUBLISHING_OFF` / `CONNECTED`. Front end not changed (`owner-inventory.js`, `owner.html` still show fixed wording).
- **Tests:** `tests/test_whatnot_channel.py` (unit), `tests/whatnot_channel_postgres.py` (19 scenarios on real PostgreSQL with fake Whatnot, eBay and Shopify; workflow `whatnot-channel.yml`, which also runs the eBay/Shopify cross-channel test without the migration), grants fixture and eBay schema-drift guards extended.
- **Not built:** Whatnot labels and tracking push, automatic refunds, graded/sealed/pooled listings, live-show listings. **Not proven:** anything against the real Whatnot API (no sandbox is documented). **Not done (owner):** merge, apply the migration, credentials and switches in Railway, webhook address in Seller Hub.

## 4 December 2026 — Pictures and fonts keep their type on any host, and are never gzipped (branch `fix/static-asset-types`, not merged; no migration)

- **Problem:** Railway's pre-deploy tests failed after #1247 (`test_lighter_pages.py:74`): `/assets/brand-assets/storefront-logo-458.webp` came back `text/plain; charset=utf-8` and gzipped. Starlette names a static file's type from Python's `mimetypes`, which reads the host's MIME database; Railway's image has no `.webp` or `.woff2` entry (CI's does), so the file fell back to `text/plain`, and the new compression middleware treated it as text.
- **Not new:** the live app (before #1247, plain `StaticFiles`) already served `.webp` pictures and `InterVariable.woff2` as `text/plain`, gzipped by Railway's edge (checked with live GETs on 4 Dec). SVG was correct.
- **Change:** `static_types.py` holds the app's own table of types for every extension it ships; `VersionedStaticFiles.file_response` uses it, and `create_app` also registers it with `mimetypes`. `CompressTextMiddleware` keeps its allow-list of text types and now also skips already-compressed extensions (webp, png, jpg, gif, avif, woff, woff2, ico, gz, br, zip) whatever their label.
- **Tests:** `tests/test_lighter_pages.py` (+3): a host whose MIME database lacks `.webp`/`.woff2` still gets `image/webp`, `image/png`, `font/woff2` and no content-encoding (fails on the old code); every shipped static extension has an explicit type; a mislabelled compressed file is never gzipped.

## 4 December 2026 — Consent at sign-up and a saved return visit (plan 24-H part 3; PR #1247, stacked on PR #1246 and PR #1244, not merged; migration `20261204100000_device_storage_consents.sql` NOT applied)

- **Owner decision (3 Dec):** stay signed in, and ask for consent at sign-up, so the app is quick and is not loading everything again each time.
- **Position taken (UK rules, summarised in the PR; the ICO pages themselves could not be opened from the build machine):** keeping someone signed in at their request is stated, not asked. Keeping their collection on the device purely for speed is optional: off by default, as easy to switch off as on, and recorded. The app has no analytics or advertising trackers (grep of every served script and page; the policy header allows scripts from our own origin only).
- **Sign-up, prompt and profile (`owner-join.html`, `owner.html`, `storage-notice.html`):** each sign-up form says "We keep you signed in on this device." and has one unticked box, "Keep my collection and card data on this device so the app opens faster.", linked to a plain storage notice at `/storage-notice`. Existing users are asked once per device on their next visit (Yes / No thanks). The same switch is on the profile screen under "This device"; switching it off deletes the saved copy at once.
- **Record (`device_storage.py`, migration `20261204100000`):** `POST /api/v1/owner/device-storage-consent` writes one row per decision to `tcg.device_storage_consents` (user, owner, notice version, GRANTED / REFUSED / WITHDRAWN, where it was chosen, phone / tablet / desktop, database time). Append-only (no update or delete for the app, and a trigger refuses any update), row-level security to the person's own rows, audited by trigger into `tcg.audit_events`. A retry of the same answer is one row; an answer for an older notice version is refused with 409. The browser acts on a yes only after this route has recorded it.
- **Saved copy (`device-store.js`, `owner-portal.js`):** with a recorded yes only, an IndexedDB database named after the user keeps four stores, `profile`, `collection`, `games` and `meta`, each answer with its ETag. A return visit draws the saved answer at once, then re-checks it with `If-None-Match`; unchanged is an empty 304, changed is redrawn once. Searches are not kept. If the re-check fails the screen says "Showing saved data from <time>." with **Retry**; if access was taken away (401/403) the copy is dropped. Storage blocked or full: the app works from the network as before with no error.
- **Changes feed (`GET /api/v1/owner/inventory/changes?since=<cursor>`):** only the caller's own items changed since the cursor, as `changed` (collection display fields) and `removed` (sold or withdrawn); a missing, unreadable, future or 30-day-old cursor, or more than 500 changes, answers `reset: true`. Never cached. The hub asks once per visit and patches saved lists for screens that are not open.
- **Never on the device:** payouts, settlements, bank or Stripe details, addresses, scan photos, other people's data, sign-in tokens. The store list is fixed, `write()` refuses any answer carrying such a field name, and a tripwire test fails if a store or a saved path is added.
- **Deleted before the next screen:** on sign-out (this tab or another), on switching the setting off, and when a different user signs in (their page deletes the earlier copy before reading anything). A save still in flight when that happens cannot bring the copy back.
- **Web manifest and service worker (`manifest.webmanifest`, `service-worker.js` served at `/sw.js`):** the worker is registered only after a recorded yes and removed on a no. It answers only same-origin `GET /assets/...?v=<12-hex fingerprint>` that the server marked immutable; pages and every `/api/` request go straight to the network. A deploy changes the fingerprints, so new pages ask for new addresses; older copies are dropped as new ones arrive. Policy header unchanged (worker and manifest fall under `default-src 'self'`).
- **Before / after:** optional data written to a device before a recorded yes: nothing before, nothing now (tested). Return visit to Home with a yes: collection figures on screen after 1 answered request (`access/me`) instead of 4; the 3 account answers are re-checked as empty 304s instead of downloaded whole. Requests added: 1 small changes-feed request per visit, only with a yes.
- **Tests:** `tests/test_device_storage.py` (33: consent recorded / versioned / retried / refused, changes feed added-changed-removed, wrong owner, stale cursor, overflow, route order, allowed-stores tripwire, money still `no-store`, worker decisions on real addresses, manifest, sign-up markup, policy header, no analytics), `tests/ui/device-storage.cjs` (21 groups: off by default, nothing written before a recorded yes, draw-then-re-check, stale note and Retry, cleared on sign-out / other tab / withdrawal / user switch, never-stored, storage blocked or full, sign-up tick), `tests/device_storage_consents_pglite.mjs` (18 checks on the migration in a throwaway database; added to CI). Grants fixture carries the new table ahead of applying.
- **Checked in real Chromium (local server, no sign-in):** IndexedDB writes only after a yes, forbidden fields refused, worker scope, only fingerprinted `/assets/` files cached (none from `/api/`), cached file served offline while an API call fails, and a no removes database, cache and worker. **Not verified:** a signed-in session against real Supabase and production data, iPhone Safari (which may clear site storage after seven days without a visit; the app then simply loads from the network), the installed-app (manifest) experience, and the Expo WebView.
- **Owner / lead:** merge after parts 1 and 2, apply migration `20261204100000_device_storage_consents.sql` before or with the deploy (until it is applied, a yes cannot be recorded, so nothing is kept and the person is told), then refresh the grants fixture with its query. Have the storage notice wording checked against the privacy policy.
## 3 December 2026 — Lighter pages and less reloading (plan 24-H part 2; PR #1246, stacked on PR #1244, not merged; no migration)

- **Problem (code read):** opening the seller hub fetched all eleven account answers whichever screen was shown; nothing the app served was compressed by the app; pictures and fonts were checked with the server on every visit; every page used a 549 KB logo file as its favicon and logo; an unchanged collection was downloaded whole every time.
- **Load on demand (`owner-portal.js`):** each screen fetches only what it draws, the first time it is opened (`OWNER_VIEW_DATA`): Home asks for overview, collection and insights; Collection adds the channel snapshot its item sheet shows; finance answers are asked for only when Selling, Orders, Payouts or Sale breakdowns is opened. Refresh reloads the open screen now and the others when next opened. A screen whose answer failed says so and asks again when reopened. The scanner's settings (`recognition/status`) are asked once per account per page instead of up to three times (shared inside `apiRequest`; the scanner files are untouched).
- **Compression (`http_compression.py`):** gzip for text answers (HTML, script, style, JSON, SVG) of 1,024 bytes or more, for clients that accept it; pictures, fonts, event streams, partial answers and already-encoded answers are left alone. Standard library only; Brotli would need a new runtime package.
- **Year-long caching of fingerprinted files (`asset_versions.py`, `main.py`):** pages now stamp pictures and fonts as well as scripts and styles; stylesheets are served with their `url(/assets/...)` links stamped and take their own fingerprint from that text, so a changed font changes the stylesheet's address. A request whose `?v=` equals the file's current fingerprint is answered `public, max-age=31536000, immutable`; another release's fingerprint revalidates (never pins the wrong bytes); a hand-written tag keeps one day; no tag revalidates.
- **Logo and favicon:** `favicon-64.png` (6.9 KB) and `storefront-logo-458.webp` (54 KB, 458x312, three times the tallest phone use) replace the 549 KB file on all five pages; the original stays for link previews. Made by `backend/scripts/make_sized_brand_assets.py`.
- **ETags (`http_etag.py`):** `owner/inventory`, `owner/overview`, `owner/profile`, `owner/channels` and `catalogue-browser/games` answer with an `ETag` of their own bytes and `Cache-Control: private, no-cache`; the hub sends `If-None-Match` and an unchanged answer is an empty 304. The server still runs the same query under the same sign-in and row-level security. The hub keeps the last answers in page memory only and asks the browser not to store them, so nothing new is kept on the device before the consent work in part 3. Money endpoints are not listed and stay `no-store`.
- **Before / after (from the code):** account requests on opening the hub at Home, after `public-config` and `access/me`: 11 → 3; at Payouts: 11 → 4; `recognition/status` on opening the scanner: up to 3 → 1. Script on the first screen: 30 files, 945 KB sent as-is → 260 KB gzipped; style: 24 files, 435 KB → 92 KB. Logo and favicon: 549 KB → 61 KB. Return visit with nothing changed: every script, style, picture and font comes from the browser's cache with no request, where each picture and font used to be checked.
- **Tests:** `tests/test_lighter_pages.py` (13), `tests/ui/hub-load-on-demand.cjs` (7 groups: exact requests per screen, refresh, failure, If-None-Match and 304, money never revalidated, no crossing accounts, shared scanner settings); updated logo assertions in five existing tests.
- **Not verified:** whether Railway's edge already compresses (then the saving on the wire is smaller than stated; the app-side gzip is harmless); real phones; the look of the re-encoded logo was checked by eye on the file only. **Not done:** bundling/minifying (30 script and 24 style requests remain on a first visit; needs a build step, described in the PR). **Owner:** merge after part 1.
## 3 December 2026 — One sign-in per device, shared by every tab (plan 24-H part 1; PR #1244, not merged; no migration)

- **Owner decision (3 Dec):** stay signed in, so the app is quick and is not loading things again each time.
- **Problem (code read):** the sign-in token's main copy was per tab (`sessionStorage`), with a 30-day device copy a new tab fell back to. Tabs never told each other about a renewed token or a sign-out, a stale tab spent an already-used refresh token before recovering, the token was renewed only after a request had failed with 401, and sign-out did not revoke anything at Supabase.
- **Change (`static/hub-session.js`, `owner-portal.js`, `app.js`, `owner.html`):** `hub-session.js` is now the only code that reads, writes, renews or clears the session, and the device copy is the session (a per-tab copy from an older build is moved to the device once; a tab copy is used only when the browser refuses device storage). A renewal or sign-out in one tab reaches the others through the `storage` event, plus a `BroadcastChannel` ping that never carries a token. The token is renewed at 80% of its life (48 minutes of a one-hour token; hidden tabs wait until shown) under a cross-tab lock (`navigator.locks`, with a storage-key lock where that is missing), so two tabs never spend the same refresh token: the loser reads the winner's token. Sign-out clears the device copy and every tab's memory and revokes the refresh token at Supabase (`/auth/v1/logout?scope=local`, sent so it outlives the page). The profile screen has **Sign out everywhere** (Supabase global sign-out; if Supabase cannot be reached the person is told and stays signed in here). A different person signing in from another tab ends the old tab's session without touching the new one. The 30-day sliding expiry is unchanged. No token is put in a URL or logged.
- **Before / after (from the code):** places that send the refresh request: 4 → 2 (`hub-session.js`, plus the founder scanner's own call in `recognition-scanner.js`, left alone because that file belongs to another work package this week); refresh requests when three tabs need a new token at once: 3 (two of them refused, then recovered) → 1; requests that fail with 401 before a renewal in a tab left open: 1 per hour → 0 while the tab is in view.
- **Tests:** `tests/ui/hub-session-device.cjs` (20 groups: device copy, older-build move, 30-day expiry, storage full/blocked, cross-tab renewal and sign-out, three tabs at once under both locks, already-used token recovery, renewal at 80%, hidden tab, revocation including an expired access token, sign out everywhere and its failure, account switch, no token in URLs), `tests/test_hub_session_single_device.py` (no served page loads a script from another origin, policy header unchanged, one file owns the key, no token-carrying URL in any script), updated `workspace-navigation.cjs` and `collector-journey.cjs`.
- **Not verified:** a real browser with real Supabase tokens (jsdom only): the lock on iPhone Safari, the sign-out request surviving the page change, and the Expo WebView. Other devices signed out by **Sign out everywhere** keep working until their current token lapses (up to an hour), because the API checks the token's signature, not Supabase's session list.
- **Not done:** moving the refresh token to an `HttpOnly` cookie set by our own session route (recommended; design note in the PR). **Owner:** merge.
## 3 December 2026 — Scanner photos sharp enough to read the printed card number: focus, distance, small-print check, best of five frames (package 24-A; PR #1242, includes #1239; not merged; no migration)

- **Problem:** on one phone most card numbers came back unreadable ("too blurred") while another phone read them at the same picture width, sleeved or not. The frames were out of focus, not too small. The scanner sent the first still video frame, never asked the camera to focus, had no tap-to-focus although the hint said "tap", and its guide needs the card about 10–13 cm from the lens (closer than many phones focus; a hypothesis until measured). The blur check of #1236 runs on a 400 px copy and refused none of those photos; the corner finder found no real card.
- **Camera (`scanner-flow.js` `configureCamera`, `applyDistance`, `focusAt`):** after the camera opens the scanner reads its settings and capabilities and asks for continuous focus where offered. **Distance:** where the camera offers zoom, raw-card scans zoom to 2× the camera's own setting (capped by its maximum) so the card fills the same guide from twice as far; where it does not, phones get a 60% guide (`scanner-flow.css`, portrait, raw cards only) cut from the larger stream, but only if that cut still leaves 700 px across; otherwise nothing changes. Slabs, sealed and books keep the camera's own zoom and guide. **Tap to focus** only where the camera offers a focus point or single-shot focus (then back to continuous); the blur hint says "tap" only on those cameras. A 4K stream slower than 15 frames a second falls back to 1080p. Every request the camera refuses is caught, recorded with our own code and the camera is used as it is.
- **Small-print check (`fineDetailScore`, checks `pq2`):** read on the photo that is sent, on the bottom 12% strip (the number) and the name band. At each pixel on print, the luma step between neighbouring pixels over the luma range a quarter-tile either side; the sharper quarter of tiles speaks for the strip, the worse of across/down counts, and the score is scaled by photo width so the same blur on the card scores the same at any photo size. Below the limit: `NUMBER_UNREADABLE`, "Hold the phone a little further away and keep it still". The 400 px check stays for gross blur. Uploaded files are measured but not refused for it.
- **Best frame (`captureBurst`, `pickBestShot`):** once a raw card is still, five frames are scored over 0.8 s and the sharpest that passes is sent; if none passes the seller sees the best frame's hint and the scanner keeps trying (one refusal per burst; sent anyway after the existing limit, as before). The shutter is still one frame with Use anyway.
- **Smallest photo:** a live crop under 700 px on its short edge is `TOO_SMALL` ("Camera is giving a small picture. Hold steady"): the stream is re-opened once at the largest size the camera offered; if still small the live scan never sends it by itself and Use anyway is shown.
- **Recorded (`recognition_capture_quality.py`):** optional, bounded: `frame_rate`, `focus_mode`, `focus_distance` (+ min/max), `zoom`, `zoom_max`, `device_class` (`IPHONE`/`ANDROID`/`DESKTOP`, never the user agent), `zoom_applied`/`zoom_code`, `focus_applied`/`focus_code`, `tap_focus`, `distance_path` (`ZOOM`/`SMALL_GUIDE`/`UNCHANGED`), `resolution_code`, `photo_width`/`photo_height`, `burst_frames`, `number_detail`/`name_detail`, and the two new refusal reasons. Old `pq1` records are accepted unchanged; a malformed record is still dropped, never refusing a scan; not in the idempotency key.
- **Calibration (`backend/scripts/photo_sharpness_calibration.py`, founder-only, read-only):** reads kept scan photos server-side through the benchmark's private-storage reader, scores them in Python with the same integer maths as the phone, takes "readable" from each scan's stored `card_number_confidence` (≥ 0.8), and prints the limit with at most 5% of readable photos refused, the confusion table and the separation (AUC). It also runs the phone's real `findCardCorners` in Node.js on those photos and prints the `corners_found` the phones recorded. Corner finding itself is unchanged (straightening is skipped when corners are not found).
- **PROVISIONAL:** `numberDetailLimit` 0.27 comes from synthetic number strips only. The script must be run on real kept photos and the limit set from its output before `NUMBER_UNREADABLE` can be trusted.
- **Tests:** `tests/ui/photo-quality.cjs` (182: sharp vs out-of-focus real-size number strip that the 400 px check passes, same blur at two photo sizes, best-of-five, interrupted burst, new reasons and hints, Use anyway after the limit, small-photo path, zoom/focus applied, capped, refused, not offered, 4K fallback, tap point, record contents); `tests/test_scan_photo_quality.py` (new fields accepted, bounded, dropped when malformed, old record accepted); `tests/test_photo_sharpness_calibration.py` (Python score equals the phone's score on the same pixels, limit choice and 5% cap, no-separation case, folder report prints counts only, corner check, read-only SQL).
- **Not verified:** anything on a real phone: which path each phone takes, whether zoom is optical or a sensor crop, whether focus is in fact better at the new distance, frame rate and heat at 4K with five scored frames, and the limit. In desktop Chromium with its fake camera the scanner opened, configured, scored a burst and laid out the smaller guide without errors. **Not done (lead):** run the calibration script, set the limit, merge.
## 3 December 2026 — Scanner asks the phone camera for 4K; every CardSight miss records which failure it was (branch `fix/cardsight-why-not-shown`; no migration)

- **Problem:** the owner's 19:01 rescan of a sleeved Japanese Eiscue ex arrived at 404×565 px (earlier phone captures ~736×1031): the guide covers only part of a 1080p frame, so the collector number was unreadable to our reader and to CardSight. CardSight's suggestion was dropped as `FAILED` with no trace of why: a declined/empty answer is not a client failure and was never logged, and the not-shown line was info level (not kept by the host).
- **Camera (`scanner-flow.js`):** `getUserMedia` asks for `ideal` 3840×2160 (falls back to the camera's best). The capture record now carries `camera_width`/`camera_height` (`recognition_capture_quality.py`, bounded 1–10000).
- **CardSight (`cardsight.py`, `recognition_cardsight.py`):** `success:false` → `PROVIDER_DECLINED`, an empty detections list → `NO_CARD`/`NO_DETECTIONS` (both were `INVALID_RESPONSE`/`FAILED`). Every non-OK answer logs `CARDSIGHT_IDENTIFY_RESULT status=… reason=…` (our words only). The scan marker keeps `outcome_detail` (allow-listed client words or `HTTP_nnn`/`ALLOWANCE_nnn`; never CardSight text), and `CARDSIGHT_SUGGESTION_NOT_SHOWN … detail=…` is now warning level.
- **Tests:** `tests/test_cardsight_outcome_detail.py` (+), updated `test_cardsight_stopgap.py`, `test_cardsight_drop_reasons_foil.py`, `test_scan_photo_quality.py` (+2), `tests/ui/photo-quality.cjs` (95).
- **Not verified:** real-phone 4K behaviour (frame rate, heat) until the owner rescans.
## 3 December 2026 — Owner's phone test (16:38 UTC): slab suggestions, partial set-prefix numbers, missing candidate pictures (branch `fix/scan-test-20261203`, not merged; no migration)

- **Slabs showed nothing (`slab_evidence.py`, `catalogue_browser.py`):** the label read was right but `slab-suggestions` returned `[]`. EEVEE #078 "POKEMON SV5a JP": cross-script name and set key `pokemonsv5ajp` != `sv5a`. NICO ROBIN OP01-017 "ONE PIECE FILM RED PREMIUM CARD COLLECTION": same name, but any unmatched set wording rejected every row. Now the label's set line drops game/language words and punctuation; a set code (`SV5a`, `OP-01`, `FB05`) is matched against `set_id` or a bracketed code in the set name (`[OP-01]`, `【EB-01】`, `[OP14-EB04]`); number + set code corroborates a cross-script name; number + exact same-script name is shown even when the set wording differs, ranked after set-corroborated rows (`slab_candidate_rank`); a printed set code that contradicts the row's own code rejects; never a bare shared number; still "slab review required". Replay: Eevee 0 → `SV5a-078` (JP); Robin 0 → `OP01-017`, `_p1`, `_p2` (EN). Scanner (`scanner-flow.js`, 2 lines): a slab with no suggestion already said so; Search now opens pre-filled with the label's number.
- **Vegeta FB05-0 (`recognition_games.py`, `recognition_engine.py`, `reference_library.py`):** the library lookup is capped at 50 rows ordered by provider id, and there are 220 English Fusion World Vegetas, so no FB05 printing was even retrieved; a partial number also scored 0 for every set. Now a partial prefixed read (`FB05-0`, `OP10-`, `EB01`; OP/EB/ST/PRB/FB/BT/P…, all games) orders that set's printings first in the lookup and gives same-prefix printings part credit (0.60 digits consistent, 0.45 prefix only; other sets 0; catalogue rows of the same set are not hard-rejected). Never a resolved number (`partial_number` is not an exact-match source). Replay: before FB01-096 first; after FB05-038/039/063/112 first. Effect text cannot narrow: the Fusion World checklist rows carry no gameplay text. CardSight was not asked: Fusion World is not in `TCG_CARDSIGHT_GAMES` (default Pokémon, One Piece, Magic) — report only.
- **Kid & Killer picture 404 x9 (`recognition.py` image route, `scanner-flow.js`):** the top candidate was catalogue card EB01-003_p2 made from a seller's library pick (`HUMAN_SELECTED_REFERENCE`) with no approved artwork, so the route had no URL. It now falls back to that picked printing's library picture (same owner check, trusted hosts only; display only, not media). Live: 74 such catalogue cards, all 74 have a library picture. The scanner remembers a 404 for the session and stops asking (re-opening the card used to clear the retry timer). Regionals stamp: Punk Records lists EB01-003 promos `_p2`/`_p3`/`_p4` (set 569901) with no event wording, so the engine offered them (ranks 1–4) but cannot say which is the Regionals one; seller chooses.
- **Eiscue ex `FAILED` (report only):** the four scans' times were the AI reading (12–25 s), not the CardSight wait. Eiscue's CardSight wait took 1.4 ms, so the task had already ended; with the default 1.5 s budget that is a client failure (HTTP error, network, invalid answer), not the scan budget — unless `TCG_CARDSIGHT_SCAN_WAIT_SECONDS` is set near 0 in Railway. The budget starts after our own lookups, so it is sensible. The sub-reason is only in the `CARDSIGHT_IDENTIFY_FAILED reason=` log line (not read here).
- **Kyros `NOT_COVERED` (`recognition_cardsight.py`):** our candidates held OP10-046 rows, so `NO_NUMBER_MATCH` there means CardSight's number did not equal `OP10-046` in our key, and `NOT_COVERED` means the reference lookup found no row by that number or exact name. Most likely CardSight spelled the number without its set code. A digits-only One Piece number is now completed (`046` → `OP10-046`) only when CardSight's own set/release text names exactly one code; otherwise unchanged. Not confirmable without CardSight's answer (not stored, by its terms).
- **Tests:** `tests/test_scan_phone_test_20261203.py` (30: slab replays, codes, bare number, ranking, prefill; partial-number prefix/credit, Vegeta replay before/after, never exact, full misread unchanged, lookup order; picture fallback route, 404 not re-asked; CardSight number completion); `tests/test_scanner_video_regressions.py` updated (same-name/other-set wording now suggested, ranked lower; contradicting code rejected).
## 3 December 2026 — Served pages stamp script/style links with a fingerprint of the file, so phones fetch a changed scanner straight after a deploy (PR #1237, merged and deployed 3 Dec; no migration)

- **Problem:** `/assets` files with `?v=` are cached by browsers for a day, and the tags were hand-written. #1236 changed `scanner-flow.js` without changing its `?v=scan-speed-20261202` tag, so a phone that had loaded the scanner earlier kept the old copy (no photo checks) for up to a day.
- **Change (`asset_versions.py`, `main.py`):** page routes use `VersionedHTMLResponse`, which rewrites same-origin `src`/`href` links to `/assets/*.js|mjs|css` as `?v=<first 12 hex of sha256(file)>` (cached by mtime and size). Missing files, paths outside the static folder, other file types, external URLs and strings inside scripts are left exactly as written. The hand-written tags stay in the HTML source as a fallback. Pages stay no-store; asset caching is unchanged.
- **Tests:** `tests/test_asset_versions.py` (tag replaced, changed file gets a new URL, unchanged keeps it, CSS/single quotes, missing/outside/external/inline left alone, real static file via the response class, `main.py` wiring).
## 3 December 2026 — Scanner checks each card photo on the phone before sending it; tilted cards straightened (PR #1236, merged and deployed 3 Dec; no migration)

- **Problem:** a blurry, glary, dark or tilted phone photo was sent to recognition anyway and came back wrong, costing a server reading.
- **Change (`scanner-flow.js`):** `assessCardPhoto` checks the card area on a ≤ 400 px copy: `BLURRY` (Crete no-reference blur score, worse of across/down), `GLARE` (solid clipped, colourless patches; holo sparkle never fills a cell), `TOO_DARK` / `TOO_BRIGHT`, and `TOO_ANGLED` (only when the corners are certain and the card is too skewed to straighten). `findCardCorners` fits a line to each side; when confident the card is perspective-warped to an upright 63:88 photo (≤ 1500 px, never enlarged); otherwise today's crop is sent unchanged. Raw cards only: slabs, sealed and books keep today's photo. All thresholds in one frozen `PHOTO_CHECKS`, deliberately conservative.
- **Seller flow:** live auto-scan does not capture a failing frame and shows the plain hint instead of "hold steady"; the shutter and (desktop) upload show the hint plus **Use anyway**. Never blocking: sent after 6 live refusals (~2.5 s) or on the 3rd shutter/upload attempt. The desktop photo pages show the hint as advice only.
- **Recorded (`recognition_capture_quality.py`, `recognition.py`):** optional `capture_quality` on `/recognition/resolve` (strict: checks version, rounded metrics, refusal counts by our code, `straightened`, `used_anyway`; no images or text). Stored in `provider_evidence.capture_quality` after the answer, only on a run this request created (never on a replay); not in the idempotency key; a malformed record is dropped and logged, never refuses the scan; old clients unchanged.
- **Tests:** `tests/ui/photo-quality.cjs` (no npm packages; also run by pytest): sharp vs blurred, glare over name/number vs holo sparkle, dark, bright, corner fit at 0°/6°/−9° and mild perspective, keystone refused, no-corner fallbacks, end-to-end with a fake canvas. `tests/test_scan_photo_quality.py` (19): accepted, stored, dropped when malformed, old clients, replays, storage failure.
- **Not verified:** real phone timing and real-photo threshold calibration (synthetic images only). **Not done (owner):** merge.
## 3 December 2026 — Pikachu 58's relist 502 explained and fixed; publication refusals logged (same branch, PR #1235; not merged)

- **Cause (read-only):** Pikachu Base Set 58 (single-copy, ARCHIVED link) failed every background pass with HTTP 502. Its own Shopify product still exists (DRAFT, stock 1, £8.13) but kept its first picture next to the stock picture #1234 re-made; the publisher requires the gallery to be exactly the approved files, so the draft check failed (`remote media`). The receipt kept only "502".
- **Change (`shopify_pipeline.py`):** on this copy's own *not-live* product, pictures no longer approved are taken off after the approved ones are attached (the file stays in Shopify Files; never on an ACTIVE product; verification unchanged). An ARCHIVED single-copy link whose product is gone at Shopify gets a fresh listing and the link is repointed (`tcg.relink_archived_shopify_link`, renamed from the pool-only detach in the same unapplied migration; keeps the key; audited; idempotent; refused before creating anything if the migration is missing or the product still exists). `catalogue_maintenance.shopify_pass` stores and logs our own reason (`reason`, `reason_code`, `SHOPIFY_SYNC_NOT_LISTED`); Sell logs 5xx refusals too.
- **Tests:** `tests/test_shopify_pool_rejoin.py` (+5: stale picture removed and live, ACTIVE gallery never trimmed, product gone → fresh listing, gone without migration → 409 before create, handle miss but product present → 409), `tests/test_catalogue_maintenance.py` (+1 reason recorded/logged), `tests/shopify_pool_rejoin_pglite.mjs` (single-copy relink). Doc: [docs/SHOPIFY_POOL_REJOIN_20261203.md](docs/SHOPIFY_POOL_REJOIN_20261203.md).
- **After deploy:** Pikachu lists on the next pass at £8.13 with the stock picture only; no migration needed for it.
## 3 December 2026 — Archived copies go back on their pooled Shopify listing (branch, not merged; migration NOT applied)

- **Problem:** #1232 relists APPROVED + For sale copies with an ARCHIVED link, but not copies whose link belongs to a pooled (shared) listing; Sell said "Drop Rate has to put it back on that listing" and nothing did. Live (read-only, 3 Dec): 3 such copies, **2 pooled**, both founder-owned: Monkey.D.Luffy OP05-119 (£10.66; pool DRAFT at 0 stock, £5.21, its only other copy sold) and Uta OP13-023 (£1.00; pool ACTIVE with 5 live copies at £1.00).
- **Change (`shopify_pool_rejoin.py`, `shopify_pipeline.py`, `shopify_client.find_product_snapshot`, `quick_sell.py`, `catalogue_maintenance.py`):** the publisher (used by Sell and the background pass) puts such a copy back on the same shared variant: live copies counted across every owner, stock +1 with compare-and-set, full read-back, then ARCHIVED → PUBLISHED in the database (audited). A pool product parked at zero stock with no live copies is reactivated only if nothing else is wrong. **One price per pool:** with other copies live at a different price it is refused with the pool price shown (`POOL_PRICE_MISMATCH`, `pool_price_minor` in the Sell response), never changing their price; with none live the shared price becomes this copy's price. Pool product gone → published as its own single listing (link detached, audited). Any Shopify or database failure after a write is undone, with a plain reason. `SHOPIFY_CANDIDATES` now includes pooled ARCHIVED links (Sell pressed after the archive).
- **Migration `20261203194500_shopify_pool_rejoin.sql` (additive, not applied):** four SECURITY DEFINER functions (context, re-join, detach, actor check), EXECUTE for `tcg_api` only; no table, grant, RLS or row change. Until applied, pooled copies keep the old reason and nothing is written.
- **Tests:** `tests/test_shopify_pool_rejoin.py` (24), `tests/shopify_pool_rejoin_pglite.mjs` (added to CI), updated `test_quick_sell_endpoint.py`, `catalogue_maintenance_postgres.py`. Doc: [docs/SHOPIFY_POOL_REJOIN_20261203.md](docs/SHOPIFY_POOL_REJOIN_20261203.md).
- **After merge:** apply the migration, then deploy. Luffy goes live on the next background Shopify pass (runs every minute) at **£10.66** (pool reactivated, stock 1); Uta joins its pool (stock 5 → 6) at £1.00. **Not done (owner):** merge; apply the migration.
## 3 December 2026 — Stock pictures whose Shopify file was gone are made again (branch, not merged; no migration)

- **Problem:** Pikachu Base Set 58 (APPROVED, For sale, ARCHIVED link, Sell pressed 3 Dec) could not go back on sale: `STOCK_IMAGE_PREPARE_FAILED ... type=ShopifyApiError` at Sell and in the background pass, then the publish was refused (422). Its stock picture row had been PROCESSING since 28 Sep.
- **Cause (read-only checks):** Shopify no longer has that file (`node(id)` returns null), so `get_file` raised "Shopify file could not be found" every time; nothing re-checks a PROCESSING/UPLOADED picture or replaces a missing one, and a FAILED picture was final. WebP is not the issue (171 READY pictures are WebP). Affected: 6 approved stock pictures (5 PROCESSING, 1 FAILED with "HTTP 503 during Shopify ingestion"), all with missing Shopify files; only Pikachu is blocked today (the other 5 products are live and show a picture).
- **Change (`stock_listing_image.py`, `shopify_client.py`, `shopify_pipeline.py`):** `get_file` raises `ShopifyFileNotFound` for a missing file; `_stage` makes a missing PROCESSING/UPLOADED file again from the same approved stock source, and retries a FAILED picture once its failure is over an hour old; Shopify's own `fileErrors` are saved in `media_assets.shopify_error`; `STOCK_IMAGE_PREPARE_FAILED` logs `detail=` (the message, ≤ 300 chars). The founder media sync route makes a missing file again too. Same media rules (approved, rights-verified, exact printing; never a scan; slabs untouched); READY only when Shopify says READY; fail closed.
- **Tests:** `tests/test_stock_listing_image.py` (9 new). Doc: [docs/STOCK_IMAGE_STUCK_FILES_20261203.md](docs/STOCK_IMAGE_STUCK_FILES_20261203.md).
- **After deploy:** Pikachu lists on the next background pass (6 h after its 14:05 UTC attempt) or when Sell is pressed again, if Shopify finishes the new file within ~6 s; otherwise the following pass. **Not done:** merge (owner's yes).
## 3 December 2026 — Save search-picked scans, relist re-sold cards, say plainly what Sell did (branch, not merged; no migration)

- **Source:** owner's 3 Dec screen recording and the friend's 2 Dec clips (`Drop Rate - Documents/VIDEO-SCAN-SELL-REVIEW-2026-12-03.md`, owner's documents, not in this repo).
- **Saving scans (`owner_portal_api.py`, `scanner-flow.js`):** seller intake accepts a card the seller found by search even when the engine had ruled it out (`rejected_candidate_blocks_intake`); a ruled-out row confirmed as the engine's own answer is still refused (422). 2 Dec: Banette, Litwick, Heatran, Armarouge and Poltchageist were refused about 45 times. A save the server refused shows "Not added: <reason>" and can be removed; a save that may have happened (timeout, network, 409/429) stays locked so a retry never adds a second copy.
- **Selling (`catalogue_maintenance.py`, `quick_sell.py`):** the background Shopify pass retries an ARCHIVED link when Sell was pressed after it was archived (never a copy of a pooled listing) and prepares the stock picture first, as Sell does. Sell returns `retrying` (true/false), logs `QUICK_SELL_NOT_LISTED` with our own reason, and says so plainly for a copy whose old link belongs to a pooled listing (re-joining a pool is not built).
- **Phone (`owner-quick-sell.js`, `owner-portal.js`, `owner-inventory.js`):** the Sell result ("On sale", "Approved · listing shortly", "Approved, but not on sale yet" + reason) shows the selling price and stays after the collection redraws; Sell asks before using a saved price more than 25% away from today's value; the tile says "Not on sale yet" instead of "Ready to sell"; the Manage listing wizard says "Live on Shopify at £X" with Change price and Stop selling, drops "submit for review" where there is no such button, and hides the eBay checklist in the sell wizard while eBay publishing is off (still shown from "Prepare for eBay").
- **Tests:** `test_owner_scan_intake.py`, `collection_intake_postgres.py` (search pick saved and replayed once, wrong seller 404, engine-confirmed ruled-out row 422), `test_quick_sell_endpoint.py`, `test_catalogue_maintenance.py`, `catalogue_maintenance_postgres.py`, UI `scanner-add.cjs`, `owner-quick-sell.cjs`, `owner-inventory.cjs`.
- **Live state found (3 Dec):** Monkey.D.Luffy OP05-119 and Uta are APPROVED/FOR_SALE with an ARCHIVED pooled link (need a pool re-join); Pikachu 58 has no approved stock picture (Shopify error at Sell) and should list on the first background pass after deploy.
## 3 December 2026 — CardSight: why a suggestion wasn't shown (reason code only) and plain "Foil"/"Holofoil" as the ordinary printing (branch, not merged; no migration)

- **Problem (video review, 3 Dec):** CardSight answered all 3 covered scans (Eiscue ex JP 020/108, Kid & Killer EB01-003, Kyros OP10-046) within milliseconds; all were dropped (`suggestion_shown: false`) and no reason was stored.
- **Fix 4 (`recognition_cardsight.py`, `recognition.py`):** a dropped answer now stores our own reason code in `provider_evidence.assist.drop_reason` (`NO_CARD`, `LOW_CONFIDENCE`, `INCOMPLETE`, `NOT_ASKED`, `FAILED`, `NO_NUMBER_MATCH`, `NAME_MISMATCH`, `LANGUAGE`, `PARALLEL`, `AMBIGUOUS`, `NOT_COVERED`, `MAPPING_ERROR`; plus `candidates_drop_reason` when our own suggestions failed differently) and logs `CARDSIGHT_SUGGESTION_NOT_SHOWN run_id=… reason=…`. Never CardSight's name, number, set, parallel or confidence. CardSight's terms forbid measuring it, so no report or dashboard of the codes; `recognition_label_policy.export_provider_evidence` strips the whole `assist` marker from learning-example copies (`recognition_learning.py`).
- **Fix 6:** in Pokémon and One Piece, `Foil`/`Holofoil`/`Holo` count as the ordinary printing on our rows and in CardSight's answer (live data: One Piece `Foil` 148, Pokémon `Holofoil` 34). Magic foil stays a separate printing. Reverse holo stays its own printing (CardSight's plain "Holo" no longer matches our `Reverse Holofoil`). Provider ids ending `_p<n>`/`_r<n>` are parallels/reprints whatever their text (Punk Records parallels have no other mark). Specific parallels must still agree. CardSight's OpenAPI: `parallelSuggestions` is omitted for ordinary cards and never mentions foil/holo.
- **Tests:** `tests/test_cardsight_drop_reasons_foil.py` (Kyros OP10-046 Foil reproduced with the real 3 Dec candidates, plain labels map, specific parallels refused, reverse holo, Magic foil, Punk Records `_p1`; each reason code; marker and log carry no CardSight text; learning copy drops the marker; tripwire if any other module reads `drop_reason`); `tests/test_cardsight_stopgap.py` updated for the new marker key. Doc: [docs/CARDSIGHT_STOPGAP_20261203.md](docs/CARDSIGHT_STOPGAP_20261203.md).
- **Not done:** merge (owner's yes). Kid & Killer still fails the name check until the "&amp;" repair (fix 5).
## 3 December 2026 — Card names decoded: no more "&amp;amp;" / "&amp;#039;" (fix 5; branch, not merged; migration NOT applied)

- **Problem:** names stored with HTML entities ("Kid &amp;amp; Killer", "Babidi&amp;#039;s Spaceship"). Our engine and the CardSight mapping scored "Kid & Killer" against it 0.833 (< 0.85), so a correct answer was refused; sellers saw "&amp;amp;" in search.
- **Affected (read-only, production):** `reference_cards.name` 111 rows (Punk Records One Piece `&amp;` 42 English + 11 Japanese; Bandai Fusion World `&#039;` 58 English, 18 of them with a rarity receipt repeating the name); `catalogue_products.name` 2 rows (Kid & Killer EB01-003_p2, Chaka & Pell EB04-023; 5 stock items, none on Shopify). All other name/set/title columns: 0.
- **Source:** Punk Records' JSON stores names HTML-escaped; the Fusion World checklist `alt` text is double encoded. Catalogue rows copied the reference name when a seller picked a reference printing.
- **Change:** `html_text.decode_entities` (`html.unescape`, up to 3 passes). Ingest: Punk card/pack names and pack art names, Bandai Fusion/Masters card and set names, backstop in `save_reference_set`. Matching: `recognition_engine._norm`/`_name_aliases` (engine + CardSight mapping), `punk_records_client` name keys and names, `cardtrader_recognition._norm`. Cardmarket price matchers left as reviewed (the Fusion matcher deliberately refuses double-encoded names); they see decoded names once stored names are fixed.
- **Migration `20261203153500_decode_html_entities_in_card_names.sql` (data repair, not applied):** decodes `catalogue_products.name`/`set_name` and `reference_cards.name` only where the decoded text differs (idempotent); keeps the Fusion rarity receipt name in step; catalogue rows audited by the existing trigger, one explicit `tcg.audit_events` row per reference card; collision guard (no unique key includes the name); no grant/RLS/schema change; dry-run SELECT in the header. Dry run on production in a rolled-back transaction: 2 + 111 rows, 18 receipts, nothing left encoded.
- **Expect:** ~59 Cardmarket guide quotes recorded the old name; those cards show no guide price until the next daily run rewrites them. Deploy the code first, then apply shortly before the 03:00 UK price run.
- **Shopify:** nothing affected is published. A listing published earlier would be found by `GET /api/v1/shopify/seo-resync/report` (reads `catalogue_products.name`) and fixed by `/apply`; that route changes SEO title/description only, not the product title.
- **Tests:** `tests/test_html_entity_names.py`; `tests/html_entity_names_pglite.mjs` (runs the migration in PGlite; added to `ci.yml`). Doc: [docs/HTML_ENTITIES_IN_CARD_NAMES_20261203.md](docs/HTML_ENTITIES_IN_CARD_NAMES_20261203.md).
- **Not done (owner):** merge; apply the migration.

## 3 December 2026 — CardSight as the scanner's first suggestion, label provenance and shadow mode (branch, not merged; migration NOT applied)

- **Owner decision (3 Dec):** use CardSight (cardsight.ai) as a live stopgap: its mapped answer is the first suggestion for Pokémon, One Piece and Magic; our own engine is the fallback and keeps learning in the background. Its terms forbid using its results to train, test, build or measure any model, allow only short-term caching, and let it train on images we send. Doc: [docs/CARDSIGHT_STOPGAP_20261203.md](docs/CARDSIGHT_STOPGAP_20261203.md).
- **Client (`cardsight.py`, REST, server only):** `POST /v1/identify/card` with `X-API-Key`, only a cropped, metadata-free card image; 3.5 s timeout, at most one retry (429/5xx/timeout), circuit breaker (5 failures → 5 min, then a probe), pacing (5/s; long waits skipped), monthly allowance (5,000 default, read from `GET /v1/subscription/` and counted before each call; overage off by default, so CardSight stops when the included calls are used; paused if usage can't be read). Founder Action Required alerts at 80 % and 95 % used, used up, paid overage started, breaker open, usage unknown; resolved on recovery.
- **Scanner (`recognition_cardsight.py`, `recognition.py`, `scanner-flow.js`):** only when `TCG_CARDSIGHT_ENABLED=true`, a key is set, the migration is applied and the game is covered; asked alongside our evidence lookups (≤ 1.5 s extra wait). Mapped onto our own suggestions (number, set total, name, language, parallel) or one reference-library printing; ambiguous → nothing. Shown first and labelled, never pre-selected. Any failure → our own scanner, unchanged. Its suggestion lives only in process memory (≤ 2 h, capped 24 h, purged every 10 min); nothing it said is stored (the scan keeps only `provider_evidence.assist` = consulted / suggestion shown).
- **Label provenance:** each answer records `OUR_SEARCH`, `OUR_MODEL_SUGGESTION`, `OUR_STOCK_PHOTO`, `OUR_REJECTION`, `CARDSIGHT_ACCEPTED`, `CARDSIGHT_CORRECTED_BY_SEARCH` (label is ours) or `CARDSIGHT_UNRESOLVED` (fail closed), plus our engine's own top guess. One policy flag, `TRAINING_ALLOWED_LABEL_SOURCES` (`recognition_label_policy.py`), filters learning examples, evaluation sets, benchmark candidates (incl. kept photos), the replay script and the shadow report; widen only with CardSight's written permission.
- **Founder routes:** `GET /api/v1/recognition/shadow-accuracy` (our engine's accuracy by game and language on our own labels only; no CardSight figure), `GET /api/v1/recognition/cardsight/health` (reachable, key accepted, usage, breaker; never the key), `POST /api/v1/recognition/cardsight/test-identify` (one test photo, confirm word, stores nothing).
- **Seller wording (Scan page):** "To suggest a match, the card part of a photo may be sent to a card-recognition service in the US."
- **Migration `20261203090000_recognition_label_provenance.sql` (additive, not applied):** `tcg.recognition_feedback` gains `label_provenance`, `assist_provider`, `engine_top_catalogue_id`, `engine_top_candidate_id`, checks and partial indexes. No grant or RLS change. Until applied CardSight is never called and feedback is written as before.
- **Tests:** `tests/test_cardsight_stopgap.py` (fake HTTP: request shape, timeout/retry/fallback, 401, invalid data, switch off/no key, breaker, pacing, 80/95 %/used-up/new-month/overage/unknown-usage alerts, crop, mapping incl. parallels and set totals, 24 h purge, provenance classes, founder routes); `tests/test_cardsight_label_policy.py` (no CardSight-accepted label reaches any export; tripwire for new label readers; feedback route; payload unchanged when off). Replay test updated for the `label` field.
- **Not done (owner):** apply the migration; set `TCG_CARDSIGHT_ENABLED=true` in Railway (key already there); check `/cardsight/health` after deploy; add the US processor to the Shopify privacy policy. **To confirm live:** subscription answer shape, how overage/exhaustion is answered, number formats per game. Merge needs the owner's yes.

## 3 December 2026 — Scan accuracy: name gate, set-total misreads, Pocket excluded, ties, stuck scans (branch, not merged; no migration)

- **Report:** a seller scanned ~180 cards on 2 Dec (247 scans, 20:49–22:01 UTC): "only 5 at a time", slow, "many were incorrect" (79 of 92 answers were CORRECTED_BY_SEARCH).
- **Findings (read-only):** 73 of those 79 picked a reference printing from the scan's own suggestions, which the scanner can only record as CORRECTED_BY_SEARCH. Measured as "first suggestion = card kept": 46/92. Real misses: Pokémon new set Pitch Black read as Phantasmal Flames (`PFL`, `/094` for `PBL`, `/084`; 31 of 60 had only the set total wrong) so a different Pokémon with the same number was suggested despite a 0.99 name read (25); digital TCG Pocket rows offered for physical cards (latent, 19); One Piece CardTrader listing 0.02 above the Punk Records row of the same card (12). Cards confirmed from a reference printing (74) were never linked back (no `provider_catalogue_mappings`). Catalogue number lookup did not match `050/084` to `050/84`.
- **Change (`recognition_engine.py`, `reference_library.py`, `reference_applicability.py`, `recognition.py`, `scanner-flow.js`):** name gate (name read ≥ 0.90 and similarity < 0.50 → `name mismatch`, same script only, containment agrees); set-total-only number mismatch with an agreeing name stays for review (`set_total_conflict`, OCR conflict, never exact; fingerprint 0.75); `HUMAN_SELECTED_REFERENCE` profile link read as the card's provider identity (not exact-print evidence); padding-free catalogue number key; Pocket excluded from the reference lookup and visual hints; marketplace twin within 0.05 listed after the card-list row, language then base-art tie order; one shared `candidate_display_order`; abandoned scans closed after 2 min (was 5) and also when the seller views scans; scanner stops re-requesting failed pictures every redraw (501 requests in 3.5 min seen) and notes "chosen from scan suggestions / search" in feedback.
- **Expected:** replay of the 245 finished scans with stored evidence, no AI calls (`backend/scripts/recognition_replay.py`): 46/92 → **86/92** answered scans suggest the kept card (Pokémon 28 → 57 of 60, One Piece 18 → 29 of 32), no answered scan worse. Decisions stay review-only.
- **Speed:** 90% is the AI reading (p50 15.8 s of 17.6 s; ~930 output tokens). Not changed; benchmark `REASONING_EFFORT=low` and a shorter reading on the 17d route.
- **"5 at a time":** the per-seller cap U = 4 derived from the pool (12 → budget 9, 2 connections per photo); observed max 4 in flight, no 429s. Owner's choice: `TCG_RECOGNITION_DB_CONNECTIONS_PER_SCAN=1`, `_PER_USER_MAX_IN_FLIGHT=6`, `_CLIENT_CONCURRENCY=6` gives 6 at once without touching the pool (check the OpenAI rate limit first).
- **Stuck scans:** the two OBSERVING runs were cut off at 21:58:05 UTC (Railway "connection closed unexpectedly"); they close when that seller next opens their scans.
- **Tests:** `tests/test_recognition_scan_accuracy_20261203.py`; `test_recognition_storage_reference.py` (a different-name card is now rejected, not just ranked lower); `test_recovery_fail_fast.py` (2 minutes). Doc: [docs/RECOGNITION_SCAN_ACCURACY_20261203.md](docs/RECOGNITION_SCAN_ACCURACY_20261203.md).
- **Not done (owner):** merge; the three Railway variables above; benchmark of the faster AI settings.

## 2 December 2026 — Marketing specialist writes: tcg_api already has the column grants (no migration; guard tests corrected)

- **Suspected:** `marketing_specialist_api.py` inserts into `tcg.marketing_specialist_jobs`/`_runs` and updates `_runs`, and `has_table_privilege('tcg_api', ..., 'INSERT')` is false for both, so they were listed as `KNOWN_UNFIXED` in `tests/test_inserts_match_grants.py`.
- **Finding (read-only production check, 2 Dec, `has_column_privilege`/`pg_policies`/`relacl`):** not a bug. Migration `20261004133308_marketing_specialists_v1` (applied 4 Oct) grants INSERT and UPDATE on named columns only, and `has_table_privilege` is false for a column-level grant. Production has exactly those grants: jobs INSERT `id, revision, created_by, input, input_sha256`, no UPDATE; runs INSERT `job_id, revision, stage, created_by, input, input_sha256, prompt_version, prompt_sha256, model` and UPDATE `state, output, output_sha256, usage, finished_at`; SELECT on all columns. The app's two inserts and two updates name only those columns. Policies match the migration (actor = `tcg.current_user_id()` and `tcg.is_platform_admin()`; inserts only `RUNNING`); RLS forced; immutability trigger present; both tables 0 rows. The newer `test_app_writes_match_grants.py` (#1222) already recorded them as `icol`/`ucol`.
- **Change (tests only, no migration, no app code, no flag):** `test_inserts_match_grants.py`: the two tables leave the no-INSERT list (now 20 tables, cross-checked against `tests/fixtures/tcg_api_production_grants.json`); `KNOWN_UNFIXED` is empty. `test_app_writes_match_grants.py`: new check that every app UPDATE of `marketing_specialist_runs` sets only the five granted columns and nothing updates `marketing_specialist_jobs`, both checked against the migration's grant statements. New `tests/marketing_specialist_grants_postgres.py` (workflow `marketing-specialist-grants.yml`): applies the canonical migration as a non-superuser owner, asserts the resulting column privileges equal the production read-back, then runs the real `PostgresStore` as `tcg_api` (NOINHERIT, NOBYPASSRLS): create, replay, claim, replay, finish, late result, five-minute UNKNOWN recovery, attention items; refused: ungranted columns (`created_at`, `state`, `id`, `started_at`), any jobs UPDATE, runs `started_at`/`created_by`/`stage` UPDATE, DELETE, TRUNCATE, forged actor, other founder (0 rows), non-admin, no user, terminal rewrite (trigger); a refusal rolls back the transaction. With the column grants removed, the store's create fails with 42501, so the test catches the suspected failure mode.
- **Not done:** merge (owner's yes). Nothing to apply in production.
## 2 December 2026 — Confirmed scan photos kept privately so scanning can be measured and tuned (branch, not merged; migration NOT applied)

- **Owner decision (2 Dec):** "Yes, keep them" (keep confirmed scan photos privately so scanning can be measured and tuned).
- **Problem:** card scans stored only `source_image_sha256`, so the founder benchmark (#1223) could use only scans whose photo had also been saved as an inventory photo. Live: 148 scans, 16 feedback rows, 0 usable candidates.
- **Change:** after a card or sealed scan answers (not failed, not a book, not a replay), a FastAPI background task stores the photo in the existing private Supabase Storage bucket at `<prefix>/scan-photos/<owner id>/<run id>.<ext>` (`S3ObjectStorage.put_scan_photo`, read back and SHA-256 verified, `no-store`, never signed) and writes one row to the new `tcg.recognition_scan_photos` as the seller (`recognition_scan_photos.py`). Best effort: a failure logs `SCAN_PHOTO_KEEP_FAILED code=...` (scan id only, never the photo, key or a link) and the scan is unaffected; an upload whose row cannot be written is removed again.
- **Retention:** hourly cleanup (`run_scan_photo_cleanup_loop`, started with the other hourly jobs, runs as the maintenance actor). Kept while the latest feedback is CONFIRMED_TOP / CORRECTED_TO_CANDIDATE / CORRECTED_BY_SEARCH; deleted when the latest feedback is REJECTED_ALL, when 30 days pass without a confirmation, or when the owner account is inactive. Mark row (reason re-checked under a row lock), delete object, record removal; each step idempotent, a failed removal is retried. Rows are never deleted; a trigger copies every insert/update to `tcg.audit_events` (as order labels do). Switches, both default on: `TCG_SCAN_PHOTO_KEEP_ENABLED`, `TCG_SCAN_PHOTO_CLEANUP_ENABLED`.
- **Benchmark:** `candidates` and `run` accept a scan with a kept photo (not marked deleted) as well as a saved inventory photo; the kept photo is read server-side as bytes from private storage (no link made) and preferred. All existing safety rules unchanged.
- **Never public:** `signed_media_url` refuses the prefix; a test fails if any listing, Shopify, eBay or page code mentions the table, prefix or read function. Listings keep using stock images only.
- **Migration `20261202233000_recognition_scan_photos.sql` (additive, not applied):** the table (RLS; `tcg_api` SELECT and INSERT only, own owner accounts; guard trigger: the scan's own owner and hash, deletion markers set once), audit trigger, and three SECURITY DEFINER cleanup functions that require a platform admin (`recognition_scan_photos_due`, `retire_recognition_scan_photo`, `recognition_scan_photo_object_removed`). Grants fixture gains `tcg.recognition_scan_photos: s i`.
- **Seller wording (Scan page):** "Confirmed scan photos are kept privately to improve scanning; unconfirmed ones are deleted after 30 days."
- **Tests:** `tests/test_recognition_scan_photos.py` (fake storage and database: storage keys and verification, idempotent retry, upload/record failures never raise and log codes only, only answered card scans queued after the answer, cleanup reasons, re-check, retry, switches, never-public, migration rules), new kept-photo cases in `tests/test_recognition_benchmark_api.py`, `tests/recognition_scan_photos_postgres.py` (CI workflow `recognition-scan-photos.yml`; not run locally, no PostgreSQL on the laptop).
- **Not done (owner's yes / lead):** apply the migration (until then keeping fails safely with `RECORD_...`, the cleanup logs a failure hourly, and the benchmark routes error because the candidate query names the new table); refresh the grants fixture after applying. **Not verified:** the PostgreSQL test (CI only), uploads against the real bucket. Runbook: [docs/RECOGNITION_VISION_BENCHMARK_ROUTE.md](docs/RECOGNITION_VISION_BENCHMARK_ROUTE.md).

## 2 December 2026 — Task 17d: scan-vision benchmark routes on real confirmed scans (branch, not merged)

- **Why:** the 17c harness needs the AI provider key and real card photos, which exist only in the production service, so the faster settings could not be measured.
- **Change (`recognition_benchmark_api.py`, platform admin only):** `GET /api/v1/recognition/benchmark/candidates?limit=N` (seller-confirmed scans with a stored photo, newest first, count per game; ids and card identity only), `GET .../profiles` (named settings sets, what each changes, live settings), `POST .../run` with `{"confirm":"RUN_VISION_BENCHMARK","profile":"...","overrides":{...},"limit":N,"run_ids":[...]}` (at most 20 photos; per-photo and total accuracy, timing, tokens, settings and model used). The scoring core moved to `recognition_vision_benchmark.py` and the command-line harness imports it (no behaviour change).
- **Ground truth and photos:** latest label CONFIRMED_TOP / CORRECTED_TO_CANDIDATE / CORRECTED_BY_SEARCH on a CARD product with a printed number. Card scans store only the photo's SHA-256; the photo is found as the seller's saved inventory photo (Shopify Files) with the same `content_sha256`. Scans whose photo was never saved are not candidates.
- **Safety:** confirm word, 20-photo cap, ~90 s budget (photos not started are listed and not charged), one run at a time (one API process), refused in CI and without a provider key, read-only snapshot, no write to recognition tables or settings; audit rows `RECOGNITION_VISION_BENCHMARK_STARTED` (before any paid call) and `_FINISHED` (totals) in `tcg.marketplace_audit_events`, owner = the founder owner running it, actor = the admin. (It first wrote to `tcg.audit_events`, which `tcg_api` may not insert into, so every run would have been refused in production.) Migration `20261202220000_marketplace_audit_recognition_benchmark.sql` adds entity type `RECOGNITION_BENCHMARK` to that table's check (additive; not applied; until applied the route refuses to run, nothing charged).
- **Tests:** `tests/test_recognition_benchmark_api.py` (fake database, photo fetcher and provider): non-admin refused, wrong confirm refused, limit capped, no recognition-table writes, concurrency refusal, time budget, candidate query conditions; `tests/test_recognition_vision_benchmark.py` unchanged and passing.
- **Not done (owner's yes):** apply the migration above before using the route.
- **Not verified:** the candidate query against the real schema and how many confirmed scans have a saved photo; real accuracy and timing per profile. Runbook: [docs/RECOGNITION_VISION_BENCHMARK_ROUTE.md](docs/RECOGNITION_VISION_BENCHMARK_ROUTE.md).

## 2 December 2026 — Japanese Pokemon prices refreshed daily; REFERENCE_PRICES no longer INCOMPLETE every hour (branch, not merged)

- **Problem 1:** every Japanese Pokemon price (9,636 cards in `tcg.reference_market_prices`, source TCGdex's Cardmarket pricing) was checked on Mon 30 Nov and expired on 1 Dec; none came back. English Pokemon looked fine only because its daily Cardmarket catalogue guide (`reference_catalogue_prices`) fills in; Japanese has no such guide.
- **Cause:** each TCGdex quote expires 24 h after it is checked, but the per-card queue in `warm_prices` (`PRICE_WARM_QUEUE_SQL`, parameter `$2`) still used the weekly Monday 03:00 slot. #1130 (28 Nov) made the REFERENCE_PRICES job daily but left this slot weekly, so a card checked on Monday was not asked for again until the next Monday. Seen in production: all priced Japanese rows checked 30 Nov 03:37-06:52 UTC, expiring 1 Dec; the latest runs report `checked: 0`.
- **Change:** the queue uses the daily 03:00 UK slot (`daily_slot`). About 37,000 free TCGdex card reads a day (English and Japanese) instead of a weekly sweep; the per-run limit (20,000) and the retry rules are unchanged.
- **Problem 2:** every REFERENCE_PRICES run since 27 Nov ended INCOMPLETE because the Pokemon CardTrader bridge counted Generations Radiant Collection (`g1:rc`), whose CardTrader export fails its identity check on every run, as a provider failure.
- **Change:** `KNOWN_INVALID_RELEASES` in `pokemon_cardtrader_market.py` records `g1:rc` once with its reason. When it fails validation it is reported under `known_invalid_releases` (with the reason seen on that run) and not counted in `provider_failures`; the bridge status is `COMPLETE_WITH_KNOWN_INVALID`. All Generations safety rules stay: `g1` stays in the failed sets, so no g1 bridge match is used and no g1 price is cleared or replaced. A provider outage on `g1:rc`, and any other release failing validation, still count and still make the run INCOMPLETE; other invalid releases now also report their reason (`invalid_release_reasons`). The bounded Generations fill (`pokemon_subset_price_refresh`) still stops on it. The bridge now names the cards in a cross-source conflict (`cross_source_conflict_ids`, up to 20).
- **Side effect:** a run that completes now runs once a day after 03:00 UK instead of retrying every hour; a full page (`more_due_at_start`) continues on the next 5-minute tick now that the run reports no failures.
- **Review changes (PR #1217):**
  - `g1:rc` is accepted only when it fails the exact expected check (`ValueError("Incomplete Radiant Collection identity export")`, constant `RADIANT_EXPORT_INCOMPLETE`). Any other error on it, or a changed message, counts as a provider failure and makes the run INCOMPLETE.
  - TCGdex 429 and 5xx (`reference_market.fetch_quotes`): up to 3 attempts per card. The wait honours Retry-After (seconds or HTTP date); without one it is 1 s, then 2 s. Waits are capped at 8 s, and a longer Retry-After is respected by not retrying (the card fails for this run and keeps its prior evidence). The wait happens outside the 6-request semaphore, so concurrency stays at 6 and the 40-card batch pacing is unchanged. The per-card time limit goes from 15 s to 45 s so three attempts and two waits fit. Other 4xx are not retried.
  - Card failures tolerated: the run completes when cards that still fail after retries are **under 1% of cards checked** and there was no provider outage (a batch that failed entirely sets `PROVIDER_UNAVAILABLE`). The first 50 failed card keys are listed in `failed_cards`, and `card_failures_within_tolerance` is set. Failed cards keep their prior evidence and are asked for again on the next run. 1% or more, or an outage, still makes the run INCOMPLETE. `due()` lets a full page with tolerated failures continue on the next tick.
  - Cut-off tests: 02:59 vs 03:01 UK in GMT and BST, and both 2026 clock-change days. On the autumn day the slots are 25 h apart, so a quote checked just after the previous slot can expire up to an hour before that day's run re-checks it.
- **Tests:** `tests/test_catalogue_maintenance.py`, `tests/test_pokemon_cardtrader_market.py`, `tests/test_generations_radiant_price_refresh.py`, `tests/test_tcgdex_rate_limits.py` (fake httpx transport), `tests/test_reference_run_tolerance.py`. Covered: known invalid recorded and not counted; a different failure on it, a new invalid release or a provider outage still fails the run; retries and caps; small vs large card failure counts; cut-off boundaries.
- **Not done / check after deploy:** the first run after deploy re-requests every card checked before today's 03:00 UK slot; Japanese prices should be back within that run (roughly an hour). The 117 English Generations cards have had no catalogue guide since 26 Oct because `g1:rc` fails; the reason CardTrader's Radiant Collection export fails is now in the report (`reason_seen`). The one cross-source conflict will be named in the first run's report.
## 2 December 2026 — Every app write checked against production grants; payout and refund row locks fixed (branch on top of #1219, not merged)

- **Guard:** `tests/test_app_writes_match_grants.py` reads every SQL string in `backend/app` and fails if an `insert into`, `update`, `delete from` or row lock (`FOR UPDATE`/`SHARE`, which needs UPDATE privilege) on a `tcg.`/`tcg_private.` table is not allowed for `tcg_api` by `tests/fixtures/tcg_api_production_grants.json` (production privileges, read 2 Dec 2026), or if the table is missing from that snapshot (the test's docstring has the read-only query to refresh it). Calls to the `tcg.record_*_audit` writers from #1219 are function calls, not table writes, and pass. The two marketing-specialist tables have column-level INSERT grants in production (checked 2 Dec with `has_column_privilege`); a check keeps the app's inserts to the granted columns.
- **Found and fixed (would be refused in production; never run yet):**
  - `select ... from tcg.owners ... for update` in the seller's **Request payout** (`finance.py`), payout approval (`stripe_connect.py`) and automatic payouts (`auto_payouts.py`): `tcg_api` may only SELECT `tcg.owners`. Now one shared transaction-scoped advisory lock, `finance.lock_owner_payout_balance` (key `owner-payout-balance:<owner>`), so the three still check one owner's balance one at a time.
  - `tcg.shopify_delivery_accounts ... for update` in Shopify refunds that return delivery money (`shopify_pipeline.py`): `tcg_api` has SELECT and INSERT only. Lock dropped; the order row the refund already locks serialises refunds for that order.
- **Tests:** the guard; `tests/test_stripe_connect.py` (approval takes the shared lock before reading the owner; all three callers use the same key). No migration, no flag.
- **Not done (owner's yes):** merge (after #1219).

## 2 December 2026 — App audit rows through narrow writers; payouts would have failed after Stripe paid (migration NOT applied)

- **Finding (read-only production check, 2 Dec):** `tcg_api` has no INSERT on `tcg.audit_events` (`has_table_privilege` false; only `postgres` and `tcg_auditor`; RLS forced). Four app paths inserted directly and would fail with 42501 inside their transaction: `shopify_pipeline._discard_one_orphan_draft` (`SHOPIFY_ORPHAN_DRAFT_DELETED`), `stripe_connect.approve_payout_request` (`STRIPE_PAYOUT_APPROVED`, also used by automatic payouts), `reject_stripe_payout` (`STRIPE_PAYOUT_REJECTED`) and `payout_execution.execute_payout` (`STRIPE_PAYOUT_TRANSFERRED`). The last one runs after the Stripe transfer, so the request would stay APPROVED with no PAYOUT ledger debit for money already sent.
- **Never ran in production:** 0 audit rows for all four actions, 0 payout requests, 0 payout executions, one test-mode connected account; no matching errors in Railway or Postgres logs. No money moved and no data needs correcting.
- **Why CI missed it:** `tests/payout_execution_postgres.py` and `auto_payouts_postgres.py` connect as the superuser, which needs no grant.
- **Change:** additive migration `20261202200000_app_audit_writers.sql` adds four SECURITY DEFINER functions, one fixed action/entity_type each, actor from `tcg.current_user_id()`. Payout writers require `tcg.is_platform_admin()`; approved/rejected also require the matching request status; transferred checks only that the request exists (it must not roll back a real transfer's ledger row). The orphan-draft writer reads the owner from the item and uses `tcg.shopify_publication_user_allowed`. Execute granted to `tcg_api` only. No table grant, policy or RLS change. The four call sites call these instead.
- **Tests:** new `tests/test_inserts_match_grants.py` fails when app SQL inserts into any of the 22 tables `tcg_api` cannot insert into (production list, 2 Dec); it flags all four old inserts. New `tests/app_audit_writers_postgres.py` (workflow `app-audit-writers.yml`) copies production's grants, forced RLS and non-superuser owner, and calls everything as `tcg_api`: direct insert refused, actor, fixed actions, wrong owner, inactive member, no user, non-admin, wrong status, unknown rows, rollback, execute ACLs, replay. The payout PostgreSQL tests now apply the migration and assert the transferred audit row.
- **Known, not fixed here:** `marketing_specialist_api.py` inserts into `marketing_specialist_jobs`/`_runs`, where `tcg_api` has SELECT only. The feature is off and both tables are empty. Listed as a known exception in the new test. *(Corrected later on 2 Dec: false positive. tcg_api has column-level INSERT/UPDATE grants there; see the entry above.)*
- **Pending:** owner approval to apply the migration (Supabase migration gate, `apply`). Deploy the code only after the migration is applied, or the four paths call a missing function.
## 2 December 2026 — eBay refunds recorded for sellers' cards; reconnect re-checks the postage price (PR open, not live)

- **Gap 1 (sellers' eBay refunds):** `refunds.py` only refunds the caller's own lines and nothing imported eBay refunds, so a refunded eBay sale of a seller's card would still have released 7 days after delivery unless someone acted on `EBAY_REFUND_NOT_RECORDED`. New `backend/app/ebay_refunds.py` reads eBay's refund fields from getOrder (existing scope) and records them for every card on the order, whoever owns it, from the order notification, the hourly fee pass and the daily re-read, with the `refunds.py`/Shopify conventions (refund event, `REFUND`, `SHIPPING_REFUND`, commission back, order status, eBay fee back). Before release the line releases only what is left; after release the refund comes off the seller's AVAILABLE balance and a negative balance is flagged (blocks payout). A refund eBay does not attribute on a several-card order, an unreadable amount or a refund still processing raises a critical `EBAY_REFUND_NEEDS_REVIEW` hold (same transaction); while it or `EBAY_REFUND_NOT_RECORDED` is open the order is not released and its owners are not paid out automatically. Founder route `POST /api/v1/finance/ebay/refunds/record-for-card`. Detail: `docs/EBAY_FEES_AND_CHANNEL_SYNC.md`. No migration.
- **Gap 2 (reconnect postage):** a reconnect kept READY without re-reading the postage policy. It now reads the chosen fulfilment policy and runs `_sync_drop_rate_postage` in verify-only mode (never writes to eBay); if the price cannot be confirmed the connection stays `CONNECTED` with `last_error_code=EBAY_POSTAGE_NOT_VERIFIED` (publishing needs READY) until Complete setup runs. Publishing stays paused; no flag changed.
- **Found on the way:** `.github/workflows/ebay-channel.yml` had invalid YAML (unquoted `: ` in its name), so GitHub never ran the eBay PostgreSQL suites on a pull request; fixed, and the latent test issues they exposed fixed (C4 passed a UUID as text; C6 now expects the cancellation to be recorded). `refunds.py`'s refund ledger insert gets explicit parameter casts (PostgreSQL 16 could not deduce `$7`).
- **Tests:** `tests/test_ebay_refunds.py` (32), `tests/ebay_refunds_postgres.py` (R1-R9), new cases in `tests/test_ebay_oauth_reconnect.py`; all four eBay channel suites and the Shopify order journey suite pass on a local PostgreSQL 16 (CI uses 17.6); full pytest 13,548 passed, 34 skipped.
- **Review fixes (2 Dec):** (1) postage inside a `refunds.py` refund event (card + postage in one amount) now counts against postage, so eBay's full refund cannot refund it again, and `refunds.py` no longer refunds postage already refunded as `SHIPPING_REFUND`; (2) if Drop Rate has recorded more for the order than eBay shows (founder put it on card A, eBay names card B) nothing more is written and the hold opens; (3) eBay documents `paymentSummary.refunds` as excluding line refunds, so when order and line totals are both non-zero and differ the named lines are recorded and the order is held (no more max of the two); (4) new refund watch reads each eBay order about daily until 90 days after release (unreleased: orders under 180 days), independent of the 30-day fee re-read, and the fee is recorded on part-refunded orders (fee pass records the fee before the refund); (5) every line's release lock is taken before a hold is decided; (6) any error in the reconnect postage check keeps the connection saved as `CONNECTED` + `EBAY_POSTAGE_NOT_VERIFIED`. New tests R10-R14 and unit cases.
- **Not covered:** refunds more than 90 days after a line's release (or on orders over 180 days old never released) are only seen by the notification path. A refunded card that was posted stays SOLD (eBay's order does not say whether it comes back). A full refund without a cancellation on a card not yet posted also stays SOLD.
- **Not done (owner's yes):** merge, deploy, live verification.
## 2 December 2026 — Collectr re-export: held slabs and sealed sets no longer "new"; cancel an unfinished import (PR open, not live; migration not applied)

- **Problem:** a Collectr re-export showed items already held as new: graded slabs and sealed sets imported earlier no longer matched their stored identity and would come back as new on every export. An unfinished import that had added draft copies could stay open indefinitely, blocking the next export, and could not be cancelled in the app.
- **Finding (code and made-up fixtures only; no production rows read):** four ways a held row's key differed from the new export row: (A) Collectr said Ungraded in an earlier export (grading company, grade); (B) older rows had no stored source identity and a confirmed catalogue match rewrote name/rarity/finish; (C) older records without the grade; (D) sealed sets were read as cards missing a number. The legacy baseline also kept one row per row number across all batches and dropped every row with a parse issue (so sealed rows never entered it). Which applies to an account is not known without its rows; a read-only check is in the doc.
- **Change:** baseline identity re-read from the stored Collectr row with today's parser (no stored row changed); a held ungraded card now exported graded (same card, set, number, name, rarity, finish, language) is matched by default and labelled "Probably the same card, now graded" with the alternative spelled out (sold the ungraded copy, bought this slab), and the row offers "Treat as a new copy" (`POST .../candidates/{id}/new-copy`: adds the paired units as new drafts, notes the held ungraded copy is no longer in Collectr; owner-scoped, version-checked, idempotent; open import, or the latest finished Collectr import while no newer one is open); two slabs competing for one freed raw unit: earlier file row wins, deterministic; legacy baseline per (batch, row), finished Collectr/legacy imports only, flagged rows kept; `collectr_product_type`: no number, no rarity, no grade = SEALED (never auto-created in the catalogue); `POST /api/v1/owner/imports/{id}/cancel` sets the import CANCELLED under the owner's import lock **before** withdrawing (so a racing confirm/skip cannot add drafts or finish it), refuses a finished import (withdraws nothing) or any draft that moved on (lists them), then withdraws drafts through the Withdraw button's path (nothing deleted); asking again finishes drafts left open; audited; Imports screen shows an unfinished import's age with Finish or Cancel.
- **Migration:** `20261202210000_import_batch_cancel_audit.sql` (additive audit trigger; not applied). Until applied, cancel answers 503 "not set up yet".
- **Tests:** `tests/test_collectr_snapshot.py`, `tests/test_owner_csv_imports.py` (slab held ungraded + export graded = 0 new, labelled probable match with the alternative; new-copy choice = 1 new unit, only paired units on an already-added row, refused when a later import is based on it, replay; PSA 9 + PSA 10 from one raw drop in file order; language never paired in a full preview; rewritten record = 0; sealed held = 0; new slab = 1; 1→2 = 1; 2 of 3 graded; different finish not paired; cancel closes the import before withdrawing, refused when finished first, confirm/skip refused after cancel, repeat cancel finishes open drafts, moved-on copy never withdrawn), `tests/owner_auto_import_postgres.py` (real PostgreSQL, CI only: cancel 503/404/409, drafts withdrawn not deleted, audited, twice = same, sold draft refused with list, cancel racing skip, interrupted cancel resumed; re-export on real legacy rows; new-copy choice creates one more draft), `tests/ui/owner-import-stale.cjs`.
- **Not done (owner's yes for each):** merge, apply the migration, preview the next export. A sealed set an earlier import skipped is not in the baseline and shows as new once. Details: [docs/COLLECTR_REEXPORT_IDENTITY_20261202.md](docs/COLLECTR_REEXPORT_IDENTITY_20261202.md).

## 2 December 2026 — Founder routes for the SEO re-sync and small-picture jobs (PR open, not live)

- **Why:** the SEO text re-sync (#1202) and the small listing picture backfill (#1203) existed only as command-line scripts that need the production database URL and Shopify credentials, which only the Railway service holds. The owner wants to run each step (dry run, a small first apply, the rest) as separate actions from the signed-in app, as with the eBay fee backfill.
- **Change:** `backend/app/shopify_one_off_jobs.py`, registered beside the other Shopify admin routers under `/api/v1/shopify`, `require_platform_admin_request` on the router (same dependency as the eBay fee backfill routes):
  - `GET /seo-resync/report?limit=&after=` (dry run; before/after SEO title and description, counts, read-only database snapshot) and `POST /seo-resync/apply` `{"confirm":"RESYNC_SEO_TEXT","product_ids":[...]}` (max 50), calling `resync_seo_text` with the script's pacing, retries, read-back check and stop-on-mismatch.
  - `GET /small-images/report?include_held=&after=` (the backfill's dry run incl. `ebay_listings_probably_showing_old_picture`, plus `product_ids_to_fix`/`product_ids_held`) and `POST /small-images/apply` `{"confirm":"ENLARGE_SMALL_IMAGES","product_ids":[...],"include_held":false}` (max 10), calling `run_backfill` as the script does.
  - Time budget: no new product (SEO, 45 s) or picture step (35 s) is started past the budget and no retry wait that would pass it is begun; a step already started is finished and verified. Responses give `remaining_product_ids` (apply) or `products_not_checked` + `resume_after` (report).
  - Audit: one `tcg.marketplace_audit_events` row per linked inventory item for every product an apply wrote or tried to write (`SHOPIFY_SEO_TEXT_RESYNCED` / `_RESYNC_UNVERIFIED`, `SHOPIFY_LISTING_IMAGE_ENLARGED` / `_ENLARGE_FAILED`; entity `LISTING` = the Shopify inventory link), as the founder, straight after that product. `tcg.audit_events` was not used: production grants `tcg_api` no INSERT on it (checked read-only 2 Dec); `marketplace_audit_events` allows owner-scoped inserts by the acting user. No migration.
  - `shopify_seo_resync.py` and `listing_image_backfill.py` gained optional `only_product_gids`/`product_ids`, `after`, `deadline` and an audit hook; defaults unchanged, so both scripts behave as before. Nothing runs automatically; no route changes title, handle, price, stock or publication.
- **Tests:** `tests/test_shopify_one_off_jobs.py` (32, reusing the jobs' Shopify and database fakes; non-admin refused on all four routes, wrong/missing confirmation, over-limit and unknown ids refused with nothing called, reports write nothing, apply touches only named products, read-back mismatch stops and lists what remains, time budget for report and apply incl. a retry wait past the deadline, write not read back in time, idempotent second apply, audit rows, production-like variables present). Full suite under the parity workflow's variables: 13540 passed, 34 skipped (88 s).
- **Review fix (1,000-row cap):** the backfill's live-listing read stopped at 1,000 rows with `after`/`product_ids` filtered afterwards in Python, so later products were unreachable; both now go into the SQL (bound parameters, keyset paging in 1,000-row reads, `collate "C"`), the report takes `limit` (default 200 products, max 1,000) and returns `next_after`, apply finds a named product anywhere, and the script (`--limit` now defaults to none) still covers every live product; the SEO candidate read has no cap, so it was left as is (6 new tests).
- **Not done (owner's yes for each):** merge and deploy; then per job, in order: report, small first apply, the rest; `include_held` only after the six pre-release pictures are checked. Runbooks: [docs/SHOPIFY_GOOGLE_SEO_TEXT.md](docs/SHOPIFY_GOOGLE_SEO_TEXT.md) and [docs/SMALL_LISTING_IMAGES_20261202.md](docs/SMALL_LISTING_IMAGES_20261202.md) ("From the signed-in app").
- **Found, not fixed here:** `shopify_pipeline.py`, `payout_execution.py` and `stripe_connect.py` insert into `tcg.audit_events` directly, which production would refuse for `tcg_api`; raised as a separate task.

## 2 December 2026 — Railway pre-deploy: tests run without production settings; parity check in CI

- **Problem:** Railway's pre-deploy (`python -m compileall -q backend && PYTHONPATH=backend pytest`, then the Stripe sandbox self-tests and the social market probe; 300 s limit) runs inside `drop-rate-api-live` with ~140 production variables set, including the database URL and Shopify, eBay, Stripe and OpenAI credentials. GitHub's checks run with none of them, with `requirements-dev.txt` and with git. A failed or timed-out pre-deploy leaves the previous version serving, so `/health/ready` stays 200 and nothing looks wrong. 20 deploys failed this way from 25 Oct to 2 Dec 2026 (two by the 300 s timeout); on 2 Dec #1208 (tests needing git) and #1209 (`TCG_RECOGNITION_MODEL` read by a test) did not reach production until #1211 and #1213. `tests/conftest.py` had removed four named variables, each added after an earlier failure.
- **Change:** `tests/conftest.py` removes every variable with a production prefix (`TCG_`, `DROP_RATE_`, `BASE44_`, `LOVABLE_`, `MARKET_API_`, `RAILWAY_`) from the pytest process before any test module is imported, and again per test; tests set what they need with `monkeypatch.setenv` (as they already must, since CI has none). Only the pytest process is affected; the API and the Stripe self-tests keep their settings. The run ends with "tests ran without production settings: N removed". `faulthandler_timeout = 120` prints the stack of any test stuck for 2 minutes. New workflow `railway-predeploy-parity.yml` runs Railway's exact command with only `requirements.txt`, no git, stand-in production variables and a 300 s limit.
- **Tests:** `tests/test_test_environment_is_clean.py`; 554 tests across today's areas pass locally with production-like variables set.
- **Not covered:** the Stripe sandbox self-tests and the social market probe need real keys and network, so the parity job does not run them. After any merge, still confirm the Railway deployment is SUCCESS, not only `/health/ready`.

## 2 December 2026 — Postage labels in the app through Shopify Shipping (built, OFF; migration not applied)

- **Owner decision (2 Dec):** build automatic labels now. A seller posting a sold card taps **Get label**; the app buys the Royal Mail label through Shopify Shipping and shows **Print label**. Reprinting never buys again. Founders get the same for cards Drop Rate posts, and a list of every label with its cost.
- **Built:** `backend/app/shipping_labels.py` (routes under `/api/v1/fulfilment`: get label, label status, label document, posting address; founder list, record cost, record void, close an unclear purchase), `owner-labels.js/.css`, `founder-labels.js`. Migration `20261202190000_shipping_label_purchases.sql`: purchase journal (RESERVED, SUBMITTED, PURCHASED, FAILED, UNKNOWN, VOIDED; one live row per Shopify fulfilment order and per parcel), seller posting address (owner-only, never in audit values), Drop Rate's label cost entries (append-only, reversed on void). Nothing is written to the sellers' ledger.
- **Shopify limits found (schema checked 2 Dec):** no rates or prices before purchase and no price on the label, so the service is asked for by exact code (Shopify refuses if not offered) and the founder records the real cost from the Shopify bill; no API to void, so the founder voids in Shopify admin and records it, checked against Shopify.
- **Switches:** `TCG_SHOPIFY_LABELS_ENABLED` (default false), daily caps, per-service cost estimates, split per sender (`TCG_SHOPIFY_LABEL_SPLIT_ENABLED`, default false). With the master switch off the "to ship" response and screens are unchanged (pinned against `main` in `tests/test_to_ship_label_coexistence.py`); with it on, Shopify lines get a separate `shopify_label` key and `label` keeps the eBay uploaded-label shape; the founder page makes one extra read that shows nothing.
- **Tests:** `tests/test_shipping_labels.py`, `tests/shipping_labels_postgres.py` (real database, fake Shopify, in `.github/workflows/shopify-order-journey.yml`), `tests/ui/owner-labels.cjs`, `tests/ui/founder-labels.cjs`. No live Shopify call.
- **Review fixes (2 Dec):** "Not bought" reads Shopify first and keeps any label Shopify has (Get label stays locked); a void counts only when Shopify shows the label `LABEL_VOIDED` (a cancelled fulfilment is not a void); Shopify's purchase id is kept on the row in any state; posting-address routes are behind the master switch and say "not set up yet" before the migration; Print label fetches nothing until `TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS` is set; package type stays `ENVELOPE` (the shipping profile has no package type). Shopify gives no price before or after purchase, so the per-service amounts are renamed estimates (`TCG_SHOPIFY_LABEL_TRACKED_ESTIMATE_MINOR` 500, `TCG_SHOPIFY_LABEL_SPECIAL_DELIVERY_ESTIMATE_MINOR` 1200); the daily label count (10) and spend (£50) caps are the hard limits. The Shopify field names the module uses are listed in the runbook for checking against Shopify's schema; they are unverified.
- **Not done (owner's yes for each):** merge, apply the migration, confirm Shopify Shipping terms and scopes, set Shopify's Royal Mail carrier and service codes, check the listed Shopify field names, set the label document host, one real label (check package type), one void (check Shopify shows `LABEL_VOIDED`). eBay orders stay on the manual route. Runbook: [docs/SHOPIFY_SHIPPING_LABELS_20261202.md](docs/SHOPIFY_SHIPPING_LABELS_20261202.md).

## 2 December 2026 — eBay reconnect keeps the chosen policies and never locks the setup screens (PR open, not live)

- **Problem (29 Nov):** after eBay revoked the seller authorisation and the owner reconnected, the app forgot its postage policy, showed "action required", and the screens for choosing a policy refused to load. It was repaired with a direct database update.
- **Cause:** the reconnect's first write blanked the three saved policy ids and the location. It then only picked a policy when the account had exactly one of that kind (the account has several, another tool made extras), so the status became `ACTION_REQUIRED`. The three setup routes used the same status check as publishing, so they could not open in that state.
- **Change (`ebay_oauth.py`, `ebay_seller_connection.py`):**
  - Reconnect chooses each policy and the location in this order: the saved one if eBay still lists it; else Drop Rate's own (by name; `drop-rate-london` for the location); else the only one; else none. It creates and changes nothing on eBay.
  - The first write keeps the stored choices (row locked while read and rewritten). A saved choice is erased only when eBay answered and no longer lists it; that erase is its own audited row change with `last_error_code=SAVED_SELECTION_NOT_LISTED_BY_EBAY`. If eBay fails to answer, nothing is erased and the status is `ACTION_REQUIRED` until confirmed.
  - `READY` is kept only when it was `READY` before, all four choices are unchanged, and eBay still confirms the order notification (read-only check). Otherwise the result is `CONNECTED` and "Complete setup" re-verifies, as before.
  - `/options`, `/complete-setup` and `/configuration` may read the connection while it is `ACTION_REQUIRED` (`allow_action_required=True`). Publish, withdraw, reprice, reconciliation and order handling still need `CONNECTED`/`READY`; a test fails if any other module opts in.
  - Reconnect writes now run in one transaction each, so the audit trail names the person and the reconnect attempt (it recorded `tcg_api` before).
- **Not changed:** no flag, no migration, no eBay policy; `TCG_EBAY_PUBLISH_ENABLED` untouched. Postage read-back in `_sync_drop_rate_postage` kept and now tested.
- **Tests:** `tests/test_ebay_oauth_reconnect.py` (44, in-memory fakes, no eBay call; 24 failed on `main` before the fix) and `tests/test_ebay_oauth_reconnect_postgres.py` (2, the real SQL against the real connection-table migration in disposable PostgreSQL; added to the CI eBay contract step).
- **To verify after deploy:** nothing to run by hand. The next real reconnect should leave Founder HQ showing the same policies and no "action required".
## 2 December 2026 — Price accuracy report: one read-only command (PR open, not yet run on production)

- **Why:** pricing changes had no common measure. The 28 Nov audit found Cardmarket products priced onto several cards, vintage versions sharing a price, a few very high One Piece prices and numbers that do not match their set; coverage of UK asking prices is thin.
- **Change:** `PYTHONPATH=backend python backend/scripts/price_accuracy_report.py --out-dir DIR` writes `PRICE_ACCURACY_<date>.md` and `.json` to a folder outside the repository (no default). Per game and language: coverage (the stored daily receipt recounted by `coverage_by_line`; the 19 s coverage query is not run again), freshness and expired prices, Cardmarket products shared by several cards, number prefix against set code, eBay against Cardmarket (within ±25% and ±50%, 20 largest disagreements), 20 highest prices per game. Ends with a fixed-seed hand-check sample (20 cards per game across four value bands, blank columns for the real Cardmarket and eBay UK price); `--score FILE.md` gives the share within ±25%.
- **Safety:** three bounded `SELECT`s, each in its own `READ ONLY` transaction with a 20 s statement timeout, primary-key batches, no temporary table, no write. Stops if PostgreSQL does not confirm read-only, and if row security hides the cards or the prices. No migration, no flag, no price, value or rule changed.
- **No `price-check` tool existed** in the repository, so this is a new command beside the coverage receipt.
- **Tests:** `tests/test_price_accuracy.py` (96: each check, a parallel, promo and 1st Edition on a base card's product flagged, one printing in two languages and normal/foil fields kept out of the headline, a non-English eBay comparison flagged, output folder refused inside the work tree, not-measured never zero, each asking rule, sample fixed by seed, scoring, example file); `tests/price_accuracy_postgres.py` on real PostgreSQL through the real migrations (read-only enforced, timeout cancels, row security, batches, report equals the pure calculation, current asking averages equal the app's SQL, every table unchanged afterwards); workflow `price-accuracy.yml`.
- **Review fixes (2 Dec):** shared Cardmarket products are split into different printings (the problem; the only kind in the headline), one printing in several languages (expected: the guide is all-language) and normal/foil fields (expected). eBay against Cardmarket marks a non-English card on the all-language guide as not like for like and leaves it out of the headline shares. Headline keys renamed: `cardmarket_products_on_different_printings`, `cards_on_a_wrongly_shared_cardmarket_product`, `ebay_and_cardmarket_both_other_language_on_all_language_guide`.
- **Not done:** the first run against production (owner's local session; watch its duration, it is untimed there). A production report must not be committed: the repository is public; the command refuses a folder inside the git work tree unless git ignores the files, and `.gitignore` excludes `PRICE_ACCURACY_2*` anywhere and `price-accuracy-reports/`; only the fixture example `docs/PRICE_ACCURACY_EXAMPLE.*` is committed. Runbook: [docs/PRICE_ACCURACY_REPORT.md](docs/PRICE_ACCURACY_REPORT.md).
## 2 December 2026 — Task 17c: scan speed made tunable and measurable (branch, not merged)

- **Problem (measured 29 Nov and 2 Dec):** a scan takes about 20 s, 15–16.5 s of it the AI vision reading; two photos are read at a time, so 4 cards take ~45 s and 10 cards ~100 s. Goal: a clear card under 8 s, 10 cards under 30 s once vision settings are tuned.
- **Change (defaults = today's behaviour):** vision image detail, output tokens and reasoning effort are settings (reasoning sent only to models that take it; a refused value falls back once to today's request and stops being sent); optional faster first-pass model, used only when its reading is sure by the existing cut-offs (off by default); each run records the vision settings and model in `provider_evidence->'vision_telemetry'->'settings'`. Measuring harness `backend/scripts/recognition_vision_benchmark.py` (refuses without `--call-provider`, always refuses in CI; `--replay` for tests).
- **Quick match:** `POST /recognition/quick-match` offers a reference-picture suggestion before the AI reading only when approved artwork matches at ≥ 0.94 and every other printing is ≥ 0.10 behind. The scanner shows it as "checking", nothing can be added from it, and a disagreeing full reading replaces it and says so. Decision rules and exact gates are unchanged (tested: same run with and without a quick match).
- **Fewer calls and connections:** TCGdex finish lookups run together and successful answers are cached an hour (6 → 2 calls, same evidence); per-scan cap on reference-picture downloads (default 24 = previous maximum); one scan holds at most 2 pooled connections (was up to 4); per-seller cap derived from the pool (429, nothing read or charged; the scanner waits and resends).
- **Paying once:** new photos no longer send `force_refresh: true` (scanner and old batch capture); only "Retry this photo" does. The scanner's reading limit comes from `/recognition/status` `scan_settings` (default 2). Counter: "N reading · N to check · N ready" in every mode.
- **Settings:** `TCG_RECOGNITION_IMAGE_DETAIL`, `_MAX_OUTPUT_TOKENS`, `_REASONING_EFFORT`, `_FAST_MODEL`, `_FAST_MODEL_TIMEOUT_SECONDS`, `_CLIENT_CONCURRENCY`, `_PER_USER_MAX_IN_FLIGHT`, `_DB_CONNECTIONS_PER_SCAN`, `_REFERENCE_DOWNLOADS_PER_SCAN`, `_QUICK_MATCH_ENABLED` (all `TCG_RECOGNITION_*`). No migration.
- **Tests:** `tests/test_recognition_scan_speed.py`, `tests/test_recognition_vision_benchmark.py`, `tests/ui/scanner-speed.cjs`; updated `test_recognition_vision_transport.py`, `test_recognition_engine.py`, `test_owner_portal_shell.py`, `tests/ui/scanner-errors.cjs`, `tests/ui/scan-photo-handoff.py`.
- **Review fixes (PR #1209, 2 Dec):** quick match now checks sign-in, body size (413 before reading), a per-seller slot and the seller account before reading or scoring the photo, and is labelled a "quick guess" (its runner-up check only sees the latest 10,000 fingerprints). Scan connections derived from the pool: reserve R = max(2, ceil(P/4)), all scans together ≤ S = P − R (process-wide gate), a photo and its quick match ≤ 2 together, per seller min(4, max(2, S//2)): pool 5 → budget 3, 2 per seller (as `main`); pool 12 → budget 9, 4 per seller; recorded in `provider_evidence->'scan_capacity'`. Production is one process. Reasoning fallback only when the 400 names the reasoning parameter. Fast first pass (still off) also needs a sure set, rarity, art treatment and finish, and always sends graded slabs, non-English cards and possible parallels/alt arts/promos to the main model. TCGdex empty answers kept 5 minutes. Picture downloads likeliest first; skipped ones named in telemetry. Scanner: 429 waiting is off the 70 s clock, a FAILED earlier run of the same photo is read again once automatically, queued photos shown as "N waiting".
- **Not done (owner's session, each with a yes):** merge and deploy; raise `TCG_DB_POOL_MAX` to ~12, then `TCG_RECOGNITION_CLIENT_CONCURRENCY` to 4; run the harness on a fixed photo set per profile; choose settings; phone test. Speed and accuracy of any setting are unproven until then. Notes: [docs/RECOGNITION_SCAN_SPEED.md](docs/RECOGNITION_SCAN_SPEED.md).

## 2 December 2026 — Listing pictures under 500x500 enlarged for Google (PR open, not live)

- **Problem:** Google rejects product images under 500x500 from 31 Jan 2027. 25 live Dragon Ball Super listings were smaller (Shopify readback): BT13 251x350, BT18 313x437, BT20/23/24 ~470x656 (CardTrader's own originals), six pre-release cards 260x364 (Bandai). No free source we use has them at 500px.
- **Owner decision (2 Dec):** fix them all. One Piece "SAMPLE" watermark left for later (findings in the doc: Bandai and CardTrader One Piece pictures are both stamped).
- **Change:** `listing_image_size.py` enlarges the same exact-printing picture to 500px on the short side (at most 2x, no other change; provenance note and hash recorded). Sell-time `stock_listing_image` does this before upload. Dry-run-first backfill `backend/scripts/fix_small_listing_images.py` swaps only the small main stock picture on live products, verifies the readback, keeps the old row (REJECTED/REVOKED with reason) and re-runs the #1162 Google rule. Slabs, real photos, multi-picture products, price, stock, title and publication untouched. Pre-release pictures held until a person checks them (`--include-held`).
- **Review fixes (2 Dec):** Sell holds a pooled DB connection inside the publish transaction (the new stock-picture row is uncommitted), so it cannot be released; instead no download when the size is already known 500px+ (process memo, reference-picture cache, or a 64 KB header read, 2 s), and the whole enlargement attempt is capped at 6 s (was up to 15 s + 45 s). Any failure (time limit, download, upload, fileCreate, Shopify unable to process the enlarged copy) falls back to the original picture via `create_file_from_url` as before and notes `ENLARGE_PENDING_V1: <reason>` on the row; a listing never loses its picture to this change. Upload names carry the source hash and size, and a READY file from an interrupted attempt is reused (Sell and backfill), so retries leave no duplicate files. Backfill report lists live eBay listings per product (read-only, `ebay_listings_probably_showing_old_picture`); eBay is never called and refreshing those is a separate owner decision, not built.
- **Tests:** `test_listing_image_size.py` (incl. reuse match rules, header probe, cache), `test_listing_image_backfill.py` (happy path, dry run, source unavailable, too small, wrong printing/language/owner, slab, own photo, held, idempotent, partial failure + resume, small Shopify file, stale row, shared printing, eBay report, Sell-fallback marker, unrecorded upload reused), `test_stock_listing_image.py` (no download when big, each fallback point, slow source within budget, later FAILED enlarged copy, retry reuses upload).
- **Not done:** merge, deploy; then three separate owner yeses: dry run, `--apply` after reading it, `--include-held` after a person checks the six held pictures. eBay refresh not built. Find-by-filename in Shopify Files is untested against live Shopify. Runbook: [docs/SMALL_LISTING_IMAGES_20261202.md](docs/SMALL_LISTING_IMAGES_20261202.md).
## 2 December 2026 — Google Shopping text: richer SEO title/description, set → series, SEO-only re-sync (PR open, not live)

- **Problem:** Google approved the Merchant Center account (2 Dec) but cards do not rank; the "Update descriptions for Trading Cards" report flags 1,104 of ~1,473 entries (491 products × 3 feeds) as missing Game and Series. The SEO title/description were short ("Tyranitar ex | 211/197 | Obsidian Flames | EN | Drop Rate").
- **Change:** `seo_title` stays within **70** characters (Shopify page title; Google search cuts at ~70; publishing reads it back exactly). Card name and number always, then game, grade (slabs), language, set, series, rarity, condition only while they fit; parts are dropped whole, and a word is cut only if the name alone is over 70. `seo_description` (320, Shopify's limit) carries the full wording: game, series, set, number, rarity (One Piece codes spelled out), finish, language, condition/grade. Placeholders and "Normal" finish are omitted. Product title, handle, body HTML, tags and metafields are unchanged.
- **Unverified:** whether the Google & YouTube channel sends the SEO title or the product title to Merchant Center (Shopify's docs do not say); check after the canary.
- **Read-back:** unchanged; it already ignores only surrounding/repeated spaces. Shopify's docs (SEOInput) describe no other normalisation, so it was not loosened.
- **Series:** `backend/app/tcg_series.py`, fixed tables checked against `tcg.reference_sets` (TCGdex Pokémon ids, Bandai One Piece codes) and the game for Dragon Ball (Masters / Fusion World). Unmapped sets get no series; nothing is guessed.
- **Not added:** Google GTIN/MPN metafields; Shopify's docs could not confirm them.
- **Live listings:** `backend/scripts/resync_shopify_seo_text.py` (dry run unless `--apply`, read-only database session) changes only `seo` on PUBLISHED non-test products, checks the live product first, skips matching ones, reads back and stops on any mismatch. Pauses `--pause` s (0.5) between products; retries 429/5xx/timeouts and GraphQL `THROTTLED` (HTTP 200; `shopify_client.py` now marks it retryable with the wait Shopify's `throttleStatus` implies) up to `--max-retries` (3) with capped backoff; three products in a row with errors stop the run. Runbook: [docs/SHOPIFY_GOOGLE_SEO_TEXT.md](docs/SHOPIFY_GOOGLE_SEO_TEXT.md).
- **Tests:** `tests/test_shopify_google_seo_text.py` (real examples, long names, Japanese, graded, sealed, unknown series, placeholders, limits, series mapping, verify, dry run, SEO-only writes, idempotency, pools, stale remote, throttled client with backoff/bounds, GraphQL THROTTLED retried/capped, stop rules); `tests/test_shopify_client_session.py` (THROTTLED reply shape); `tests/test_shopify_completeness.py` updated.
- **Not done:** merge and deploy (owner's yes). Each re-sync step needs its own owner yes: dry run, one-product canary, then all; then the Merchant Center check.
## 2 December 2026 — eBay fees on every sale; cross-channel stock sync proved (PR open, not merged, nothing live)

- **Owner requirement:** if a card sells on one channel it comes off the others, and we record where it sold and what the fees were.
- **eBay fee:** new `backend/app/ebay_fees.py` reads `totalMarketplaceFee` from eBay's `getOrder` (already-granted `sell.fulfillment` scope) and writes one `PLATFORM_FEE` row per sold line against the sale's own owner, order and order item. Once only (source key `ebay-fee:<order>:<line>`, per-order lock, fees confirmation). Fee not known yet: left for the hourly pass. **Off by default** (`TCG_EBAY_FEE_RECORDING_ENABLED`). Dry-run report `GET /api/v1/finance/ebay/fees/backfill-report`; owner-approved `POST .../backfill-apply`.
- **Not available without a new eBay consent:** the fee split (final value / per-order / regulatory) and separately billed fees (promoted listings, monthly listing fee): Sell Finances API, `sell.finances` scope, signed requests.
- **Fixed, failed on `main`:** (1) a cancelled Shopify order did not put a fee-priced card back on eBay, silently (`tcg.ebay_restore_ready` compared the listed price with store price x markup); price check moved to `restore_ebay_after_shopify_release`, migration `20261202120000_ebay_restore_fee_cover_price.sql` **not applied**. (2) The fee-confirmation lock in `finance.py` passed a UUID where text is required (`DataError`), so Shopify fees and the founder's manual eBay fee could never be confirmed; no seller sale had reached it yet.
- **Added:** founder alerts (category `CHANNEL`) when a sale could not be mirrored on the other channel or an eBay order arrives for a card already sold; closed when the re-sent webhook succeeds. Sale rows in the owner portal and founder finance say where the card sold and list postage, eBay fee, payment fee, commission and net.
- **Tests:** `tests/ebay_fee_recording_postgres.py`, `tests/cross_channel_sync_postgres.py` (real PostgreSQL, fake eBay and Shopify, new workflow `ebay-channel.yml`), `tests/test_ebay_fee_recording.py`.
- **Not done:** merge, migration, deploy, switching recording on, backfill of the existing eBay orders, live verification. Open owner decisions are listed in the PR. Details: [docs/EBAY_FEES_AND_CHANNEL_SYNC.md](docs/EBAY_FEES_AND_CHANNEL_SYNC.md).
- **Review fixes (same PR, 2 Dec):**
  - (A) Kept as is: per-order lock, unique `source_key` with `on conflict do nothing`, ALREADY_RECORDED; recording off by default.
  - (B) Refunded/cancelled orders blocked the hourly batch for ever. New table `tcg.ebay_fee_checks` remembers each check (reason, tries, next try: 1h, 2h, 4h, 8h, 16h, then 24h); never-checked orders (new sales) go first, then least recently checked; stops after 20 tries (no fee yet), 4 (needs a person) or 12 (eBay unreadable) and raises one `EBAY_FEE_NOT_RECORDED` founder alert. Before the migration is applied: newest orders first. Test: 30 stuck orders, a new sale still gets its fee (with and without the table).
  - (C) Refunds now give the eBay fee back once (`ebay-fee-reversal:<order item>`) on a full refund or cancellation: by what eBay kept when its refunded order shows a lower fee, otherwise in full with an `EBAY_FEE_REVERSED_IN_FULL` alert. Part refund: nothing changed, `EBAY_FEE_PARTIAL_REFUND` alert with the amounts. `refunds.py` keeps its bucket rule (the reversal goes in the same bucket as its refund row); the daily re-read uses PENDING before release, AVAILABLE after. `refunds.py` only refunds the founder's own lines and there is no eBay refund import for sellers' lines: the re-read raises a critical `EBAY_REFUND_NOT_RECORDED` alert when eBay shows a refund Drop Rate has not recorded (follow-up: an eBay refund import).
  - (D) A recorded fee is re-read once a day for 30 days: a changed figure adds an adjusting `PLATFORM_FEE` row (`ebay-fee-adjust:<order>:<line>:<n>`, original never edited) while unreleased; after release nothing is written and `EBAY_FEE_CHANGED_AFTER_RELEASE` is raised. Needs the new table. The recorded fee is `totalMarketplaceFee` only: promoted-listing and monthly listing fees are not in it (documented).
  - (E) eBay sales were never released (postage never confirmed). `sale_reconciliation.py` now confirms postage as nil for sellers' eBay lines too (Drop Rate pays the label; nothing deducted), exactly as for Shopify; Shopify checks unchanged; eBay fees are never sent to the Shopify fee import. Founder eBay lines keep the manual route, as on Shopify. Release still needs fee + postage + delivery + order PAID/PARTIALLY_REFUNDED.
  - (F) `tests/test_ebay_channel_schema_drift.py` fails if a stand-in table column differs from the migrations, a migration touching the eBay tables is not applied by `tests/ebay_channel_schema.py`, or a migration newer than the production snapshot changes a snapshot table.
  - **Migration (not applied):** `20261202170000_ebay_fee_checks.sql` (one new admin-only table, additive; rollback `drop table tcg.ebay_fee_checks`).
  - **Settings:** `TCG_EBAY_FEE_RECORDING_ENABLED` default off (no new settings; tries, back-off and the 30-day re-read are constants in `ebay_fees.py`).
  - **Tests:** `tests/ebay_fee_followups_postgres.py` (new, CI only), `tests/ebay_fee_recording_postgres.py` (updated, CI only), `tests/test_ebay_fee_recording.py`, `tests/test_ebay_channel_schema_drift.py`.
  - **With PR #1206:** #1206 records posted/delivered for eBay lines in `tcg.order_item_fulfilments` (`record_delivered`, ASSUMED after 5 days); this PR's postage confirmation makes those lines releasable. Once both are merged, #1206's `tests/order_labels_postgres.py` can drop its hand-written `order_item_reconciliations` insert (it does not call the postage job, so it should still pass as written; not run together).
  - **Owner steps after merge:** (1) apply `20261202120000_ebay_restore_fee_cover_price.sql` and `20261202170000_ebay_fee_checks.sql` through the migration gate; (2) run `GET /api/v1/finance/ebay/fees/backfill-report`; (3) review it; (4) `POST .../backfill-apply` for the approved orders; (5) switch `TCG_EBAY_FEE_RECORDING_ENABLED` on.
## 2 December 2026 — eBay orders: uploaded postage label, and eBay sales join the posting flow (branch, not merged; migration NOT applied)

- **Owner decision (2 Dec):** Royal Mail Click & Drop is not used. For an eBay order a founder buys the label in eBay Seller Hub and adds the file to the order line in the app; the seller prints it from their sold order, posts the card and taps "Mark as posted". eBay's own label-purchase API is limited release, so the app cannot buy the label itself yet.
- **Found (read-only, live):** the three eBay orders so far (all founder stock, PAID, SOLD, linked to their eBay order) had no posting record and could never get one: the seller list, the founder order list, the "posted" check, the posting-detect job and the delivery job each required a Shopify order line. Nothing started their delivery or 7-day clock.
- **Fixed:** eBay sales appear in the seller "to ship" list and Founder HQ "Orders & delivery", can be marked posted (seller or founder), are treated as delivered 5 days after posting (the app has no carrier feed for eBay labels) or when a founder marks delivery, and are then picked up by the unchanged 7-day release. Every Shopify check is unchanged.
- **Labels** (`backend/app/order_labels.py`, `static/order-labels.js`): founder-only upload (PDF, PNG or JPEG checked by content, 5 MB), replace keeps history, remove keeps the record; the seller sees "Label ready / Print label" or "Label on its way". The file is stored privately under `order-labels/`, is never given a signed link and is streamed only to the line's owner or a founder with `no-store`. A seller cannot open it after delivery. A warning (not a block) is shown when a card over £75 is not on Special Delivery.
- **Migration written, not applied:** `database/migrations/20261202180000_order_item_labels.sql` (new table `tcg.order_item_labels`, additive). Until it is applied eBay lines show "Label on its way" and "Add label" is hidden; nothing else depends on it.
- **eBay dispatch:** eBay's help pages say a label bought through eBay uploads tracking and marks the order dispatched automatically, so the app does not tell eBay anything and no setting was added. Not yet confirmed on a real UK order (see the PR).
- **Not done:** eBay fees and postage are not confirmed automatically for eBay sales (`sale_reconciliation.py` is Shopify-only), so the 7-day release waits for that; stored label files are never deleted (retention is an owner decision); printing a PDF label was not tried on a real phone.
- **Tests:** `tests/test_order_labels.py`, `tests/order_labels_postgres.py` (real PostgreSQL, API role), `tests/ui/order-labels.cjs`.

## 2 December 2026 — Plan 22 clean-up: Cloudflare code removed (app has been Supabase Storage only since 1 Dec 16:30 UTC)

- **Verified (1 Dec):** all 97,820 R2 objects (6.62 GB) are in Supabase Storage `drop-rate-private`, byte for byte, with no R2 writes after the switch. Pictures load through Supabase signed links on the owner's phone. Live Check has a read-only login for `private-media/` only (migration `20261201182902`).
- **Removed in this PR:** Cloudflare D1 schemas (`database/cloudflare_d1/`), Workers (`cloudflare/`), wrangler and D1 tools (`tools/d1_*`, `tools/artwork_shadow_worker_deploy.py`, `tools/cloudflare_full_exit_preflight.py`), the GitHub-OIDC `/api/v1/internal/d1-shadow/*` export routes, the inactive D1 finance, authorisation and OIDC shadow modules, the Cloudflare exit scripts, the plan 22 copy tool, 18 `d1-*`/Worker workflows (all already disabled on GitHub) and the Cloudflare/D1 docs. No migration, no data change; nothing live used these.
- **Kept:** `r2_*` module names and `TCG_R2_*` flags are legacy labels for the Supabase store. `tools/history-archive-verify/` (PGlite for CI) is unrelated and kept.
- **Owner to do:** cancel Cloudflare; remove the old `TCG_OBJECT_STORE_ENDPOINT/REGION/ACCESS_KEY_ID/SECRET_ACCESS_KEY` Railway variables and the Cloudflare GitHub secrets. Runbook: [docs/ops/PLAN22_SUPABASE_STORAGE_MOVE.md](docs/ops/PLAN22_SUPABASE_STORAGE_MOVE.md).

## 1 December 2026 — Plan 23 WP-B1: one eBay ledger, run slots shared by rule, receipts per line (PR open, not live)

- **Problem:** the 4,500-call eBay day ran out mid-afternoon (15:24 on 29 Nov, 17:01 on 30 Nov), cards were chosen by highest Cardmarket guide across four games together with no share per line, and three eBay callers (book listings, the market adapter, the provider probes) did not charge the daily ledger at all.
- **Owner decision A2 (1 Dec):** each quarter-hour run has 25 slots: stock (no cap), asked-for (900 calls held back until 20:00 UTC), lines with no Cardmarket price 15%, Pokémon 30%, One Piece and Dragon Ball 15%, Magic/Yu-Gi-Oh!/Lorcana/Riftbound 15%, leftover to Pokémon. A claim with nothing due passes its slots down.
- **Change:** `backend/app/ebay_budget.py` (pure: claims, slots, hold-back, pacing); `choose_targets` fills stock, asked-for (empty list behind `no_asked_for` until a later package), then each claim by guide value; `backend/app/ebay_call_ledger.py` charges one finished run row per call (`report.job`) for the callers that bypassed the ledger, and they make no call they cannot charge; `report.by_line` and the schedule log give targets, requests, searched, priced and insufficient per system code. The 4,500 ceiling, the trigger, the 500-call provider headroom and every matching rule are unchanged. No migration.
- **Measured (read-only, 1 Dec):** scheduled runs spent 3.6 to 3.9 calls per searched card; receipts were at most 8.8 KB of the 15.5 KB limit.
- **Tests:** `tests/test_ebay_budget.py`, `tests/test_ebay_call_ledger.py` (also fails on any new unreserved Browse caller), additions to `tests/test_reference_asking_schedule.py` and `tests/test_reference_asking_backfill.py`, and the real-PostgreSQL contract `tests/reference_asking_postgres.py` (side-caller row accepted by the trigger; refused when the day is spent).
- **Not yet done:** merge, deploy, first live day check (calls, searched and priced per line; stock searched not lower than before; allowance not exhausted before 20:00 UTC). Claims 3 and 6 have no candidate source yet, the asked-for list is a later package, and the book probe script makes no eBay call until it is given a database connection. Rules: [docs/REFERENCE_ASKING_BACKFILL.md](docs/REFERENCE_ASKING_BACKFILL.md) "Sharing the daily allowance".
## 1 December 2026 — Plan 23 WP-S: the scanner can find Magic, Yu-Gi-Oh! and Lorcana cards (PR open, not live)

- **Problem:** a Magic card scanned as "unsupported game"; the Magic, Yu-Gi-Oh! and Lorcana card lists (the storage-file catalogue) were never read by a scan; a card confirmed from those lists got no game profile row, so later scans could not see it; and the game list existed in four hand-written copies.
- **Change:** (1) `recognition_games.SYSTEM_BY_GAME` is the one game list: the vision schema, its `game` Literal, the prompt's game paragraph and the scanner's hand-entry list are generated from it, and Magic: The Gathering is added. (2) A fifth evidence lookup, `r2_reference_candidates`, reads the storage-file catalogue for the scanned game only: exact set code and number, or exact name, at most 50 rows, from the index already in memory (`Snapshot.lookup`, every statement pinned to an index). A cold or broken index gives no storage candidates and never fails the scan. (3) Pictures are compared for at most 8 of those candidates through the existing dHash path; `cards.scryfall.io` is the only host added (Magic only). No fingerprint index. (4) Storage-file printings are scored with `score_candidate` and keep its hard rejects (game, collector number, language), plus a set-code reject when a printed set code was read confidently. (5) The exact gate is the per-game setting `EXACT_ALLOWED`, on only for Pokémon and One Piece; every other game is NEEDS_REVIEW as before, and a storage-file printing is review-only in every game. (6) A printing with more than one finish returns `needs_choice: ["finish"]` with that printing's own finishes; the scanner asks and preselects nothing. (7) `r2_first_service.materialize` also ensures a NEEDS_REVIEW `tcg.catalogue_product_profiles` row. Engine version `v1.11.0` (new observation field `set_code`).
- **Games:** Magic: The Gathering, Yu-Gi-Oh! and Disney Lorcana only (`recognition_r2_reference.SCAN_SYSTEMS`). Riftbound is **not** included: its only source (Riftcodex) is deferred pending Riot's permission (`r2_first_sources.normalize_source` refuses it), so the storage catalogue holds no Riftbound cards. Riftbound scans behave as on `main`.
- **Migration written, NOT applied:** `20261201190000_plan23_storage_reference_profile.sql` adds one insert rule so a seller's confirmation can write that profile row (today only an admin may). The scan-correction record (`POST /recognition/runs/{id}/feedback`, `CORRECTED_BY_SEARCH`) is refused (422) for a card with no profile row, so **without the migration a storage suggestion could not be saved**.
- **Before the migration (production today):** each scan of these three games checks once whether the rule exists (`pg_policies`, cached 5 minutes, any error counts as "not yet"). It does not, so the scan offers **no** storage-catalogue suggestion and returns `storage_catalogue_notice`: "Card suggestions from the Magic, Yu-Gi-Oh! and Lorcana card lists are not available yet. Search for your card or add it the usual way." The scanner shows that line and drops any storage suggestion it is sent. Everything else (catalogue cards, search, hand entry from a slab label) works as on `main`. This applies to founders too.
- **After the migration:** within 5 minutes, without a redeploy, scans offer storage suggestions; confirming one creates the card, its link and a NEEDS_REVIEW profile row, and the save is recorded.
- **Off switch:** `TCG_STORAGE_CATALOGUE_SCAN_ENABLED` (default `true`). `false` makes every scan behave as before WP-S (no storage lookup, no notice). It is separate from `TCG_R2_FIRST_CATALOGUE_ENABLED`, which also runs catalogue browsing.
- **"Review only" means the seller reviews:** a storage suggestion is never EXACT_CANDIDATE and is never preselected; the seller picks it and its finish. Under £50 the seller's confirmation is enough to list (owner decision 28 Nov), except when the scan carries a printing-ambiguity flag: `STORAGE_REFERENCE_AMBIGUOUS_PRINTING` (two printings share the collector number) now joins `quick_sell.PRINTING_AMBIGUITY_FLAGS`, so those go to a founder check when `TCG_SELLER_LISTING_CHECK_ENABLED=true`. With that setting off (its default) every seller confirmation is auto-approved, as for all games.
- **Value:** cards from these games show **no collection value**. Cardmarket guides (`r2_first_cardmarket.py`) appear only on catalogue browse pages and are never Market Value, Store Price, portfolio totals or settlements; the scanner says "No verified GBP value is available…".
- **Vision prompt:** the answer schema gains `set_code`/`set_code_confidence` and the Magic game choice for every scan. `tests/test_recognition_vision_contract_existing_games.py` compares with `main`'s prompt and schema: only those fields and the supported-games paragraph change, and `set_code` cannot change a Pokémon, One Piece or Dragon Ball result. Not proven: whether the longer prompt changes what the model writes in other fields (needs a live photo evaluation).
- **Tests:** `tests/test_recognition_game_registry.py`, `tests/test_r2_reference_lookup.py`, `tests/test_recognition_storage_reference.py` (Pokémon and One Piece compared with a capture from unchanged `main`), `tests/test_recognition_magic_scan_end_to_end.py` (both migration states, the cache, the off switch, and the feedback endpoint refusing without a profile row), `tests/test_recognition_vision_contract_existing_games.py`, `tests/test_quick_sell.py`, `tests/test_scanner_storage_finish_choice.py`, `tests/ui/scanner-flow.cjs` (its feedback fake now refuses like the server), `tests/r2_first_postgres.py` (the insert rule and the capability check before and after the migration).
- **Not yet done:** owner's yes for the migration, merge, deploy, phone test. No measured accuracy for the new games exists yet, which is why exact matches stay off. Notes: [docs/RECOGNITION_STORAGE_CATALOGUE.md](docs/RECOGNITION_STORAGE_CATALOGUE.md).
## 1 December 2026 — Browse and owned SQL price only the page they return (branch, not merged)

- **Problem:** the live catalogue parity baselines took browse 36.8 s and owned 29.6 s at 20:03 UTC (12 s and 9 s on 29 Nov) against a 60 s case budget; the same SQL is the customer fallback under the 12 s request deadline.
- **Cause (read-only production inspection, 1 Dec ~20:10–20:40 UTC):** `product_query` built every catalogue entry (76,807 rows) with both price tables joined (`reference_market_prices` 60k rows, `reference_catalogue_prices` 28k, jsonb identity checks), then sorted and kept ten. No browse/owned sort or filter reads a price. `pg_stat_statements`: 140–178k buffer touches and ~34 MB temp per call for 10 rows. The growth is the host, not these tables: database 1,186 MB (361 MB on 30 Oct; new weight `r2_first_cardmarket_guides` 282 MB, `storage.objects` 239 MB, `audit_events` 202 MB) on 224 MB `shared_buffers`; the same cached 70k-row scan took 278 ms and 3,310 ms twenty minutes apart. No index helps (the sort spans two tables), so no migration.
- **Change:** `SOURCE_CTE` splits `entries` into `entry_identities` (identity/display/sort facts) and `entries` (those plus the same price joins and conditions, now outside the union and keyed by `source_kind`). Non-value pages choose their rows from `entry_identities`, then join `entries` by key, so only the page's rows are priced. Every price table has a primary key on the join columns (checked on production), so rows are identical. The R2 indexed reader adds `entry_identities` over its own shortlist; its price rules are unchanged. Value sorts, games, sets and every other `SOURCE_CTE` caller keep their output; only plans change.
- **2 Dec review fix:** `entry_identities` was referenced twice, so PostgreSQL materialised all ~77k identities before any filter: a one-set Pokémon page took ~690 ms against ~50 ms on main. It is now `not materialized`, and the selected rows are priced directly with the same price joins as `entries` (no join back on the md5 key). The R2 reader rewrites the page to price through its own shortlist `entries`, as before; a reference snapshot swaps the same price inputs for the page. Production, read-only, main vs fix, two runs each: newest 2,392/2,119 → 618/596 ms, Pokémon 1,317/1,279 → 305/308 ms, one set (sv05) 43/42 → 36/35 ms (first review: branch 905/855, 762/756, 681/691 ms). Digest over every returned column identical to main for newest, Pokémon, one set, value-sort set page and owned page. `tests/catalogue_price_after_page_postgres.py` updated (also checks the identity list is never a CTE scan; needs native PostgreSQL, runs in CI); catalogue/R2 unit tests pass apart from 11 Windows-only failures that also fail without this change.
- **Measured on production (read-only, founder account, parity page size, old and new back to back, digest over every returned column):** browse 18.5 s → 6.6 s, owned 19.8 s → 2.5 s, digests identical (`f6c9bf4f…`, `c253d7a5…`). Most of the remaining browse time is reading 70k cards on the degraded host (~60 µs per cached page).
- **Tests:** new `tests/catalogue_price_after_page_postgres.py` (in the catalogue R2 workflow): a frozen copy of the previous SQL against the new one on native PostgreSQL, two owners under RLS: whole `entries` relation (every column), games, sets and 43 page shapes (all sorts incl. value and shared prices, filters, text/number search, owned/not owned, offsets); price rows for every join rule; a newest page reads at most its own price rows. Mutation-checked (sealed timestamp, guide expiry, dropped page row all fail). `tests/test_catalogue_r2_cache.py` alias updated (`sm`). Existing native suites (`catalogue_r2_cache`, `catalogue_r2_live` incl. 70k fixture, `catalogue_r2_market`) and catalogue unit tests pass.
- **Not done:** merge, deploy (owner's yes), first hourly publication after deploy to confirm the parity baselines in Railway logs. **Separately recommended:** the database host is memory-starved; a compute upgrade or working-set review is an owner decision and would help every query. Noticed, not changed: the R2 shortlist's guide filter (`catalogue_r2_browse.py`) differs from `SOURCE_CTE` for `DROP_RATE_COMPUTED_MARKET_V1` and `CARDTRADER_EXPANSION_ASKING` rows (302 and 116 fresh on 1 Dec); worth checking whether R2 pages can show those.

## 1 December 2026 — Live catalogue publication stuck since 29 Nov: parity check out of time (branch, not merged)

- **Symptom:** every hourly run logged `CATALOGUE_R2_LIVE_PUBLICATION_TIMEOUT timeout_seconds=180`; the last publication was 29 Nov 23:09 UTC (generation 141831); from 30 Nov browse pages fell back to slow SQL (`r2_ready=False`) and Pokémon pages hit the 12 s request deadline (504).
- **Cause (Railway logs, read-only):** runs took ~100–150 s, never 180 s. A single read-only parity query gave up on its own: the value case's database baseline grew from 15 s (29 Nov) to 18–28 s (30 Nov) and over 30 s (1 Dec), and the case then re-ran the same database query under the job pool's 15 s limit. Browse (12–26 s) and owned (12–22 s) baselines also neared the fixed 30 s limit (17:40 run stopped in browse). Python 3.12 raises the same `TimeoutError` for both, so the loop reported the 180 s run limit.
- **Value case compared nothing:** both 29 Nov successes logged `CATALOGUE_R2_FILTERED_VALUE_FALLBACK type=ValueError` — the shortlist refuses an unfiltered value sort, so the "R2" side was PostgreSQL again. Production answers that page from PostgreSQL whatever is published.
- **Change:** `verify` decides first, with the same gates as `fetch`, whether the published set would serve the value page; if not it records `compared: false, reason: R2_NOT_USED_FOR_THIS_PAGE` and runs no query; if so it compares as before. Every other case is unchanged. Per-case budget `TCG_R2_LIVE_PARITY_CASE_SECONDS` (default 60, bounded 10–120); a case that runs out returns `PARITY_TIMEOUT` naming the case (fails closed, retried after an hour). The live publication gets its own 420 s budget (`R2_LIVE_PUBLICATION_TIMEOUT_SECONDS`; prices keep 180 s), and only that budget is logged as `..._PUBLICATION_TIMEOUT`; an inner timeout logs `..._PUBLICATION_FAILED type=TimeoutError`.
- **Tests:** `tests/test_catalogue_r2_live_parity.py` (value not re-run, real shortlist refusal, compared when served, value difference refuses, gates as `fetch`, browse/owned timeouts fail closed, budget on statement and client, setting bounds, source change); `tests/test_catalogue_publication_deadline.py` (inner timeout label, budgets, PARITY_TIMEOUT back-off, other statuses keep cadence); `tests/catalogue_r2_live_postgres.py` value assertion updated.
- **Magic prices (checked, separate):** Magic pages are served by the R2-first catalogue, not this publication. 146,339 Magic Cardmarket guides were current and matched the active manifest on 1 Dec (Magic republished 15:25 UTC, guides re-matched 15:31 UTC). Needs its own look.
- **Not done:** merge and deploy (owner's yes; check `tcg.catalogue_job_runs` for running jobs first), live verification of the first `PUBLISHED` run. The legacy browse/owned/value SQL themselves are still slow.

## 1 December 2026 — Plan 23 WP-A: coverage scoreboard for every product line (PR open, not live)

- **Problem:** the daily coverage receipt (`CATALOGUE_COVERAGE`) counted only the SQL reference cards. Magic, Yu-Gi-Oh! and Lorcana were reported as "pricing not imported, artwork not imported, not measured" although the daily Cardmarket guide job and Scryfall pictures have been live since 28 Nov; One Piece and Dragon Ball read as 0% because an all-language guide is not an exact price.
- **Owner decision A1 (1 Dec):** an all-language Cardmarket guide is shown labelled "all languages" and counted separately from exact prices.
- **Change:** `summary.by_line` lists every line and language with `stored`, `released`, `exact`, `guide`, `none`, `priced_at_100_minor_or_more` and `none_by_reason`: SQL reference lines, every active storage-file catalogue (Magic, Yu-Gi-Oh!, Lorcana, sports, figures) and registered games with no catalogue (Riftbound, all zero). Storage-file sources now report measured guide counts (one grouped read of `tcg.r2_first_cardmarket_guides`, same freshness rule as the catalogue page, matched to the current catalogue generation) and their picture source. The Magic "finish not priced" split is read from the catalogue file only when it is already in memory; otherwise it is reported as not measured. `COVERAGE_SQL` gains one output count (values of one pound or more). All earlier receipt blocks are unchanged. No migration, no schema change, no write.
- **Measured (read-only, 1 Dec):** the guide count takes about 3 s cold. The existing coverage query averages about 19 s and has reached 44 s against its 45 s limit; this change adds no join or scan to it, but the headroom was already thin.
- **Tests:** `tests/test_catalogue_coverage_by_line.py` (each tier and reason, earlier blocks compared with a capture from unchanged `main`, not-measured never zero, bad counts fail closed, reader off, finish-count failure, missing table), `tests/test_r2_first_catalogue.py` (finish counts), `tests/catalogue_maintenance_postgres.py` (real query: one-pound count, tiers add up).
- **Not yet done:** merge, deploy, live receipt check. The founder dashboard sentence "pricing and artwork feeds pending" is still shown and is a follow-up. Rules: [docs/PRICING_RULES.md](docs/PRICING_RULES.md) "Coverage tiers".

## 1 December 2026 — Plan 22: Cloudflare R2 removed; private bucket moves to Supabase Storage only (copy running, not switched)

- **Owner decision (1 Dec):** Cloudflare leaves the stack completely (no default or fallback). Everything in R2 moves to Supabase Storage, checked; Cloudflare stays paid until the switch is verified live.
- **Inventory (1 Dec, copy tool):** R2 bucket `drop-rate-private` held 97,303 objects / 6.60 GB: `private-media` 66,845 (5.81 GB), `catalogue-reference-inputs` 30,074 (668 MB), `reference-history` 338, `exports` 46; largest 26.6 MB. DB names 66,788 distinct picture keys, each equal to its SHA-256. Only `drop-rate-api-live` held R2 keys. Cloudflare also holds 7 small D1 shadow databases and the `drop-rate-artwork-shadow` Worker (copies of Supabase data). DNS is not on Cloudflare.
- **Change (PR #1194):** app storage reads only `TCG_SUPABASE_STORAGE_*` and accepts only the Supabase `/storage/v1/s3` endpoint; CSP uses its origin; signed links must stay under the S3 path; shared `s3_client_config()` (path-style, checksums only when required); history receipts record the origin; Drive transfer accepts pre-move manifests via `TCG_OBJECT_STORE_LEGACY_ORIGINS` and creates control records read-first (Supabase ignores If-None-Match). One-off `backend/scripts/copy_object_store_to_supabase.py` is the only code that reads R2 (probe, inventory, copy with read-back, full verify). Private bucket created by migration `20261201141304_plan22_private_storage_bucket` (200 MB objects, no storage policies, RLS on).
- **Live probe on Supabase (1 Dec):** missing-object codes, puts with app headers, SHA-256 read-back, prefix/StartAfter listing and signed-link download all PASS; If-None-Match NOT enforced (handled as above).
- **Not yet done:** full copy/verify, Railway variables, merge, delta copy, live checks, Cloudflare cancellation and clean-up PR; each production step needs the owner's yes. Runbook: [docs/ops/PLAN22_SUPABASE_STORAGE_MOVE.md](docs/ops/PLAN22_SUPABASE_STORAGE_MOVE.md).

## 30 November 2026 — Why founder and seller totals were low; two owner-approved fixes

- **Owner report (30 Nov):** totals on both accounts are lower than they should be. Founder home: £86.15 over 282 of 550 copies; seller: no value for 9 items.
- **Found (read-only):** founder copies by what the shared resolver gives them – 253 Cardmarket guide (£27.68, bulk commons at pennies, correct), 29 UK asking average (£58.47), **84 expired eBay sold values** (last known £384.92; eBay's sold feed stopped after 1 Nov, so rule 4 keeps them out), **184 with no current evidence** (store prices £1,065.85: Japanese One Piece without Cardmarket, English One Piece bases whose exact English Cardmarket product came through CardTrader and was reference-only, Japanese Pokémon, parallels, Dragon Ball). The asking job searched ~640 stock references in 4 days but produced an average for 34 (One Piece JP and Dragon Ball: 0). The stored inventory column (£613.75) is older evidence and is not what the home page shows.
- **Owner decisions (30 Nov):** (1) English One Piece base printings matched through CardTrader count as stock value, like the Japanese bridge; (2) expired values stay out of the total and are shown on a separate line; (3) the low asking yield is investigated as its own package after plan 20 WP-B.
- **Change:** `cardmarket_valuations.bandai_guide_values` accepts `CARDTRADER_ONE_PIECE_BLUEPRINT_ENGLISH_CARDMARKET_ID` for One Piece only; the existing base-printing gate (`provider_id == card number`, rarity finish) still excludes parallels, reprints and alternate arts; other bases (e.g. official base-with-parallel) stay reference only. New values appear after the next nightly Cardmarket values run (about +£86 founder from 82 copies, +£4 seller). `reference_totals` adds `out_of_date_count` and `out_of_date_last_known_minor`; `/owner/overview` returns them; the home page shows "Out of date: £X across N cards (last known)" under the market value, hidden when none.
- **Tests:** `tests/test_one_piece_cardtrader_stock_value.py` (base valued; parallel, reprint, Japanese copy, other basis, duplicate references, bad quote fields, wrong finish and Dragon Ball rejected); `tests/test_shared_owner_portfolio.py` (stale sums never in the total); `tests/ui/owner-overview-values.cjs` (line shown, hidden, singular).
- **Follow-up (#1192 had no effect on real cards):** the first live CARDMARKET_VALUES run after #1192 (17:51 UK) wrote no new English values. Real checklists list the base beside its parallels (`OP11-101`, `OP11-101_p1`) under one name and number, so every plain catalogue card had two candidates and stayed ambiguous; #1192's tests had the base alone. `_one_piece_base_beside_its_parallels` now takes the base when the only other candidates are its own `_pN`/`_rN` records from the same checklist and the base's quote carries the CardTrader English match; a second base, any other suffix, other match bases and other games stay ambiguous. Parallel-titled copies ("(Parallel)", "(Alternate Art)") and `_pN` variants never reach it. Checked on the real founder/seller references (read-only export, both code versions run locally): 46 catalogue cards / 77 copies gain £79.29; no parallel gains a value; no other value changes.

## 30 November 2026 — Founder home loads faster (plan 20 WP-A; continues plan 18 WP-E and plan 17 WP-B item 7)

- **Problem:** signed in as the founder (551 copies, 500 cards), the Seller Hub home showed "Loading your account…" for about 20 s; the seller (9 copies) took about 2 s. `/owner/overview` took 15.4 s and `/owner/insights` 9.9 s, and the page asks for both at once.
- **Cause (measured in production, read-only, 30 Nov 01:10 UK):** `REFERENCE_VALUES_SQL` evaluated `tcg.cardmarket_reference_current(evidence)` (a cache lookup with a jsonb containment test) for every stored snapshot below the DISTINCT ON sort: about 13,000 rows for the founder, 2.6 s per 100 cards (`pg_stat_statements`: mean 1.8 s, max 13.7 s per batch). Both endpoints ran the whole portfolio, so the work was done twice in parallel on the small pool.
- **Change 1:** the check now runs in an outer query on the rows DISTINCT ON kept. It is only an output column, so rows and values are unchanged: same 111 rows and 0 disagreements in one production snapshot, 0.24 s instead of 2.6 s per 100 cards.
- **Change 2:** `shared_owner_portfolio` (in `inventory_reference_values.py`): overview and insights requests for the same owner and signed-in user that arrive together share one computation. Each gets its own copy, a failed or cancelled computation makes the waiter compute on its own, and nothing is kept once it finishes, so the next load reads fresh values. `/inventory/intelligence` and `/founder/accounts` call `reference_portfolio` directly as before (they get change 1 only).
- **Not changed:** what any figure means, pool size, timeouts, indexes, `catalogue_browser.py`, `catalogue_coverage.py`.
- **Tests:** `tests/reference_values_sql_equivalence_postgres.py` (PGlite: new statement equals the previous one on deep history, an uncached latest guide behind a cached older one, sold and guide rows, a vetoed mapping, an empty card and future rows; fails if the check is dropped); `tests/test_shared_owner_portfolio.py` (once per load, separate copies, fresh next load, owner/user separation, failure, cancellation of either side).
- **Live after #1189 (30 Nov 07:41 UK):** founder home 7.5 s, 5.8 s, 4.9–11 s (was 13.9 s); overview and insights JSON identical shared vs alone; `/inventory/intelligence` and `/founder/accounts` agree (282 valued, £86.15). Per load, `ASKING_DISPLAY_SQL` then took 5.0 s (4 calls × 1.25 s) of ~5 s.
- **Part 2 (asking lookup order):** with the set groups and the asking row in one flat join, PostgreSQL estimated one page card, paired every printing group with every asking row of the same game and language (10,635 pairs, each re-reading the row's evidence) and matched the page's cards last (319,020 comparisons). `ASKING_DISPLAY_SQL` now materialises the groups, then each page card's own asking row by primary key, and checks the group count last; same rows in production (digest over all 275 founder keys). The rules are shared text (`_asking_groups_sql`, `_ASKING_IDENTITY_RULES`, `_asking_row_rules`); `asking_cache_join` output is byte-identical, so catalogue coverage and the backfill are unchanged; `MODEL_DISPLAY_SQL` still derives from it. Test: `tests/asking_display_sql_equivalence_postgres.py` (old vs new statement and UK/EU model in 16 page/clock cases; fails if the group rule is dropped).

## 30 November 2026 — "Worth grading" marker for raw stock (built, OFF; migration not applied)

- **Owner request (29 Nov):** the app should recognise raw cards worth grading before they sell cheaply. Owner decision on the data: "you should build on Ebay, and when there's no ebay you should build on cardmarket, none of these others". eBay's official API has asking prices only (its sold feed is closed to new users) and Cardmarket's daily file has no graded prices, so the owner chose eBay **asking** prices for graded copies, reduced by 15% before the sums.
- **Lookup** (`graded_asking.py`, `graded_asking_schedule.py`): for each raw Near Mint card in stock, one Browse search for PSA, then BGS and CGC only if a PSA listing matched. A listing counts only if its title states one tracked grader and grade (PSA 10, PSA 9, BGS 10, BGS 10 Black Label, CGC 10) and, with the grading words removed, passes the raw collector's exact-printing matcher. "PSA 10?", "candidate", two grades, other graders, 1st Edition/Shadowless/promo/parallel/alt art and other languages are rejected. One seller counts once; far-out prices are dropped; fewer than 5 sellers is thin, 1–2 is very low confidence.
- **Budget:** every call is reserved in `tcg.reference_asking_runs` before it is made, so the 4,500-call day is shared and unchanged. The job has its own allowance (`TCG_GRADING_DAILY_CALLS`, default 200) and runs ahead of the raw asking pass under the same lock. About 450 cards refresh in roughly a week.
- **Rule** (`grading_worth.py`): likely sale = asking × (1 − 15%); net = likely sale × (1 − 13% fees) − £38 grading; gain = net − raw value (shown Market Value, else Store Price). **Worth grading:** PSA 10 gain ≥ £40 and PSA 9 gain ≥ £0. **Only if flawless:** PSA 10 pays but a 9 loses or has no listings. **Not worth it** otherwise. Checks older than 14 days read "out of date". Candidates with look-alike versions carry "Check the printing". All numbers are settings (`TCG_GRADING_*`).
- **Where:** `GET /api/v1/owner/inventory/grading-candidates`; `grading_check` on collection rows (summary) and on the item page (grades, sellers, listings, assumptions); marker and panel in `grading-marker.js`. It only flags: no status, price or listing is changed.
- **Storage:** migration `20261130090000_graded_asking_checks.sql` (one current row per printing and language, RLS forced, admin writes). Asking evidence only; never Market Value, totals or sold observations.
- **Tests:** `test_graded_asking.py`, `test_grading_worth.py`, `test_graded_asking_schedule.py`, `tests/ui/grading-marker.cjs`.
- **To go live (owner approval for each):** apply the migration through the Supabase migration gate, then set `TCG_GRADING_CHECK_ENABLED=true` on `drop-rate-api-live`. Until then nothing is read, asked or shown.
- **Not done:** PSA population and gem rate (PSA's free API works by certificate, not by card); sold prices for slabs (no lawful source the owner accepts); a live run against eBay.

## 29 November 2026 — eBay prices cover eBay's fees; postage £2.90 buyer-paid

- **Owner decision (29 Nov):** every eBay listing is priced so the seller nets the Store Price after eBay's fees, and buyers pay £2.90 postage. Listing ~274 cards showed eBay charges business sellers without a Shop 30p per fixed-price listing, every month for Good 'Til Cancelled listings.
- **Price:** `_ebay_listing_price` solves `price − 11.25%·(price + postage) − per-order fee − listing fee ≥ Store Price` (Collectables 10.9% + regulatory 0.35%; per-order 30p up to a £10 order, 40p above; 30p listing fee), rounded up to the penny. All rates are settings (`TCG_EBAY_FEE_*`, `TCG_EBAY_PER_ORDER_FEE_*`, `TCG_EBAY_LISTING_FEE_MINOR`); `TCG_EBAY_FEE_COVER_ENABLED=false` restores the plain markup.
- **Postage:** complete-setup keeps the policy named "Drop Rate - Royal Mail Tracked 48" at `TCG_EBAY_STANDARD_SHIPPING_MINOR`, buyer-paid, verified by read-back; other policies are never touched.
- **Live listings:** `POST /api/v1/ebay/reprice` (platform admin, `limit` ≤ 50, `dry_run`) revises out-of-date live prices from the re-read eBay offer (eBay's quantity kept), records a price only after eBay confirms it, and audits `EBAY_PRICE_REVISED`. Price revisions add no listing fee.
- **Paused:** `TCG_EBAY_PUBLISH_ENABLED=false` since 29 Nov 18:51 (owner asked to stop new eBay listings); sale and withdrawal sync unaffected.

## 29 November 2026 — eBay moves from Marketplace Connect to the backend eBay channel (branch, not yet live)

- **Owner decisions (29 Nov):** list on eBay through the backend Sell API (`ebay_sales.py`), not Shopify Marketplace Connect, which could not set eBay's required trading-card "Card Condition" in bulk, defaulted these cards to "Everything Else" and left existing cards with free postage. Raw cards may use the same image as Shopify (copy photo first, else exact STOREFRONT_ALLOWED catalogue art) and seller-declared Near Mint; graded slabs keep real slab photos and VERIFIED_GRADED review.
- **Listing content:** word-boundary 80-character titles (name, number, set, game, language, variant, condition/grade); Drop Rate branded HTML description with a stock-image note when applicable and no internal Inventory ID; item specifics mapped to eBay values (Game, Language, Graded, Features).
- **Sell → eBay:** `POST /sell` lists on eBay after Shopify goes live when `TCG_EBAY_SELLER_SYNC_ENABLED`, `TCG_EBAY_PUBLISH_ENABLED` and `TCG_EBAY_SHARED_STORE_OWNER_ID` are set; an eBay refusal never undoes the Shopify sale (`ebay_status`). Publish errors now store eBay's numeric error IDs (e.g. `PUBLISH:400:25002`).
- **Not done:** switch-over (connector listing off, flags on), one-card live test, eBay order round trip; sealed products, extra graders and order polling remain unsupported.

## 28 November 2026 — Simple scan-to-sell, steps 2–4 built on branch (plan 15; not merged, owner asked to merge only when everything works)

- **Sell action** (`backend/app/quick_sell.py`): `POST /api/v1/owner/inventory/{id}/sell` saves price/condition/place, approves when allowed and publishes through `publish_inventory_to_shopify`, answering LIVE / QUEUED / CHECKING / SEND_TO_DROP_RATE / BLOCKED with plain reasons. `POST /{id}/stop-selling` reuses the Personal Collection route (takes the card off Shopify and eBay).
- **Identity rule:** live without a person only if already confirmed, confirmed by the founder, or a seller-confirmed EXACT recognition match of that exact card with no risk flags and Store Price and known values under £50 (owner decision). Everything else waits in INSPECTION.
- **Who posts it:** seller self-posting gets an owner-scoped `SELLER-DISPATCH` location and, if missing, a RAW_CARD/GRADED_CARD shipping profile copied from Drop Rate's approved packaging standard. "Drop Rate posts it" waits for the founder to confirm arrival, which records an owner-scoped `DROP-RATE-HELD` location.
- **Founder queue** (`backend/app/seller_checks.py`, platform admin only): list, confirm (identity + approve + publish as the admin), reject (back to the seller's collection with a reason). Decisions stored in `source_record.seller_check`.
- **Screens:** scan form with prefilled price, who posts it / storage location, **Add and sell** and **Add to collection only**; Sell/Stop on collection rows and tiles; "Seller cards to check" panel for the founder (`owner-quick-sell.js/.css`).
- **Tests:** `test_quick_sell.py`, `test_quick_sell_endpoint.py`, `test_seller_checks.py`, `tests/ui/owner-quick-sell.cjs`; existing owner page, RBAC and Node UI suites pass locally.
- **Not done:** seen running against a real app; full CI; owner yes to merge, apply migrations and switch on seller Shopify sync; one live list-and-stop check.

## 28 November 2026 — Sellers may publish their own approved items (step 1 of simple scan-to-sell; migration not applied)

- **Owner request (28 Nov):** "the database shouldn't only let admins publish". Scan → Add and sell → Shopify (eBay follows via Marketplace Connect), built in four steps: (1) seller publication permission, (2) simple screens, (3) who posts the card, (4) seller confirmation for cards under £50 with human review above.
- **Found:** `save_shopify_inventory_draft` and `mark_shopify_inventory_published` (20261010153600, live definition checked) accept a signed-in user only if they are a platform administrator, so the seller route `POST /owner/inventory/{id}/channels/shopify/sync` always fails for a consignor. `join_shopify_raw_pool_member` (20261128200000) required a PLATFORM_ADMIN membership on the item's own owner, which would also refuse a founder publishing a consignor's copy (not reachable today: consignor cards cannot yet be APPROVED).
- **Change:** migration `20261128235000_seller_publication_owner_actor.sql` adds `tcg.shopify_publication_user_allowed(owner, user)`: the claimed user must equal `tcg.current_user_id()` and be a platform administrator or an active OWNER/PLATFORM_ADMIN member of that exact owner. All three publication functions use it. Item must still be APPROVED + FOR_SALE at the expected version; owner/item match, automation-event path, audit rows, grants and RLS unchanged.
- **Not changed yet:** who can mark a consignor card APPROVED (steps 3–4), the Shopify seller-sync flags (`TCG_SHOPIFY_SELLER_SYNC_ENABLED`, `TCG_SHOPIFY_PUBLISH_ENABLED`).
- **Tests:** `tests/seller_publication_actor_postgres.py` on disposable PostgreSQL via `.github/workflows/seller-publication-actor.yml`: own item, another seller's item, spoofed/absent/inactive user, approval still required, admin still allowed, pool join by owner and refusal for another seller, idempotent publish, audit actor, grants.
- **To go live (owner approval):** merge, then apply through the Supabase migration gate.

## 28 November 2026 — A new raw-card copy joins the live Shopify offer instead of becoming a duplicate (built, OFF)

- **Why:** every approved copy is published as its own Shopify product. A second copy of the same card, language and condition becomes a second live listing until an operator runs raw pooling, and Phase B refuses automation-published links ("no admin actor"). With Shopify Marketplace Connect auto-listing new Shopify products on eBay (owner decision, 28 Nov), each duplicate would also be listed on eBay.
- **Live state checked (read-only, 28 Nov):** 0 published raw duplicate groups; 35 active pooled (`DRP-`) offers and 427 single-copy (`INV-`) offers.
- **Change:** `publish_inventory_to_shopify` keeps the new copy's product as a verified DRAFT, then `shopify_pool_join.join_existing_raw_pool` checks for exactly one live offer for the same canonical card + language + condition at the same Store Price, location and publication. If found: the new copy's own product is zeroed and ARCHIVED (it never goes live), the live offer adopts the pooled description and `DRP-` SKU if it was a single copy, its stock rises by one with a compare-and-set Shopify write (`changeFromQuantity`), and the new migration `tcg.join_shopify_raw_pool_member` repoints the links in one audited transaction (admin or exact `inventory.approved` automation actor). Every Inventory ID keeps its own link, owner and allocation priority; orders, refunds and settlement use the existing per-copy allocation.
- **Falls back to single-copy publication (no remote write):** flag off, function not installed, no live offer, copies split across products (left to Phase B), price/location/publication differences, graded/uncertain/reserved stock, unrecognised description, non-DENY or untracked offer. A checkout holding stock or a busy pool returns retryable 503. A failure after a remote write restores the live offer (quantity by compare-and-set) and returns the new copy to DRAFT for retry.
- **Switches (both need owner approval):** apply migration `20261128200000_shopify_raw_pool_join_member.sql` through the Supabase migration gate, then set `TCG_SHOPIFY_JOIN_EXISTING_POOL_ENABLED=true` on `drop-rate-api-live`. Default is off, so merging changes nothing live.
- **Tests:** `tests/test_shopify_pool_join.py` (eligibility, happy path, already-pooled, fallbacks, retryable cases, compensation), two wiring tests in `tests/test_shopify_publication_service.py`, and `tests/shopify_pool_join_postgres.py` on disposable PostgreSQL (actors, owner, versions, unseen live member, reservation, idempotent retry, priorities, audit, grants) via `.github/workflows/shopify-pool-join.yml`.

## 28 November 2026 — Overnight result at 04:08 UTC (PRs #1116 to #1124 all LIVE)

- **State:** `drop-rate-api-live` runs `d0d069b` (deployment `9b7004dd`, 03:26 UTC), `/health/ready` 200. No 5xx in the period. `DROP_RATE_CATALOGUE_BULK_HOLD` is still lifted.
- **Catalogue coverage, 01:35 → 04:08 UTC** (live = priced within 7 days and not expired):

  | Catalogue | Cards | With image | Live price before | Live price now |
  |---|---|---|---|---|
  | Pokémon English | 23,912 | 98% | 67% | **87%** (97% of the 21,432 physical cards) |
  | Pokémon Japanese | 13,156 | 78% | 73% | 73% |
  | Dragon Ball Masters | 9,255 | 100% | 56% | 56% |
  | One Piece English | 4,686 | 100% | 47% | 50% (OP-18 added: 96 of 159 priced) |
  | One Piece Japanese | 4,480 | 100% | 34% | 34% |
  | Fusion World English | 4,366 | 100% | 30% | 30% |
  | Fusion World Japanese | 3,231 | 100% | 13% | 13% |
  | Naruto (both) | 7,166 | 100% | 0% | 0% |
- **Images:** every card that has a source image is mirrored (66,773 verified, 4 Pokémon cards retrying). The remaining gaps are cards with no source image: 581 Pokémon English and 2,894 Pokémon Japanese.
- **Stock (approved items with a Market Value):** 333 of 507. Pokémon 177/202, One Piece 140/270, Dragon Ball 16/29, Fusion World 0/6. One Piece stood at 74 and Dragon Ball at 0 before PR #1122.
- **What is still limited, and why:**
  - Naruto, Fusion World Japanese FB06–FB11 and much of One Piece Japanese have no price at any connected source.
  - The 2,480 digital TCG Pocket cards cannot have a market price.
  - 93 Japanese One Piece stock items are outside the stock-guide rule (English references only).
  - 60 English One Piece, Dragon Ball and Fusion World stock items need a human choice (ambiguous printing, promo, name or set mismatch); see the PR #1122 entry.
- **Still open:** `REFERENCE_PRICES` ends INCOMPLETE on every run because `g1:rc` fails its identity check, so it retries hourly. Stock guide values for One Piece and Dragon Ball disappear for a few minutes in each run between the quote rewrite and the closing step. Database size 502 MB (452 MB at 01:35), from new price history.
- **Scheduled:** read-only check-ins at 05:17 and 07:23 UTC in the working session.

## 28 November 2026 — One invalid release no longer hides later releases in the Pokémon CardTrader bridge (PR #1124, LIVE `d0d069b`)

- **Live:** merged as `d0d069b` at 03:24 UTC while no job was running. Run 5 (03:59–04:03 UTC): bridge `sets_checked` 163 (was 62), 167 provider calls, `invalid_releases: ["g1:rc"]`, not stopped early. Bridge-priced cards 17,895 (was 4,623); catalogue guide priced 19,451 (was 13,195). `CARDMARKET_VALUES` re-applied 82 stock values at 04:03.

- **Found:** every `REFERENCE_PRICES` run reports `pokemon_catalogue.cardtrader_bridge` as `PARTIAL` with `sets_checked: 62` and one failure, including the run of 8 Nov. The checked releases stop at `g1:base`, `gym1` and `gym2`; `g1:rc` (Generations Radiant Collection) is never among them.
- **Cause:** `cardtrader_matches` stopped all later batches as soon as any release failed, whether the provider failed or one release's export failed its own identity checks. `g1:rc` fails its check on every run, so the releases ordered after it were never requested.
- **Effect (read-only, 03:20 UTC):** English releases up to `gym2` are 94% live-priced (5,667 of 6,052 cards). The 130 releases after it are 83% (12,826 of 15,380); 2,554 of their cards have no live price.
- **Fix:**
  - A provider failure (`CardTraderApiError`) still stops later batches, and every release not reached keeps its prior evidence.
  - A release whose export fails validation keeps its prior evidence and is reported in `invalid_releases`, but later releases are still requested.
  - Three invalid releases in a row are treated as provider trouble and stop the run.
  - The failure still counts in `provider_failures`, so the job's status and its hourly retry are unchanged.
- **Not changed:** matching rules, the Generations partition checks, batch size (three concurrent reads), and the 400-release bound. `g1:rc` itself still fails; why its export no longer passes is not investigated (it needs the CardTrader API).
- **Tests:** four new cases in `tests/test_pokemon_cardtrader_market.py` (one invalid release, provider failure, three invalid in a row, separated invalid releases).

## 28 November 2026 — Pokémon price queue no longer blocked by cards that never resolve (PR #1123, LIVE `b3cddd9`)

- **Live:** merged as `b3cddd9` at 02:15 UTC, deployment `3b636702` succeeded at 02:17. Run 4 (02:57–03:09 UTC) checked 15,832 cards and priced 13,049 with no provider failure; run 3 had priced 6. `CARDMARKET_VALUES` then re-applied 82 stock values.
- **Coverage at 03:15 UTC:** Pokémon English 77% live (18,492 of 23,912; 67% at 01:35), Pokémon Japanese 73%, One Piece English 50% (OP-18 now 96 of 159), Dragon Ball Masters 56%. Stock: 333 of 507 approved items valued (Pokémon 177/202, One Piece 140/270, Dragon Ball 16/29, Fusion World 0/6).
- **Observed:** `REFERENCE_PRICES` still ends INCOMPLETE on every run because of the one bridge failure described above, so it retries hourly. That hourly retry is also what keeps the bulk guide quotes inside their one-day expiry; it is left as it is.

- **Found:** the per-card Pokémon price refresh was stuck. Run 3 (01:54–02:00 UTC) checked 4,200 cards, priced 6 and stopped as `PROVIDER_UNAVAILABLE`. **15,825 English cards were never reached that night**; 7,009 of them still show an old price.
- **Cause:** the queue was ordered by `checked_at` alone and ignored `retry_after`.
  - A card with no quote at the source, or whose request failed, keeps its old `checked_at` (`FAILED_REFRESH_SQL` moves only `retry_after`). Those cards stayed at the front of every run: 2,670 English and 3,499 Japanese that night.
  - The 69 failures were all in `B1` "Mega Rising", a digital TCG Pocket set. One batch of 40 failing requests ends the run, so everything ordered after it was never tried.
- **Fix (`PRICE_WARM_QUEUE_SQL`):**
  - The fifteen digital Pocket releases are not queued. Their 2,480 cards have never had a price.
  - A card is not requested again before its own `retry_after`.
  - Cards already tried without a result are ordered after every card not yet tried.
  - Which cards are due, the scope, the batch size, the provider-outage stop and the backoff are unchanged.
- **Checked read-only on production before merge:** the new queue holds 15,832 cards (15,810 English, 22 Japanese) across 172 sets, none digital and none already tried.
- **Tests:** real-PostgreSQL ordering and exclusion cases in `tests/catalogue_maintenance_postgres.py`; SQL contract and call-site cases in `tests/test_catalogue_maintenance.py`.
- **Not changed:** no pricing rule. A set that fails at the source can still end a run, but only after every untried card has been processed.

## 28 November 2026 — Stock guide values are restored after an interrupted price run (PR #1122, LIVE `e7b2096`)

- **Live:** merged as `e7b2096` at 02:05 UTC, while the price run was backing off, so nothing was interrupted. The 82 values had already returned at 02:00:40 when run 3 reached its closing step (`CARDMARKET_VALUES` updated 84 items).

- **Found:** in the founder account, 66 One Piece and 16 Dragon Ball items had no Market Value although current, qualifying Cardmarket evidence existed for every one of them.
  - 00:00 UTC: `CARDMARKET_VALUES` applied guide values to 245 items (163 Pokémon, 66 One Piece, 16 Dragon Ball).
  - 00:54: the next `REFERENCE_PRICES` run rewrote the One Piece and Dragon Ball quotes in its bulk stages.
  - 01:02:37: the live-market pass cleared the 82 values, because `tcg.cardmarket_reference_current` requires the recorded quote to still be the stored one.
  - 01:02:43: the deploy of PR #1118 interrupted the run before its closing `refresh_cardmarket_values` step. The retry then waited out the one-hour backoff.
- **Fix:** `daily_pass` re-applies stock guide values when the latest `REFERENCE_PRICES` receipt is newer than the latest `CARDMARKET_VALUES` receipt and the price run is not due in this pass. It reads stored quotes only; no provider is called. The one-hour backoff after an interrupted bulk run is unchanged, because it protects provider quotas across a burst of deploys.
- **Not changed:** the clearing rule, every eligibility rule, and the valuation rules. Values still disappear for the length of a price run (about 15 minutes) between the quote rewrite and the closing step.
- **Why the rest of the stock has no guide value** (read-only analysis of the 142 unvalued English One Piece, Dragon Ball and Fusion World items; nothing changed):

  | Reason | Items |
  |---|---|
  | Eligible, cleared by the interruption above | 82 |
  | Two or three equally exact reference printings (needs a printing choice) | 18 |
  | Set name differs from every reference with that number (pre-release, premium booster, parallel) | 15 |
  | Reference is a promo, starter or tournament release, which the rule excludes | 13 |
  | Card name differs from the reference | 6 |
  | No reference card with that number | 4 |
  | Quote exists only for the other finish | 2 |
  | "Normal" recorded for an always-foil rarity | 1 |
  | Reference has no quote at all | 1 |

  The 93 Japanese One Piece items are outside the rule: stock guides use English references only.
- **Tests:** eight new scheduling cases run the real `daily_pass` body (interrupted run, backing-off run, already applied, due run, first run of the week, capacity guard, receipt comparison, unchanged backoff).

## 28 November 2026 — Overnight service check: Railway, Supabase, GitHub, Shopify

- **Railway `drop-rate-api-live`:** 3,731 requests in 24 h, no 5xx. Memory 1.3 GB of 8 GB. `drop-rate-n8n-e840` redeploys on every merge to `main`, including docs-only ones.
- **Supabase:** 452 MB. API, job and lock sessions separate, all idle between runs. Image mirror 66,614 verified, 4 retrying. Advisors, none changed:
  - security: leaked-password protection is off (an Auth dashboard setting); nine tables have RLS enabled and no policy, which denies the API role by design;
  - performance: four RLS policies re-evaluate `current_setting()` per row, nine tables have overlapping permissive policies, 103 indexes are unused, one foreign key is unindexed.
- **GitHub:** `Business production readback` failed on every release since 10 Nov. Cause: since #891 the Seller Hub deliberately loads the founder bundle, and the check still forbade it. Fixed in PR #1121 (workflow only); the founder APIs still return 401 with `no-store` to anonymous requests. Two cancelled D1 workflow files (`d1-followon-r2-shadow.yml`, `d1-legacy-r2-shadow.yml`) do not parse; they last ran on 11 Nov and are left for the D1 clean-up.
- **Shopify:** 506 items for sale, 506 published links, 166 sync runs in 7 days with no failure. Eight graded items still lack slab photos (issue #959).
- **Catalogue coverage at 01:35 UTC** (reference cards; live = priced within 7 days and not expired):

  | Catalogue | Cards | With image | Live price |
  |---|---|---|---|
  | Pokémon English | 23,912 | 98% | 67% |
  | Pokémon Japanese | 13,156 | 78% | 73% |
  | Dragon Ball Masters | 9,255 | 100% | 56% |
  | One Piece English | 4,686 | 100% | 47% |
  | One Piece Japanese | 4,480 | 100% | 34% |
  | Fusion World English | 4,366 | 100% | 30% |
  | Fusion World Japanese | 3,231 | 100% | 13% |
  | Naruto (both) | 7,166 | 100% | 0% (no price source) |
- **Held for the owner** (not changed unattended): Supabase RLS policy tuning and unused-index removal; the leaked-password setting; a price source for Naruto and Fusion World Japanese FB06–FB11; whether Japanese One Piece stock may use the non-English regional guide; an artwork source for 2,894 Japanese Pokémon cards.

## 28 November 2026 — Three catalogue sources that failed every run now load (PR #1120, LIVE `22a92c3`)

- **Live:** merged as `22a92c3`, Railway deployment `40fb7e17` succeeded at 01:31 UTC. The first pass ran all three sources to COMPLETE: `one_piece_official` 4 sets and 679 cards, `naruto_kayou` 43 sets and 2,679 cards, `naruto_bandai` 38 sets and 4,487 cards. OP-18 is in the catalogue with 159 cards, all with images, and shows in the app.
- **PR #1118 verified in production by the same event:** the import moved the catalogue publication 7,846 generations behind. `CATALOGUE_R2_LIVE_LAST_PUBLISHED_SERVED published_generation=123004 generations_behind=7846` was logged at 01:34:12 UTC and the publication was current again at 01:34:16.

- **Found:** `one_piece_official`, `naruto_kayou` and `naruto_bandai` ended INCOMPLETE with 0 records on every run. The receipt held only `{"reason": "ReferenceFeedError"}`, so the cause was not visible. Each was reproduced read-only against the live sites.

  | Source | Failing since | Cause | Effect |
  |---|---|---|---|
  | `one_piece_official` | 3 failed runs since 1 Nov; last success 8 Nov | The checklist count now reads "159 Results"; the importer required lower-case "results". | OP-18 "The Dominance of God" (English, released 20 Nov, 159 cards) never reached the catalogue. |
  | `naruto_kayou` | 30 Oct, 68 runs | The site moved `/archive/kayou/…` to `/kayou/…` and answers the old path with HTTP 308. Feeds never follow redirects. | Stored cards frozen at 29 Oct (2,679). |
  | `naruto_bandai` | 30 Oct, 68 runs | Same move: `/archive/classic-ccg/…` to `/naruto-ccg/…`. | Stored cards frozen at 29 Oct (4,487). |
- **Fix:**
  - One Piece: the count label is read in any letter case. The number must still equal the cards read from the page.
  - Naruto: the two reviewed paths are updated, including page links. Redirects are still refused. If page links exist but not under the reviewed path, the import now stops instead of reporting the first 150 cards as a complete checklist.
  - A failed run records the importer's own message in `report.failures[].detail` (160 characters at most). Only `ReferenceFeedError` text is recorded: it is fixed text written in the importers. Other errors still record the type only.
  - `SOURCE_REVISIONS`: `one_piece_official` 2→3, both Naruto sources 1→2, so they are due on the next pass.
- **Verified read-only against the live sites with the fixed importers (no database writes):** One Piece 4 sets, 679 cards (OP-15 196, OP-16 155, OP-17 169, OP-18 159). Naruto Kayou 43 sets, 2,679 cards over 18 pages. Naruto Bandai legacy 38 sets, 4,487 cards over 30 pages. The Naruto set and card counts equal what is stored, so those cards update in place.
- **What the first run changes in production:** adds the OP-18 set and its 159 cards. Re-points about 7,200 Naruto cards at the new page addresses (`source_url`); their identities and artwork addresses are unchanged. Both changes move the catalogue publication behind once, which is what PR #1118 covers.
- **Tests:** letter-case and strictness cases for the One Piece count; Naruto feed end to end at the new addresses, moved page links, repeated page and missing identity; failure-reason recording and its limits.
- **Not changed:** no pricing rule, RLS, schema or migration. No other source.
- **Rollback:** revert the PR. Imported reference rows stay; nothing is deleted.

## 28 November 2026 — Browse keeps the last published card list while a republish is pending (PR #1118, LIVE `53da239`)

- **Live:** merged as `53da239`, Railway deployment `f54b97b0` succeeded at 01:02 UTC, `/health/ready` 200 (83 ms). All 16 CI checks passed, including the real-PostgreSQL R2 catalogue parity job with the new cases.
- **Checked after deploy (signed-in consignor, list current):** Pokémon page 200 in 0.86 s, games list 200 in 1.7 s on the fresh process. No `CATALOGUE_R2_LIVE_FALLBACK`, `UNHANDLED_REQUEST_ERROR` or `CATALOGUE_PRODUCTS_TIMING` lines.
- **NOT YET VERIFIED IN PRODUCTION:** the new path itself. At 01:04 UTC `generation` and `published_generation` were both 123004, so no request has needed the last published list since the deploy.

- **OWNER DECISION (28 Nov):** keep catalogue pages fast during refreshes by showing the last published card list until the new one is ready. Newly added cards can appear a little later.
- **Problem:** after any change to the shared catalogue, every reader refused the R2 list until the maintenance worker republished at the end of its pass. Catalogue pages took 7–21 s for that whole period (27 Nov: until 00:04:57 UTC). One newly created product has the same effect for everyone.
- **Change:** `catalogue_r2_live.read()` takes `last_published_owner`. The `games`, `sets` and `products` browse endpoints pass it; every other reader is unchanged and still refuses a list that is behind. Rules and reasons are in [the R2 delivery notes](docs/R2_LIVE_CATALOGUE_20261030.md):
  - trading-card game pages only; never Sports, Figures, Comics, Manga, an unscoped page or a saved-key selection;
  - only when every product the signed-in owner holds stock in is in the list, otherwise that owner gets the current-SQL page;
  - for at most `TCG_R2_LIVE_CATALOGUE_LAST_PUBLISHED_SECONDS` (default 7200);
  - only the verified snapshot recorded in the publication row.
- **Unchanged:** prices, ownership counts, media and history are live SQL on every page. No pricing rule, RLS, schema or data change. Recognition and the reference library still require a current snapshot.
- **Tests:** new `tests/test_catalogue_r2_last_published.py` (strict default, owner rule, fail-closed ownership read, window and reset, setting bounds, scope rules, cold load, which callers opt in). `tests/catalogue_r2_live_postgres.py` adds real-PostgreSQL cases under two owners' RLS.
- **Turn off:** `TCG_R2_LIVE_CATALOGUE_LAST_PUBLISHED_SECONDS=0` on `drop-rate-api-live`, or revert the PR.
- **Not verified until a catalogue change next happens in production:** the list is current now, so the new path is exercised only when a refresh or a new product moves it behind. Look for `CATALOGUE_R2_LIVE_LAST_PUBLISHED_SERVED` in the Railway logs.

## 28 November 2026 — Catalogue page speed: two price lookups bounded to the page (PR #1116, LIVE `baf8861`)

- **Live:** merged as `baf8861`, Railway deployment `f2fd6aaa` succeeded at 00:32 UTC, `/health/ready` 200. All 20 CI checks passed, including the real-PostgreSQL asking-price contract.
- **Measured after deploy** (signed-in consignor, hold lifted, R2 index current, same requests as before):

  | Page | Before | After |
  |---|---|---|
  | Pokémon, first page | 5.9 s | 0.69 s |
  | Pokémon, second page | 6.8 s | 0.52 s |
  | One Piece | 7.3 s | 0.52 s |
  | Dragon Ball Fusion World | 3.8 s | 0.54 s |
  | Dragon Ball Masters | 2.4 s | 0.79 s |
  | Games list | 4.3 s (during a republish) | 1.1 s |

  Value labels on the pages are unchanged ("Estimate: £0.08 · Cardmarket EU guide", "Value unavailable"). No `UNHANDLED_REQUEST_ERROR` and no `CATALOGUE_PRODUCTS_TIMING` line (logged only at 1.5 s or more) since the deploy.

- **Problem (measured in production, hold lifted, index current):** `/api/v1/catalogue-browser/products` took 5.9–6.8 s for a Pokémon page, 7.3 s for One Piece, 3.8 s for Fusion World. A `pg_stat_statements` diff of one 6.8 s Pokémon page:
  - asking-price lookup (`ASKING_DISPLAY_SQL`): **5,529 ms**, returning no rows. `tcg.reference_asking_prices` holds 2 rows.
  - price-history lookup (`HISTORY_SQL`): 462 ms.
  - indexed browse query 37 ms; everything else under 100 ms together.
- **Cause:** both were planned as one flat join. For the asking lookup PostgreSQL joined the 41 requested keys to every printing group on provider/game/language (8,487 rows) and then walked whole sets through `reference_cards_set_idx` (831,726 buffer hits). The history lookup went keys → sets → all cards of those sets instead of 41 primary-key reads.
- **Fix (no rule change):** both queries now read the requested cards by primary key in `MATERIALIZED` steps.
  - The asking lookup keeps only cards that have a cached asking row before anything else. The final `where a.provider_id is not null` already required that, so the result is the same.
  - Printing groups are counted only inside the sets of those cards. The count is still over every card of each set. `asking_cache_join()` takes the set scope as a parameter; the coverage and backfill callers use the unchanged default.
  - `MODEL_DISPLAY_SQL` (UK/EU estimate) is derived from the asking lookup and inherits the same shape.
  - `CATALOGUE_PRODUCTS_TIMING` now logs at warning level. Production does not emit info lines, so slow pages left no stage timings.
- **Verified read-only on production before merge:**
  - Asking lookup: about 2 ms (was 5.5 s). History lookup: about 50 ms (was 462 ms). Both by `EXPLAIN ANALYZE` on a 41-card Pokémon page.
  - Old and new SQL compared row for row on live data: asking lookup 2 = 2 rows, history lookup 41 = 41 rows, no differences either way.
- **Tests:** new `tests/test_catalogue_page_query_shape.py`. `tests/reference_asking_postgres.py` now runs both page queries in real PostgreSQL: one matching row, none for cards without an ask, none after the three-day window, and none once a same-number printing outside the page makes the group count differ.
- **27 Nov correction:** the signed-in catalogue request listed as not verified below was verified on 28 Nov 00:02–00:10 UTC with the hold lifted. Home, collection, catalogue and item detail all returned 200 for a signed-in consignor; only the catalogue pages were slow.
- **Not changed, still slow (owner decision or separate work):**
  - While the catalogue has changed and the R2 index has not been republished, `catalogue_r2_live.read()` refuses the old index and pages fall back to 7–21 s SQL. On 27 Nov that lasted from the first catalogue change of the refresh until 00:04:57 UTC.
  - Each republish runs a parity check with 14–22 s database queries.
  - Background load seen in `pg_stat_statements`: the image-mirror pending-queue query (mean 1.2–2.7 s, over 3,000 calls) and coverage queries (about 10 s mean).
- **Rollback:** revert this PR. No migration, no data change, no setting change.

## 27 November 2026 — Pool fix, wrong-output fixes and pricing rules LIVE; bulk hold lifted and verified

- **Merged and deployed to `drop-rate-api-live`** (each Railway predeploy passed, `/health/ready` 200 after each):
  - PR #1114 `c1d23ca`: Playwright workflows pinned to `ubuntu-24.04`. Workflow files only; Railway skipped the deploy.
  - PR #1111 `d2a8693` (DR-OPS-1 job pool): deployment `a95f3df5`, 11,846 predeploy tests passed.
  - PR #1112 `60eda06` (stop wrong output): deployment `b1299264`, 11,867 passed.
  - PR #1113 `8088a4a` (owner pricing rules): deployment `352bb9b9`, 11,880 passed.
- **Hold lifted:** `DROP_RATE_CATALOGUE_BULK_HOLD=false` since deployment `2636a8fb`, live 23:29:22 UTC. The owner chose to keep it lifted after the test.
- **DR-OPS-1 production acceptance (23:29–23:55 UTC, refresh jobs running):**
  - n8n heartbeats every 5 minutes, all HTTP 200: 23:30:34 (75 ms), 23:35:34 (162 ms), 23:40:34 (569 ms), 23:45:34 (35 ms), 23:50:34 (263 ms). On the 27 Nov incident the same route returned 499 after 15 s.
  - `prepare-enrichment-worklist`: eleven calls, all 200, slowest 4.7 s (499 after 180 s in the incident).
  - `/health/ready` (API pool): 43–137 ms throughout, against a 55 ms baseline.
  - `pg_stat_activity`: `drop-rate-api`, `drop-rate-jobs` and `drop-rate-jobs:…:locks` sessions stayed separate; the API pool never had more than one connection in use. No 5xx, timeouts or `UNHANDLED_REQUEST_ERROR` lines.
- **Refresh results by 23:55 UTC:** ten price and guide jobs complete; five catalogue sources synced (about 66,000 records); sealed prices 3,965 checked and 2,774 priced; `REFERENCE_PRICES` still running with 27,799 prices re-checked and 15,360 current (0 before).
- **Signed-in catalogue request:** not made during this run (none reached the server; the test had no owner login). Verified afterwards on 28 Nov, see the entry above.
- **Observations to follow up:**
  - The test was bounded by time, not by `TCG_CATALOGUE_PRICE_REFRESH_LIMIT`; the limit was left unchanged.
  - Database size grew from 457 MB to 529 MB in 26 minutes from new price history. The Pro guard pauses refreshes at 7 GB.
  - `one_piece_official`, `naruto_kayou` and `naruto_bandai` returned no records (INCOMPLETE); cause not investigated.
  - The live eBay refresh paused itself on a Trawl 429 with no calls spent.
- **Rollback:** set `DROP_RATE_CATALOGUE_BULK_HOLD=true` on `drop-rate-api-live`.

## 27 November 2026 — Owner pricing rules applied (PR #1113, LIVE `8088a4a`)

- **OWNER DECISIONS** (27 Nov): see [pricing rules](docs/PRICING_RULES.md).
  1. Stock Market Value is UK sold, otherwise a labelled Cardmarket EU guide estimate (raw NM only).
  2. Browse shows UK sold, then the UK asking median, then the Cardmarket EU estimate.
  3. US prices never feed a UK value.
  4. Expired values show "Last known £X · date" and are never totalled. Small tiles and list rows show the amount with a "Historical value" tag and no date; the dated line is in the item sheet.

  Store Price is unchanged and always owner-set.
- **Code:**
  - The resolver returns the guide value as `REFERENCE_ESTIMATE` with an estimate label and no retail recommendation.
  - Totals add `estimate_total_minor`, shown in the UI as "of which estimates".
  - STALE values keep `last_known_minor` for guides too.
  - Browse aliases keep Cardmarket guide money; the internal model is still excluded.
  - The front-end gate and browse `marketPrice` follow the rule order.
  - US sources are removed from the daily-model peers.
  - The live refresh clears stored eBay values whose newest sale is over 90 days old.
  - The pricing health page describes the new rules.
- **Tests:** tests that encoded the previous "guides never a value" policy are updated to the new rules, including the PostgreSQL and browser checks. New `tests/test_pricing_rules.py`, plus new cases in the resolver and front-end contract tests. Weekly movers stay UK-sold only.
- **Not done:** UK asking prices still have no scheduled collection, so browse step 2 is rarely available. `/pricing/inventory` still reads the stored column.

## 27 November 2026 — Stop wrong output: art, placeholders, release dates, CSP, 500 logging (PR #1112, LIVE `60eda06`)

- **Context:** these come from a read-only app audit on 27 Nov. Every change only blocks bad output; none changes which price wins, price authority, Store Prices, ownership or RLS.
- **Artwork (CLAUDE.md §9):**
  - Japanese One Piece art from Punk Records now refuses promo, stamped, pre-release, winner, SP and event printings, which were previously matched by base number only.
  - CardTrader blueprint art (English) is refused for Japanese copies unless the expansion itself is Japanese.
  - TCGGraph now requires a matching set for One Piece and Dragon Ball too, so a reprint can't take another set's art.
  - Catalogue browse art must match the product's variant, and never a definitely different language. A product with no language set is unchanged: 301 of the 427 approved images rely on that.
  - Two blank languages no longer count as a match in inventory art.
- **Product info:**
  - Reference set refreshes no longer erase known release dates.
  - "Unknown" rarity and language are left out of Shopify descriptions and tags.
  - Unknown language now blocks card publication. A read-only check on 27 Nov found 0 live inventory with unknown language and 5 live listings with Unknown rarity.
- **Ops:**
  - The CSP now allows `www.pokemon-card.com` and `cards.tcggraph.io`. Direct loads of Japanese Pokémon art had been blocked once before falling back to the proxy.
  - Unhandled 500s now log the request ID, path, type, SQLSTATE and code location. Exception text is not logged.
- **Deliberately not changed** (owner decisions or by design):
  - Browse shows a low–high range across finishes. That is by design, not a bug.
  - Guide finish fallbacks stay: they are disclosed, and apply to holo-only printings.
  - Old eBay value cleanup belongs in the pricing-precedence PR.
  - The licensed-provider rights labels are a documented legal basis, and approval remains manual.
  - Unknown-language sealed reference art in the owner view stays.
- **Tests:** new `tests/test_stop_wrong_output.py`; release-date persistence was added to the real-PostgreSQL `reference_artwork_postgres.py`. The local full suite shows no new failures against `main`, apart from one TCGGraph fixture that used mismatched set names and has been fixed.

## 27 November 2026 — DR-OPS-1 refresh jobs isolated from the API connection pool (PR #1111, LIVE `d2a8693`)

- **INCIDENT:** On 27 Nov, with `DROP_RATE_CATALOGUE_BULK_HOLD=false` on `drop-rate-api-live` (`4e12782c`), startup refresh jobs held all 5 `tcg_api` API-pool connections from 19:05:45 UTC. All DB-backed routes hung: heartbeat and receipt returned 499 after 15 s, `prepare-enrichment-worklist` after 180 s. Restoring the hold at 19:33 recovered the app.
- **FIX:**
  - Every startup background task now receives `app.state.job_db`. That is a separate job pool (`TCG_DB_JOB_POOL_MAX`, default 4) plus one advisory-lock session, with bounded acquires (`TCG_DB_JOB_ACQUIRE_TIMEOUT_SECONDS`, default 30).
  - Job lock sites use `lock_session(pool)`, so a long pass no longer pins a pooled connection.
  - Linked-draft concurrency is capped from the job pool.
  - Lock keys, receipts, bulk hold, capacity guard, pricing, RLS, Store Prices, Shopify and ownership are unchanged. No new Railway service.
  - Connections per API replica go from 5 to at most 10. A read-only check showed `max_connections=60` and no `tcg_api` role limit.
- **TESTS:** New real-PostgreSQL CI check `job-pool-isolation`, which proves a 1 s API acquire while the real `daily_pass` and a saturated job pool run with the hold off, plus a negative control. New unit tests in `tests/test_job_database.py`. The full local pytest suite was run on Windows; CI results are on the PR.
- **STATUS:** Merged, deployed and verified in production with the hold lifted; see the entry at the top. Design: [background-job database pool](docs/BACKGROUND_JOB_DATABASE_POOL.md). Rollback: `DROP_RATE_CATALOGUE_BULK_HOLD=true`.

## 14 November 2026 — Cardmarket source-qualified EU market-reference pilot LIVE; full matching and restore verified

- **Merged/deployed** PR #1095 at main `563e22a0852faaed5d79162021d58dd39328cd12`, repair PR #1097 at `8e7bdfa87638f0f27a1d9de78aabf2820ff199c9`. Railway live API deployment `b7eb03e0-32bc-441a-98b6-9c2b2c5ef121` SUCCESS, `/health/ready` HTTP 200, existing Pro bulk hold remains active.
- **PROVEN full-source read-only audit:** [Actions run #43607783746](https://github.com/pulltheorytcg/drop-rate-backend/actions/runs/43607783746) checked 64,301 historical source links against today's official Cardmarket product and daily guide; 14,506 candidate quote/printing pairs, 8,918 distinct English canonical references, 13,703 finish-specific direct sources prepared on 8,907 canonical references. Non-direct CardTrader 803 are excluded from physical/regional exact-variant publication; 0 Japanese references passed strict current matching. 497 conflicting product IDs / 342 variant price slots quarantined, plus other explicit rejections. This is not 14,506 UK paid transactions.
- **RESTORE VERIFIED — scoped logical PostgreSQL 17** in disposable Actions service: 69,867 `tcg.reference_cards`, 59,863 `reference_market_prices`, 27,822 `reference_catalogue_prices`; source critical-table backup SHA-256 `c2fe800ed88dd33c15f9ed19b2e4e041d91bf1c9c3bde06409a17a7c1a3e132c`. This validates relevant table restore, not a full Supabase point-in-time recovery. Separately, official Supabase Management API read-only rerun #42873462449 reports 8 completed project backups, latest 2026-11-14 07:22:53 UTC.
- **FIRST LIVE PILOT VERIFIED:** temporary Railway one-shot service `cardmarket-verified-pilot-once-20261114` deployment `86dcf4a6-9f13-4c97-8b86-222cf7d2e632`, pinned to `8e7bdfa...`, returned `applied=100, blocked=0, unchanged=0`. Supabase readback: 100 current regional reference rows, 100 immutable historical rows, 159 direct Cardmarket seven-day EU-sale aggregate GBP quotes. All 159 passed source role/age/finish/FX arithmetic and zero physical-value eligibility. All 100 hash identities match canonical English Pokémon refs; history byte values equal context; 621 physical inventory items and 244 priced physical items unchanged. No Shopify, Store Price, owner or settlement write.
- **SECOND NON-OVERLAPPING LIVE BATCH:** another independently provisioned one-shot Railway service `cardmarket-verified-100-once-20261114` (ID `a353cc88-015d-4c25-8ba8-c1e39aa7ad0e`, deployment `6726357f-d966-4648-8766-83dda5904adc`) was observed after the first pilot. It applied `500` additional references at `start_index=100`, with `blocked=0`, `unchanged=0`, and zero physical/Shopify/Store Price writes. Supabase readback: **600 regional current records and 600 append-only history records**. The full rollout must now verify all 600 keys before starting from index 600; do not run overlapping workers.
- **NEXT CONTROLLED STEP (PR for review):** resume from 100 with exact pinned official product/price-guide/crosswalk SHA checks, first-100 RLS identity readback and at most 500 source-qualified reference context writes per batch. Any missing/conflicting row stops the job. It never overrides physical UK SOLD values or Shopify. Full 8,907 coverage is **not** yet applied, and authenticated end-user UI readback remains unverified. Delete temporary Railway service after scoped rollout and final receipts.

## 14 November 2026 — Cardmarket official bulk feed, proven crosswalk and guarded EU market-reference preparation (PR #1095, draft)

- **VERIFIED live direct public downloads:** GitHub Actions read-only #43603764641 succeeded across Pokémon 75,731, Magic 125,485, Yu-Gi-Oh! 87,771, One Piece 12,736 and Lorcana 3,691 distinct product IDs present in both Cardmarket public catalogue and price files (**305,414 source-side intersections, NOT Drop Rate values**). Existing MTGJSON Foundations pilot accepted 738 Cardmarket IDs / 1,145 per-finish guide candidates with zero DB writes.
- **VERIFIED Supabase identity evidence:** historical TCGdex/Cardmarket and CardTrader source IDs link 30,425 Pokémon canonical reference candidates; 345 Cardmarket IDs collide across distinct TCGdex canonical references. Conflict-free direct source-ID population is 11,631 English + 9,578 Japanese canonical refs (21,209), not yet current exact-feed/finish validated. The live 28/28 Fusion Strike source-ID/finish canary passed, with no source/variant collisions.
- **IN CODE REVIEW:** Added deterministic exact-ID/source game/set/name/number/variant matching, current public Cardmarket 7-day European aggregated-sale/ECB GBP context preparation, source receipts, bounded manual RLS administration and append-only `tcg.reference_regional_price_history` with current `reference_regional_price_context`. Existing Shopify, physical UK sold-only authority and owner pricing remain distinct. Source-labelled catalogue EU market value renderer is optional and source-qualified.
- **RIGHTS:** Cardmarket's 15 July 2025 announcement allows incorporation of its *direct public downloadable* data into applications without additional access. This is not authenticated API permission or permission for TCGdex-derived redistribution; those other source gates stay disabled. See `docs/CARDMARKET_PUBLIC_BULK_READONLY_AUDIT_20261114.md`.
- **NOT YET RELEASED OR APPLIED:** Full CI on the latest commit and live RLS/restore verification remain mandatory. No production writes, source context rows, new UK sold observations, Store Prices or measured new market coverage from this PR. A genuine bounded 100-reference authorisation and production readback must precede any larger batch, without creating a new Railway service or cron.

## 14 November 2026 — Cardmarket public bulk source compatibility audit (DRAFT / NOT DEPLOYED)

- **CODE REVIEW ONLY:** Branch `feat/cardmarket-public-bulk-readonly-audit-20261114` adds a bounded, explicit manual two-GET audit of official downloadable catalogue/price-guide feeds for Pokémon, One Piece, Yu-Gi-Oh!, Lorcana and Magic, singles and sealed. It reuses the existing MTG Cardmarket strict parser, measures source-side ID alignment, and fails closed on malformed/stale/conflicting files. No unverified Drop Rate exact printing match or Cardmarket product-ID mapping is created.
- **LIVE READ-ONLY SUPABASE RECEIPT:** 14 November query grouped `tcg.provider_catalogue_mappings` by `source_provider, match_status`; existing 1,605 mappings include **zero Cardmarket-sourced mappings**. This is why a source-id overlap is not eligible physical Market Value coverage. Existing Cardmarket guides remain context, not verified individual UK sold prices.
- **NO PRODUCTION CHANGE:** No Supabase data/migrations, Railway services/jobs, Shopify, R2, ownership, Store Prices or settlements changed. Bulk hold remains untouched. Commercial display rights remain unverified; no Cardmarket public prices are published or written.
- **GATES:** Scoped tests and complete CI, manually captured official source receipts, exact-print crosswalk review, Cardmarket commercial permission decision, then separate explicit approval for any future staging import or display. See `docs/CARDMARKET_PUBLIC_BULK_READONLY_AUDIT_20261114.md`. No claim of increased pricing coverage.

## 14 November 2026 — Supabase advisor fixes prepared; production apply gated

- Reviewed the supplied four RLS initplan changes and twelve FK indexes against live project `ozrxenrdladkooixutmm` (PostgreSQL 17.6). All four expressions, roles, commands, permissiveness and forced RLS match; all twelve FK columns exist without a suitable leading index. Largest affected heap is 2,703,360 bytes. Existing founder photo policies, grants, ownership and UI remain unchanged.
- Added two canonical migrations with 2-second lock acquisition and 30-second statement limits. Unknown policy drift, incompatible index names and unexpectedly large tables abort. Original four-policy rollback is saved; no index or data deletion is part of rollout. Real PostgreSQL before/after access, pooled actor changes, rollback, duplicate index prevention and lock-contention tests are release gates.
- Verified the already-applied CardTrader job SQL is byte-identical (849 bytes, MD5 `a1edd2313e3342293cc5addcca32e154`) at remote version `20261114101405`. The local staging manifest maps its timestamp without replaying SQL or editing production history. No pricing/source/schedule changes.
- **Not applied yet:** require reviewed exact-head CI, canonical production dry-run listing only the two advisor migrations, apply and independent live policy/index/grant/readiness readback. See `docs/ops/SUPABASE_ADVISOR_20261114.md`.

## 12 November 2026 — Signed-in eBay research added to Seller Hub (draft, not deployed)

- **DEVELOPMENT CODE ONLY:** PR #1076 now includes authenticated founder-only `GET/POST /api/v1/pricing/ebay-research/inventory/{inventory_code}/search|preview` API routes and a five-sale review workbench in Seller Hub. The endpoint resolves only the current user's existing physical inventory with owner-scoped PostgreSQL RLS read-only transactions, checks exact confirmed identity through the pre-existing eBay target-snapshot guard, and prepares an eBay UK signed-in sold-search link. Reviewed actual paid-price claims pass through the existing exact matcher and return a non-authoritative candidate only. No eBay session cookie, paid scraper, provider call, DB insert, Store Price, Market Value, Shopify, ownership or settlement mutation. CI and authenticated deployed UI remain release gates.
- **INDEPENDENT READ-ONLY SUPABASE SQL:** `tcg.market_observations` currently has **1,083 eBay SOLD** records, 120 with sale timestamps in the last 14 days, and **zero ingested in the last seven days**. All 1,083 are `access_method=TRAWL_API` with no newer `provider_evidence.normalization_revision` (legacy). They do **not** establish fresh eligible UK paid-price coverage and must not be silently reclassified or promoted. Existing 505-item Tier 1 0-eligible baseline remains unaltered until independent new verification.
- **BROWSER BLOCKER:** The Chat browser connector again failed with `originating browser context`, so `droprate_tcg` Product Research actual paid-price readback is still NOT VERIFIED. Do not claim any improvement, sale-data sourcing or production deployment. See `docs/EBAY_SIGNED_IN_RESEARCH_PILOT_20261112.md`.

## 12 November 2026 — Signed-in eBay UK research preview (draft / not released)

- **DRAFT ONLY:** Added a no-network, no-write, human-assisted eBay Product Research preview on branch `feat/ebay-signed-in-research-preview-20261112`. It generates exact-identity signed-in sold-search links, requires manually reviewed item-level actual GBP paid-price claims and exact printing/condition, rejects duplicates/stale/uncertain sales, and reports a median candidate only for separate review. The existing exact-card matching rules are reused; the preview can never publish Market Value or Store Price.
- **ACCESS LIMITATION:** The ChatGPT connected-browser context was unavailable; the authorised `droprate_tcg` eBay account was not accessed and no live sold transactions were retrieved. This is not an automatic scraping integration or a proven provider connection.
- **NO PROD IMPACT:** No Railway service, schedule, eBay credential, Supabase mutation, Shopify product/price, owner/settlement record, R2/Cloudflare change or new paid provider. Supabase Pro and bulk hold unchanged. Scoped unit tests added; CI, genuine eBay Product Research paid-price readback, source permissions and human review remain open release gates. See docs/EBAY_SIGNED_IN_RESEARCH_PILOT_20261112.md.

## 12 November 2026 — Signed-in founder/search proof and Scryfall locator correction

- Search PR #1074 merged `6e1aef9b103040c5b0e167af18c925152554d724`; Railway deployment succeeded at 18:03:57 UTC. Full CI: 11,521 passed, 32 optional skipped. Actual signed-in search now renders the two Charmander 011/094 records; Normal and Reverse Holofoil detail both say Value unavailable. Founder stock lookup separately confirms English NM copies with £1 Store Prices, not Market Values. Catalogue detail language still Unknown: exact identity/dependency correction remains outstanding.
- Founder business dashboard is now verified under the authorised founder session. It shows six active accounts and all-owner read-only stock; personal stock/reviews remain owner scoped. Original artwork tasks belong to Sunny workspace; current founder's personal stock is empty and its exceptions are automation-related. No private photo ownership or permission was changed.
- Live first-five artwork previews: Yu-Gi-Oh! 3/5 byte-verified candidates, two set-print identity mismatches; Lorcana 5/5 byte-verified candidates; Magic 0/5 rejected for image locators. These are review-only, not published artwork or visual-printing certification. Broad founder coverage displays 21,091/67,387 legacy price references including guides, and 63,930 image links/3,457 missing; neither is UK sold/inventory valuation coverage. Independent read-only reconciliation: 69,867 raw reference rows minus 2,480 digital = **67,387 physical references**, matching the live dashboard. Fusion World has 7,595 rows (the earlier checkpoint transcribed 759). Recent eligible-method UK sold snapshots checked in the last seven days: **0**. Do not count the 21,091 guide-inclusive references as fresh UK sold coverage.
- Identified exact Magic technical defect: Scryfall's real UNH/116 response has an HTTPS cards.scryfall.io normal/front UUID JPEG with numeric `?1783944234` cache timestamp. The validator rejected all query strings. Follow-up accepts only an optional 1–20 digit bare timestamp; hostname, HTTPS, UUID/shards, front/size, exact set/collector/finish/English paper checks, redirect blocking and pending crosswalk/rights gates remain. No mirror, publication, media approval, database/R2 write or UI change. Tests cover valid timestamps, arbitrary-query/fragment rejection and byte/hash verification without rights promotion. Release CI and live five-printing readback are required.

## 12 November 2026 — Exact image selection and pricing isolation released; search follow-up

- Merged artwork PR #1073: `9215dfe082c62f015c9409b2ab1d7623ae2c0942`, Railway `8be45f67-a0a3-4605-b10c-1eef5cbec5d9`. All CI passed (11,497 backend tests, 32 optional skips). Signed-in seller collection and detail both retain **Slab photo required** after reload for the copy without a valid slab; no other owner's photo is substituted.
- Merged pricing PR #1070: `1446c927b0c64c2afabeedf5abebdab267e3a9ec`, Railway `e36acef1-d128-49e2-8981-e49b9af265fa`. All combined CI passed (11,520 backend tests, 32 optional skips), including real PostgreSQL budget/concurrency/RLS and original evidence preservation. Canonical migration workflow run `43272600193` applied only the isolated regional tables and retry_after column. No physical price/ownership/Store Price/settlement writes. Regional sources remain permission-disabled/default budget zero; bulk hold stays true, Supabase Pro unchanged.
- Fresh pre-repair Tier 1 denominator **505** CARD/SEALED copies: **0 current eligible physical UK sold values**, 249 stale, 82 ineligible reference estimates, 174 unavailable. These releases do not add sold evidence or increase that coverage. Corrected SQL denominator is 67,387 physical references (69,867 raw less 2,480 digital); R2-only source metadata is separate. Historical 90/100 artwork byte successes are not visual certification. Latias source is 404 with no replacement in exact metadata; Trunks official 260x363 image is below threshold; missing slab photos still need the actual copy.
- Signed-in session exposes seller tools; `/founders` returns to Seller Hub. Founder queue/other-owner visual verification and real physical-iPhone camera tests remain outstanding; do not bypass permissions or claim them complete.
- Live verification found broad literal catalogue search stalling. Bounded original SQL timed out at 10 seconds twice; an equivalent bound AND-term predicate returned the two exact Charmander search rows in **3.330 seconds**, without changing schema/data/RLS. Follow-up changes only that predicate; real PostgreSQL tests compare identities, order, values and ownership against the original all-terms expression (Unicode, quotes, percent/underscore and unmatched terms). CI/deployment/readback are still required for the follow-up. Rollback is a code revert/redeploy; no provider calls, new services, read-path cutover or UI changes.

## 12 November 2026 — Founder architecture decision and regional catalogue release corrections

- **FOUNDER DECISION:** Cloudflare migration cancelled. Target stack is Railway/FastAPI and jobs, Supabase Pro (catalogue, inventory, ownership, pricing evidence, media metadata and permitted Supabase Storage artwork), GitHub and Shopify. Tracker #1010 and D1/R2/Worker cutovers are historical. Preserve legacy R2 assets/backups and trace current dependencies before any read switch; verify required records/images in Supabase with counts/checksums/rendering and rollback first.
- Continue existing PR #1070 rather than another pricing integration. Replace its shared-price-cache writes with isolated catalogue context/history, durable cross-replica request reservations/leases and 429 backoff. Regional aggregates cannot become physical Market Value or outrank eligible UK sold evidence. Source display permissions and daily ceiling default closed; no provider calls or paid scrapers are activated.
- Preserve DROP_RATE_CATALOGUE_BULK_HOLD and Pro capacity policy. Context/schema changes require CI and controlled release; live counts and signed-in proof remain separate gates. See docs/REGIONAL_CATALOGUE_SALES.md.

## 11 November 2026 — exact regional Pokémon price context PR #1070 reviewed; release held

- **IN REVIEW / NOT DEPLOYED:** [PR #1070](https://github.com/pulltheorytcg/drop-rate-backend/pull/1070) adds bounded per-reference TCGdex Cardmarket EUR seven-day average and TCGplayer USD market context in GBP, with exact finish, dated FX, UK-priority UI and no physical/owner financial pricing authority. Existing no-paid-scraper decision stands. Previous head `f395fcc7a669d365b750a16c0beb5c32c887acb5` had 13 successful PR workflow runs; NEW head requires full CI re-verification.
- **REVIEW FIX IN THIS BRANCH:** A card-detail regional lookup previously passed Cardmarket **trend** into `tcg.reference_market_prices.market_value_minor` via `price_view`, despite displaying regional `avg7` as context. Now that lookup writes quote evidence while explicitly NULLing guide-derived `market_value_minor`, `market_value_high_minor` and `pricing_updated_at`. Added regression assertion and release explanation. **Code is not yet deployed or live-verified.**
- **RELEASE HOLD:** TCGplayer's published API terms restrict unapproved commercial redistribution and price aggregation; TCGdex catalogue-data licensing is not proof of downstream Cardmarket/TCGplayer price-display rights. Written rights and provider-aware daily rate guards remain outstanding, along with revised CI, mobile/browser readback, error states and rollback. [PR review comment](https://github.com/pulltheorytcg/drop-rate-backend/pull/1070#issuecomment-6803975420) records the blockers. No production DB/R2/Shopify/Railway/n8n writes, paid subscriptions or provider calls made during this continuation.
- **LIVE READ-ONLY CHECK:** Railway production logs at 18:22 UTC show Pro 8 GB and `DROP_RATE_CATALOGUE_BULK_HOLD` remains enforced with `BULK_REFRESH_DEFERRED_OPERATOR_HOLD` and `refresh_allowed=false`; original R2 catalogue generation 122674 and market generation 163207 both CURRENT, not evidence of newly repaired valuation coverage.

## 10 November 2026 — Tier 1 UK sold one-shot finished, 429 fail-closed, service removed

- **RESULT:** Single approved/published Charmander 011/094 Normal, English NM, one-page Trawl UK sold preview attempted from isolated Railway one-shot `c576f0df-be77-40b0-867e-0d0a0ee18799` after PR #1068 full CI. Provider returned **HTTP 429** (`PROVIDER_429_NO_RETRY`, `applied=false`). **Zero eligible new sold comparisons, zero new source writes, zero price changes. No automatic retry.**
- **VERIFIED DATA:** Supabase inventory `INV-3B801C9CE17B48DEA1EE0DD8AB38EA25` remained version 21, approved, Market Value NULL, Store Price **£1**; 0 new market observations or pricing snapshots after the run began. Existing five September UK sold observations are historical and cannot be promoted as fresh price.
- **CLEANUP:** Temporary service `6e207142-b925-4d88-96a5-b4d61e161d3d` deleted; service absent in Railway readback, 0 staged changes, no domains or volumes. Production live API `03abe695-4162-4b54-b1de-97c391e9b830` **SUCCESS**, /health/ready 200 at 22:21 UTC, Pro 8GB limit confirmed; operator hold `DROP_RATE_CATALOGUE_BULK_HOLD` still blocks catalogue and R2 reference refreshes.
- **NEXT GATE:** Determine provider rate-credit reset/legitimate alternative **completed-sale** evidence before any new manual single-item pilot. Do not enable bulk refresh or use Cardmarket guides, eBay Browse active offers, historic September median, or Store Price as Market Value. Ten first-tier artwork reviews remain OPEN and not auto-approved. [Full receipt](docs/ops/TIER1_FRESH_UK_SOLD_ONE_SHOT_20261110.md).

## 10 November 2026 — Tier 1 sold-only price pilot pending isolated run (no price writes)

- **READ-ONLY EVIDENCE:** Of 505 physical approved/published CARD/SEALED items, 160 had >=5 like-for-like historic UK sold records over 90 days but only 1 **unpriced** physical copy did. This English Near Mint Phantasmal Flames Charmander 011/094 has five Trawl-origin sold observations from **20–30 Sep 2026**, last ingested 9 Oct; the historical median **£1.43 is NOT a current/applicable Market Value**. The current Store Price remains £1.
- **STAGED SCRIPT, NOT EXECUTED:** `backend/scripts/tier1_fresh_sold_preview.py` restricts to the exact reviewed physical item and at most one Trawl sold API page. Force read-only DB lease, require existing maintenance admin actor, no retries or price/R2/Shopify writes, no provider listing IDs/URLs in output. A candidate is eligible only for **separate human review** if five normalized exact UK sold comps exist and at least one sold in 14 days. A 429 or any identity change fails closed.
- **RELEASE GATE:** After full CI, run once in a documented 75s-bounded, no-restart isolated Railway service with existing secret references, capture real receipt, clean up service. No changes to bulk hold/Pro plan. [Runbook](docs/ops/TIER1_FRESH_UK_SOLD_ONE_SHOT_20261110.md). Artwork 10-item exceptions remain owner-scoped and awaiting validated rights-cleared photos; do not claim repaired images.
 
## 10 November 2026 — strict sold-only Market Value display correction (in PR review)

- **IN REVIEW, NOT YET DEPLOYED:** Port existing tested PR #964 onto current main, with no overwrite of newer collection/seller code. Only fresh eligible sold-evidence `AVAILABLE` responses can populate current Market Value and sort; Cardmarket guides, stale/historical/model/retail estimates cannot appear as Market Value or recommended retail. Stored original source observations, Store Prices, Shopify listings, owner allocations and settlement records stay unchanged. Existing guide prices may disappear as `Value unavailable` until licensed sold-evidence coverage improves.
- **TEST/RELEASE GATE:** Python unit/integration/RLS, UI/mobile jsdom, n8n, Railway predeploy/ready and actual live readback. Keep Supabase Pro 8GB guard, **bulk hold active**. No database or R2 mutation. [Contract and rollback](docs/audits/2026-11-10_market_value_sold_only_display.md).

## 10 November 2026 — Founders HQ owner media review LIVE (backend/UI tests and Railway verified)

- **PRODUCTION VERIFIED:** [PR #1062](https://github.com/pulltheorytcg/drop-rate-backend/pull/1062) merged SHA `99086377638fb1e97f3d6ab88a29d669c86d3ca0`; Railway API deployment `a382f089-db13-47d4-83a0-383919cf9a27` SUCCESS, full predeploy **11,485 tests passed / 32 optional skipped**, API startup complete and `/health/ready 200`. The new premium Founder HQ `/founders` **Artwork and listing reviews** panel reads owner-scoped MEDIA Action Required records via the existing authenticated RLS API. It shows 8 priority issues by default, up to 50 on expand, and exact Inventory ID find links. It never approves media or publishes prices and fails independently on API errors; stale logout responses are ignored. Authenticated founder **browser readback not independently performed**, despite code+CI+deploy validation.
- **ACTUAL DATABASE WRITE VERIFIED:** 9 new HIGH media review tasks from 100-item R2 audit, all owner-scoped and audit-trigger-logged, plus the previously open graded-slab task = **10/10 audit exceptions tracked**; owners, media, Shopify and prices unchanged.
- **PRODUCTION SAFETY VERIFIED:** `DROP_RATE_SUPABASE_PLAN=pro`, 8 GB guard; `DROP_RATE_CATALOGUE_BULK_HOLD=true` continues to block bulk pricing and R2 media writes, with exact startup logs `refresh_allowed=false`. No staged Railway changes. **Artwork and Market Value gaps still await licensed source/physical photo reviews and real sold comparables.** [Receipt and manual founder acceptance](docs/audits/2026-11-10_tier1_media_review_queue.md).

## 10 November 2026 — Tier 1 artwork exception queue created; Founders HQ owner review panel in review

- **PRODUCTION READBACK (queue only):** Nine new OPEN, HIGH-priority, owner-scoped `MEDIA` Action Required records were inserted idempotently for the first 100-item real R2 audit. Five pending image approvals, one DEAD source, two CardTrader-source restrictions, one low-resolution R2 image. The tenth item (graded Swinub) had an existing OPEN slab-photo task. **10/10 audited image exceptions have an OPEN task**; all nine inserts were independently verified against the action-required audit trigger. No owner/price/media/Shopify/R2 objects changed.
- **CODE IN REVIEW (not yet deployed):** Founder `/founders` stock screen gains an authenticated owner-only artwork/listing review panel through existing `GET /api/v1/action-required`, with safe plain-text issue rendering, inventory navigation and logout isolation; nav from one account cannot reveal another founder's queue. JS DOM and full CI/production readback are required before marking visible in the app.
- **STILL BLOCKED:** The original 90/100 R2 byte successes do **not** prove visual or commercial rights; outstanding sources need manual review/first-party photography. EBay Browse active ask prices must not become Market Value. The 505-item read-only pricing preview still has 0 INSERT/0 UPDATE/505 SKIP. The Supabase Pro bulk guard remains held. [Detailed actions and test contract](docs/audits/2026-11-10_tier1_media_review_queue.md).

## 10 November 2026 — Supabase Pro API guard LIVE, controlled hold VERIFIED; Tier 1 image/price review complete

- **LIVE VERIFIED:** Railway API `drop-rate-api-live` deployment [`3dab404d-83cf-453f-87f7-137a7fffdeb6`](https://railway.com/project/9329767b-b092-495c-bf18-75cf69c28536) SUCCESS at 19:25:47 UTC, main `9288a0f158afbe1c15a3367858d0f704da1b076c`, pre-deploy `11,485 passed / 32 optional skipped`, Stripe selftests passed, `/health/ready=200`. Live startup logs verify **Pro 8 GB**, database **428,133,523 bytes**, remaining **7,571,866,477 bytes**, and **`BULK_REFRESH_DEFERRED_OPERATOR_HOLD` / `refresh_allowed=false`** for both catalogue pricing and R2 reference media; independent R2-first/eBay market startup jobs suppressed. Safe 7 GB pause and 7.5 GB urgent thresholds tested. The operator hold **must remain active** until a separately approved source/price and artwork rollout. No pending Railway staged changes.
- **INDEPENDENT MONITOR VERIFIED:** existing operations monitor service `4307b725-08be-47fd-b85f-b8617a785d31`, log `2026-11-10T19:01:30Z`, Pro 8 GB, healthy, no bulk-work execution (monitor refresh_allowed=true only indicates database physical headroom, not that production API permits refresh).
- **AUDIT DONE / TEMPORARY SERVICE DELETED:** bounded first 100 physical CARD/SEALED samples; 90 actual R2 byte/size/pixel checks passed with visual identity unreviewed; 5 no approved asset, 4 no mirror, 1 low resolution. Railway audit `bc923f69-c572-4b1a-89e3-819d4b8a37e9` evidence recorded in [PR #1056](https://github.com/pulltheorytcg/drop-rate-backend/pull/1056); **no database/R2 writes**.
- **PRICING PREVIEW DONE / NO MUTATIONS:** 505 approved/published physical items, 98 with at least one narrowly matched recent sold sale, 33 with 3+, but 0 currently unpriced/stale with three eligible recent sales; **INSERT 0 / UPDATE 0 / SKIP 505**. Existing stored guide/retail values are not compliant sold Market Value proof. [20-example SQL and audit](docs/audits/2026-11-10_tier1_pro_sold_dryrun.md).
- **RECOVERY GAP:** [8 COMPLETED Supabase backup inventory receipts](https://github.com/pulltheorytcg/drop-rate-backend/actions/runs/42873462449), latest 07:19 UTC; **restore not tested; no R2 backup in this scope**. No app image or market-value improvement is claimed. [Full exact deployment and release evidence](docs/ops/SUPABASE_PRO_R2_TIER1_FIRST_RUN_20261110.md); merged PRs [#1057](https://github.com/pulltheorytcg/drop-rate-backend/pull/1057), [#1059](https://github.com/pulltheorytcg/drop-rate-backend/pull/1059), [#1060](https://github.com/pulltheorytcg/drop-rate-backend/pull/1060).

## 10 November 2026 — Tier 1 R2 first page completed; Pro operator-safe activation in review

- **LIVE VERIFIED (read-only audit only):** Isolated Railway service `c0f61c4e-3a3a-459e-bcb8-ff10ff47824c` completed deployment `bc923f69-c572-4b1a-89e3-819d4b8a37e9` at 18:41:54 UTC. 100 physical CARD/SEALED items examined; 90 passed actual R2 byte/SHA/size/resolution checks (**visual identity not verified**); 5 had no approved asset, 4 no R2 mirror, 1 low resolution. First attempt hit IPv6 network error and was corrected only on temporary service. Structured Railway result was recorded on [PR #1056](https://github.com/pulltheorytcg/drop-rate-backend/pull/1056). Ephemeral service then **deleted**; no original archive/backup service altered, no SQL/R2/media write or D1 migration.
- **DEPLOYED, LIVE REPORT PENDING:** Pro plan setting was applied to existing Railway operations monitor `4307b725-08be-47fd-b85f-b8617a785d31`; wait for timed production capacity log before claiming the monitor actually reports Pro. The live API is not yet Pro-configured.
- **IN REVIEW:** Small reversible `DROP_RATE_CATALOGUE_BULK_HOLD=true` guard permits Pro capacity reporting while preventing automatic database/media refresh and separate R2-first/eBay startup jobs. It preserves existing archive and normal Shopify loops and refuses invalid values. Local/full CI, reviewed merge, controlled API deployment and live readback remain gates; **no unauthorised bulk job or automatic refresh is activated**.
- **VERIFIED READ-ONLY PRICE PREVIEW:** 505 Tier 1 physical units; 168 recent GBP UK sold observations from `TRAWL_API`, not eBay Browse sold data; 98 physical units with any matching recent sale, 33 with ≥3; none of the currently unpriced/stale items had ≥3. Conservative INSERT 0 / UPDATE 0 / SKIP 505; 20 safe sample references and SQL in [the dry-run report](docs/audits/2026-11-10_tier1_pro_sold_dryrun.md). **No values or artwork restored**; rights and provenance still require review.

## 10 November 2026 — Pro backup evidence and isolated Tier 1 R2 byte audit (staged, not deployed)

- **VERIFIED:** Supabase Pro organisation `nqfcumedzjhmnjinmyit`, healthy project `ozrxenrdladkooixutmm`, 428,133,523-byte writable PostgreSQL, and read-only Management API workflow [42873462449](https://github.com/pulltheorytcg/drop-rate-backend/actions/runs/42873462449) (eight completed backups, latest 2026-11-10 07:19:02 UTC). No restore drill; this backup excludes R2.
- **STAGED/NOT DEPLOYED:** Single-run Railway service `tier1-r2-readonly-audit-20261110` (`c0f61c4e-3a3a-459e-bcb8-ff10ff47824c`), to pin existing reviewed SHA `02859aac9734b8a7bd61196475b83376dfb8f112`, read up to 100 Tier 1 rows/actual R2 image bytes (hard 180-second timeout), save JSON result, then delete service. Never alter source archive one-shot, product media, prices or PostgreSQL.
- **NOT ACTIVATED:** The live API and operations monitor still use default Free-plan capacity policy until the explicitly approved, safely isolated Pro activation is verified in the production logs; default Free guard is currently deferring catalogue refresh. Setting Pro must not trigger unapproved bulk processing.
- **NOT REPAIRED:** A successful byte audit does not repair missing artwork or market prices; separately verified rights, exact identities, eligibility, dry-run INSERT/UPDATE/SKIP samples, and deployment/readback are required. Runbook: [Supabase Pro and R2 first-run](docs/ops/SUPABASE_PRO_R2_TIER1_FIRST_RUN_20261110.md).

## 9 November 2026 — Refresh inactive Magic D1 writer to 153,679 verified R2 records (in review)

- Current R2 source is MTGJSON English 153,679 references (151,609 released) with immutable manifest SHA `e3bda5f54affe0055ec64d7ffb943cb5cae23df8108e74f29e250f7ec63e662a`. Its protected read-only R2 source audit returned SUCCESS against #1040 main. Previously the D1 follow-on writer expected 153,662 (17 stale).
- Re-pinned the *inactive* D1 follow-on source to current SHA/count and aggregate four-source completion check to **155,505**; original exact-run SHA+GitHub-run approval and 8,000/day reservation remain. No Magic D1 rows staged by this PR, no release of unreleased card rows/artwork, no public or financial cutover. See `docs/D1_MAGIC_CURRENT_SOURCE_REPIN_20261109.md`.
- Offline CI/backend, pinned n8n/dashboard and Railway deployment receipt still required; no Supabase retirement gate satisfied.

## 9 November 2026 — Remove unrelated Magic/follow-on blocking from original-game D1 stage (PR review)

- Original-game R2 publication is already generation 122674 / 69,867 cards across Pokémon, One Piece, Dragon Ball, Naruto and 79,357 owner-free rows across five relations. The legacy D1 shadow importer had wrongly required FULL completion of Magic/sports/figures D1 follow-on before starting any legacy card stage. This serialised the four original games behind ~155k unrelated rows.
- Its private preflight now independently checks *existing* Yu-Gi-Oh and Magic/follow-on same-day D1 receipts, all D1 account size/database-slot budget, and existing SHA/source/daily row guards without requiring other games to be complete. Synthetic tests prove staging if Magic DB is absent and fail-closed if competing same-day YGO/follow-on jobs wrote, wrong manifest, or broken rows. There is **NO** change to GitHub workflow exact-SHA/run write approval nor activation.
- Critically, write-capable legacy D1 importer pins remain on **obsolete 122500 / 79,186 / old per-relation SHA** until independent protected latest-R2 byte and SHA proof is obtained. This PR by itself does NOT stage new D1 rows or remove Supabase. Runbook: `docs/D1_ORIGINAL_GAME_INDEPENDENT_STAGING_20261109.md`.
- Full CI and deployment verification pending during PR authoring; source owner, physical inventory, auth, settlement, Shopify, price data and public routes remain unchanged. Supabase exit gates 0/8.

## 9 November 2026 — Original TCG families and Magic: current R2 source proof (read-only PR)

- Live read-only source shows **69,867** original-game `reference_cards`: Pokémon 37,068; One Piece 9,007; Dragon Ball 16,626; Naruto 7,166. Current verified publication metadata is legacy R2 generation **122674** with **79,357** five-relation records (69,867 cards, 1,473 sets, 3,893 sealed, 2,062 products, 2,062 profiles), 161 parts, 29,886,526 bytes and canonical manifest SHA `977c9d114cf1aa96225e14bf5f76144cfd60ad2d85dffd82987e1197fdd4ef35`. Previous D1 importer is still pinned to 122500/79,186 and **not yet repinned or activated**.
- Magic R2 has **153,679** records (151,609 released), 98,902,731 bytes and immutable publication manifest SHA `e3bda5f54affe0055ec64d7ffb943cb5cae23df8108e74f29e250f7ec63e662a`. Its prior preflight and D1 follow-on job were pinned to 153,662. Refresh **read-only preflight** only, not yet the write-capable Magic D1 importer.
- Refreshed the legacy signed exporter to the current approved R2 publication, read-only Legacy and Magic preflight manifest/count pins, and their source-proof-only GitHub workflows. Full object-byte SHA and row identity proof must be independently passed in protected GitHub Actions before adjusting importers. No D1 write, money, owner, auth, public storefront or Shopify switch.
- Developer safety: legacy D1 writer remains conservatively blocked by the prior source pin and follow-on sequencing. Its old dependency on finishing Magic before starting Pokémon/One Piece/DB/Naruto must be reworked in the **next** reviewed source-verified importer PR. README/steps in `docs/D1_ORIGINAL_GAMES_MAGIC_SOURCE_REFRESH_20261109.md`; issue #1010 remains NO-GO.

## 9 November 2026 — Preserve original operational replay reservation across midnight (in review)

- Reproduced two offline interrupted-stage cases that returned verified replay after creating a second day's reservation for the same unchanged generation; source and checkpoint capture timestamps could disagree. Recovery now binds to the first immutable generation reservation and preserves its original parent, UTC day, row limit, capture timestamp and snapshot marker.
- Duplicate/inconsistent historical reservations, stale capture or changed parent fail closed without rewriting evidence. Already-verified retries additionally check checkpoint/head/generation metadata and all nine typed/source-JSON projections, preventing a stale success response from concealing corrupt legacy replay state. Lost-acknowledgement retries remain idempotent.
- 88 focused local replay/schedule/source/drift/preflight tests pass; 112 combined tests including the newly merged restore verifier pass (0 failed, 0 skipped). Both new midnight regressions fail against the original implementation. These simulations are not remote D1 transaction/restore or production replay proof. Exact-head CI, safe merge and deployment remain pending.
- Entire write-capable protected operational stage now requires exact commit AND run approval; push/schedule/dispatch cannot initiate an import alone. Existing read-only drift monitoring, production environment, single-writer concurrency, daily 2,500-row bound and Supabase authority are preserved. No approval variables configured or protected run initiated. See docs/OPERATIONAL_SHADOW_CATCHUP_20261108.md. Gates A–H remain 0/8.

## 9 November 2026 — Existing operational shadow local restore drill (in review; no remote restore)

- Added a bounded local-only SQLite restoration verifier for the existing operational shadow. Independently pinned private backup bytes are restored into disposable memory; exact schema/triggers, full-row hashes, nine source receipts, typed original JSON, owner/currency balances, identity/link scope and replay ancestry/high-water marks must agree. No cloud or PostgreSQL client is instantiated.
- Existing inventory replay is reused to validate journals and demonstrate recovery after an interrupted stage on the restored disposable copy. Missing reservations, wrong heads, corruption, lost triggers, unknown tables, nonempty unsupported relations and live WAL inputs fail closed. Private records and balances never enter the public receipt.
- 86 focused local restore/replay/source/preflight tests pass (0 failed, 0 skipped). This is actual local SQLite backup/restore with synthetic records, NOT a real D1 restore, all-150-relations parity or production recovery. No approved production snapshot or independent live restore receipt is available yet. Gates A–H remain 0/8; Supabase authoritative.
- CLI procedure and limits: docs/D1_OPERATIONAL_LOCAL_RESTORE_DRILL_20261109.md. Exact-head CI, reviewed safe merge, deployment and live snapshot acceptance are pending at authoring. No imports, protected reruns, schema or route switches, financial/owner writes or paid cloud operations initiated.

## 9 November 2026 — Reconciled 150 source relations; lifecycle review still pending (PR)

- Independent Supabase system-catalogue SELECT at 15:46:18 UTC captured 150 ordinary relations: 107 tcg, 6 tcg_private, 27 Auth and 10 Storage. All prior 148 names remain; the only additions are storage.bucket_lifecycle_states and storage.lifecycle_abandoned_artifacts (24,576 bytes each; estimated rows zero, not exact row counts). No application, Auth or financial record values were queried.
- Updated the existing register with fresh relation metadata and explicit provisional managed-Storage routes. These two relations are neither approved for bulk D1 copy nor excluded from runtime/restore review. The validator rejects silent rerouting, invented lifecycle exemptions and completion flags. Gate A and retirement remain incomplete.
- Discovery now includes tables, partitioned tables, views and materialized views, safely avoiding physical-size requests for plain views; same-name relation-kind drift fails closed. 23 focused inventory/preflight tests pass locally. Fresh downloaded metadata matches all 150 names/kinds; this is schema-scope reconciliation, not data parity, restore verification or zero runtime dependency. Exact-head CI, review, merge and deployment remain pending.
- Metadata-only CSV receipt SHA256: 6bf64eefcb51ba0a5b1676d787fedb87f540b8dc2ad26ba3f71158006a9e6e1a. No import, source mutation, credential, financial, authentication or production-route changes.
## 9 November 2026 — PR #1035 import release guard (unmerged; no import)

- Review found that main pushes/schedules could still start the ordinary 8,000-row YGO import without separate release authorisation. The entire write-capable job now requires maintainer approval of both the exact commit SHA and GitHub run ID; the Paid supplement retains its additional marker/date checks. No approval variables were configured and no protected run was rerun.
- All 86 focused YGO/export/shadow tests passed locally under Python 3.12. Ten release-condition scenarios cover missing/partial approvals, changed commit/run, PR/branch rejection and approved same-run retries. The new regressions fail against the previous workflow. Fresh exact-head CI remains a release requirement.
- Read-only production checks: API readiness is ready/database connected; Railway API deployment 559160b1-820d-4bf9-8c8c-da4782fac763 is ACTIVE/successful and API/n8n are online on the earlier release. This PR has not been deployed. Retirement gates A–H remain 0/8.
- Full local dependency installation is blocked by the configured package registry lacking pinned ijson==3.6.0. Focused suites do not require that package; the pin was preserved. No full-suite result is claimed.

## 9 November 2026 — One-time paid-capacity Yu-Gi-Oh D1 catch-up (PR pending; no public cutover)

- The founder confirms Workers Paid upgrade. Previously Free-blocked production D1 source/finance read-only gates now passed on the same UTC day; independent billing subscription and monthly use remain unverified.
- Original 8,000-new-rows/day quota receipt is kept unchanged. New separate immutable, source SHA/run-ID/UTC-day pinned, bounded **at most 40,000 additional new-row reservation** is permitted **ONLY 9 November 2026** on the explicitly approved protected main importer. A partial D1 crash can resume within the same original GitHub run up to its reserved target; unrelated reruns cannot spend it again.
- The last proven Yu-Gi-Oh new-generation checkpoint is 8,000/45,419 and 37,419 remaining. **The catch-up implementation is not itself a successful live import**; require new protected SHA/prefix/checksum receipt and isolated active pointer readback. The original 24,000-row generation remains intact. No storefront, financial, Auth, owner or Shopify switch.
- Offline tests for original-receipt preservation, invalid date/approval, partial retry and checksum are added; full CI and protected production readback pending. See `docs/D1_PAID_YUGIOH_ONE_TIME_CATCHUP_20261109.md`. Migration retirement tracker #1010 remains NO-GO.

## 9 November 2026 — Inactive signed atomic D1 financial Worker candidate (CI pending; NO CUTOVER)

- Added an isolated staging-only Cloudflare Worker which accepts just five HMAC-authenticated, fixed-schema event classes (SALE, CARD_REFUND, SHIPPING_ALLOCATION, SHIPPING_REFUND, PAYMENT_FEE) and transforms them into fixed, parameter-bound SQL mapped to the already-merged Python financial planners and D1 candidate schema. A mixed-owner order becomes **one** `D1Database.batch()` call: order, webhook inbox, original physical inventory line(s) and pending outbox, with D1 triggers enforcing ownership/stock/version/cost/commission and immutable ledger.
- No arbitrary caller-supplied SQL, D1 selector, permission claim, owner override, webhook listener, Shopify publish, actual payment, settlement or payout. HMAC + explicit staging flag + separate candidate DB binding; no Worker deployment, credentials, production route or Supabase writes. Candidate Worker cannot run until separately bound and enabled.
- Offline Node 22 direct Worker fetch tests exercise authenticated plan, two-owner single batch, invalid/old signatures, rogue SQL, monetary/UUID/duplicate copy rejection, D1 errors and unavailable configuration. Existing Python and full CI results, real D1 transactional behaviour, authentication and signed staging deployment still **pending**; test fakes are not real D1 parity.
- Connected migration plan: `docs/D1_INACTIVE_SIGNED_FINANCE_WORKER_20261109.md` and GitHub issue #1010. Supabase remains source of truth; no production financial or Auth cutover.

## 9 November 2026 — Harden inactive Cloudflare owner-read client host boundary (PR in review; no cutover)

- The unconnected `backend/app/d1_private_read_client.py` accepted a generic HTTPS DNS hostname with only `ipaddress.ip_address` for literal IP blocking. Short numeric loopback aliases such as `127.1` were not IP literals to that validator, creating a potential SSRF/routing hazard if future internal-worker endpoint configuration is incorrect.
- Restrict the preconfigured endpoint to an exact fixed HTTPS path on `*.workers.dev` or `*.droprate.co.uk`. Preserve existing HMAC, canonical UUID, owner isolation, response validation, no redirect, no public route, no SQL/Worker deployment and zero live D1 reads/writes from this change. Reject private/short numeric aliases, arbitrary domains and DNS helper domains. This is a security boundary in future Cloudflare-to-FastAPI integration, not a new authentication provider.
- Extend synthetic `httpx` client regression with accepted approved-domain and rejected numeric-alias, unrelated HTTPS and attacker-suffix hostnames. Local CI and Railway fresh source build/production readiness **pending** at PR authoring; no deployment success inferred from merged code. Rollback: revert inactive client/test/docs only; existing Supabase-owned production API remains default.
- Migration tracker [#1010](https://github.com/pulltheorytcg/drop-rate-backend/issues/1010); code and tests audited on 9 November. No operational source, Shopify, owner, pricing, credentials or settlement change.

## 9 November 2026 — Protected Cloudflare D1 parity restored after founder-reported Workers Paid upgrade (verified receipts; NO CUTOVER)

- Founder reports Cloudflare Workers Paid is enabled. Billing tier and remaining monthly included usage were **not independently readable** from the connected tools; overage spending is not authorised or assumed. This does not change application-side D1 write-budget receipts or migration identity/finance gates.
- At **13:47 UTC**, the previously Free-quota-blocked **read-only finance typed/source/penny parity** job [#129198228602](https://github.com/pulltheorytcg/drop-rate-backend/actions/runs/42548078246) succeeded on protected rerun: `FINANCIAL_TYPED_SHADOW_PARITY_VERIFIED; NO PRODUCTION CUTOVER`. Assertions checked financial invariants, original source SHA, typed rows and **zero source/D1 writes**. Retained artifact `operational-d1-finance-typed-no-cutover` (ID 13680256086). Scope is the existing shadow, NOT 148 operational relations or a transaction-writing release.
- At **13:48 UTC**, previously quota-blocked **read-only operational source drift** job [#129199089633](https://github.com/pulltheorytcg/drop-rate-backend/actions/runs/42577648340) also succeeded: `D1_SOURCE_PARITY_STILL_EXACT; live Supabase unchanged; NO CUTOVER`, with **zero changed/missing records** in its covered generation and **zero source writes**. Retained artifact `private-d1-read-only-source-drift-counts` (ID 13680351246). This verifies the existing nine-table scope, not complete source exit.
- Direct live Supabase read-only aggregate at **13:52:56 UTC**: `pg_database_size(current_database())=428067987` bytes, **621 physical inventory rows** and **six owners**. Current source remains ACTIVE_HEALTHY and authoritative.
- Railway production audit: latest API commit `1a56797232bf59d42844c384812e7001810ffef8` build `0e96f5a8-c663-414a-b274-73fc7ed05247` FAILED at Railpack BUILD_IMAGE (`frontend grpc server closed unexpectedly`), before Python application startup. Last successful API `ca6b352e-f80a-46ff-984c-170d3638e8fe` is ONLINE, and latest n8n deployment `33c66dde-2b61-4728-9e0d-c62d8de95705` SUCCESS. A **fresh source build and live readiness** are required before claiming the #1031 private helper runs on the API.
- **NO-GO** for public D1 reads, founder/consignor Auth switch, atomic D1 finance writer, payments, Shopify event routing or Supabase retirement. Remaining gates: all applicable relation/source parity; complete safeguarded catalogue staging and immutable R2 keys; private Worker deployment and owner isolation; external identity/roster/revocation; real D1 sale/refund/shipping/fee transaction receipts; every Railway/n8n consumer removed from Supabase; rollback/restore drill. No production data, pricing, ownership, schedule, credentials, Cloudflare config or payment action modified by these protected reruns.
- Evidence tracker: [issue #1010](https://github.com/pulltheorytcg/drop-rate-backend/issues/1010#issuecomment-6741702063). Tests: two protected workflow readbacks and existing offline jobs green. This documentation change has no runtime code paths.

## 9 November 2026 — Protected Yu-Gi-Oh source-drift column diagnostic (CI/live pending)

- Existing approved main-branch importer at 00:30 UTC failed safely on independently verified R2 source count growth beyond the 8 November 45,418-row checkpoint; the merged source-growth importer (#1015) then failed safely at 00:32 UTC on changed previously staged D1 identity fields. Neither run writes changed source identities or switches production routes. Source Supabase remains authoritative.
- Add a strictly read-only, aggregated per-column difference diagnosis for previously staged Yu-Gi-Oh D1 records versus the newly verified R2 source: source row count, retained row count, missing stable keys, changed row count and column-name counts. No actual card IDs, values, provider data, token or per-card differences are logged. Any change still raises and blocks new D1 generation creation; existing 24,000 staged rows and prior pointers stay untouched.
- Offline regression asserts precise aggregate counts, absence of sample card identities/names, and zero additional D1 writes after drift detection. CI/production receipt pending; acceptance requires diagnostic evidence, then a separately reviewed policy for any permitted display-metadata changes. No automatic ownership/price/financial changes.

## 9 November 2026 — D1 capacity status follows verified source count

- Corrected the read-only Cloudflare capacity GitHub status publisher so it takes `yugioh_source_rows` from the verified D1 capacity report instead of assuming immutable 45,418 rows. Strict range/type and no-write guards remain; a newer partially staged generation is correctly PENDING rather than falsely FAILED or prematurely green.
- Added static workflow regression assertions. CI and live readback are release gates. This workflow does not import, delete or modify D1 objects, routes, prices, owners, authentication or settlements; Supabase exit remains blocked until independent runtime/finance/auth cutover verification.
- Related #1010 and PR #1015; standalone follow-on correctness patch.

## 9 November 2026 — Yu-Gi-Oh D1 retained-generation source growth (review/CI pending)

- The protected Yu-Gi-Oh R2→D1 stage previously expected 45,418 source references while the current verified source can grow; strict equality stopped the existing 24,000-row partial stage. This change accepts only an independently verified current source with at least the prior approved count (maximum 50,000), preserving existing D1 rows and daily quota receipts.
- Before appending a distinct current-manifest generation, compare every previously staged immutable card against the new source by stable key and all canonical identity fields. Changed/removed keys, malformed metadata, more than two generations, incomplete active generations and corrupt staged rows fail closed. No generation is silently relabelled or removed; the old active pointer stays until exact full new-generation checksum/readback and atomic compare-and-swap.
- Offline regression coverage added for 23→24-card source growth, resumed 7-row daily quotas, retained old rows and rejection of changed identities. No network test, production Cloudflare import, production routing switch, financial writer, Supabase data change, plan upgrade or rollback claimed. CI and protected live import readback are mandatory before classifying this as released.
- Linked tracker: https://github.com/pulltheorytcg/drop-rate-backend/issues/1010.

## 8 November 2026 — Existing Lorcana D1 generation refresh (CI pending)

- Live recheck found current R2 source differs from the earlier D1 generation. Extend the existing importer/database with append-only generation refresh, resumable exact readback, daily quota receipt and compare-and-swap activation.
- Previous source identities and generation retained; removals/decreased counts require review. A deferred refresh publishes pending parity. No production catalogue route cutover.
- See docs/LORCANA_D1_REFRESH_20261108.md. Local importer/YGO simulations passed; fresh protected live parity remains required.

## 8 November 2026 — Version-aware immutable inventory shadow catch-up (CI pending)

- Extend the existing protected operational staging workflow with field classification, immutable generation replay, per-item version high-water mark, private journal, persistent daily reservation and independent source recapture.
- Typed D1 fields and original JSON now receive exact readback comparison. Partial generations stay quarantined; financial/ownership/Store Price changes remain blocking. No production read/write or authentication cutover.
- See docs/OPERATIONAL_SHADOW_CATCHUP_20261108.md. Local simulations passed; live parity remains unverified until protected deployment receipts.

## 8 November 2026 — Supabase exit evidence and dependency inventory (PR pending)

- Rechecked merged migration PRs and downloaded current count-only staging artifacts. D1 shadow has 94 changed inventory hashes; YGO 24,000/45,418; follow-on and legacy remain deferred. No cutover authorised by these results.
- Added a read-only tracked-code dependency inventory that emits paths/categories/line numbers, never source values; historical SQL and docs remain distinct from runtime candidates.
- Live exit tracker: https://github.com/pulltheorytcg/drop-rate-backend/issues/1010. See docs/SUPABASE_EXIT_TRACKER_20261108.md for stage gates, evidence and limitations. No UI or production connection changes.

## 7 November 2026 — MTGJSON registry revision repair (local tests passed; not deployed)

- Align the source registry's stale v1 metadata revision with the existing v2 downloader, preserving strict permission and checksum enforcement. No UI, price, schema, integration or capacity-safeguard changes.
- Add a regression through the real registry-to-downloader entry point and reject the old descriptor explicitly. Affected local suites pass with simulated upstream data; production import and CI remain separate verification gates.
- See [repair and rollback notes](docs/MTGJSON_REGISTRY_REVISION_REPAIR_20261107.md). This is an isolated Cloudflare migration repair, not completed pricing recovery or a production cutover.

## 7 November 2026 — Full slab tiles and reviewed raw-card reference fallback (CI pending)

- Founder and consignor Collection grids now give graded items a taller **uncropped** object-contain image frame on desktop and mobile, keeping the grading label and full slab visible.
- Private reference precedence: owner first-party slab → certificate-matched approved grader slab → certificate-matched approved grader raw card → exact catalogue art **only for staff-verified graded physical items**. Last fallback is explicitly labelled **not a slab photo** or grader image. No owner/rights/price/Shopify/eBay changes.
- Production SQL read-only check: PSA 9 Charizard V certificate 62398872 selects approved exact Darkness Ablaze 019/189 TCGdex art (no stored PSA photo); PSA 10 Mega Charizard X ex still selects its exact official slab image. No production records changed.
- Tests cover Python provenance gates and UI captions/mobile layout. See [full-slab fallback plan](docs/GRADED_FULL_SLAB_RAW_REFERENCE_20261107.md). **CI, merge, deployment and signed-in owner acceptance pending verification.**

## 7 November 2026 — Private certificate images and highest-value-first Collection (PR pending CI)

- Read-only production audit: 12 active graded copies (Founder 1: 8, Founder 2: 1, consignor: 3). Seven approved Founder 1 slabs have approved, exact certificate-bound PSA/ACE front images, presently `INTERNAL_REFERENCE_ONLY`. Eight graded image requests showed 404 before this fix. Other slabs have no qualifying recorded provider front image.
- Scope: authenticated founder/seller collection now accepts approved, exact-owner/Inventory ID/certificate-matched PSA, ACE, BGS and CGC provider images for private reference display only; first-party photography still takes precedence. The original rights tier and Shopify/eBay photo publication checks are unchanged. Missing, revoked or wrong-certificate images remain unavailable, not replaced with raw art.
- Both Collection screens initially request existing `value_desc` sorted pages, unvalued items last; retain explicit manual sort and migrate old implicit updated-sort preferences. No pricing algorithm, inventory, ownership, schema, Shopify, payout, media approval or R2 changes.
- Regression updates cover all four graders, wrong provider, first-party precedence, media SQL provenance, cache versions, default sort and saved-sort override. CI/merge/deployment/live authenticated device acceptance remain **UNVERIFIED** at authoring. See `docs/PRIVATE_GRADED_COLLECTION_REFERENCE_20261107.md`.

## 7 November 2026 — eBay first-party photo publication safety (PR in review; NOT deployed)

- Live read-only SQL: the sole eBay listing link remains ERROR / PUBLISH:400, GBP 35, no stored offer/listing ID and no publication timestamp (last attempted 4 Nov 14:21 UTC). The connected EBAY_GB seller record is READY with all three API business policy IDs; this does **not** establish eBay seller registration/payment verification. Previous authenticated Seller Hub inspection showed missing payout and selling-cost payment methods and individual-account status.
- The approved Luffy ST10-006 PSA 9 physical copy has two PSA-provider images marked \`INTERNAL_REFERENCE_ONLY\`, not \`FIRST_PARTY_CAPTURE\`. Current eBay publisher and owner detail readiness SQL check VERIFIED/APPROVED/READY but omit image rights tier, origin and graded capture context. This could accept reference-only images for a public sale.
- Scoped code repair: require owner- and inventory-bound \`FIRST_PARTY_CAPTURE\` front/back images from actual founder or consignor upload, verified/approved and active, and \`GRADED_SLAB\` capture context for graded copies. Align the owner UI's nine-point eBay preparation check with the actual publisher. Do not substitute PSA reference images or relax media rights. Existing unique SKU offer recovery, owner/price/policy gates and retry handling remain unchanged.
- PostgreSQL fixture tests now exercise the real publisher photo SQL and owner detail readiness SQL, including provider-only photos, foreign owners/copies, revoked/pending images, wrong capture context and raw-vs-graded behavior. **CI, merge, Railway deployment, seller onboarding, approved first-party photo capture and live eBay publication all remain unverified.**
- No new item/offer, DB migration, inventory ownership, storefront price, settlement or production environment change is part of this PR. Live acceptance requires eBay seller verification and actual rights-cleared front/back photos before a controlled founder-app retry; require real eBay listing ID and URL for success.

## 7 November 2026 — DR101 existing Cloudflare artwork Worker release gate (PR pending CI)

- Verified GitHub Actions run [42308082427](https://github.com/pulltheorytcg/drop-rate-backend/actions/runs/42308082427) provisioned the named **EMPTY** artwork-only D1 shadow with two exact schema objects; this was an independent successful 6 November remote receipt, not an inference from merge. Current worker code remains **not confirmed deployed**, and no new-game card images are published.
- Added a **manual-only, variable-gated** release workflow for the existing HMAC-only Cloudflare Worker with read-only exact-account D1/schema preflight, explicitly supplied existing R2 bucket, independent limited-scope Worker credential and HMAC secret, pinned Wrangler, and safe public-route 404 / bad-signature 401 smoke tests. No n8n DR95 activation, public artwork pointer, market values, Shopify, owner/finance or R2 image-write changes.
- [DR101 exact setup, tests and rollback](docs/DR101_PRIVATE_ARTWORK_WORKER_RELEASE_20261107.md). **State: IN REVIEW** until PR CI, separately configured Cloudflare Worker token/bucket/HMAC credentials, manual release, remote deployment receipt and both network smokes are verified. A private evidence queue or empty D1 does not solve #966 rights/printing requirements.

## 7 November 2026 — DR-100 first-party graded Shopify photo audit (CI pending)

- Built an hourly, deterministic **owner-scoped** audit of existing non-test published Shopify graded inventory. The current 506 published physical item links include 8 graded copies; no READY approved `FIRST_PARTY_CAPTURE` slab front/back photos are in the media registry. Certification-image records remain `INTERNAL_REFERENCE_ONLY`.
- Existing Shopify sync will emit/reopen idempotent HIGH Action Required `SHOPIFY_PUBLISHED_GRADED_PHOTOS_MISSING` for each exact physical copy without both first-party rights-approved READY sides, and close only that code when proof is obtained. Owner ID and inventory ID must match. The audit will not unpublish, relist, change stock, ownership, price, sales or founder review overrides. No bulk reference writes. Audit exceptions are included in SHOPIFY_SYNC heartbeat.
- [DR-100 safety details](docs/DR100_SHOPIFY_GRADED_IMAGE_EXCEPTIONS_20261107.md). **CI/deployment not yet verified as of writing.**

## 7 November 2026 — DR-99 verified market-expiry regression repair (CI pending)

- The legacy catalogue browser and /market-values can still display an old reference quote when its seven-day observed/updated timestamp is recent but its explicit `expires_at` passed. Live Supabase checked: **all 59,693 legacy market-price rows expired by 4 November 2026**, and no unexpired Market Value rows remained. Repair gates every m/b reference and sealed market value by `expires_at > now()`, makes coverage report expired evidence as `STALE_EVIDENCE`, and prevents provisional Cardmarket canonical snapshots populating Market Value via `STORED_SNAPSHOT` filter. No expiry extension or new pricing provider is claimed.
- Shopify SQL audit: all **506** approved for-sale physical copies show non-test `PUBLISHED` inventory links and valid product/variant GIDs; zero publication candidates. Exact Shopify GraphQL storefront/item-image readback still outstanding. **Eight** graded physical copies have no verified ready `FIRST_PARTY_CAPTURE` store photos in the database, but existing founder certification review/overrides must be checked individually; no silent delisting.
- Artwork R2 reference mirrors: 66,218 verified and 4 source-unavailable retries; legacy Pokémon refs missing 3,475 image sources. R2-first source references: 204,411 metadata records across 6 active partitions; commercial exact-print artwork and sold-evidence inputs still unavailable. Riot Riftbound App-specific key/approval missing; no unauthorized ingestion.
- Tests/docs: [DR-99 runbook](docs/DR99_MARKET_EXPIRY_AND_SHOPIFY_MEDIA_AUDIT_20261107.md). **Status at authoring: under CI; not yet merged/deployed.** Do not claim full four requested features finished.

## 7 November 2026 — DR-98 private R2 artwork/Market Value evidence bridge (staged)

- New six independently scheduled, source-specific DR98 workflows run 15-minute signed FastAPI commands to convert previously published **R2-first catalogue source shards** into immutable, SHA-256 verified private R2 evidence worklists. No Supabase card bulk writes; no new image rights, Market Value, owner, stock or Shopify publication authority.
- The backend derives canonical source keys, exact print identifiers, release dates, potential identity-review requirements and the remaining distinct image/UK sold-price proofs, with 6 shards (up to 3,000 candidates) per bounded run. Source binding is verified against active SQL publication both before and after R2 IO. Duplicate writes are idempotent; stale generations fail closed.
- This **does not yet download/publish new game artwork or provide values**: rights-approved image sources and permitted UK sold evidence adapters remain outstanding; Cloudflare artwork Worker/D1 live staging deployment unresolved, as does full legacy Supabase 400MB capacity migration and Riot Riftbound access.
- [DR-98 security and rollout guide](docs/DR98_R2_ARTWORK_MARKET_EVIDENCE_BRIDGE_20261107.md). CI and live activation pending verification. 

## 6 November 2026 — DR-97 Pokémon/One Piece/Naruto/Dragon Ball/Riftbound release scouts (staged)

- Eight independent **initially inactive** n8n schedules added for TCGdex Pokémon; One Piece official/Punk; Dragon Ball Masters/Fusion; Naruto Kayou/Bandai; Riot Riftbound access readiness. Signed FastAPI route delegates to existing legacy catalogue adapters and shared daily advisory lock, with daily due checks and Supabase capacity fail-close.
- Last production check: Supabase ~430 MB, bulk data updates must remain **DEFERRED_CAPACITY** until Cloudflare data migration or safe archive frees space. No false publication claims or duplicate network loads.
- Riot Riftbound requires official App-specific API access or written licence before importing or mirroring; status is **DEFERRED_RIOT_APPROVAL** only. No unofficial asset scraping.
- CI must prove source signing, user/admin permissions, capacity, retry failures, source drift, guarded offline n8n backups and exact activation. New source-check successes do not approve artwork, physical slabs, Shopify listing, prices or owner changes.
- [DR-97 runbook](docs/DR97_LEGACY_RIFTBOUND_RELEASE_SCOUTS_20261106.md). Production activations require subsequent readback.

## 6 November 2026 — Per-game new-release automation DR-96 (staged pending n8n activation)

- Six separate **inactive** n8n release scouts created for YGOPRODeck/Yu-Gi-Oh, Lorcast/Lorcana, MTGJSON/Magic, two selected sports feeds, and curated figures. Daily or weekly staggered schedules, DR-90 error routing, HMAC-signed FastAPI source commands. Existing background importer remains; a shared advisory lock suppresses duplicate overlapping downloads.
- Backend source cadence: Lorcast and MTGJSON can refresh daily; YGOPRODeck remains 48h to respect its published two-day cache; sports/figures retain weekly policy. Immutable R2 metadata generation re-upload is skipped when fetched provider revision is unchanged. No new provider URLs, unapproved source, live price, owner, Shopify product, grade/slab or copyright/approval rights are inferred.
- Existing Pokémon, One Piece, Dragon Ball and Naruto metadata maintenance is separate and currently subject to SQL capacity guard; Riftbound source remains gated on Riot API approval. Commercial artwork per-print mappings and live Cloudflare D1/Worker image publication are **not** solved by these metadata-only scouts.
- [DR-96 detailed runbook](docs/DR96_PER_GAME_RELEASE_SCOUTS_20261106.md). Do not mark active until persistent n8n publication and signed execution are verified.

## 6 November 2026 — All-eligible artwork n8n controller DR-95 (in review; NOT automatically publishing new games)

- Production n8n deploy logs at 22:24 UTC confirmed existing DR-94 approved canonical artwork workflow already **ACTIVE**. The separate API reference-image worker also runs, but defers because live Supabase was **430,484,627 bytes**, above the 400 MB bulk-refresh guard. Current verified mirrors: **66,218** legacy reference images + **401** canonical image mirrors; four reference retries remain. Do not duplicate these workers or relax the capacity guard.
- Added source-controlled, **inactive** DR-95 hourly HMAC-signed workflow and deterministic FastAPI `/api/v1/automation/commands/storage/refresh-eligible-artwork` orchestration. DR-95 ordinarily requests **zero canonical downloads** (DR-94 already handles these) and automatically delegates legacy reference work to the live API worker. An explicitly permitted failover can process small batches after SQL capacity clearance, with exact source/rights recheck and immutable R2 SHA-256 receipts. New R2-first metadata-only card references **do not gain images or Shopify publishing rights** through this controller.
- Security/failure tests: invalid HMAC command schema, 0–5 canonical and 1–20 reference bounds, capacity deferrals, double-worker suppression, error receipts and reference-only separation. No AI price/owner/Shopify changes. DR-95 must pass CI, n8n stored-definition/DR90 routing and a signed production pilot before being activated; workflow provisioner imports it inactive by default.
- [Runbook and evidence](docs/DR95_ARTWORK_AUTOMATION_20261106.md) · [Artwork workstream #966](https://github.com/pulltheorytcg/drop-rate-backend/issues/966).

## 6 November 2026 — New-game artwork exact-ID preview pilot (PR pending; NOT deployed)

- Live Supabase read-only source registry: R2-first Yu-Gi-Oh 45,418, Lorcana 3,505 and MTG 153,662 metadata references; none are proven reference-art image deliveries. Existing 66,218 VERIFIED R2 reference images cover original games only.
- Added disconnected, read-only, max-25-candidate YGO and Lorcast artwork preview functions with exact reference identity, official-host locator checks, alternate-art ambiguity rejection, and rights/printing-review status. Unit cases cover wrong print, malicious URLs, missing permission, duplicate keys and scope. Source adapters, snapshots, DB/R2/Shopify/media publication and prices are **unchanged**.
- Source metadata access is not commercial card-image permission. Every candidate remains pending publisher rights and visual/byte verification; no live UI change, R2 image mirror or Shopify photo was created. Read [pilot design](docs/EXPANDED_ARTWORK_PILOT_20261106.md) and [issue #966](https://github.com/pulltheorytcg/drop-rate-backend/issues/966). CI/PR review and real-source pilot are distinct pending gates.

## 6 November 2026 — FULL source-verified reference R2 image bytes and all 1,083 eBay sold rows independently backed up

- **21:19 UTC, real Railway deployment** `bed6c419-5a15-47b2-895b-ade96a38ae4f`: ALL **66,218** R2 objects linked from source-`VERIFIED` reference images + **401** canonical/provider media objects (**66,619/66,619**, 5,785,719,660 recorded bytes) had byte size, WebP and SHA256 readback verified; **0 errors**, full scoped reference coverage. Private receipt SHA256 `86613aef6139432bfd069b20eb83c240f59ec17ab2ea0f48dabc0bbfd118a0e2`. Four reference images remain `RETRY` and are not verified.
- **21:22 UTC, real Railway deployment** `5be5b623-19ea-4439-ac7b-1b1c09365d32`: all **1,083** source-classified UK eBay sold observations copied to private immutable R2 with exact byte and source record roundtrip, excluding potentially sensitive provider JSON. Private report SHA256 `6946342d6e1ebadbcbeca3350d047fb46610efc85b341e8f65102bca7b8d714f`. Not a Market Value publication, usage-rights approval, or full price-history migration.
- **CRITICAL remaining link/photography gap:** these 401 canonical/provider images are NOT first-party photographs of inventory copies. Live 21:27 audit: **621** physical items, including **12** graded; **0** have an inventory-linked R2 mirror. Correct physical-copy/slab image and owner-scoped scan upload still block media cutover, despite valid catalogue artwork bytes.
- [Full live receipts and limitations](docs/CLOUDFLARE_R2_FULL_MEDIA_AND_UK_SOLD_LIVE_RECEIPTS_20261106.md). Supabase live, no founder/consignor Auth switch, D1 settlement cutover or money movement.

## 6 November 2026 — VERIFIED R2 byte audit, explicit copy-photo gap and sold-evidence shortage

- One-shot Railway R2 byte-readback deployment `e27e8689-26cd-4bb6-bee0-329cabe0fd72`: **481/481 actual R2 objects passed downloaded SHA256, size and WebP checks** (all 401 *canonical* `media_object_mirrors` + 80 stratified provider references). Private receipt SHA256 `e805b45c73fa68f99648edd9a448aeb18f5984b50d4e1797b830b700d27b5046`. This is NOT 481 photographed physical copies. Full 66,218 reference-image byte verification has a separate explicit one-shot job and must not be marked complete before its own readback.
- Live source: **621 physical items, 12 graded**. Only **43** items have linked `media_assets`, of which most are provider artwork; **0/621** have a linked R2 mirror for a physical item. Exact inventory/slab photo capture and private first-party storage remain a distinct migration blocker.
- Market evidence: 1,083 eBay `SOLD` rows (1,040 recent GB positive across 145 product IDs), 5,158 Cardmarket `PRICE_GUIDE` rows. None of these aggregate counts alone certifies final legally usable Market Value. RRP, guide and asking must never be silently published as Market Value.
- [Full source-backed image and pricing audit](docs/CLOUDFLARE_ARTWORK_PRICE_EVIDENCE_AUDIT_20261106.md). Production is still Supabase; no auth, multi-owner finance or store cutover.

## 6 November 2026 — 67,801 real operational source records backed up and read back in PRIVATE R2 (10/11 approved relations)

- One-shot Railway [verified deployment](https://railway.com/project/9329767b-b092-495c-bf18-75cf69c28536) `36a888c4-a5f5-4b23-8d1a-8a8e35317c5e` completed at 20:16:26 UTC and produced `PRIVATE_OPERATIONAL_R2_PARTIAL_SOURCE_VERIFIED`, `r2_uploaded=true`, 10 verified relations, source SQL writes 0 and private manifest SHA256 `419698b6856f3cdef5ca57558e44397e919878f425c8957abfe7b1898416c3d4`. The 10 full-source tables contain **67,801 original records**; 66,222 of these are reference-image *metadata*, not verified image bytes.
- `owner_memberships` was explicitly excluded: the maintenance account sees **1/6** rows under existing RLS. The separate protected-main operational **D1** run already verified **all 6 memberships** as part of 1,184 real source records, but that does not complete 11/11 R2 nor authorise cutover. Supabase/Shopify production remains unchanged.
- Read [actual private R2 readback receipt](docs/CLOUDFLARE_PRIVATE_R2_OPERATIONAL_LIVE_READBACK_20261106.md). Continue strict source-snapshot reconciliation, sensitive audit/price data review, media bytes, replacement Auth, remaining table scope and operational access/rollback testing. This is **no longer an unexecuted backup design**, but it is a **partial** R2 checkpoint only.

## 6 November 2026 — 1,184 REAL business records verified in PRIVATE Cloudflare D1 (No production cutover)

- [Protected-main run 42283108326](https://github.com/pulltheorytcg/drop-rate-backend/actions/runs/42283108326) succeeded at 19:51 UTC from PR #946 merge `db660dce5c65096c96faeb7b098fecf08b6ef989`. The existing privileged Postgres connection was used for a **read-only, repeatable-read** snapshot through protected GitHub Actions; no app RLS policy or login privilege was changed.
- Exactly **1,184 source rows** now have matching source identity/hash readbacks in the isolated private D1 shadow: **6 owners (3 founder + 3 consignor), 6 memberships, 621 physical inventory, 3 orders, 3 order items, 13 immutable ledger, 3 refunds, 14 Shopify webhook records, and 515 media asset metadata**. Nine source-table receipts and all owner/currency ledger sums matched. Source SHA256 `b82fe8a43aba41b2835283fd3c588bececcb705f18afb2ffcba5b39d36ad54cc`.
- **Do not confuse this with full Supabase exit:** D1 generation remains `STAGING` with no production pointer, no user/Auth cutover, no R2 byte-level artwork/price/archive confirmation, no payment movement and no deletion of SQL. Source mirror metadata and referenced-catalogue fingerprints are not claims of verified artwork bytes. See [source receipt](docs/CLOUDFLARE_OPERATIONAL_D1_REAL_SOURCE_RECEIPT_20261106.md).

## 6 November 2026 — RLS-safe private R2 source checkpoint follow-up (In review)

- [PR #944](https://github.com/pulltheorytcg/drop-rate-backend/pull/944) merged the **11-table** private source archival worker with all required CI checks; merge is code, not proof any R2 operational row was transferred.
- Actual Railway read-only dry run on maintenance actor verified **only 1 of 6 owner-membership rows** are visible under existing `tcg_api` RLS. The prior all-or-nothing export failed closed. No R2 write was requested, no Supabase rows were changed and no D1 business rows were imported.
- New follow-up skips **entire** tables when RLS full-source parity cannot be established and publishes only a source-exact private *partial* manifest if other tables pass, naming each blocked relation. Never export 1/6 memberships or represent 10/11 as complete. All source columns/types, identity checks and read-only typed roundtrip remain pinned. Standalone private archive is not a transactional D1 cutover; matching owner membership and any other blocked data must be exported under separately reviewed restricted admin access.
- A distinct one-off Railway service dry-run pinned to this PR commit is an integration test, not production acceptance. Full source capture, D1 owner/ledger parity, artwork bytes, market history and Supabase Auth retirement remain pending. Do not relax RLS, force a full-coverage success or spend without approval.

## 6 November 2026 — Private R2 source checkpoint for real ownership, finance and media metadata (In review)

- Built a one-shot, **read-only source-consistent** PostgreSQL → private R2 checkpoint worker for 11 reviewed, approved operational tables: owners, membership, 621 physical inventory, orders/items, ledger, refunds, Shopify webhook inbox, media assets and mirror metadata, reference artwork-mirror index records. Source counts at the 6 Nov read-only audit are documented in [checkpoint scope](docs/CLOUDFLARE_PRIVATE_R2_OPERATIONAL_SOURCE_STAGE1_20261106.md).
- It exports every original column, validates fixed primary-key identity and complete row counts in one repeatable-read snapshot, uses private immutable SHA256 object keys, verifies actual R2 download and reconstructs each record through **read-only** PostgreSQL typed JSON. A final R2 manifest is only published after every source passes. Production D1 remains empty; backup source values are not new Market Values.
- No `auth`, OAuth/Stripe/eBay tokens, customer sessions, payment-card details, active settlement moves, existing SQL delete/UPDATE or store read switch. Explicit opt-in on an existing dedicated Railway service is required for R2 upload; default is offline verification. Added fail-closed tests for tampering, id collisions, schema mismatches and RLS actor checks.
- Read-only content review found 157/46,577 audit rows and 13/6,241 market-observation rows with credential-like text patterns (false positives possible). These two raw-JSON tables are **excluded**, untouched and require a separately protected credential-sensitive archive path. Schema/SQL type allowlist is pinned to a 6 Nov production metadata manifest; a new source column blocks export.
- **Status: In review; not executed in production.** Confirm CI and actual Railway source snapshot/R2 typed readback before reporting rows moved. This backs up only 11/148 source tables; it does not complete full Supabase exit, operational D1 parity, artwork bytes, complete price history or sign-in replacement.

## 6 November 2026 — Cloudflare operational D1 private schema provisioned (Live verified; NO data cutover)

- PR #942 merged at `c6222b4420949196b847f2b40a75bf8b8789ae67` after complete backend and D1 schema CI passed. Protected-main GitHub [run 42271327650](https://github.com/pulltheorytcg/drop-rate-backend/actions/runs/42271327650) created `drop-rate-d1-operational-shadow-20261106`, read back **32/32** exact named operational schema objects, and published `drop-rate-d1-operational-schema-only: success`. DDL source SHA256: `bbae6a1b909069fd50e2f038abfa4659a1bc46ec86d557b443d75949f0cef9f9`. This is **an empty, isolated D1 schema** with no production route, not proof of imported inventory, values or financial records.
- Supabase read-only exact source counts at 18:29:21 UTC: 621 physical inventory records, six owner records, 515 media assets, 401 physical media mirror records, 66,222 reference mirror index records of which 66,218 marked VERIFIED with hash/key, 59,693 market quote rows, 27,676 catalogue quote rows, 6,241 market observations, 92 history-R2 archive receipts totalling 117,148 archived history rows, 13 ledger rows, three orders and three order items. These are registry counts, not independently re-downloaded asset bytes, unique Market Value coverage, or seller payments.
- The source remains PostgreSQL. **No owner/consignor, Shopify, user login/Auth, media binary, price history or monetary data was transferred by the D1 schema-only run**; all protected operational cutover, cross-owner authorisation, exact typed R2/D1 restore and financial reconciliation gates remain outstanding. No bulk cap raised, no paid Cloudflare plan, no Supabase deletion and no production feature flag changed. See [live receipt](docs/CLOUDFLARE_OPERATIONAL_D1_SCHEMA_LIVE_RECEIPT_20261106.md).

## 6 November 2026 — Full Supabase exit coverage register and fail-closed live-schema preflight (In review)

- Founder confirms migration of the **entire** Drop Rate stack away from Supabase to Cloudflare R2 + D1, not merely Magic or reference catalogues. Retain Shopify, Railway/FastAPI and n8n in their existing roles. A separate replacement identity provider and D1-native financial/permission implementation are required; neither is a database-string swap.
- Read-only live PostgreSQL system-catalogue audit identifies **107 tcg application tables, 6 tcg_private, 27 auth and 8 storage relations**; tcg has **128 functions, 156 custom triggers, 272 RLS policies, 185 foreign keys, 396 indexes**. The full database was **430,476,435 bytes at 17:52:40 UTC**, above the unchanged bulk-ingestion guard. Numbers are dated and relation row estimates are not actual export parity.
- Added `docs/CLOUDFLARE_FULL_EXIT_TABLE_REGISTER_20261106.json` with an explicit target/route for all **148** source relations; `tools/cloudflare_full_exit_preflight.py` rejects missing, new, wrongly categorised or duplicate tables and optionally verifies live metadata with the existing maintenance-admin and a read-only SQL transaction. New regression tests check inventory/ledger isolation, asking vs Market Value, Auth token non-copy and schema drift. See `docs/CLOUDFLARE_FULL_EXIT_EXECUTION_20261106.md`.
- Existing real GitHub execution receipts: Lorcana 3,505 D1 parity success; Yu-Gi-Oh 8,000/45,418 (6 November daily staging receipt spent); follow-on 0/155,488 pending; typed legacy 0/79,186 pending. Approved source R2 manifests and partial shadow are **not** live operational D1, price, media, authentication or ledger cutover.
- **Status: In review.** In addition to the full register/readonly schema preflight, this PR now includes `database/cloudflare_d1/0001_operational_shadow.sql` (isolated exact-owner inventory, orders, reservations, refunds, Shopify allocation, append-only ledger/audit, private image metadata), `0002_market_value_shadow.sql` (eligible sold-based GB GBP value only, separate guide/asking/missing), SQLite regression suites, and an account/slot-guarded protected-main workflow to provision the **empty operational D1 shadow schema** without importing customer data. A successful schema-only run is NOT live business cutover. Existing catalogue D1 jobs retain their daily source gates. No Supabase SQL row exports, R2 data/media transfer, customer/price/Shopify/ownership/settlement writes, auth switch, Cloudflare spend/plan change or production routing/retirement. Full operational source snapshots, price-history/media transfer, user migration, and end-to-end ledger parity remain unverified; CI, D1 schema readback and independent rollout review required.

## 6 November 2026 — Branded logos for three game browse tiles (in review)

- Local transparent/source-original PNG game marks added for Yu-Gi-Oh!, Disney Lorcana and Magic: The Gathering, using the existing 78px contain-fit logo tiles and automatic text fallback on broken image load. Exact game identifiers, search navigation and set mapping are unchanged.
- Browser game art, server set-art fallback registry and source manifest now agree. The original files have documented third-party upstream provenance, byte sizes and SHA-256 checksums; this is **not a commercial-use licence**, so usage rights remain a pre-release review item.
- Added regression coverage for client/server/source mapping parity, file integrity, checksums and unknown-set fallback. Bumped the owner page script cache key.
- Status: **In review**, with CI and authenticated mobile/desktop visual verification pending. No catalogue or pricing records, inventory, ownership, settlement, Shopify assets, runtime services or production deployments were changed.

## 5 November 2026 — Market-value source and capacity recovery reconciled; no production change

- Read-only Supabase, Railway and GitHub checks confirm PostgreSQL **430,419,091 bytes** (5 Nov 18:11 UTC), above the existing **400,000,000-byte** bulk refresh pause; live API logs still record `BULK_REFRESH_DEFERRED_CAPACITY`.
- The 5 Nov 00:12 UTC receipt recorded **39,680/67,217 (59.03%)** current *original SQL reference prices*, including Cardmarket guides, not eligible sold-market-value coverage. Published TCG source references total **269,599** after Yu-Gi-Oh!, Lorcana and Magic metadata-only R2 imports; their market-value/artwork coverage has not been established. Riftbound remains unpublished.
- Existing 3 Nov R2 backup has a verified typed restore of **87,369** complete market/catalogue quote rows. It reclaimed **0 SQL bytes**; it is not permission to delete/overwrite SQL, relax the capacity guard or report a refreshed price.
- Measured **133** distinct catalogues with last-seven-day eBay V4 snapshot dates, not a guarantee of strict comparable or sell-grade eligibility. Original SQL artwork URL gap remains **3,316**; the 380-candidate exact TCGdex repair returned HTTP 404 for all 380.
- Documented source quality, accurate denominators, capacity options, R2 cutover parity/rollback, permitted new-game sourcing and test gates in [the 5 November recovery report](docs/MARKET_VALUE_RECOVERY_20261105.md). **Documentation only; no source, financial, inventory, media or production mutation.** Owner decision remains necessary before any paid capacity upgrade or physical SQL price-payload cutover.

## 4 November 2026 — Manga demographic expansion deployed; signed-in acceptance pending

- PR #908 merged as `d0adc8d6303c3f3e1096eef63af0bb6834e9b22b` with
  the full GitHub Backend checks and R2-first catalogue safety suites green,
  including PostgreSQL 17 group-query, SQL binding and owner-visibility tests.
- Exact Railway `drop-rate-api-live` deployment
  `a7a39c7a-2df4-48e9-ab2f-201c102762a7` reached SUCCESS after 10,109
  pre-deploy tests passed (28 optional skips); startup completed and
  `GET /health/ready` returned HTTP 200 at 18:16:51 UTC.
- Post-deployment read-only SQL using the **52-key deployed allowlist**:
  Shōnen 129, Shōjo 57, Seinen 69, Josei 6, Unclassified 544.
  **261 of 805 catalogue manga references now classify (32.42%)**, up from
  53/805 (6.58%), an increase of 208 correct exact-series matches.
  These are reference counts, not unique physical stock or market coverage.
- No SQL data write, schema change, R2 import, artwork/market value,
  inventory, ownership, payout or Shopify mutation. Uncertain manhwa,
  adaptations and series remain Unclassified; no Kodomo cases were invented.
- A real authenticated device browse remains an explicit separate acceptance
  gate; do not equate ready/SQL receipt with end-user visual verification.
  Deployment evidence was recorded on PR #908. Reviewed source details:
  [Manga demographic review](docs/MANGA_DEMOGRAPHIC_REVIEW_20261104.md).

## 4 November 2026 — Reviewed manga demographic expansion — in review

- Extend the existing strict, exact-series manga demographic allowlist with
  42 independently reviewed original-publication title/edition keys. No
  genre/publisher inference, fuzzy matching, physical stock or financial writes.
- Read-only SQL baseline: 805 manga reference printings; 53 previously
  classified, 752 Unclassified. The approved literal map is projected to
  classify **208 additional rows** (261/805 classified, 544 Unclassified)
  after the matching commit is deployed. These are catalogue references, not
  owned inventory; no production row mutation is required.
- Reviewed shōnen/shōjo/seinen/josei publisher-magazine evidence and exclusion
  cases are recorded in
  [Manga demographic source review](docs/MANGA_DEMOGRAPHIC_REVIEW_20261104.md).
  Manhwa, ambiguous adaptations and sequel editions remain Unclassified.
- Automated exact-series/negative matching and bound SQL parity tests are
  added to full backend and R2 catalogue CI. Merge, exact Railway deployment,
  health, correct owner-scoped browse and signed-in acceptance remain
  separate gates until explicitly verified.
- No artwork, quotes/prices, R2 data migration, schema, authentication,
  permissions, ownership, storefront or settlement changes.

## 4 November 2026 — eBay app blockers repaired; seller verification blocks publication

- Fixed the missing `EBAY_INVENTORY_LINK` audit entity, first-offer HTTP
  404/error 25713 handling and eBay's 65-character Card Name specific. The
  complete canonical identity, unique physical-copy SKU, price, owner, photos,
  preparation checks, RLS and append-only audit permissions are preserved.
- PRs #895, #898, #899, #901 and #905 passed their CI checks and deployed.
  Latest listing fix: `2c330a01ff42f1bd5abf206830fb7db8ab0fa1be`, Railway
  `da770f7b-8bf3-429c-b5fc-ed0e4d192543` SUCCESS; 10,045 pre-deploy tests passed
  and 28 optional tests skipped. Database regressions ran explicitly in CI.
- The authorised founder retry at 13:33 UTC used the approved Luffy ST10-006
  PSA 9 physical copy at GBP 35. It passed the Card Name rejection and reached
  eBay publish validation: HTTP 400/error 25002, with static account and
  verification requirement hints. The link remains ERROR / PUBLISH:400,
  with no verified offer or listing ID; owner match remains true. This is
  **not a successful listing**. Do not retry until the account action is resolved.
- The app now maps this narrowly identified publication error to a static
  instruction to check eBay Seller Hub. It does not guess which identity,
  bank or contact information is missing, expose provider prose or credentials,
  or change the API rejection into success. Other failures remain unchanged.
- eBay Seller Hub requires a separate browser sign-in. Drop Rate's signed-in
  founder session and connected API do not establish that seller verification
  is complete. A live listing and subsequent sale remain unverified.
- See [scope, validation and rollback](docs/EBAY_AUDIT_PUBLICATION_FIX_20261104.md).

## 4 November 2026 — Catalogue groups deployed; Topps Heritage published

- User confirmed Magic is visible in the app. New navigation groups expose
  Comics → Marvel / DC / Indie / Other; Manga → Shōnen / Shōjo / Seinen / Josei /
  Kodomo / Unclassified; Sports → Panini / Topps / Other; Figures → Funko Pops /
  Figurines / Other. Empty groups are not advertised as complete catalogues.
- Groups filter the full matching catalogue before counting and pagination,
  including series, saved references and owner-scoped views. Canonical IDs,
  physical inventory, ownership, valuation and sale approval are unchanged.
  Exact reviewed publisher/series/manufacturer facts determine classification;
  unknowns stay unclassified, and manga demographics are not inferred from genre.
- PR #896 merged as `ccb72621a7a759e841450a3a2bf7fe75df101438` after all
  12 PR workflows passed, including native PostgreSQL 17 group/RLS checks.
  Local and Railway pre-deploy Python suites each passed 9,997 tests (25
  optional skips); the full local dashboard UI suite passed.
- Railway deployments `18615e6d-ab33-421a-8477-a73e8ccce8e9` (code) and
  `43c924fc-8b1d-4bf7-844e-ed285ee9b1ee` (additive source activation) succeeded
  for that exact commit. Public JS/CSS hashes matched the merged files; the
  owner shell references the new assets, readiness passed and anonymous browse
  correctly remained HTTP 401. Signed-in device acceptance is still pending.
- The separate Topps Heritage partition published at 12:47:32 UTC with 100
  released numbered references, one set, 104,647 raw bytes, verified R2 cold
  readback/search and zero bulk SQL rows written. Existing five publication
  pointers, generations and counts remained unchanged. Six R2-first partitions
  now contain 204,208 source records / 202,159 released references. Existing SQL
  reference tables remain 69,697 cards / 1,472 sets.
- Coverage is deliberately partial: 1,822 selected Topps/Bowman R2 references,
  four existing Funko references and two existing canonical Nendoroid references;
  no new complete Panini or figure catalogue. Reviewed manga rules currently
  classify 53 of 805 structured references (42 Shōnen, five Shōjo, six Seinen);
  752 remain Unclassified. Josei/Kodomo currently have no matching records.
- Artwork, market values and physical-language/parallel confirmation are not
  supplied by the new checklist. Original identities, ownership and financial
  history are not migrated or modified by this rollout.
- Riftbound remains deferred pending Drop Rate-specific Riot approval/key.
  Full Panini and bulk Funko/figure feeds still require appropriate source rights;
  consumer websites and unofficial mirrors are not activated as bulk feeds.
- Authenticated browse/pagination and real-browser visual acceptance are not
  claimed from health or publication alone. See the [release receipt](docs/CATALOGUE_GROUPS_RELEASE_20261104.md),
  [grouping and evidence](docs/CATALOGUE_BROWSE_GROUPS_20261104.md) and
  [Topps Heritage source bounds](docs/TOPPS_HERITAGE_SOURCE_20261104.md).

## 4 November 2026 — Shared Seller Hub for founders (release in progress)

- Founders enter the real Seller Hub at `/owner`, with its existing Home, Collection,
  Scan, Search, Selling, account menu and responsive navy/white/blue/orange design.
- Settings contains a verified-founder dashboard: company account/stock/sale
  oversight and access to existing inventory, identity, media, action-required,
  finance, payout and platform controls. Advanced forms remain at `/founders`
  with shared Hub navigation and a return to the founder dashboard.
- Personal APIs remain bound to the signed-in owner ID; the three-account roster
  still gates founder operations. Profile updates support verified founders and
  retain uniqueness, caller scope and audited old/new values. No membership,
  inventory, price, settlement, Shopify publication or money movement is made.
- Validation: 9,433 Python tests passed, 25 optional tests skipped; full dashboard
  interaction suite and dedicated shared-Hub navigation/access/revocation/logout
  checks passed. Actual disposable PostgreSQL roster/profile/audit tests passed.
  The backward-compatible profile migration is applied and verified in production.
  No new security-advisor findings. Public-repository publication and deployment
  are explicitly approved. GitHub CI and exact-commit Railway SUCCESS remain
  release gates; signed-in visual acceptance is recorded separately.
- See [design, security and rollback](docs/UNIFIED_FOUNDER_HUB_20261104.md).

## 4 November 2026 — R2-first catalogues (five partitions published; Magic visible on device)

- PR #892's reviewed expansion is deployed. PR #893's rolling-deployment lock
  handover fix merged as `684acf69f304054b1c04f0cfb5d1fbf129f27207` after three
  applicable GitHub workflows/six jobs passed. Exact Railway deployment
  `09bc2af1-11c7-4333-ba41-79059fa06e12` reached `SUCCESS` at 11:51 UTC;
  pre-deploy tests: 9,799 passed, 25 optional skips; readiness HTTP 200.
- SQL readback and runtime receipts confirm 45,215 Yu-Gi-Oh!, 3,505 Lorcana,
  1,722 selected sports-checklist and four curated Funko references in private
  R2. Magic published at 11:56 UTC: 153,662 stored English paper printing/finish
  references, 151,613 released/search-eligible across 669 sets; 2,049 future-release
  records remain intentionally hidden from current search. Its immutable upload,
  readback and cold-search reconstruction passed before generation 1 was activated.
  All five partitions were independently read back from SQL at 11:57 UTC.
- Total new-path R2 scope: 204,108 stored source records / 202,059 currently
  released/search-eligible records, 119,677,864 raw bytes. These are reference facts,
  not physical stock or comprehensive sports/Funko coverage. The user subsequently
  confirmed Magic is visible in the app; this does not establish artwork, price
  completeness or acceptance of the new grouping/import work above.
- SQL reference tables remain 69,697 cards / 1,472 sets; database size remains
  430,214,291 bytes. No bulk SQL catalogue insert, cleanup/deletion, capacity
  override or ownership/financial mutation. Artwork/values remain absent where
  unsupported; authenticated device acceptance and the separate operations
  monitor/insights errors remain open checks.

- Pre-release validation evidence: Lorcast (3,505 English printings), MTGJSON
  (153,662 English paper printing/finish records), Card Collector Capital
  (1,722 entries from three selected Bowman checklists), and four individually
  reviewed Funko product references. The current publication receipts above
  supersede those dry-run-only statuses. Existing Good Smile and sports records
  are preserved.
- No artwork or market values are inferred; partial sports/figure identity needs
  seller confirmation. Attribution and source coverage are visible in the app.
  Riftbound remains gated on Riot approval; no restricted Funko feed is used.
- Private R2 holds reference metadata; PostgreSQL retains audited publication
  pointers, approved canonical identity, all ownership and financial records.
  No bulk reference-table inserts or database-capacity guard override.
- CI, exact-commit Railway deployment and all five publication/readback gates
  have passed; serving-reader and authenticated device acceptance remain open. See
  [scope, permissions, bounds and rollout](docs/R2_CATALOGUE_EXPANSION_20261104.md).

## 3 November 2026 — Direct-to-R2 catalogue expansion (in review; activation gated)

Historical checkpoint; current rollout status is recorded in the 4 November
R2-first catalogue checkpoint above.

- New metadata catalogues ingest straight into private R2; no bulk insert into
  Supabase reference cards/sets/quotes. PostgreSQL retains the approved version
  pointer, publication audit, on-demand canonical IDs and all physical/financial
  records. Existing catalogues and Shopify publication gates stay unchanged.
- Immutable verified shards/manifests, cold-rebuildable Railway search index,
  bounded pagination, owner-scoped exact links, saved references and atomic
  inventory receipts. Empty/corrupt/stale imports cannot replace a good source.
- Yu-Gi-Oh! metadata is the first explicitly opt-in source. Lorcana/Magic offline
  adapters are prepared but data-use review remains; Riftbound/sports/Funko are
  not claimed imported. No new artwork or verified prices are inferred.
- Reader/import flags default off. Local/unit, real PostgreSQL, full CI and
  exact Railway deployment/import evidence are distinct release gates.
- Earlier lossless quote-table compaction recovered 23,248,896 bytes; the two
  source tables retained all 87,369 rows. This is not a destructive quote offload.
- See [architecture, bounds, source permissions and rollout](docs/R2_FIRST_EXPANSION_20261103.md).

## 1 November 2026 — R2 startup reload capacity and exact comic listing blockers (in review)

- **R2 diagnosis:** The production catalogue and market generations were already fully published. Background `ObjectStorageError` events on cold Railway startup are consistent with overlapping catalogue/market reloads exceeding a shared four-thread read budget; the log does not identify a narrower error reason. Whole-catalogue and market readers now wait asynchronously for that budget, while interactive exact-set reads retain their fail-fast SQL fallback. Publishers return `CURRENT` for an already-committed generation rather than duplicating a bulk download alongside startup prewarm. Newly changed generations still require byte-verified upload, full readback, SQL parity and atomic generation commit. No object deletion, manual cache invalidation, new R2 permissions or database mutation.
- **Shopify:** Seller-safe comic details show the exact first-party photo and owner-scoped `COMIC_BOOK`/`MANGA_BOOK` shipping prerequisites, even if a generic catalogue cover image exists. A failed sync now displays the concrete backend blockers rather than only a generic error heading. These are *readiness messages*, not automatic approval or publication: inventory ownership, dispatch intake, verified physical media, package measurements and explicit shipping profiles remain gated. No particular customer's record is included in this public log.
- **Verification:** New startup-collision and already-published-generation tests; existing R2, seller approval, media, Shopify and UI regressions; full CI, exact commit and Railway readiness are release gates. A signed-in real-device check remains separate from automated tests.

## 1 November 2026 — Comic Shopify path, fast slab lookup, bounded reference values and scan-photo fallback (released in #866)

- **Live diagnosis:** Read-only checks confirmed that an unapproved second-printing comic cannot be listed until exact identity, intake/dispatch, first-party media and shipping configuration pass the existing checks. No owner-specific inventory identifiers, costs or prices are recorded in this public release log. Publication remains fail-closed; this change performs no automatic inventory approval or live Shopify write.
- **Shopify:** The COMIC path now has book-specific issue/printing/condition/language description, SEO, tags, metafields, the `Comic Books` Shopify taxonomy and `Comics`/`Manga` collection requirements. Book shipping uses an explicit `COMIC_BOOK`/`MANGA_BOOK` key (never a guessed profile or parcel weight); comics no longer incorrectly require a sealed status. Physical front photography of the *actual copy* is required, plus back for graded comics. Founder-owned comics enter the founder's photo queue with a dedicated comic count and labels. Consignor-owned physical-media intake and configured owner shipping still require an authorised founder/operator workflow; this code does not silently grant one or attach unverified publisher-cover art.
- **Recognition:** Grade-label suggestions use a new owner-authenticated, bounded number-and-label candidate route without pricing, R2 market snapshots or stock counts; manual human printing/certificate review remains. The scanner can display its own local capture when exact catalogued art is missing or fails to load, explicitly labelled *Scan photo*; it does not persist or publish that capture as an approved asset. A recognised canonical raw card can reuse existing exact, same-printing, age-checked shared GBP guide data as **display-only** `shared_price`; no graded valuations, inventory totals or Store Prices are inferred.
- **Catalogue:** Ordinary page market-guide enrichment now probes the existing production `catalogue_products_card_number_normalized_idx` in batches and evaluates expensive identity/mapping predicates only for the matching number family, preserving ambiguous unpriced sibling records. Value-sorted results retain their separate reviewed shortlist/full-fallback policy. PostgreSQL `EXPLAIN` confirms the indexed query and both new slab SQL statements parse against production; actual phone speed remains unverified until a signed-in smoke test.
- **Price freshness:** No new prices were generated or source-expiry gate bypassed. The 04:00 UK daily job is a *verified archive* schedule; heavy free-provider repricing remains explicitly approved for Mondays at 03:00 UK, with the existing database-capacity guard. Some exact printings, comics and grades remain honestly unvalued until admissible fresh source evidence is ingested.
- **Release gate:** Focused Python and UI regressions, full backend suite, GitHub CI, Railway exact-commit SUCCESS, authenticated founder/seller scanner and comic-preview smoke tests; do not infer live acceptance from mocked UI tests. Revert the single PR if catalogue identity/pricing parity, Shopify approval gates or scanner flow regress. No migration, credentials, new Railway service, provider subscription, price write or inventory mutation.

## 1 November 2026 — Four exact TCGdex image 404s recovered from reviewed low-resolution assets (release in progress)

- **Live evidence:** Eight TCGdex image mirror identities were in `RETRY/SOURCE_UNAVAILABLE` with up to 14 failures. Read-only source checks found `high.webp` returning 404 but `low.webp` returning 200 for exactly four: English Leftovers `sv03.5-163`, Abomasnow `A2a-021`, Shiftry ex `ex14-97` and Blacephalon `A3a-072`. Each 245×337 WebP was downloaded, hashed and visually matched to the exact printed English name and card number. The other four retry images have no verified same-path low asset and are untouched.
- **Fix:** The TCGdex feed emits the exact verified `low.webp` URL and scoped review provenance only when provider ID, set, name, local number, printed fraction and original provider image base *all* match the reviewed tuple. A one-off guarded migration updates those four already-existing references immediately if their original `high.webp` link and provenance still match. The normal background mirror then sees a changed image URL and retries copying the exact low asset to R2. No high/low rewrite across the catalogue, no cross-print or cross-language fallback, no invented provider evidence.
- **Safety:** Only reference-card artwork URL and `image_reference` evidence change; no owner image approval, personal scan, market value, inventory, Shopify, RLS or payment mutation. R2 mirror receipts still require fetched/decoded/optimized bytes, verified private storage and live source URL match. The alternate URL remains provider-hosted until the worker verifies its R2 copy; unknown sources keep an honest missing-artwork state.
- **Test/release:** Exact four-card evidence, wrong identity/changed image base rejection, ordinary/null cases, full feed integration, guarded SQL and existing reference/mirror tests. Run full GitHub CI and deploy; apply the tracked migration and query back four exact URLs, then observe R2 mirror status and signed-in card details. Roll back this narrow URL repair if the source bytes drift or an exact printing mismatches. This does not resolve the 3,488 blank Pokémon source URLs or the unsupported price-source gap.

## 1 November 2026 — Reuse bounded private R2 artwork links across catalogue views (in review)

- **Problem:** Each authenticated catalogue response signed a fresh one-hour S3/R2 GET URL for every unchanged content-addressed reference image. A changing signature URL prevents the browser from reliably reusing its private image HTTP cache across search, sort and revisit requests, even when the same exact image remains eligible.
- **Fix and connection:** `S3ObjectStorage.signed_media_url` now reuses a validated signed URL for up to five minutes per exact immutable object key and requested expiry. A short custom expiry is cached for at most half its lifetime. The existing database-authorized `with_signed_mirror` call still gates all signing by current media rights/source identity; R2 retains the bytes and Supabase retains the authoritative records. Cache memory is capped at 2,048 links per API process.
- **Failure/security:** Do not sign scans, archives or arbitrary paths. Key and expiry validation happens before cache lookup, and bad-host signatures are never cached. Revoked/replaced source rows stop being returned by the existing SQL gate; already-issued bearer URLs retain their existing maximum one-hour validity, unchanged by the cache. An R2 or signing failure still falls back to the original provider image. No schema, ownership, price, provider quota, Shopify or scanner changes.
- **Tests and rollout:** Exact signed-link reuse, 5-minute rollover, 60-second lifetime, LRU eviction, invalid paths and rights-disabled fallback; the existing R2 reference and object-storage suites. Run full backend/UI/native-PostgreSQL release checks, then measure actual repeat-image network requests on signed-in desktop and phone before claiming a visible speedup. Roll back this isolated patch if image loading or access control regresses.

## 1 November 2026 — Exact bounded R2 market shortlist for value sorting (in review)

- **Problem:** Pokémon/One Piece newest browse is fast, but value-desc/asc performs a full provider-catalogue ranking (sometimes >15 seconds) or sends tens of thousands of R2 identities as arrays to PostgreSQL. During mobile filter changes several requests were abandoned.
- **Fix:** For eligible game-filtered value sorts only, verify the *current* R2 market publication under the normal owner-scoped SQL snapshot. Using the exact shared quote/printing/rarity/recency rules, conservatively retain every canonical-linked, alias-priced and potential top-page reference, including all ties at the cutoff. Hand the bounded shortlist back to the **unchanged** SQL value-sort, RLS owner join, pricing function and media rules. Use one compact typed JSON projection and bounded R2 price rows (<=1,800 candidate identities); unsupported predicates, missing current market snapshots, fewer valid candidates or near-expiry evidence fall back to the original authorised SQL.
- **Safeguards:** No pre-sorting of the first 40 cards, arbitrary value generation, owner price snapshots, quote relaxations, provider calls, schema/permission changes or extra services. Supabase price-table triggers invalidate the R2 market generation on relevant writes. Both high and low value directions retain the same SQL order and stock/owner rules. No change to historical evidence.
- **Failure tests:** Fake price-source/stale/identity/rarity and ties/canonical alias unit tests; two-owner native PostgreSQL parity in both sort directions; disabled market snapshot full-query fallback. GitHub backend/UI/R2/SQL CI and Railway readiness/finance checks required before declaring production success. Benchmark with logged staging and live signed-in catalogue timings; no target latency claimed until observed.
- **Rollback:** Revert the PR if the bounded proof or database parity fails, or if production shows mismatched sorting/latency. The old full-SQL route stays available automatically for unsupported shapes.

## 1 November 2026 — Defer per-book eBay context until deliberate interaction (in review)

- **Problem:** Live Railway catalogue sessions showed repeated `/api/v1/catalogue-browser/books/{edition}/listing-context` requests during Manga/Comics browse, often 1–4s each; scrolling caused unnecessary owner-authorised API and permitted eBay context work for items nobody opened.
- **Fix:** Keep the existing exact-edition, authenticated, rate-limited contextual eBay lookup and verified publisher/OL artwork. Book tiles now request their optional live asking-price/listing-photo context only after direct pointer hover or keyboard/touch focus; opening a book detail still requests it immediately. Merely rendering or scrolling a page triggers no per-book listing-context requests. The existing two-at-a-time bounded queue, cache, active-ask labels and context expiry remain.
- **Safety:** Active eBay asks remain clearly **not UK sold valuations**, do not fill `market_value_minor`, Store Prices or inventory condition, and cannot approve a physical copy or a reference cover for Shopify. No DB, provider, workflow, paid quota, ownership or settlement changes.
- **Testing:** Browser regression asserts no passive list-context calls, authenticated explicit-interest loading, detail lookup, zero leaks across owners, abort on close, expiry, and preserved images/links. Run CI and compare signed-in mobile network request counts and catalogue latency. Roll back by reverting this PR if details or cover fallbacks regress.

## 1 November 2026 — Read-only catalogue stage timings (in review)

- **What/why:** Previously only total HTTP time and broad R2 fallback events were visible. A slow user browse could spend time waiting for the connection pool, calculating shared catalogue prices, reading the R2 publication, executing SQL, enriching prices/history, or signing artwork. Add one sanitized stage log for requests taking at least 1.5 seconds, so real usage identifies the actual bottleneck without guesswork.
- **Connection:** Existing `/api/v1/catalogue-browser/products` FastAPI handler. Captures monotonic timing and logs only the fixed sort/game/product-type labels, R2 availability flags, stage durations and bounded returned-row count.
- **Security:** Never log user/customer/owner IDs, search text, card/provider IDs, watchlist keys, raw SQL, prices, financial data or private records. No query, retry, RLS, store price, physical inventory, provider, database or scheduled-workflow changes.
- **Tests:** Pure timing calculation and AST-based no-private-log check, then full backend/dashboard/native Postgres release workflows. After Railway deployment, review stage logs from real signed-in browsing before attempting a new performance shortcut.
- **Failure/rollback:** Logging only when slow limits volume; timing overhead is small but nonzero. Revert PR and redeploy if unexpected latency or any sensitive log data appears. No schema migration.

## 1 November 2026 — Distinguish mobile scanner user exit from internal review hand-off (in review)

- **Defect:** PR #852's shared scanner called its workspace `onClose` callback on every `Scanner.close()`. A comic/manga hand-off and the successful-save inventory transition also call `close()`, so those internal operations could incorrectly navigate the mobile Scan view to Home.
- **Fix:** Explicit top-bar/review Close and native dialog cancel pass `{userExit:true}`; internal book review and save call `close()` without navigation. A close notification fires at most once for an open dialog. All existing camera cleanup, saved mode, pending queue, session isolation and desktop upload behaviour remain unchanged.
- **Verification:** New JS tests assert book review opens without Home navigation, returns to the same unsaved scan queue, and native cancel navigates once. Existing founder/seller mobile close tests are updated to use the actual user action. Full CI, Railway readiness and real phone smoke remain release gates.
- **Rollback:** Revert the dedicated PR if mobile navigation or book review regresses. No database, price, ownership, service or schedule changes.

## 1 November 2026 — Warm verified R2 catalogue before the first customer browse (in review)

- **What/why:** The R2 catalogue download and 75k-row in-memory browse index were started lazily by the first signed-in catalogue request after a Railway restart; cold users could fall back to expensive PostgreSQL queries. Reuse the existing authorised maintenance identity to start warming the shared R2 index during API startup, before a visitor reaches Search.
- **Connection:** `main.py` schedules a best-effort `catalogue_r2_live.prewarm` task only with the current `TCG_R2_LIVE_CATALOGUE_DELIVERY_ENABLED` gate and authorised `catalogue_maintenance_actor_user_id`. It runs the existing publication/version RLS check and verified R2 loader. Prices, ownership, mappings, exact identity, permissions and stock remain live in PostgreSQL.
- **Safety/failure:** No database, price or Shopify writes; no new service or extra provider. Startup readiness is not blocked by a slow/missing R2 object; logged failures still fall back to the authorised SQL browse path. Download remains bounded and validated by existing R2 SHA-256 checks. Prewarming may compete briefly for I/O and CPU during a new deployment; monitor CPU, DB connections and readiness.
- **Tests/release:** Test prewarm uses the existing RLS actor, returns without waiting for slow R2, warms the existing index when ready, and skips/handles unavailable dependencies. Run full backend, UI and real-PostgreSQL parity gates; inspect Railway deployment, cold-start logs and signed-in timings. A passing test does not establish a live speedup.
- **Rollback:** Revert this PR and redeploy previous healthy API if startup resource pressure or catalogue failures increase. No migration or data rollback required.

## 1 November 2026 — Mobile Scan-only release verification (Deployed, iPhone smoke pending)

- **Merged:** PR #852 (https://github.com/pulltheorytcg/drop-rate-backend/pull/852), squash commit `b868ef3dea619087b6ee4bad7e126b4cf497a3c5`. Applies to Founder HQ and Seller Hub mobile Scan only. Desktop photo uploads are unchanged.
- **GitHub release checks:** Six workflows completed successfully: Backend checks, Collection-first confirmation, Shared inventory images, Shared inventory reference consistency, Immediate owner imports and Seller inventory persistence.
- **Railway deployment:** `6c69c404-28f4-4ebc-809e-8c5c9006b0d1` on production `drop-rate-api-live` was `SUCCESS` at 2026-11-01 02:25 UTC, matching commit `b868ef3`. The deployment pre-check reported `8665 passed, 25 skipped`; `/health/ready`, `/owner` and `/assets/scanner-flow.js?v=catalogue-history-v1` subsequently returned HTTP 200 in deploy/runtime logs.
- **Environment snapshot:** 8 Railway services, zero recent failures and no services with issues at the verification check. Scanner navigation and gallery rules are client-side; this state does not prove every phone/browser layout.
- **Outstanding real-device acceptance:** Founder and seller mobile: tap Scan → full-screen live camera; scan/confirm/review; close → Home, not upload page; reopen with same RAW/GRADED/SEALED mode and unsaved queue; launch from Search and close without route change; failed camera permission remains in scanner with retry; desktop upload remains available. A real iPhone smoke is still **UNKNOWN**; do not mark `Live verified` until checked.
- **No impact:** No DB migration, RLS/policy change, new service, pricing calculation, inventory or Shopify write, payment or provider subscription. Roll back by reverting PR #852 if camera permission, navigation, session isolation or saving regresses.

## 1 November 2026 — Mobile scanner-only navigation and exit cleanup (in review)

- **User issue:** On iPhone, closing the full-screen scanner exposed the older card-photo upload form. The application carried two overlapping scan interfaces, creating an unnecessary extra screen.
- **Fix:** On mobile widths ≤900px, both seller and founder Scan views expose only a small re-entry control, not the legacy upload/preview/results panels. Selecting the mobile Scan tab opens the shared full-screen live camera; closing its dialog returns the active Scan tab to Home. Opening the scanner from another page does not redirect that page. The scanner's mobile gallery/picker and file-replacement controls are disabled; desktop upload tools remain unchanged.
- **Additional continuity:** Preserve the selected RAW/GRADED/SEALED/COMIC scanning mode and in-memory unsaved queue when reopening after a close. Failed camera permission stays inside the full-screen scanner with explicit permission/retry wording; no hidden legacy fallback starts on mobile.
- **Connections:** Shared scanner presentation (`scanner-flow.js/css`), founder scanner launch (`recognition-scanner.js`), seller scanner launch (`owner-recognition.js`) and seller Scan markup (`owner.html`). Supabase/Railway inventory, recognition, financial and ownership rules are untouched.
- **Failure checks:** Mobile/desktop nav, direct `#scan` entry, Escape/Close, stale camera grants, camera-denied state, unsaved queue retention, multi-mode reopen, gallery/file-picker gating, owner session changes. Run the existing UI and backend CI before merge, then verify Railway and an actual phone.
- **Release and rollback:** PR `fix/mobile-scan-only-exit-20261101` pending CI. Revert that single PR if mobile Scan or intake regresses. No database migration, service, worker schedule, provider or payment change.

## 1 November 2026 — Catalogue read-only pricing and versioned reference-artwork cache (in review)

- **Problem:** User-reported slow catalogue browsing despite the recovered indexed catalogue. Frontend browsing requested a second `/api/v1/catalogue-browser/market-values` refresh, and value sorts calculated unrelated shared prices. Authenticated reference-image responses were globally marked `no-store`, preventing reuse across visits.
- **Scope:** The browser renders stored market observations only; its legacy price endpoint returns existing verified evidence without provider HTTP or database writes. Shared-price ranking limits canonical aliases to the selected game/language/product scope while retaining exact-printing and buyer/owner isolation. Exact trusted reference-art image URLs include a SHA-256 source revision and receive a 7-day **private** client cache when versioned, with server-side identity and membership checks on network requests. Unversioned requests retain the previous 30-minute route policy. All other API, account, financial, personal scan and mutation responses remain no-store.
- **Safety:** No price, ownership, inventory, catalogue, Shopify, database migration, maintenance schedule, workflow or provider configuration change. R2 content and its signing rules are unchanged. Artwork source permissions, exact variant checks and no invented prices remain enforced.
- **Testing gate:** Complete backend/frontend CI, targeted exact-identity/owner isolation, missing image/error, provider no-write, middleware cache headers, and real-phone page/image latency. Deployment success alone is **not** a real-device performance confirmation.
- **Release/rollback:** PR on `fix/catalogue-browse-read-cache-20261101`, pending CI and approval checks. Railway watches `main`; on regression, revert this PR and redeploy the last healthy release. Do not disable readiness, finance tests or RLS.
- **Remaining:** Cache first-load/search timing and CDNs on a real iPhone; reference source URLs still missing for some Pokémon; 35% of reference valuations remain unpriced; recognition/provider reliability is a separate follow-up.

## 1 November 2026 — Correct source-backed 89% coverage reporting (in review)

- **Problem:** The daily catalogue KPI counted `DROP_RATE_CALCULATED_VALUE` internal same-set/rank model estimates in `priced` and toward the 89% supported-source target. Those estimates are useful provisional display guides, not fresh external market observations; the evidence-only pricing query and founder's target already exclude them.
- **Fix and connection:** Keep the existing query status and display values, but count only `REFERENCE_AVAILABLE` and `MIXED_LANGUAGE_GUIDE` toward the main 89% target. Add an explicitly separate `provisional_model_estimates` count, preserving the original public JSON fields for consumers. Asking-price estimates remain their own optional labelled combined metric, not a verified sold price.
- **Failure/security:** No database table, prices, owner inventory, Shopify Store Prices, authorization, source API, or scan logic is changed. Historical reports remain unchanged; future daily receipts use the corrected classification. Watch any dashboard using `physical_cards.priced` or `coverage_target.priced` for an expected downward correction, not a loss of data.
- **Tests and rollout:** Synthetic 85 verified + 5 model + 10 missing below the 89% gate, mixed asking/model values without double counting, original digital exclusions, and full catalogue/report suites. Compare the signed-in API receipt to the read-only verified-source SQL before declaring the production KPI correct. Revert this patch only if the published reporting schema regresses.

## 31 October 2026 — Official Japanese Pokémon R2 mirror repair (recovered batch complete)

Production reference-image batches had been failing 20/20 with
`InsufficientPrivilegeError` because forced-RLS mirror receipt policies did
not allow independently verified official Japanese Pokémon artwork. PR #843
passed both GitHub checks and merged; the exact-path INSERT/UPDATE policy
migration is applied in Supabase as version `20261031232331`, corresponding
to canonical repo migration `20261031230000`. Source identity, seller media
rights, existing table grants, ownership and market values are unchanged.

Live batches recovered immediately to 20/20 successful copies and zero
failures. At 23:36 UTC, all 3,065 recovered official assets have current
verified private-R2 mirrors, with zero pending and zero retries. Another 2,907 Japanese and 581 English Pokémon
references have no source art URL and remain a separate provider-data gap.
The recorded R2 receipts do not yet constitute signed-in mobile visual QA.
See [artwork mirror repair](docs/R2_POKEMON_OFFICIAL_POLICY_20261031.md).

## 31 October 2026 — Recognition failure diagnostics live; accuracy benchmark next

PR #844 persists vision HTTP timings and token telemetry even when scans
end early as empty-frame/no game/unknown object or failed provider calls;
provider errors save only sanitized status/retryability. No model, prompt,
image detail, hard identity gate, review decision or inventory rule changed.
A time-sensitive unrelated price-redaction test blocked the initial Railway
release, and was made deterministic by PR #845 without changing pricing code.
Both PRs passed GitHub CI; the recovered Railway deployment
`c05d1c47d` passed 8,638 tests (25 optional PGlite tests skipped) and the
public `/health/ready` check returned HTTP 200.

The latest 19 persisted scan attempts before rollout (29 October) were all
provider rejections; there is no subsequent real scan acceptance evidence.
The new instrumentation alone does not speed scans or demonstrate better
card, sealed or manga recognition. Request a consented human-labelled photo
benchmark and investigate any fresh provider rejection before tuning model
or image detail. See [vision latency](docs/RECOGNITION_VISION_LATENCY.md).

## 31 October 2026 — Shopify Seller Hub launch-list contact mirror (prepared; disabled)
## 31 October 2026 — Shopify Seller Hub launch-list contact mirror (prepared; disabled)

Added a consent-scoped customer contact mirror to the existing Seller Hub
waitlist. A distinct explicit disclosure/version gates export. Old prelaunch
opt-ins remain `NOT_REQUESTED` in Supabase, with no automatic Shopify sharing.
Server-side `customerSet` upserts by email and `tagsAdd` appends the
`Drop Rate Seller Hub - Launch List` segment without overwriting existing
customer tags, profiles or general marketing subscription preferences.
Postgres leases, retries and acknowledgement tokens keep the mirror safe when
Shopify is unavailable; Supabase stays the consent record. No launch emails,
theme publication or early seller-account marketing enrolment are enabled.

Production Supabase migration `20261031203048` is applied and read-back
verified; RLS is still forced, no browser/API table reads were granted, and
the waitlist contains zero records as of the verification. Historical
migration-version mappings include this and the original Seller Hub opt-in.

**Activation blocked:** Installed Shopify app's active version lacks
`write_customers`; updating its permissions/protected-customer-data approval
and the explicit `TCG_SHOPIFY_WAITLIST_SYNC_ENABLED=true` rollout remain
separate steps after code/CI and migration verification. See
[Seller Hub contact sync](docs/SELLER_HUB_LAUNCH.md#optional-shopify-customer-contact-mirror).

## 31 October 2026 — Seller Hub prelaunch registration (release in progress)

Built the existing Railway/FastAPI public landing at `app.droprate.co.uk`
(host-aware root and explicit `/seller-hub` route) with approved Drop Rate
Seller Hub artwork, prelaunch feature descriptions, a consent-based launch
list, and a clearly separate link to existing early seller account creation.
Invitation-token onboarding, founder root on the Railway origin, Seller Hub
auth and all commerce paths are retained.

Canonical Supabase migration `20261031190234_seller_hub_launch_waitlist`
creates a unique opt-in table with forced RLS, no direct `anon`/`authenticated`
or `tcg_api` table privileges, and a private validated/idempotent registration
function. No customer credentials or inventory are collected. Actual launch
emails remain off until sender, unsubscribe and delivery gates are approved.
No new Railway service, checkout change, store publication, n8n automation,
owner grant, stock or financial mutation is included. See
[the launch runbook](docs/SELLER_HUB_LAUNCH.md). CI, migration, production
deployment, Squarespace subdomain, Shopify live Sell With Us link and mobile
visual checks must be verified separately before claiming launch-list go-live.

## 30 October 2026 — Resumable R2 reference image migration

The existing API can now run the exact-reference image copier continuously in
bounded batches of 20, with four downloads at once and a single-writer advisory
lock. Both worker and apply flags are required. Every object is read back and
hashed before its current provider/printing/source link is recorded. Restarts
resume from durable mirror rows; failed sources back off. Signed R2 delivery
already exists in the catalogue UI, with original-source fallback.

The existing host scope covers Pokemon/Dragon Ball/One Piece. Naruto and the
CardTrader-sourced Pokemon images require the separate host-policy extension.
No success or bulk completion is claimed until deployed counts are read back.

## 30 October 2026 — R2 value-sort publication repair

Production generation 121595 has 161 independently verified objects but is not
published: seven parity cases pass and the value-sort query times out. The reader
now supplies the complete Railway-indexed R2 candidate population directly to
the live price/owner joins, avoiding repeated joins across five source arrays.
Canonical valuation uses the existing authorised resolver before the array-only
planner settings. No prices, ownership rules or pagination order are weakened.
Native PostgreSQL parity and deployed publication readback remain required.
See [the migration record](docs/R2_LIVE_CATALOGUE_20261030.md).

## 30 October 2026 — Complete R2 catalogue delivery prepared

PR #799 passed CI, was merged, and deployed with build enabled and delivery off.
Its first publication validation timed out because JSON row counts produced a
nested-loop plan. The follow-up adds statement-scoped planner settings and a
70,000-card/50,000-price PostgreSQL regression. No incomplete publication was
activated; API health and ordinary catalogue reads remain available.
The second attempt verified all 161 objects but still hit a JSONB query timeout.
The follow-up uses compact column bindings and hash joins; a production read-only
plan completed in 2.71 seconds. Delivery remains gated on final live parity.

The new whole-catalogue R2 path covers games/sets, card browsing and searches,
sealed products and comic/manga catalogue identities. A private generation
record invalidates old objects atomically on source edits; complete verified
publications feed the existing SQL rules and live owner/pricing overlays.
Source rows, inventory, Store Prices, Shopify and archive automation are retained.
This delivery change does not itself reclaim Supabase disk space.

Local SQL parity and failure/access-control checks pass on PGlite PostgreSQL
18.6. Native PostgreSQL 17 CI, migration, deployment and production readback
remain release gates. Both new feature flags default false. See
[scope, rollout and verification](docs/R2_LIVE_CATALOGUE_20261030.md).

## 29 October 2026 — Pricing repair deployed; later Masters aliases and accurate coverage readback

PR #781 is merged and both API/worker deployments reached SUCCESS. The live
860-request continuation is `503d9c3f-b368-498c-89b7-6ffef19be279`; inspect
its durable receipt before acting. At 08:01:47 UTC it was running at 280 calls
with zero accepted prices. Inventory remains 616 unchanged rows.

Five later Masters releases now have exact official short-name aliases,
bringing the reviewed map to eleven releases. Local focused validation passes
383 tests; this extension requires normal CI before the next run. Do not
replace the active pinned worker to apply it midway through execution.

The new [coverage SQL](docs/evidence/market_coverage_20261029.sql) counts valid
asking estimates without double counting existing guides. Verified coverage
is 43,454/67,066 (64.7929%), target 59,689, gap 16,235. Read the
[full deployment, evidence and continuation handoff](docs/REFERENCE_ASKING_DETAIL_RECOVERY.md).
The existing hourly continuation task has been updated; source limits,
printing identity, daily budgets and physical inventory protections remain.

## 29 October 2026 — Full details verified; final normalization and resumed allowance

The repaired worker completed a second 100-call verification slice with 42
searches, 58 full listing details and zero accepted prices. Actual details
confirm missing language/finish evidence and some condition conflicts. The
daily ledger is 1,140/2,000; the next continuation has at most 860 calls.

Final normalization fixes accept explicit Non-Holofoil and deduplicate equal
item-specific values while preserving contradictions. Unresolved suffixed
Masters printings are excluded before search, and the bounded receipt shows
different actual rejection reasons. All 348 focused tests pass locally; normal
CI must pass on this final head before execution. Prior head passed 8,269
backend tests and all six other applicable checks and deployed successfully.

Coverage remains 43,454/67,066 (gap 16,235 to 89%); no gain is claimed from
requests or tests. Resume run `d5722b11-ec47-4a16-b075-6cc05d5f2054` using the
same English/apply scope. Full evidence and cursor are in
[the detail recovery runbook](docs/REFERENCE_ASKING_DETAIL_RECOVERY.md).

## 29 October 2026 — Live detail canary completed; printing-specific follow-up

The repaired worker completed a 40-request canary: 26 searches, 14 actual
listing details, zero provider failures and zero accepted prices. It exposed
unresolved Masters promotional identifiers and a negative grading sentinel.
The follow-up skips unresolved specials before search, accepts the explicit
ungraded wording and retains more useful detailed rejection evidence.

Local focused validation now passes 322 tests. The previous head passed all
applicable CI including 8,264 backend tests and deployed to the dedicated
worker. The follow-up requires its own CI before execution. Today's durable
ledger is 1,040/2,000 requests. Coverage remains 43,454; an independently added
reference makes the current denominator 67,066 and the remaining gap 16,235.
See [the live receipt](docs/REFERENCE_ASKING_DETAIL_RECOVERY.md).

## 29 October 2026 — Recover complete listing evidence after zero-yield batch

The first cloud run finished at 00:36 UTC with 1,000 charged searches, 513
summaries and zero accepted prices. It preserved its cursor and quota ledger.
Last verified coverage remains **43,454/67,065 (64.7939%)**, gap **16,234**.

The follow-up reads complete official eBay item details, structured condition
descriptors and Bandai's documented former Masters game name. Discovery no
longer requires language in the title; exact-language and printing checks
remain. Search and detail requests share the same durable limits and pacing.
`--max-queries 1000` caps total Browse calls, including details, so fewer than
1,000 distinct cards may be checked. No arbitrary values are introduced.

Six verified Masters releases also accept their official short set names.
Local focused validation passed 317 tests. Normal CI, reviewed deployment and
live readback remain required; no new price gain is claimed from code alone.
See [detail recovery and live continuation](docs/REFERENCE_ASKING_DETAIL_RECOVERY.md).

## 29 October 2026 — First 1,000-check batch running in the cloud

Resolved the laptop command-session dependency by launching the existing
pricing operator in a dedicated Railway worker, pinned to the tested release.
Deployment `c40c993b-1335-4582-83f3-ea6d46224834` succeeded; durable run
`ce1f435a-3a1c-4a94-889d-8fe887da7147` started at 00:16:32 UTC in apply
mode for at most 1,000 English checks. At 00:17:42 UTC it had reserved 55
requests and collected 54, with zero accepted estimates so far.

The worker has no scheduler, automatic restart or public endpoint. Progress
and quota reservations persist in PostgreSQL; the stable run ID prevents a
new batch on an accidental restart. Existing API/storefront services were not
reconfigured. See [the cloud runner receipt and recovery procedure](docs/REFERENCE_ASKING_CLOUD_RUNNER.md).
The run is active; no final result or coverage increase is claimed yet.

## 28 October 2026 — Larger reference-pricing batches

PR #778 implements 1,000–2,000 eligible eBay Browse checks per run, with a
2,000-request global UTC-day budget. Candidate scans use 100-row pages and a
20,000-reference ceiling. Quota is refreshed every 100 attempts; a durable
reservation marker preserves the 500-request provider headroom across restarts
and UTC-day changes. Collection remains sequential at one request per second
and stops after 45 minutes with a resumable cursor.

Validation at commit `7fdd4fa41239aa0d2e2d60240c51933fb5bf49b9`: all three
applicable workflows passed, including **8,169 backend tests** (18 skipped),
dashboard/n8n checks, shared-inventory consistency and the real PostgreSQL
500-to-2,000 migration/concurrency/permission contract. Independent review found
stale quota reuse across invocations; the implementation now carries a global
reservation anchor across runs and conservatively accounts for legacy receipts.

Applied `20261028235621_reference_asking_budget_2000.sql`. All three existing
run records and 30 charged requests have the identical before/after ledger
snapshot `e3e748c71f7561ad6371a27e7eb6fb03`; no asking prices were added.
The migration preserves history, audits and RLS. Exact identity, language,
shipping and seller requirements remain unchanged. Larger batches are search
capacity, not a guarantee of accepted prices.

The planned first 1,000-check live batch has **not started**. The local operator
session disconnected; the cloud connector can manage deployment but does not
provide an authenticated command runner. Inspect the durable run ledger before
launching or resuming. Last verified catalogue coverage is
**43,454/67,065 (64.79%)**, leaving **16,234** records to reach 89%.

## 28 October 2026 — Recovered pricing rollout and Black Bolt source matching

PRs #774, #775 and #776 are merged and live. The latest code deployment is
`89ed3d11e501364e2cede8f26e1d4d04dee478d2`; readiness is healthy.
All four applicable final CI workflows passed, including 8,147 backend tests
(18 skipped), dashboard checks, artwork preservation and the real PostgreSQL
repair rollback contract.

Corrected all 174 Japanese Black Bolt collector fractions from /174 to /086
with 174 immutable old/new audit records and an importer guard against the
stale upstream API. A scoped five-request dry run then five-request apply
recovered **92** eligible Cardmarket catalogue guides. Exact full-set printing
checks rejected 80 ambiguous fractions and two missing guide prices.

Coverage is **43,454/67,065 (64.79%)**, up from 43,362 (64.66%). The 89% target
is **not met**: **16,234** additional records are still needed. Three bounded
eBay pilots used 30 Browse searches and accepted zero asking estimates;
shorter retrieval queries recovered listings while identity/language checks
remained strict. All 616 physical inventory records have an identical
before/after snapshot, including ownership, costs and selling prices.

Receipts, primary evidence and remaining source/mapping constraints:
[SV11B live recovery](docs/SV11B_NUMBER_RECOVERY.md) and
[asking-price pilots](docs/REFERENCE_ASKING_BACKFILL.md).

## 28 October 2026 - Current-listing estimates and bounded backfill

Recovery validation: all eight GitHub workflows passed on `999c6530`, including
8,104 backend tests (18 skipped), dashboard UI and both native PostgreSQL
contracts. The deployment tool applied `20261028224708_reference_asking_prices`;
readback confirms forced RLS and no direct anon/authenticated access. Deployment and three bounded live batches are complete; the asking pilots
accepted zero estimates. The separate reviewed SV11B repair recovered 92
existing-source guides, as recorded in the latest section above.

The 22:04 UTC read-only audit measured **43,362 / 67,065 (64.66%)** supported
references/labelled guides; **16,326** additional records are needed for the
**59,688** threshold. No coverage gain is attributed to this implementation.

Adds a separate, explicitly labelled eBay asking-price estimate for missing
catalogue references. Exact identity, language, raw NM/Mint condition, finish,
three independent sellers, known delivery costs, robust statistics and a
three-day expiry are required. Postage uses the configured shop postcode as a
delivery benchmark, never a customer's checkout quote. Existing physical-card
valuations, store prices and settlements retain their current rules.

The operator backfill is explicit and resumable, with durable request
reservations, provider quota checks, a 500/day application-side ceiling,
database-capacity checks, immutable evidence and atomic cache/audit writes.
There is no new Railway service, subscription or unattended schedule.
Reference-only coverage remains available separately from coverage including
asking estimates. Migration, final CI, deployment and live batch results are
recorded in the associated PR before reporting this as active.

See [current-listing rollout](docs/REFERENCE_ASKING_BACKFILL.md) and
[database contract](docs/REFERENCE_ASKING_DATABASE_CONTRACT.md).

## 28 October 2026 - Decodo eBay acquisition pilot prepared

Verified **43,279 / 67,065 (64.53%)** at 19:39 UTC; **16,409** additional
references are required for 89%. Added a separate Decodo Web Data API client,
a 36-reference diagnostic manifest, reproducible read-only coverage SQL and a
plan-first CLI. The client caps requests at 10/second and 200/run; the CLI starts
at 1/second and 72/run and stops on provider, access-gate or schema errors.

The founder instructed proceeding with Decodo while handling the eBay permission
request separately. The remaining execution input is `TCG_DECODO_API_KEY`.
No live scrape, new valuation, database write, subscription or schedule has been
activated. Search results remain evidence for review until exact matching and
live payload validation justify production imports.

See [pilot usage and validation](docs/DECODO_EBAY_PILOT.md) and the
[source evaluation](docs/MARKET_COVERAGE_SOURCE_PILOT_20261028.md).

## 28 October 2026 — One Piece numbered-title recovery under verification

The current measured coverage remains **43,277 / 67,065 (64.53%)**, requiring
**16,411** additional supported prices for the 89% goal. Fresh One Piece bulk
exports do not add safe candidates under the existing exact matchers.

A narrowly scoped English base-title matcher accepts the provider's documented
own-number suffix only with agreeing Cardmarket title/URL and base-version
evidence. Existing collision, release, rarity, quota and write protections
remain. Local tests pass after correcting a workspace-only transport dependency;
normal CI and live source/deployment verification remain required. No new
coverage is attributed to this candidate change. See the
[matching contract](docs/ONE_PIECE_NUMBERED_NAME_RECOVERY_20261028.md).

## 28 October 2026 — 89% physical-card pricing goal and importer recovery

The founder's current coverage target is **89%**, using the unchanged full
physical-reference denominator and supported dated price/guide rules. The
10:07:18 UTC production receipt records **43,269 / 67,065 (64.52%)**, requiring
**16,419** additional priced references to reach the exact **59,688** threshold.
The 61-reference gain since yesterday belongs to existing scheduled work.

This repair lets expired positive detailed caches re-enter One Piece/Dragon
Ball source checks, revisits the Japanese Pokémon adapter's own older guides,
and accepts the provider's documented negative Cardmarket-only set IDs. Exact
release/collector/printing gates remain unchanged. Bounded rejection diagnostics
and an opt-in three-call source probe separate provider shape from real quote
coverage. PokéWallet's last-price-change timestamp remains distinct from the
successful fresh observation date; failed calls never renew evidence.

The local focused suites and native PostgreSQL persistence checks passed.
Normal exact-head CI, deployment and live source/coverage verification remain
required and are recorded in the associated PR. These code and reporting
changes alone do not establish any new priced references or meet the target.
See the [recovery contract](docs/PRICING_89_PERCENT_RECOVERY_20261028.md) and
[measured baseline](docs/evidence/pricing-89-baseline-20261028.json).

## 27 October 2026 — Ordinary eBay discovery works; publication-date alias repair

PR #768 deployed successfully as `19c140e50a09cf38d6ae3d8f755fcc94fe4757b7`.
All three normal CI jobs passed, with **7,657 backend tests**. At 22:00 UTC the
ordinary ISBN lookup found two source offers in seven Browse calls, including
the independently checked New paperback at **£13.20** with free quoted postage.
Both exact returned photos decoded under the production image policy.

Independent source-page review found that the cheaper candidate declares
`Date of Publication: 2007-09-03`, conflicting with the canonical 2003 year.
The matcher had checked only `Publication Year`. Activation is held while the
equivalent date fields are added to the same conflict gate and diagnostics.
The new offer has no conflicting date; absent date metadata remains distinct
from a stated conflicting date. No prices, media or catalogue records were
written. See the [ordinary lookup and source review](docs/evidence/book-ebay-normal-search-date-review-20261027.json)
and [exact returned photo checks](docs/evidence/book-ebay-normal-search-images-20261027.json).

## 27 October 2026 — Live eBay book offer verified; discovery expansion pending

PR #767 is deployed as `cd23bce9ac2c03bb60e65debbb17573f71f23f8e`.
All three applicable checks passed, and normal Railway gates passed **7,640
tests**. The official Browse probe accepted Naruto volume 1, ISBN
9781569319000, at **£5.03** in Good condition with zero quoted postage.
Its returned listing photo decoded in Chromium and visibly matches the title
and volume. This is an ACTIVE asking-price reference, not a sold market value.

The normal first-ten-result search omitted that offer. Its three selected
details were correctly rejected for a conflicting publication year, no explicit
physical binding, or missing ISBN. A fifty-result GTIN check returned only
fifteen results and still omitted the reviewed offers; exact ISBN13 and ISBN10
keyword checks returned thirty-five and thirty-three and found both. The next
release uses one documented ISBN keyword query and progressive detail checks
within the same seven-call bound. Display remains disabled pending its normal
live lookup. No catalogue, inventory,
market, media or financial records were written. See the
[actual offer and discovery receipt](docs/evidence/book-ebay-discovery-gap-20261027.json)
and [returned photo check](docs/evidence/book-ebay-naruto-image-delivery-20261027.json).
The [search comparison](docs/evidence/book-ebay-isbn-search-comparison-20261027.json)
records the source discovery gap without treating summary prices as quotes.

## 27 October 2026 — eBay book identifier compatibility follow-up

PR #766 is deployed successfully on API release
`27d746c03ebe203e2458d159cb073ffe67932ef9`. Public health and assets match the
reviewed release, and all four previously blocked covers load using its actual
image policy. All seven PR workflows passed; Python CI and Railway each passed
7,550 tests, with 18 optional skips and one warning.

The first live Naruto probe confirmed official Browse access with four calls,
ten summaries and three examined details. None exposed an ISBN through the
initially supported fields, so no quote was accepted and the display stayed
disabled. The temporary probe command was removed after the run.

The follow-up reads documented nested PRODUCT identifiers/aspects and supports
a conditional COMPACT identity check tied to the same item and seller revision.
It ranks the ten returned summaries before spending at most three detail slots.
Normal requests remain bounded to seven Browse calls, and explicit pinned-item
diagnostics require at most two. Conflicts still reject the quote; no sold or
physical values are created. Activation requires a usable live source result.
See [the contract](docs/BOOK_EBAY_LISTING_CONTEXT_20261027.md) and
[the first source result](docs/evidence/book-ebay-first-production-probe-20261027.json).

## 27 October 2026 — Book image redirects and eBay asking-price context

The remaining artwork audit found an actual browser policy failure: four of
twelve sampled medium Open Library covers redirect through Internet Archive.
The corrected image policy loads all four in a real Chromium before/after
comparison (zero before, four after). Other resource policies remain unchanged;
this sample is not an assertion of full catalogue coverage.

An opt-in, authenticated catalogue endpoint and display now provide exact-ISBN
active eBay listing context through the official Browse API. Prices are labelled
asking prices, with source condition, links and postage information. Matching
listing photos can replace a failed source image and remain labelled references.
The integration is bounded, cached, read-only and independent of sold pricing.
It defaults off pending the bounded production provider probe. No book sold
values, inventory values, physical printing status or approved media are created.

See [the feature contract](docs/BOOK_EBAY_LISTING_CONTEXT_20261027.md) and
[the real cover redirect check](docs/evidence/book-cover-redirect-browser-20261027.json).
The associated PR records normal CI, deployment, provider and activation results.

## 27 October 2026 — Comic/manga cover references and ISBN price matching repair

The new book catalogue contained metadata without an artwork display path for
its Open Library imports. This release adds a separate, attributed community
cover reference in catalogue browsing, book selection, saved collections and
the founder inventory grid. It verifies the exact unchanged import and provider
mapping before returning a direct, lazy source image. Existing publisher/copy
images keep priority; community references do not become approved media,
recognition evidence, physical-printing proof or R2/Shopify assets.

A read-only run of the new helper over all current source rows accepted 1,540
edition references: 767 manga, 547 other comics, 130 Marvel and 96 DC. There are
1,541 Open Library-sourced editions; the 1,542 mapping count includes a mapping
to an already publisher-sourced edition. The known wrong-language/wrong-volume
cover on OL9465913M is excluded. These are eligible source lookups, not a claim
that 1,540 images have loaded or are correct. Six bounded source checks returned
five decodable JPEGs and one 404; four images agreed with the visible title and
volume, and the fifth produced the exclusion. The UI labels community images
as cover references and handles missing images without another-edition guesses.

Book sold-price matching now recognises an exact hyphenated ISBN without
mistaking it for a multi-volume range or a publication year. Wrong/extended identifiers, real bundles,
different printings, duplicate sales and condition/grade mismatches remain
rejected. The actual v4 price calculation produces the same result for plain
and formatted ISBNs in the five-sale regression. This repair does not create
book prices or change the valuation policy.

The 19:49 UTC live readback still contains zero book market observations and
zero positive shared book snapshots. The latest recorded provider usage is
zero remaining out of 250, with its recorded reset on 1 November; subsequent
provider responses are 429 and the existing pause next checks at 20:34 UTC on
27 October. Imported editions remain STRUCTURED. No source retry, invented
printing verification, retailer-price substitution or production data write
was used to fill missing values.

Integrated focused artwork/market tests passed 85 checks; the full JavaScript
DOM command passed, including five new cover behavior groups. The release also
refreshes the founder catalogue script version and keeps attribution compact.
Normal protected-branch CI and deployment verification remain the release gates;
their exact results are recorded on the associated pull request. See the
[cover contract](docs/BOOK_COMMUNITY_COVER_REFERENCES_20261027.md) and
[dated source/provider evidence](docs/evidence/comic-manga-artwork-values-20261027.json).

## 27 October 2026 — Founder import migration installed and rebuild enabled

The import-specific connector blocker is resolved. After a fresh read confirmed
the function and ledger entry were still absent, the exact reviewed migration
from [PR #760](https://github.com/pulltheorytcg/drop-rate-backend/pull/760) was
installed through the governed Supabase migration tool as
`20261027192257_founder_import_preview_rebuild`. The 19:23:15 UTC preflight
readback verifies unchanged role attributes, table and column privileges,
RLS, private-schema permissions, import policies and candidate audit trigger.
The function identity read at 19:23:30 UTC confirms the reviewed body SHA-256
`2b4bc9cd72b3246992b7304befd58322ebbfdf4bd939493530904b3267b83db7`,
owner `postgres`, fixed `search_path=pg_catalog`, two-second lock timeout and
execution restricted to `postgres` and `tcg_api`. Advisor findings are unchanged.

The migration blob is identical at the reviewed PR head, its merge, the deployed
API release and current main. All four original PR workflows passed, including
the native PostgreSQL 17.6 rebuild suite; no replacement migration or broader
database permissions were introduced.

`TCG_IMPORT_PREVIEW_REBUILD_ENABLED=true` is configured. Targeted API deployment
`20131280-07c8-474e-8932-2a0df29baf71`, on the already successful release
`fb19e7e8477779577736d90e745ddc171374627a`, reached **SUCCESS at
19:26:37.659 UTC**. Its normal predeploy suite passed **7,256 tests, 18 skipped,
1 warning** in 23.99 seconds at 19:25:56.352; the new runtime logged
`GET /health/ready` **200 OK at 19:26:32.903 UTC**. This is a deployed and enabled
capability, with authenticated founder acceptance still outstanding. No production
batch was rebuilt, no historical import was replayed and no inventory copy was
created. The live founder UI check needs the originating browser session and
original source file; deployment readiness alone does not establish that result.

The normal DR94 media command returned HTTP 200 at 19:00:04.503 UTC; storage
health returned 200 at 19:00:24.483 and heartbeat at 19:00:34.195. This verifies
the scheduled command response, not new image counts or durable receipt fanout.
The current mirror registry still contains 401 verified entries; the latest
mirror verification is dated 26 October at 23:18 UTC.
The production eligibility query at 19:30:30 UTC returned zero eligible approved assets
awaiting mirrors. DR93/94 validate command responses without invoking DR91, so
these successful schedules do not establish production receipt fanout. See the
[runtime readback](docs/evidence/runtime-continuation-readback-20261027.json).
The weekly Drive copy remains disabled pending its existing OAuth and bounded
live-copy requirements. Catalogue coverage is not changed by this migration.

An independent read-only catalogue checkpoint at 19:34:16 UTC reports
43,208/67,065 physical references with supported values or labelled guides
(64.43%), retaining exact Pocket exclusions, seven-day price-row eligibility
and identity gates. That is 73 more
than the 12:04 checkpoint under existing background jobs; 17,151 additional
priced references are needed for 90%. Artwork URL presence is 60,283/67,065
(89.89%); measured core fields, artwork URL and value together are 38,992/67,065
(58.14%). URL presence is not load or printing verification. The 19:36:26 book
readback still has 785 comics and 805 manga, with no positive shared market
snapshots and no verified product profiles. Database size is 370,740,371 bytes.
See the [dated catalogue evidence](docs/evidence/catalogue-continuation-readback-20261027.json).

See the [activation evidence](docs/evidence/import-preview-rebuild-activation-20261027.json)
and [current completion sequence](docs/DROP_RATE_COMPLETION_PLAN_20261027.md).

## 27 October 2026 — Automation database repair and live heartbeat recovery

Supabase SQL reads are responding again. The reviewed automation migration from
[PR #762](https://github.com/pulltheorytcg/drop-rate-backend/pull/762) is installed
as `20261027173335_automation_control_runtime_repair`. Catalogue readback at
17:57:21 UTC verifies both control functions against their reviewed body hashes,
signatures, owners, settings and restricted execution grants. Table privileges,
RLS and required index shapes are unchanged. The import migration has a separate
remaining connector failure, described below.

The API remains on `fb19e7e8477779577736d90e745ddc171374627a`, deployment
`a91487a5-7e2b-42d8-809b-0439fdb01562`, which reached SUCCESS at 17:05:20 UTC
after **7,256 passed, 18 skipped, 1 warning** and readiness 200. The earlier
Railway BuildKit failure did not recur. Native PostgreSQL 17.6 regressions also
passed with the captured production audit function and schema details overlaid
in disposable local databases. Those checks used synthetic data and did not
execute production business writes.

Heartbeat recovery is **Live verified**: the first accepted scheduled execution
was `41` at 17:45:34 UTC; the durable row advanced to execution `43`, count `3`,
received at 17:55:34.490942 UTC. The ordinary R2 storage-health schedule then
returned HTTP 200 at 18:00:23 UTC, followed by heartbeat HTTP 200 at 18:00:34.
DR91 publication was independently verified at 17:55:12 UTC with a verified
SQLite backup on successful n8n deployment
`d20f969c-e663-4f84-b1ba-8546f908dfa2`; its one-time publication flag is cleared.
DR94 approved-media publication was verified at 18:02:25 UTC, with another
verified backup, on n8n deployment `73b85d89-b5a5-4931-bd16-eef34757c1cc`
(SUCCESS at 18:02:42.855). Independent metadata confirms all five DR90–94
definitions are active/published and match source. All six one-time boot
mutation flags were cleared with `skipDeploys:true`. The first normal DR94
opportunity is 19:00:03 London time (UTC on this date); its scheduled execution
and live receipt fanout have not yet been observed.

The R2 source archive is complete: fourteen reviewed files, 6,228,589 source
bytes, with the earlier 14:14:49 UTC `BYTES_VERIFIED` receipt. A fresh, deduplicated
cache checkpoint from the current deployment's 17:05–17:26 UTC warming logs is
**100 sets / 14,297 references / 855,888 compressed bytes**. This is partial
reference-input coverage, not the whole catalogue or additional database space.

Founder preview rebuilding remains **Deployed, not enabled**. Two resumed
governed import-migration attempts returned `Invalid or expired requestState`.
The 17:57:21 UTC catalogue/ledger read confirms its function and migration are
absent; the final migration list contains 136 entries, including only the
automation repair of the two pending migrations. Existing advisor warnings are
unchanged. `TCG_IMPORT_PREVIEW_REBUILD_ENABLED` remains false; no further retry
or import replay was made. Weekly Drive transfer also remains disabled: native n8n
Google OAuth is absent, and real receipt acceptance plus a bounded actual
create/download/readback remain activation requirements. Existing source holds,
historical imports, catalogue coverage counts and customer records are preserved.

See the [recovery evidence](docs/evidence/automation-import-recovery-20261027.json)
and [current completion sequence](docs/DROP_RATE_COMPLETION_PLAN_20261027.md).

## 27 October 2026 — R2 source archive and n8n runtime inspection

The founder authorized addressing the remaining work one item at a time.
The first bounded release adds a private, hash-pinned archive of fourteen
recovered book source/audit artifacts (6,228,589 source bytes), preserving the
1,495 historical imports, 909 deferred records and 57 exact review holds.
Every upload and the final manifest require actual remote-byte verification.
The existing catalogue worker can run this after pricing with daily success
and hourly failure bounds; its flag defaults off.

A separate optional n8n startup inspector reads stored/published workflow
metadata and Google Drive credential id/name/type only. It never reads tokens,
changes stored workflows or publishes schedules. Source DR92/DR93 now link the
existing error handler; actual stored definitions still require verification.

Implementation/offline checks are complete for these bounded components;
current-head CI, deployment, flag activation and runtime/storage readback are
separate pending gates. Full R2 catalogue delivery, broad artwork migration and
weekly Drive transfer are not claimed complete. See the
[completion sequence](docs/DROP_RATE_COMPLETION_PLAN_20261027.md) and
[source archive contract](docs/R2_CATALOGUE_SOURCE_ARCHIVE_20261027.md).

## 27 October 2026 — Recovered book pipeline and historical comic image correction

The interrupted final workspace is recovered: all code, workflow, tests and
data match their saved checksums (20 of 21 manifest files; only the runbook had
subsequent completion documentation). Existing PR #751 now carries the final
book import safeguards, exact review registry, original subject audit, immutable
snapshots and all 30 committed production receipts. No import is replayed.

The continuation preserves a review hold by ISBN or source ID, rechecks old
cached reviews, and adds an offline integrity gate over the already imported
1,495-edition cohort. All 909 additional candidates remain deferred after a
focused review found six possible form conflicts. The image route also stops
rejecting the five identified historical publisher comic references merely
because their exact release date is NULL; strict past-year and existing
publisher/identity/digest checks still apply.

Release state: **LIVE**. PR #751 merged as
`e79ca7efadf6aa396e214ce93864052f6c43c472`. All seven current-head workflows
passed: 7,047 backend tests plus the dedicated 80-case import/artwork suite
with isolated PostgreSQL enabled. Railway deployment
`39868c24-1d43-431d-a665-c3dcd06598a3` is **SUCCESS** at 12:50:44 UTC; its
normal predeploy suite passed 7,047 tests, startup completed, and the new
runtime logged readiness **200 OK at 12:50:41 UTC**.
See the [release receipt](docs/evidence/catalogue-recovery-release-20261027.json).

Detailed Supabase SQL reads stalled in this continuation. The last exact
coverage checkpoint remains 12:03–12:04 UTC, and no newer percentage is claimed.
No live authenticated owner image request is claimed; the actual SQL and all
five reviewed identities passed the focused SQL/route tests.
No provider, quota, scheduler revision, schema, inventory, ownership, market
value or Store Price is changed by this code release. Auction scanning remains
design only. See [recovered handover](docs/CATALOGUE_RECOVERY_20261027.md),
[file integrity](docs/evidence/book-recovery-file-integrity-20261027.json) and
[deferred review](docs/evidence/book-deferred-review-20261027.json).

## 27 October 2026 — Card fixes live; 1,495 book editions imported

PR [#752](https://github.com/pulltheorytcg/drop-rate-backend/pull/752) is merged as
`7f98b9c803daec7bad8a404000f0ed2cac8e6f89`. All four current-head workflows
passed, including **6,985 backend tests**. Railway deployment
`ad845201-ebaf-4d56-aa9c-1953742c2ea8` is **SUCCESS**; its normal predeploy
suite passed the same tests and the new runtime logged readiness **200 OK at
12:15:22 UTC**.

The release preserves reviewed M1S artwork through provider refreshes and adds
bounded exact-number recovery for explicitly truncated Dragon Ball searches.
Existing source permissions, quotas and scheduler revision remain unchanged.

Already committed and independently read back: **92 Japanese Pokémon artwork
repairs**, **one exact VIZ manga cover**, and **1,495 comic/manga metadata imports
in 30 batches**. All three durable run receipts are COMPLETE. Live totals at
12:03–12:04 UTC: **785 comics + 805 manga = 1,590 editions**, **43,135 / 67,065
physical cards priced or carrying labelled guides (64.32%)**, and **38,919
(58.03%)** with basic identity, artwork URL and a supported value/guide together.
Physical artwork URL coverage is **60,283 / 67,065 (89.89%)**. The 90% pricing
goal remains unmet by **17,224 references**.

**Books still have zero positive shared market snapshots** and zero VERIFIED
profile identities. Metadata growth is not complete artwork/printing/value
coverage. Inventory remains 616 rows; the completed imports preserved its
full-row checksum. Database size at readback is 370,625,683 bytes, writable and
below the unchanged 400,000,000-byte guard.

**Remaining release blocker:** the coding workspace disconnected before the
final book subject-preservation/57-hold-registry patch and review datasets were
uploaded. Draft PR [#751](https://github.com/pulltheorytcg/drop-rate-backend/pull/751)
preserves the earlier version. Recover final local files before releasing that
pipeline; do not rerun the already committed 1,495 imports. Another 909 novel
records were staged, not imported. GitHub/Supabase/Railway connections still work.

The live auction scanner is **design and research only, not implemented**.
See [current production checkpoint and resume order](docs/CATALOGUE_RECOVERY_20261027.md),
[machine-readable evidence](docs/evidence/catalogue-recovery-readback-20261027.json)
and [scanner proposal](docs/LIVE_AUCTION_SCANNER_PROPOSAL.md).

## 27 October 2026 — Catalogue scheduling fixes deployed and verified

PR [#749](https://github.com/pulltheorytcg/drop-rate-backend/pull/749) is merged
as `674bcb56d4df35420e6bba3c6b01c6bffa16f72a`. Railway API deployment
`95ca326e-10cb-4030-8a55-262be89b6fde` reached **SUCCESS**; public readiness
returned **HTTP 200**, with the database connected. All **6,924 backend tests**
passed locally and during deployment; all eight GitHub workflows passed on the
corrected PR head.

Existing hourly price jobs now precede daily metadata, provider failures record
INCOMPLETE, and discovery receipts distinguish newly added set identities from
refreshes. The prepared TCGCSV importer rejects additional variant collisions
and reports verified committed writes rather than attempted writes.

TCGCSV remains **disabled**, with zero source-tagged price rows. Its upstream
commercial permission is unresolved; free access and passing technical checks
do not clear that hold. The existing approved-source jobs remain active. The
hourly **Drop Rate Catalogue Watch** now explicitly carries the source hold and
committed-count rule; the separate archive watch is unchanged.

The live database readback at **10:25 UTC** contained a **10:07 UTC** coverage
receipt: **43,033 / 67,065 physical cards (64.17%)**. This is 71 more covered
references than the previous handover, from existing imports before this release.
The user's 90% target remains unmet: **17,326** additional supported values or
labelled guides are required. The 2,480 digital Pocket references remain excluded.

A separate **10:32 UTC** intersection query found **38,819 / 67,065 (57.88%)**
with basic identity fields, an artwork URL and a supported value/guide on the
same record. This is core data presence, not full image/printing verification.

Artwork URLs remain missing for **7,033 / 69,545** references. Approved R2 media
has **401 verified mirrors and zero eligible backlog**; the broad reference-image
mirror count remains zero. Comics/manga remains at **95 editions (37 comics,
58 manga)**. Neither category has a positive shared catalogue market snapshot;
**0%** of these imported editions has identity, cover and supported value complete.
R2 history
has **39,542 verified rows across 20 archives**. Database size is **357,608,595
bytes**, writable and below the unchanged 400,000,000-byte guard.

Four of the ten previously pending Fusion SB01 guides were filled by the existing
importer; six remain. Railway's approval step declined the separate one-off
preview, reporting that approval was not granted. The normal predeploy checks
were restored before the successful scheduler release. No manual price addition
or new-feed activation is claimed for this continuation.

See [verified production checkpoint and resume order](docs/CATALOGUE_CONTINUATION_20261027.md)
and [source rules and automation runbook](docs/FREE_CATALOGUE_AUTOMATION.md).

## 26 October 2026 — Catalogue recovery deployed and verified

The live implementation pass added **480 supported card values/guides**, restored
**3,331 missing artwork links**, expanded comic/manga edition metadata from
**48 to 95**, and cleared the approved R2 queue: **401 verified mirrors, zero
eligible backlog**. Actual catalogue-query signing and private image delivery
passed HTTP/WebP/SHA-256 verification.

Final physical-card pricing coverage is **42,962 / 67,065 (64.06%)**. The user’s
90% target is **not achieved**: 17,397 additional supported values are required.
Coverage includes explicitly labelled marketplace guides, not just
condition-specific UK sold comparables. The 2,480 documented Pokémon Pocket
digital references remain excluded consistently. Sealed guides cover
2,740 / 3,890 (70.44%).

Artwork URLs are populated for **62,512 / 69,545 references**; **7,033 remain
blank**. Every newly repaired image was decoded and verified, but this does not
assert that every pre-existing external URL loads. The 95 book editions contain
reviewed factual metadata; comprehensive books, covers and values remain open.

PRs #736–#747 implement source-date preservation, bounded hourly refresh order,
exact display/mapping repairs, reviewed book imports, safe R2 backfill, exact
Hidden Fates/Generations/OP-16/Fusion guides and explicit V1 foil selection.
The final backend suite passed **6,880 tests**, dashboard checks and n8n build;
independent reviews cleared source/variant and operator safeguards.

The final foil import committed **36 of 46 previewed guides** before the
existing provider `SHARED_QUOTA_LOW` guard stopped it. Ten SB01 guides remain
unapplied. Their identities and durable complete/incomplete receipts are saved
in the implementation report. No quota bypass or paid feed was introduced.

Normal deployment `cef03cbd-f59b-4815-abbc-22b9cc19abf6` is **SUCCESS**, readiness
**HTTP 200**, with the original predeploy checks restored and no one-off import
command. All 616 inventory rows retain their full-row checksum. Current prices,
ownership and Store Prices remain authoritative in Supabase.

Private R2 history contains **39,045 verified rows across nine archives**.
Database size is **356,215,955 bytes**, below the unchanged refresh guard.
Recurring DR94 remains inactive pending actual scheduler/error-routing proof;
the broad reference-image cache remains source-permission gated.

See [production receipts, final counts and resume order](docs/CATALOGUE_COMPLETION_RUN_20261026.md)
and [machine-readable checkpoint](docs/CATALOGUE_COMPLETION_COUNTS_20261026.json).

## 26 October 2026 - R2 history archival live verified

PR #734 is merged as 8f5bf7955bf8a825c1df999cd70649783153c36a. All six
CI workflows passed, including 6,493 backend tests, dashboard/browser checks,
and real PostgreSQL 17 archive/concurrency/security/rollback tests. Migration
20261026204421_reference_history_r2_archive is registered in Supabase; permission
readback confirms forced RLS, no anonymous execution, no API receipt-table access
and no general API TRUNCATE grant. No new security advisor finding was introduced.

Copy-only deployment 3a27785b-bd0c-403e-b93f-50ad2d1010d5 reached SUCCESS;
HTTP readiness returned 200. At 20:50:21 UTC the downloaded R2 snapshot passed
full typed restoration for all 33,702 rows. Supabase still retained the identical
count and content root before cleanup was enabled.

Cleanup deployment 6cb32a73-5d43-4335-a57f-22ebf2dfc4ff reached SUCCESS with
readiness 200. Durable receipt committed at 20:53:36 UTC: 33,702 rows archived,
54,050,816 bytes reclaimed. Archive ID is r2-reference-history-
2881bf674573c9e2f42dd0c60e485a9d670f8812ca199db8035b365486763b37
(join the wrapped line); its suffix is the canonical full-row content root.
The history relation fell from 54,083,584 to 32,768 bytes. Immediate database
readback was 353,127,571 bytes, below the unchanged 400,000,000-byte refresh guard.
All 616 inventory rows retained checksum b37b9df22b5ca5b6a525bc5a684d9d3c.
A new REFERENCE_PRICES job was RUNNING at 20:53:55 UTC, proving the capacity
blocker cleared; this does not assert that every provider or pricing gap is fixed.

Both archive flags are enabled on the API service. Each attempt still downloads,
restores and verifies before guarded cleanup; failures preserve the live history.
The worker attempts at startup and at most hourly per process. Current prices,
ownership, acquisition costs, Store Prices and settlements are not archival targets.
Supabase remains their authority; previous Drive archives remain retained.

Cloudflare's private bucket has public URL disabled, no custom domain and no
completed-object expiry. A one-image approved-media signed bridge probe succeeded,
increasing verified mirrors from 2 to 3; the one-shot flag was reset. Recurring
DR94 remains off pending stored-workflow validation, DR90 routing and actual n8n
execution proof. Broad reference-image caching remains source-permission gated.
The R2 image CSP defect is fixed for either independent delivery switch.

Latest pre-resumption coverage was 42,482 / 67,065 physical references (63.34%),
including explicitly labelled guides. The 90% user target and 95% software target
remain unmet. Live R2 price-cache delivery, a history-reading API for R2 archives,
missing artwork/source permissions and the full comics/manga import remain
separate unfinished work. Do not describe archiving as new pricing coverage.

See [archive, recovery and live evidence](docs/R2_HISTORY_ARCHIVE_20261026.md).

# Build status

## 24 October 2026 - Pricing recovery (live verified, PR #699)

PR #699 is merged as 7b22901e0b90ad4d377a00048bbae6d9c30a0159.
Railway deployment 0b08188e-f4dd-4597-80f6-0510a6773123 reached SUCCESS at
17:34:07 UTC; public readiness is HTTP 200 with the database connected, one
running replica and no active failures. All five final PR workflows passed,
including restricted-role PostgreSQL checks. The full local Python suite and
all 6,307 Railway predeploy tests passed.

Recovered 80 previously unpriced Fusion references: 56 starter records and
24 records in other releases with escaped names. The guarded backfill used
exact reference identities, current Cardmarket source data and verified ECB
conversion; it committed exactly 80 new immutable history records. All guides
remain labelled mixed-language reference context, ineligible for physical-copy
valuation. No inventory, ownership, Store Price or Shopify changes.

Catalogue coverage is now 40,628 / 67,065 physical references (60.58%), up from
40,548. English Fusion coverage is 1,319 / 4,365. The overall 95% target is not
met: 26,437 physical references still lack supported values or labelled guides.
Missing source access, exact variant mappings and absent quotes remain explicit.

Verified private archival preserved all 35,802 preceding history rows and
reclaimed 56,606,720 bytes. Typed restore, full-field/quote digests, private
upload, complete download SHA-256 and ZIP CRC passed. Inventory and all three
current-price-cache fingerprints were unchanged. After the new price backfill,
the database is 339,471,507 bytes, writable and below the unchanged 400 MB guard.
Archive receipt: drop-rate-reference-history-20261024-172650.
Coverage receipt: 66b0b505-498d-4267-96bf-181300289e09.
See [scope, evidence and remaining gaps](docs/PRICING_RECOVERY_20261024.md).

The preceding PR #698 release is also verified live. Its older pending wording
below records the state when that patch was committed.

## 22 October 2026 — Catalogue price visibility recovery (release verification pending)

The founder requested live app polish, prioritising missing artwork and prices.
A read-only audit measured 37,504 / 67,060 physical reference records with recent
supported values or labelled guides, with 3,060 English Pokémon records classed
as stale. Missing Pokémon image URLs remain 10,364 (1,240 English including
159 digital Pocket entries, 9,124 Japanese); this patch does not claim to fill
those source gaps.

Catalogue browsing now returns eligible dated Cardmarket guides as explicitly
last-known ranges when current evidence is unavailable. They keep original source,
identity, currency conversion and observation dates; current valuation fields,
retail recommendations, portfolio totals and value sorting stay unchanged. The
existing on-demand refresh continues, preserves the dated display on empty/failed
responses and replaces it when a current value arrives. Search, scanner review,
founder and seller views share the same labels. Book-only lookups no longer skip
shared-price resolution; stale near-mint comparisons retain their historical label.

No schema, owner, stock, Shopify listing, provider credential or paid-plan change.
All 6,276 Python tests and the full Node UI suite passed before final review;
PostgreSQL and Chromium/WebKit CI release gates must pass on the final PR head.
Local browser binary downloads were blocked by the network gateway. Railway
project discovery did not respond, so a live deployment is not claimed here.
The saved comic/manga artwork release still requires exact live asset readback.
Capacity recovery completed through the existing full-content-guarded helper:
42,724 history rows were exported, restored with exact row/quote digests, uploaded
to the verified private Drop Rate Drive, downloaded and checksum/ZIP-CRC checked.
The committed archive reclaimed 66,281,472 bytes; fresh database size is
336,047,251 bytes (previously 402,328,723), writable and below the unchanged
400 MB guard. Inventory and all three current-price-cache digests are unchanged.
Drive archive: `1IkHkFIN3EeJXxFvGZDZI0vNazqJL9pwW`; package SHA-256:
`7c923dbec50db19c60abf02ec973538f3410e9750a31869ba998c245849aea81`.
Fresh pricing jobs and improved coverage still need live observation.

## 21 October 2026 — Comic and manga bulk imports prepared for more storage

The founder requested preparation now and the large data load after a storage
upgrade. The new operator pipeline supports authorised GCD issue/series exports,
PRH ISBN title feeds and publisher JSONL for both comics and manga. Download and
staging checkpoints resume interrupted jobs; source mappings prevent duplicate
products. Conflicting editions remain in review. Checked publisher covers connect
to private catalogue thumbnails, scan research and saved-book Choose cover; GCD
data retains source/CC BY-SA attribution without using its cover scans.

No bulk production import or schedule is enabled. The preflight database size was
402,304,147 bytes, above the unchanged decimal 400 MB bulk guard. A verified future
quota can be supplied explicitly to the book job, retaining at least 20% / 100 MB
headroom and all read-only checks. Real GCD/PRH account access and completed source
snapshots are still required. The existing baseline remains 46 publisher editions
(36 manga, 10 comics); no new stock, prices, ownership or listing-media approval.

Local Python and Node suites pass, including 2,500-record staging/restart and both
source/category adapters. Actual Postgres transaction/RLS/readback and existing
mobile/desktop browser checks are release gates in the PR's collection workflow.
The earlier artwork release remains subject to Railway deployment recovery; no
live-artwork or full-catalogue claim is made. See the complete
[source requirements, commands, activation and rollback runbook](docs/BOOK_BULK_IMPORT_20261021.md).

## 21 October 2026 — Comic/manga catalogue imported; artwork release blocked by Railway outage

The missing saved-book artwork is traced to receipt-only inventory reads and a
14-edition catalogue. This change adds a reviewed 32-edition batch (46 publisher
editions total), shares edition artwork with saved inventory, restores a unique
barcode-matched legacy cover on read, and adds Choose cover for existing copies.
The second legacy copy lacks variant/barcode evidence and requires that choice.
Identity approval, ownership, physical copies, pricing and public listings are
unchanged. PR #695 is merged as `a0ae3add`; all six final PR workflows passed,
including 6,216 Python tests and mobile/desktop Chromium/WebKit checks. The 32
reviewed editions are now imported: 46 publisher editions (36 manga, 10 comics),
48 book products including the two seller entries, zero duplicate identity keys.
Both physical inventory rows have the same digest before and after the import.

The artwork fix is **not live**. Railway's 21 October outage has paused new builds
in every region; the attempted release returned `Deploys have been paused temporarily`.
The healthy live API still serves deployment `c69c96da` / commit `7558fd27` from
18 October. Main's browser/PostgreSQL jobs passed, but its two production asset
readbacks correctly failed because the new assets are not deployed. Deployment,
exact asset verification and authenticated seller acceptance remain outstanding; see
[scope, evidence, tests and rollback](docs/BOOK_CATALOGUE_LIBRARY_20261021.md).

## 18 October 2026 — Default-camera book handoff (live verified, PR #693)

The new phone recording loaded current assets but all eight comics entered the
Cards-only API/schema, returning NONE/UNKNOWN before any publisher lookup. The
default Auto camera now returns typed book evidence from the same vision request,
uses the existing private book receipt/review, and includes compatible reviewed
publisher artwork immediately. Explicit legacy comic observations get a bounded
book-reader fallback. Mixed queues keep card/book types and removal behavior.
Stored market values are checked automatically; missing data offers sold-listing
comparison. Numeric book values are still blocked: zero production book snapshots,
no verified book identities and the current eBay/Trawl HTTP 429 pause through
18 October 17:39:35 UTC. No provider/config/schema or production data changes.
All six final PR workflows passed, including 6,196 Python tests, the full Node
suite (64 scanner cases), PostgreSQL receipt/RLS/retry/quota checks and Chromium/
WebKit at 390/1440 widths. Final mobile Auto/book/artwork screenshots were inspected.
Railway c69c96da-0209-4665-975d-0ee200e5449e reached SUCCESS at 15:34:05 UTC
with main 7558fd27; predeploy passed all 6,196 tests. Live readback at 15:34:29 UTC
verified all four book-auto-v6 asset hashes, owner/founder entrypoints, healthy
readiness and anonymous receipt/cover 401. All three main workflows passed,
including production readback. Fresh phone OCR accuracy remains unmeasured;
the eight recorded failures are routing regression fixtures, not new model results.
See [scope, evidence, limitations and rollback](docs/BOOK_AUTO_ROUTING_20261018.md).

## 18 October 2026 — Automatic book artwork selection (Live verified, PR #691)

Follow-up to the founder's Collectr/card-flow request: matched publisher artwork
and its metadata are selected automatically, with a one-tap Add and optional
Change cover. The prior separate cover-confirmation step is removed. Selection
uses the existing verified, non-conflicting candidates and does not claim visual
proof or invent unknown printing, condition or value. Background results preserve
edits; pending saves retain the original artwork receipt and idempotency key.
The Add action stays visible while optional fields scroll. All six PR workflows
passed, including 6,180 Python tests, the full Node suite, PostgreSQL ownership/
artwork/retry checks and Chromium/WebKit at 390/1440 widths. Final default/alternative
cover screenshots were inspected. Railway 8d7cc901-ced5-4121-8d20-c4aa3c7b0f37
reached SUCCESS at 14:58:45 UTC with main fc439fe6; predeploy passed 6,180 tests.
Live readback at 14:58:58 UTC verified all four book/scanner asset hashes,
owner/founder book-cover-v5 URLs, healthy readiness and anonymous receipt/cover 401.
No production data, schema or provider changes. Fresh scans use the new default;
earlier saved copies are not rewritten. Physical-phone recognition timing remains
unmeasured, and unavailable publisher artwork is not invented.
See [scope, checks and rollback](docs/BOOK_DEFAULT_ARTWORK_20261018.md).


## 18 October 2026 — Continuous capture and progressive book review (live, PR #689)

Follow-up to the founder's 14:58 recording: capture now queues beyond two active
reads, with an integrated 44px remove control. Book OCR returns before publisher
research; two bounded background lookups preserve user edits and pending saves.
Owner-scoped original-photo receipts claim research once and recover disconnected
responses without another paid lookup. Existing hourly caps remain unchanged.
Nineteen reviewed publisher references bypass repeat web searches, including
verified covers for Amazing Spider-Man #528/#795, Spectacular #11/#114 and Batman
#463. Marvel image formats, its older image host and same-issue canonical slug
handling are repaired. No universal artwork or measured phone-speed claim.
All six PR workflows passed: 6,178 Python tests, complete Node UI suite with 63
scanner scenarios, PostgreSQL owner/digest/concurrency checks and Chromium/WebKit
at 390/1440 widths. Final mobile queue screenshots were inspected. Railway
3b0dd56c-26e1-4e77-96de-9abf6af1060c reached SUCCESS with main cfbcb756 at
14:32:24 UTC. Owner/founder entrypoints and all four scanner/book assets match
the release; readiness is healthy and anonymous book receipt/cover reads return
401. No schema, production data or configuration changes. Physical-phone
recognition timing after release remains unmeasured.
See [scope, sources, checks and rollback](docs/BOOK_SCAN_QUEUE_20261018.md).

## 18 October 2026 — Book recognition and scan removal repair (live, PR #687)

The founder's 14:10 iPhone recording and eight owner-scoped recognition receipts
from 13:08–13:16 UTC exposed two skipped publisher lookups for unreadable issues,
four publisher candidates with no artwork, and book thumbnails forced to camera
photos. Research now accepts the cover when the issue is unreadable, with uncertain
OCR separated from confirmed fields. Added DC's official archive to the existing
publisher research, exact-issue bounded metadata cover recovery, source-bound
preview delivery, and metadata prefill even when a cover cannot be inspected.
Recognised books show a compact confirmation; optional copy details stay optional.
Queued scans have accessible remove controls, including during recognition and
inside book review. Late responses cannot resurrect removed scans. Uncertain saves
retain their original retry; dismissing a saved scan never deletes inventory.

Verified: all 6,172 Python tests in CI and production predeploy, 85 focused
Python cases, 56 scanner interactions and the complete Node UI suite. All six
PR workflows passed, including PostgreSQL RLS/retry and Chromium/WebKit browser
checks at 390/1440 widths. No production dependency changed.
Fetched/decoded the official DC Batman #463 cover and visually matched the supplied
recording. Some Marvel publisher pages return HTTP 403; no bypass, substitute artwork
or universal book coverage is claimed. Main b3819857 deployed successfully as
Railway c4c41407-aee4-49c9-9751-96fd9d9e5c99. Owner/founder entrypoints and all
four scanner/book assets match the release; readiness is healthy and anonymous
book artwork/inventory reads return 401. Physical-phone recognition remains
unverified after release.
See [scope, source evidence and rollback](docs/BOOK_SCAN_REPAIR_20261018.md).

## 18 October 2026 — Verified storage recovery and safe book rescans

Archived/restored/verified all 50,378 reference-history rows in the private Drop
Rate Drive, then used the existing atomic full-content guard to reclaim 77.05 MB.
Production is writable at 328.61 MB; current-price and inventory fingerprints are
unchanged. Bulk imports are below the 400 MB guard again; weekly timing is unchanged.
Fixed host-timezone sensitivity in the disposable archive verifier. Released the
book rescan fix so failed/new photo reads cannot retain the prior identity, artwork
or value. Added browser regression cases and a bounded read-only artwork review
through the existing CardTrader connection. No source backfill is claimed before
matching/visual verification. See [receipts and phone check](docs/CATALOGUE_RECOVERY_20261018.md).
All six PR #683 workflows passed, including the forced PostgreSQL retry race and
Chromium/WebKit rescan cases. Main 88971bec deployed successfully as Railway
52e920cc-f008-490c-8644-c23bac3a76f7. Follow-up PR #684 retained all 2,137 public
source records below the log-ingestion limit. Verified and applied 540 missing
English Pokémon images across ten releases; all ten now have zero artwork gaps.
PR #685 fixed explicit gender/Prism source labels and restored three dated,
mixed-language guide references. Latest main 4a3cfe56 deployed successfully as
cf4b00cd-2915-410c-8299-3b13f08291fc with 6,161 production predeploy tests passing;
readiness and exact book-script bytes match. The original predeploy was restored.
Remaining Pokémon image gaps: 10,364; physical reference/guide coverage:
40,446/67,060 (60.31%). Exact eBay sold access and the physical comic phone test
remain pending. See [source proofs and rollback](docs/evidence/catalogue-recovery-20261018/README.md).

## 17 October 2026 — Simple collection journey (live, PR #682)

Home now leads with the collection; selling/payout panels move to More → Selling.
Search and scan use Add to collection with optional raw condition and quantity,
plain status labels and separate selling controls. Book confirmation keeps optional
copy details out of the main path and can show the chosen catalogue cover.
Source identity, owner isolation, immutable retry, sealed/slab constraints and
Draft PERSONAL_COLLECTION admission remain. No invented price or artwork:
read-only coverage remains 40,443/67,060 physical references, 10,904 Pokémon image
URLs missing and bulk pricing paused at 405.66 MB. An opt-in four-call CardTrader
artwork probe provides evidence only. No new service, schema, paid source, live
stock write or Shopify theme publication. See [scope and gaps](docs/SIMPLE_COLLECTION_JOURNEY_20261017.md).
All eight PR workflows and four post-merge workflows passed. Main bfb1f688 deployed
successfully as Railway 81a81489-b08a-480d-8bf9-874a2929a862; readiness, owner HTML,
13 exact changed asset hashes, founder bundle versions and anonymous 401 were
verified. The public artwork probe was read-only and the original predeploy was
restored. Final receipts are recorded in PR #682; physical-phone timing is pending.

## 17 October 2026 — Pending import corrections and clean session reset (PR #681)

Fixed the import-review dead end for unrecognised condition/grade and incomplete
slab details through the existing owner-only confirmation route. Explicit card
corrections preserve original CSV evidence, Collectr quantity identity, unrelated
review issues and Draft-only admission. Duplicate slab certificates across a
multi-copy row are rejected. Closing/leaving/signing out clears the upload form
and hidden results; editing a search removes stale selectable matches. Mobile
review controls are contained, including a light native-control palette for Safari.
Local Python/DOM, signed HTTP, PostgreSQL/RLS and responsive browser checks pass.
Final deployment and asset readback receipts are tracked in
[PR #681](https://github.com/pulltheorytcg/drop-rate-backend/pull/681).
No live customer import, stock rewrite, market-price change, migration or service.
See [scope and verification](docs/IMPORT_PENDING_REVIEW_REPAIR_20261017.md).

## 17 October 2026 — Beginner book research and cover confirmation (PR #678)

The real-book recording showed OCR followed by manual edition research. The book
scanner now prepares publisher-sourced suggestions and cover choices through the
existing recognition service. Supported details prefill a compact confirmation
screen; ambiguous covers remain choices and unknown printing stays optional.
An explicitly selected publisher cover follows the saved draft copy through an
owner-bound, identity-checked reference receipt. No market values, identity/media
approvals, stock publication or financial actions are inferred. Full local Python
suite: 6,124 passing; 50 scanner interactions passing. All six PR workflows passed,
including real PostgreSQL owner isolation and Chromium/WebKit phone/desktop checks.
The configured provider returned the exact known One Piece ISBN and matching VIZ
cover; the release probe initially rejected VIZ's valid `/paperback` URL alias.
The corrected probe accepts that specific print alias and additionally requires
the exact expected image and a visual match. Deployment and live readback receipts
are maintained in [PR #678](https://github.com/pulltheorytcg/drop-rate-backend/pull/678).
See [implementation and release scope](docs/BOOK_RESEARCH_REVIEW_20261017.md).

## 17 October 2026 — Comics/manga live scanner repair (live, PR #677)

The reported iPhone flow was a form launcher: Comics / Manga closed the live scanner and opened a separate photo picker. It now selects a live `COMIC` mode using the same camera stream, shutter, gallery, auto-scan/removal gate and results tray. The existing book recognition endpoint reads the capture immediately; book review reuses that response and cover, and only an explicit book intake receipt marks the scan as added. Unknown identity/copy/price fields, owner guards, immutable save retry and the card/book intake boundary remain enforced. Released via main bd03cc8 and successful Railway deployment 84326318-f91b-414c-8148-204691ee8c54. The 50 scanner interactions, focused Python checks, Chromium/WebKit, PostgreSQL, full CI and live readback passed. See [scanner repair](docs/LIVE_BOOK_SCANNER_20261017.md).

## 17 October 2026 — Publisher covers for 14 books; explicit market-price status (live, PR #676)

Released on main e28d022 through successful Railway deployment 32474dea-b3b5-4e39-87bb-bdcb6ce78798. All seven PR workflows passed; deployed owner/founder browser asset v21 matched the reviewed bytes, readiness was healthy, anonymous artwork access was denied, and production counts remained 14 catalogue books / 614 physical copies / 0 physical books / 50,378 retained reference-history rows. Full release receipt is in PR #676.

All 14 starter editions now have reviewed publisher cover references, including Marvel issue 112985. Search and details use the existing authenticated, bounded thumbnail transport, exact identity/language/source matching and approved-media priority. VIZ's missing Content-Type on the Jujutsu Kaisen JPEG is handled only after decoding a valid raster from a trusted publisher path. Book prices explicitly remain pending: production has 0 verified printings/physical book copies, and the eBay/Trawl HTTP 429 cooldown ends 17 October 17:00:42 UTC. PriceCharting cannot be adopted without redistribution permission and exact edition evidence. Added completed/sold comparison links; no numeric prices, media approvals, inventory/Shopify writes, new provider or paid plan. Both shells load browser asset v21. Local exact-identity/auth/SSRF/raster and UI checks pass; all 14 public covers were decoded through the thumbnail transport. See [artwork and price evidence](docs/BOOK_ARTWORK_AND_PRICE_STATUS_20261017.md).

## 16 October 2026 — Publisher-backed starter book catalogue (live, PR #675)

Released via main 1bda587 and successful Railway deployment c341d9f2. Production readback confirmed 14 entries, unchanged 614 physical copies and 50,378 retained history rows. Added 14 real English-language edition references: One Piece 1–3, Naruto 1–3, Dragon Ball Z 1, Hunter x Hunter 1, Jujutsu Kaisen 1, Death Note 1; Absolute Batman 1–2, Absolute Superman 1, Ultimate Spider-Man (2024) 1. Publisher URLs, release dates and ten ISBNs are recorded in the reviewed manifest. The append-only seed reuses the existing manual identity algorithm, rejects collisions and is idempotent. Records remain STRUCTURED; unknown physical printing/cover, condition, grade, stock and market values are not inferred. Catalogue selection prefills the existing book intake for explicit review/save. Cover URLs are recorded as pending-rights provenance, with publisher links; existing approved-media gates remain intact. No Shopify products, new services, schema, provider subscriptions or refreshes. See [starter catalogue](docs/BOOK_CATALOGUE_STARTER_20261016.md).

## 16 October 2026 — Comic/manga scanner and exact-book market values (release verification pending)

Seller Hub now connects the existing book intake to camera/gallery evidence recognition (up to three photos), with explicit field confirmation and draft save. Added an exact-printing branch to the existing UK sold/v4 pipeline, immutable book identity digests, shared inventory/catalogue values and a read-only form lookup. Uncertain identity, mismatched editions/grades, unverified book profiles and signed/restored/qualified copies cannot inherit a standard value. No new service/schema, asking-price update or Shopify publication. Production has zero canonical books and the existing sold provider is paused after HTTP 429 until 17 October 17:00 UTC; **no new live book prices or real-photo accuracy are claimed**. See [design, failure cases and verification](docs/BOOK_SCANNER_MARKET_VALUES_20261016.md).

## 16 October 2026 — Comics/Manga first-class sections (CI and unpublished theme verification pending)

Extended the existing **13 October owner-entered comics/manga** foundation, without new schema or reinventing intake. Supabase currently has **zero** comic/manga canonical product records, so we created no artificial products, costs, market values or owned stock. The owner-scoped catalogue browser will add **Comics** (Marvel, DC, Other) and **Manga** as separate browse families; actual approved canonical `COMIC` profiles appear automatically once entered, and zero-inventory groups offer the already-secure manual book intake. Generic card/SEALED intake remains blocked for books. Added full JSDOM category navigation tests, owner RLS/type SQL tests, and Safari versioned JS.

In the verified **Drop Rate Shopify** account, created two smart category collections (**Comics** `/collections/comics`, GID `684163105115`; **Manga** `/collections/manga`, GID `684163137883`), exact tag rules `Drop Rate:Comics` / `Drop Rate:Manga`. Both correctly contain **zero products**, with no false stock or sale price. The unpublished Brand Redesign theme GitHub overlay includes homepage discovery and collection-nav links. **Do NOT claim this preview is live until remote theme file upload/checks succeed; never publish Horizon automatically.** The existing Shopify publication pipeline still excludes `COMIC` by design. See [book release plan](docs/COMICS_MANGA_BROWSE_RELEASE_20261016.md). Next price/provider work remains separate.

## 16 October 2026 — Seller Hub homepage 104-item financial-metric clarity (CI/release pending)

Audited the founder's 125s iPhone video and live owner-scoped Supabase data: **104 original physical inventory items = 101 cards + 3 sealed; 102 DRAFT / 2 APPROVED**. Only **one live guide-based GBP market reference (£0.03)** qualifies for the portfolio metric; deterministic **£1.00 recommended retail** applies to just that one. **Two actual owner-saved £10 asking prices total £20.00**; all 101 singles have no recorded Store Price. The old Home KPI placed the £1 automatic recommendation in the headline and relegated the actual £20 Store Prices to small text, leading to confusion. The new Home shows **Saved Store Prices £20.00 (2/104)**, keeps £1 as a separate clearly labelled guide-based suggestion, labels £0.03 as a **partial** market total (1/104), and accurately distinguishes **101 cards + 3 sealed products**. Zero valued/saved counts show `Unavailable`/`Not set` rather than zero portfolio worth. Added isolated JSDOM/home UI and owner-scope tests; no actual price, owner, stored asking or archive changes. Evidence limitations: **64 REVIEW media/identity mappings** (58 JP One Piece, 6 JP Pokémon), **24 Japanese OP16** owned numbers absent from the indexed JP reference catalogue, and stale Eevee/OP17 snapshots; no licence to automatically approve or borrow English/parallel prices. See [full recording audit](docs/SELLER_HOME_104_PRICE_REVIEW_20261016.md).

## 16 October 2026 — Seller Hub full-tile details, concise historical value (release checks pending)

Founder screenshot: mobile card titles, conditions and prices were buried under an oversized **Manage** button and long **Last known 08/10/2026** timestamp. Prepared native, keyboard-accessible full-tile open action (no Manage CTA), compact GBP values labelled **Historical reference** when stale, exact checked date retained in the existing detail modal, refresh icon repositioned over artwork without accidentally opening a detail view, and iPhone Safari asset cache bust. No seller ownership, pricing caches, store price, grading, listing eligibility, Shopify or archival SQL changed. Reference history retention audit: all 50,378 current rows are from 15 Oct; a 30-day raw retention window would retain almost all ~77MB and cannot clear 400MB Free-plan guard. Actual cold backup + compressed recent-history design remains separate and must pass verified Drive/typed-restore safeguards before any deletion. See [UI+retention decision](docs/SELLER_TAPPABLE_INVENTORY_20261016.md).

## 16 October 2026 — Archived-data SLA watchdog in existing Railway worker (release verification pending)

Daily 04:00 UK market-history archival remains an **enabled ChatGPT automation**, but not a native Railway/Supabase cron and has **no successful unattended archival receipt yet**. To make failure observable without purchasing a new service or exposing private Google Drive credentials, added `backend/app/archive_backlog.py` and a once-per-day **07:00 UK** overdue-history check to the existing authorised FastAPI catalogue worker. It read-only counts any `tcg.reference_market_history` recorded at/before the 04:00 UK cutoff and logs a structured warning if the daily archive did not clear it after a three-hour grace. It does NOT claim Drive backup success, delete rows, alter current prices, pause/unpause any other work, or bypass 400MB guard. Separate ChatGPT *Drop Rate Archive Watch* conditional task verifies archive registry and private Drive metadata after the daily window. First run 17 October. Original 50,378 history records, ~405.5MB Free database, 614 inventory copies remain intact unless a later fully verified archive completes. See [monitoring/runbook](docs/ARCHIVE_BACKLOG_WATCH_20261016.md).

## 16 October 2026 — Daily archival schedule versus weekly bulk pricing (release gates pending)

Founder authorised **daily 04:00 UK ChatGPT archive**, enabled starting **17 October**, and **weekly Monday 03:00 UK heavy market updates**, first eligible **19 October**. A ChatGPT schedule is **not** a Railway cron or proof of successful cloud archiving. Prepared deterministic `weekly_price_due` and `weekly_price_slot` in the existing Railway FastAPI worker for `REFERENCE_PRICES`, `SEALED_REFERENCE_PRICES`, `CATALOGUE_VALUES` and `CARDMARKET_VALUES`, preserving daily reference identity ingestion and independent Shopify reconciliation. Incomplete pages/failures retain their existing retry paths; IANA London DST respected. **400MB capacity guard and all 7-day quote validity remain unchanged**. Supabase still has 50,378 unarchived records / 405.5MB; do not run bulk refresh or delete history until complete correct-Drive archive/restore/readback succeeds. No paid sources, scraping, new services, migrations, stock or price changes in this release. See [cadence/runbook](docs/WEEKLY_BULK_PRICING_DAILY_ARCHIVE_20261016.md).

## 15 October 2026 — Honest Pokémon missing-art reference display (release checks pending)

Source audit: **10,904 TCGdex reference cards lack an image URL** (9,124 Japanese / 1,780 English). No already-approved exact canonical media matches were available. To avoid a broken-looking Seller Hub while protecting card identity, references with no real artwork (or with failed exact TCGdex low/high images) now show Drop Rate's *existing local Pokémon game mark*, explicitly labelled **Card image not yet available · Reference only**. It is not a replacement card photograph or a physical SKU approval. This does **not** add image URLs to the database and does not count as image-coverage growth. Mobile Safari JS/CSS cache versions bumped, with targeted functional/UI regressions. Details in [artwork fallback design](docs/POKEMON_REFERENCE_IMAGE_FALLBACK_20261015.md).

## 15 October 2026 — Official Kayou Naruto sealed pilot (release verification pending)

Prepared a hand-curated **four-product** official Kayou sealed reference import with source-backed manufacturer model numbers and exact box pack counts (Heaven Scroll Series 1, Earth Scroll Series 2, Chapter Jin Series 3, Ninja Age Premium Collector Box). No paid source, site scraping, invented package, standalone pack SKU, unauthorised image, sales estimate or copy/Store Price change. Reference language remains Unknown until a seller explicitly confirms it, exact release day is not invented, every manufacturer model is collision-checked, and all price fields stay absent. Seller Hub will show a truthful image-rights pending placeholder and clickable, host-validated manufacturer page, within the existing unified Naruto browse family. Implemented an opt-in admin-only atomic reference importer with offline dry-run and adversarial tests. **No production references added until tests and verified import/readback**. See [pilot manifest and test plan](docs/VERIFIED_KAYOU_NARUTO_SEALED_20261015.md).

## 15 October 2026 — Seller Hub video: visible sorts, truthful Naruto sealed gap, Dragon Ball variant labels (release checks pending)

The founder's 20:40 iPhone capture showed hidden sort controls, generic empty Naruto sealed results, visually repeated Dragon Ball cards, and missing price/artwork. The shared catalogue page now exposes compact Sort/Filters controls including Name A–Z/Z–A, Latest/Oldest, Number, GBP Value high/low; value sorting continues server-side before pagination, unknown prices last. Source-identified Dragon Ball `_pN` records display explicit `Printing variant pN` without merging distinct artwork/editions or borrowing the base-card quote. Naruto sealed shows an explicit verified-catalogue gap and a working card-browse action instead of an unhelpful no-match message. Read-only live audit: **0 Naruto sealed references**, **1,584 Fusion World repeated-number groups all with distinct image URLs**, and **10,904 TCGdex Pokémon records with no image URL** (9,124 JP / 1,780 EN). Price coverage and publisher SAMPLE artwork are **not fixed** by this UI release; no source, image or price data changed. See [video review and safety](docs/SELLER_SEARCH_RECORDING_AUDIT_20261015.md) and release PR.

## 15 October 2026 — Free first-party Cardmarket 30-day fallback (release checks pending)

Without any paid source or retailer scraping, exact matched singles may use the official public Cardmarket `avg30` statistic where `trend` is missing/zero, retaining source date/FX, explicit 30-day aggregate provenance and `physical_valuation_eligible=false`. Nonfinite/corrupt trend cannot fall through; parallel, language and duplicate identities remain blocked. Applies to One Piece/Dragon Ball and English Pokémon bulk references, with foil slots only where individually supported. No new prices have been imported yet; do **not** count hypothetical matches as live gains or force the scheduled refresh while Supabase Free storage remains near the limit. See [design and tests](docs/FREE_CARDMARKET_30DAY_GUIDE_FALLBACK_20261015.md) and release PR.

## 15 October 2026 — Free database bulk-pricing capacity guard (release checks pending)

Read-only checks confirm database **405,499,027 bytes** (Free allowance 500 MB), and 50,378 fresh history rows from the latest complete reference job. To protect current values, ownership and checkout, the existing operations monitor now warns from **400 MB** and reports a critical failure from **450 MB** or read-only state. The existing daily catalogue refresh skips bulk imports at **≥400 MB** rather than risking another data-capacity shutdown; it resumes below the threshold after verified archive cleanup. No history is deleted, archived or rewritten by this guard. Temporary stale prices are preferable to corrupt/unwritable inventory; the original seven-day source-age labels stay truthful. No new paid service/DB migration/worker. See [guard and verification](docs/FREE_DB_PRICING_CAPACITY_GUARD_20261015.md) and existing [history archive runbook](docs/REFERENCE_HISTORY_ARCHIVE_RUNBOOK.md).

## 15 October 2026 — 95% global physical-card pricing acceptance target

The founder set a **95% credible GBP price coverage** requirement across the entire global card reference library, not just owned inventory. Live evidence baseline: **40,443 / 67,060 physical references (60.31%)**; at least **63,707** priced identities are required, so **23,264** additional eligible prices are needed. The excluded digital Pokémon Pocket cohort contains 2,480 references. Missing: 13,064 needing permitted external evidence (including 7,166 Naruto), 9,358 unresolved exact provider mappings, 4,167 without exact quotes, and 28 US-only contexts. Existing daily coverage reports now calculate the exact target, shortfall and per-game/language progress without counting fabricated/stale/USD asking prices or changing physical stock. **Target is NOT met; this PR does not add new source prices.** See [scope, safety and source plan](docs/PRICING_95_PERCENT_COVERAGE_20261015.md). CI/deployment verification must finish before claiming release.

## 15 October 2026 — Unified inventory copy quantities

Matching raw cards and sealed products now share one inventory entry with a quantity in Seller Hub and Founder HQ. Exact printing/language/condition/seal boundaries remain; graded or certificate-bearing copies stay individual. Groups paginate before copy loading, and management still selects a physical copy. Market values render immediately per copy with their existing evidence labels. Read-only production audit: **614 copies → 557 entries**, removing **57 repeated tiles** across **43 groups** without merging/deleting stock or changing channel quantities. Full local backend/JSDOM checks passed; PostgreSQL, Chromium/WebKit and deployment gates tracked on the release PR. See [rules and evidence](docs/INVENTORY_COPY_QUANTITIES_20261015.md).

## 15 October 2026 — Immediate shared prices across search, sets and inventory

Inventory grid/table now render the shared price already in their first response. Search and set cards reuse eligible existing evidence across exact canonical/reference identities; explicit SuperRare/SR and SecretRare/SEC spelling aliases no longer block matches. Production-data comparison restores **27 additional catalogue displays** (24 provider entries, 3 canonical entries), without inventing values, choosing parallels or assigning ownership. Value sorts resolve these references before pagination. Indexed OP11-101 lookup returned the same five rows in **14 ms**, versus **3,036 ms** before (database execution sample). Existing global source gaps remain; no all-card completion or upstream quota recovery is claimed. See [evidence and release gates](docs/IMMEDIATE_MARKET_PRICES_20261015.md); final CI/deployment receipt is on the release PR.

## 15 October 2026 — Missing inventory reference display repaired (release checks pending)

The inventory resolver did not read the catalogue guide caches and hid near-mint comparisons for unfinished copies. A separate display-only reference now surfaces eligible dated guides/ranges and near-mint comparisons, while preserving physical valuation, recommendation and Store Price fields. Historical values remain visible with a **Last known** date when stale. Live-data replay restores **7** previously blank copy displays, including both Capone copies: **340/614** now have a current value or labelled comparison; **333** remain in existing valuation totals. **274 inventory copies and 26,617 physical catalogue references still lack eligible current values.** No all-card completion is claimed. No source subscription, schema or production financial write. Full local backend suite: **5,884 passed**; CI/deployment gates tracked on the PR. See [audit and acceptance](docs/INVENTORY_MARKET_DISPLAY_20261015.md).

## 14 October 2026 — Inventory cards and mobile actions cleaned up

The seller screenshot exposed unstyled native buttons and card contents wider than their clipped containers. Inventory cards now use one compact **Manage** action plus an accessible 44px refresh control where available. Text stays inside each card, actions align at the bottom, market/store prices have a clearer hierarchy, and the inventory panel no longer receives duplicate mobile padding. The search/import/view toolbar also keeps its controls in deliberate rows instead of stretching the refresh button across desktop.

The existing real-browser check now loads the collector presentation, exercises 320/390/430/1440px layouts, checks each card's internal bounds and touch targets, and verifies refresh failure/retry behavior. The inventory CI workflow covers Chromium and WebKit. Local seller interaction checks (31 scenarios) and focused portal/sealed tests (48) pass. This is a presentation change in the existing Seller Hub; release verification is recorded on the associated PR and Railway deployment.

## 14 October 2026 — Archive moved to the correct Drop Rate account

The price-history archive is now private to **dropratetcg@gmail.com**, in the [Drop Rate archive folder](https://drive.google.com/drive/folders/1NhFIsWesgxlf059UMdx65ps9kFMqQeO9). The complete 70,408,023-byte / 722,511-record archive passed a fresh download SHA-256 and ZIP CRC check at **17:54:22 UTC**. The earlier part and corrected receipt also passed readback checks. The database archive registry now points to the new file with original content/restore evidence preserved; misplaced JUSO copies were removed afterward. The runbook requires explicit connection-email and destination-owner verification before future uploads. No current-price, inventory, schema or runtime change. See [account correction evidence](docs/DATABASE_READ_ONLY_INCIDENT_20261014.md).

## 14 October 2026 — Free database archive and space recovery verified

All **722,511** original price-history records are preserved in a private **70.4 MB Google Drive archive**, with full typed restore verification and fresh upload/download SHA-256 verification. Guarded reclamation committed at **17:04:18 UTC**. Database usage is **321,334,419 bytes (321 MB)**, down from **1.51 GB**; **1,189,609,472 bytes** of history storage reclaimed. All **614 inventory rows**, **69,538 card references**, and all three current-price caches are preserved; full-row cache/inventory checksums match. Supabase remains on **Free**, with normal default read-write mode. The FX-only duplicate-history guard and admin-only archive registry are applied. PR #643 merged; its readiness deployment exposed a pre-existing environment-dependent adapter test, now isolated and rechecked in this follow-up. Runtime deployment verification remains the final release gate. See [incident and archive receipt](docs/DATABASE_READ_ONLY_INCIDENT_20261014.md).

## 14 October 2026 — Missing-price sources checked; access trial prepared

Read-only source research reconfirms **40,423 priced / 26,635 unpriced physical references**; **zero new prices imported in this pass**. PriceCharting has exact Japanese sample pages but requires separate commercial display permission. Flipzi's tested Japanese Web Ivysaur exists in its catalogue with no returned RAW/UK quote; other Japanese quote coverage remains unverified. Naruto's public price index contains US asking prices, not eligible UK sold evidence. The existing Trawl feed's latest recorded failure is HTTP 429 after the measured free allowance exhaustion. Prepared 100 real unpriced discovery candidates and a bounded 100-query / 200-credit trial; **not executed, no paid plan activated**. Proposed Trawl Basic is USD $20/month, renewing monthly; commercial spend still requires founder approval. No runtime/schema/service/stock changes. See [source audit and access decision](docs/PRICING_SOURCE_AUDIT_20261014.md) and [candidate manifest](docs/PRICING_SOURCE_PILOT_20261014.json).

## 14 October 2026 — Masters rarity and leader pricing; printed-number search (verified live)

Worker revisions **21–22** recovered **745 additional GBP catalogue guide records / 670 distinct products**: 595 ordinary printings plus 150 faces for 75 two-sided leaders. Independent coverage **39,678 → 40,423/69,538**; Masters **4,416 → 5,161/9,002**. The remaining physical gap is **26,635/67,058 (39.72%)**; 2,480 digital records remain N/A. **All-card pricing is incomplete** where exact printing identities or eligible source evidence are unavailable. Printed-number Seller Hub searches now find Masters parallel printings with separate prices; changed rarity invalidates stale guides. PRs #638/#639, final pricing code `3ec3692ff6d95ecfcfd30a781184a3b5f9505410`; all seven final-head CI workflows passed, 5,854 local backend tests passed. Railway `55b50ac6-129b-4eb7-b8af-aed5e64e2910` SUCCESS; revision 22 COMPLETE at **07:01:26.380611 UTC**, zero provider failures/conflicts. Live readiness and production catalogue SQL readbacks pass. Inventory **614 / 327 stored values** and owner/status/Store Price fingerprint unchanged. No new service, source subscription, schema or stock publication. Detailed counts, exact product proofs and remaining requirements: [14 October live receipt](docs/PRICING_RECOVERY_LIVE_RESULTS_20261014.md).

## 13 October 2026 — Expansion and deck pricing recovery (verified live)

Reference worker revision **20** recognises 28 Masters expansion/anniversary/expert releases and nine exact One Piece deck labels that the earlier parser skipped. **Verified live gain: 471 supported GBP references** (396 Masters, 75 One Piece), from **39,204 to 39,675/69,538**. Cumulative recovery **5,703** from 33,972. Remaining physical gap **27,383/67,058 (40.83%)**; 2,480 digital records are N/A. Full reference identity, release/category, printed number and ambiguity checks remain required; all new quotes are explicitly excluded from physical-copy valuation. PR #636 / `e3a2ff802daf361fab748b983785d23d87c29ca0`, all four applicable CI workflows and **5,805 local tests** passed. Railway `737c3c71-8901-42a3-a1f7-d434995a0664` SUCCESS; revision 20 COMPLETE at **23:32:25.882622 UTC**, zero provider failures. Seller Hub's shared catalogue SQL returns recovered examples with original source timestamps. Inventory **614 / 327 stored values**; owner/status/Store Price fingerprint unchanged. No new source, schema, service or subscription. See docs/SUPPLEMENTAL_RELEASE_PRICE_RECOVERY_20261013.md and docs/PRICING_RECOVERY_LIVE_RESULTS_20261013.md. All-card pricing remains incomplete where exact mappings or eligible source quotes are unavailable.

## 13 October 2026 — Pricing recovery verified: 5,056 additional records

The session's deployed repairs are verified live at **39,028/69,538** priced card references, up **5,056** from 33,972. English physical Pokemon is **20,472/21,290 (96.2%)**. Remaining: **28,030 physical references** without eligible values and **2,480 digital Pocket records** explicitly N/A. **All-card pricing is not complete**: unresolved exact printings and missing source evidence are recorded in docs/PRICING_RECOVERY_LIVE_RESULTS_20261013.md with per-game counts and concrete requirements. Existing daily workers contain the fixes; no new services/subscriptions. Owner/Store Price/status fingerprint unchanged, physical inventory **613 / 327 valued**.

## 13 October 2026 — Masters paired leader-face reference recovery (verified live)

Worker revision **18** adds a separate guide matcher for official English Masters leader front/back records. Both exact names must appear together on one Cardmarket product in the independently confirmed release. Both official records must share the exact collector number/rarity, declare LEADER/OFFICIAL_CHECKLIST, and use the matching official `.png` / `_b.png` image identities. All same-name, third-face, parallel, product and release collisions still block. Current export replay finds **344 matched face records**, including **314 previously unpriced positive candidates (157 two-sided cards)**; read-only production checks confirm required official metadata for all 314. These are reference records, not 314 new physical cards. New quotes record both face IDs and remain ineligible for physical valuation. Baseline **38,684/69,538**; actual live lift remains an acceptance gate. See docs/MASTERS_PAIRED_LEADER_PRICE_RECOVERY_20261013.md.

**Verified:** PR #631 / `9a7096e498c59019bdd2a57c750a46a7655eac1c`; all four applicable CI workflows and **5,750 local tests** passed. Railway `3904737b-3d75-463d-b3b4-1f238a52cc13` SUCCESS. Revision 18 COMPLETE at **18:06:15 UTC** with no provider failures. Actual net lift **344 face records / 172 paired card identities**, including 30 with eligible foil-field quotes beyond the conservative normal-trend replay. All 344 are excluded from physical valuation. Global **39,028/69,538** and owner/Store Price fingerprint unchanged.

## 13 October 2026 — Pokemon numeric-level and explicit product-ID recovery (verified live)

Worker revision **17** fixes numeric `Lv.50` name metadata while preserving `Lv.X` and printing suffixes: real-source replay identifies **612** additional previously unpriced candidates. The verified existing CardTrader connection now supplies explicit collector-number/singleton Cardmarket product-ID mappings across complete English Pokemon checklists, replacing the read-only eight-set probe. Prices still use the current Cardmarket export and ECB FX; all new quotes remain reference-only. Duplicate prints, conflicting cross-IDs and cross-release reuse fail closed; outages preserve prior dated bridge evidence. No subscription, source credential, schema or service added. Baseline **35,152/69,538**; bridge net gain requires live readback. See docs/POKEMON_IDENTITY_PRICE_RECOVERY_20261013.md.

**Verified:** PR #630 / `9047b2acb4e0ae3bed120feba8d85d63853b1c63`, all four applicable CI workflows successful. Railway `e4e015a0-d9ff-42c3-bdc4-01ca075159bc`, revision 17 COMPLETE at **17:54:00 UTC**, no provider failures. CardTrader checked 100 releases with 103 calls; one cross-source conflict rejected. Actual global coverage **38,684/69,538**, net release gain **3,532**, cumulative session gain **4,712**. English physical Pokemon **20,472/21,290 (96.2%)**. Remaining physical gap **28,374**, digital references **2,480**. Inventory **613 / 327 valued** and owner/Store Price fingerprint unchanged.

## 13 October 2026 — Existing CardTrader identity coverage verification (verified)

Before introducing a paid feed, worker revision **16** adds a bounded read-only probe of the existing CardTrader connection for eight high-gap English Pokemon releases. At most ten read requests verify explicit collector numbers, singleton Cardmarket cross-IDs and exact source identities. Reports contain only public identity examples/counts, no credentials, and the probe writes **zero prices or mappings**. This is coverage investigation, not a claim of new values. See docs/CARDTRADER_REFERENCE_COVERAGE_PROBE.md.

**Verified:** PR #629 / `bf6911c0f5c7fa86eecc5e11088ada569c121858`, all five CI workflows successful, Railway `edc25f5c-3a59-4f62-937b-e72139200ba0` SUCCESS. Revision 16 completed at 17:29:42 UTC, ten provider calls, zero diagnostic price writes. Existing CardTrader exposes exact number/cross-ID data, including 207 XY and 90 BW promo identity candidates. These counts are not price gains.

## 13 October 2026 — Fusion World exact-number guide recovery (verified live)

Found and fixed a second coverage defect: the existing general name matcher rejects distinct Fusion World collector numbers sharing a character name. An additional reference-only matcher uses exact English release/name/number, counts all official and market printing collisions, rejects unsupported source suffixes and requires the official base identity. Read-only replay finds **422 previously unpriced positive guides** across FB01–10 and SB01–02; **475** additional exact matches include currently absent quotes. Reuses existing source downloads and worker revision **15**, with explicit recovery/conflict receipts. New guides cannot value physical stock. Full backend suite **5,675 passed**; live release gates pending. See docs/FUSION_NUMBER_PRICE_RECOVERY_20261013.md.

**Verified:** PR #628, commit `65c887a6e3e9a1d718dea3d1d8f386a1255a2c98`, all four CI workflows successful, Railway `b2751be0-4c09-4d24-b48b-c8042e7648ce` SUCCESS. Revision 15 COMPLETE at 17:15:57 UTC with **422** new Fusion prices and no provider failures. Global **35,152/69,538**, total session gain **1,180**. Physical gap **31,906**, digital references **2,480**. Inventory 613 / 327 valued and owner/Store Price fingerprint unchanged.

## 13 October 2026 — Catalogue release aliases and physical/digital coverage (verified live)

Current live baseline **33,972/69,538** positive GBP card references/guides. Full read-only replay of existing Cardmarket exports and original database checklists found **758 previously unpriced candidates**: 416 Pokemon EX, 300 Dragon Ball release-title corrections, 42 One Piece PRB reprints. Scoped release aliases preserve game/language/printing uniqueness and original quote identity; newly recovered guide types stay outside physical-copy valuation. Existing worker revision **14**, no new service/provider/schema or owner/Store Price/Shopify writes. Coverage explicitly identifies **2,480 TCG Pocket digital records** and provides a separate physical denominator without removing records or counting N/A as priced. Full CI, deployment, revision-14 receipt and post-write counts remain acceptance gates. Details: docs/CATALOGUE_RELEASE_PRICE_RECOVERY_20261013.md.

**Verified:** PR #627, commit `99f8a18564df969deb3f8f93ce05dcc0f6788b3d`, all four CI workflows successful, Railway `02253a7a-5418-4d2c-a69e-8c0fbcf649ee` SUCCESS and readiness healthy. Revision 14 COMPLETE at 17:05:55 UTC with zero provider failures. Actual coverage **34,730/69,538**, gain **758**; **32,328** physical references still unpriced plus **2,480** digital. Inventory **613 / 327 valued** and owner/Store Price fingerprint unchanged.

## 13 October 2026 — English Dragon Ball Masters high-gap Cardmarket price recovery (release checks pending)

A separate exact-identity adapter for seven previously unpriced Bandai English Masters release families (Draft Box 04–06, three Themed Boosters, Battle Evolution Booster) reuses the *existing* Cardmarket game-13 daily products/price-guide and ECB FX. Verified read-only replay of **902 official reference records** against Cardmarket's 13 October product export found **579** unique market product matches and **558** eligible positive GBP guide candidates: 85 Dragon Brawl, 156 Divine Multiverse, 122 Giant Force, 58 Tournament of Power, 38 World Martial Arts, 50 Clash of Fates and 49 Battle Evolution. Original printed collector number (including two-digit EB1), exact official full set/name, both card/market uniqueness, independent release expansion/category and alternate/promo/front-back collision checks remain mandatory. This is a *source guide*, not an independently verified sold/graded/condition price. The reference job advances revision **12→13**; no new source, scraper, service, schema, Shopify publishing or owner/asking-price changes. The pre-release global denominator was **33,393/69,538** references with positive GBP quote/guide and **613 physical items / 327 valued**. **The 558 are replay candidates; do not claim live coverage gain until reference refresh, full CI, deployment and readback.** See docs/MASTERS_HIGH_GAP_CARDMARKET_BATCH_20261013.md.

## 13 October 2026 — Larger pricing batches: multi-set Fusion World (implementation; release evidence in PR)

Moved from one-set FB01 matching to **ten official Japanese Fusion World FB02–FB11 releases in one bounded batch**, processing 1,585 global reference identities (1,263 independently identified base-print candidates) using existing first-party Cardmarket game-13 source downloads and existing daily reference worker revision 12. Original English/Japanese Bandai IDs, printed numbers, official titles, unique source region IDs and exact market products are all required; alternate arts, promos, malformed/unpriced duplicates and conflicting expansions fail closed. Each resulting GBP quote remains `MIXED_NON_ENGLISH_REFERENCE`, physical valuation ineligible, *not* a verified Japanese sold/condition price.

Actual source snapshot before release has positive regional prices largely for FB02–FB05; FB06–FB10 Non-English region expansions have no listed singles and FB11 has no positive guide trends. **Processed volume is not newly priced output** and this batch cannot honestly promise 1,000–2,000 new valuations without genuine upstream data. Per-set receipt separates `checked`, `base_candidate_count`, `unique_market_matches` and `priced`. No new provider, service, schema, workflow, owner, Store Price, Shopify or settlement write. Prior global GBP references: 33,096 of 69,538. Full source and acceptance: docs/MARKET_VALUATION_BATCH_02_1585_JP_FUSION.md. Do not claim production coverage lift until the actual reference job completes and the database is re-read.

## 13 October 2026 — Market value in batches: Batch 1 (Japanese Fusion World FB01)

This intentionally limited recovery reads existing Cardmarket game-13 first-party guides, matches only exact official Bandai FB01 Japanese base-print references and independent English counterparts, then selects a uniquely identified **Non-English** regional marketplace product. Quote provenance explicitly states `MIXED_NON_ENGLISH_REFERENCE`, `physical_language_confirmed=false`, `physical_valuation_eligible=false`. No Japanese sold or graded value is claimed. Prior global measured coverage **33,010/69,538** cards, JP Fusion World **0/3,227**; up to 88 unique positive-priced Non-English regional marketplace products could potentially qualify before strict official double-checklist matching, which must be measured in actual production readback. Existing reference job revision 10→11, no new providers, paid APIs, services, workflows, stock owner edits, store-price change or Shopify publishing. Tests/rollout/remaining gaps: docs/VALUATION_BATCH_01_JP_FUSION_FB01_20261013.md; **not complete until CI, deployed job and real reference increase are verified**.

## 13 October 2026 — CRITICAL One Piece source-language isolation and data containment (release gates separate)

After PR #620's Japanese/non-English guide backfill, read-only live pricing evidence exposed a collision: **454** Japanese cards had inadvertently inherited **English Cardmarket guide products** via the fallback dictionary keyed on the same provider ID. We caught it before signing off the 1,424 legitimate regional source matches. **Contained in production:** the 454 erroneous current quote values were atomically nulled with exact-source/role/match-basis criteria, historical provenance preserved by the existing audit trigger, and a newer checked_at preventing stale imports from restoring them. Verified current Japanese One Piece: **1,424** legitimate distinct Non-English/Asia-region guides, **0** English-only fallback quote rows; 454 invalid historical records retained for audit (do not use them as legitimate market history). No owner/Store Price/Shopify/finance mutation.

Permanent fix: explicit separate EN vs JP product selection (an unmatched Japanese record cannot inherit an English price), plus new PostgreSQL CHECK requiring explicit Japanese-language provenance for **Japanese One Piece Cardmarket bulk price guides**. Add regressions for real starter and wrong-release provider-ID collisions; bump maintenance revision 9→10 to re-evaluate 4,480 JP rows. The migration must be applied with Supabase.apply_migration only after CI and a zero-violations read-only production preflight. The constraint persists across application rollbacks as a safety guard. See docs/JAPANESE_SOURCE_LANGUAGE_ISOLATION_20261013.md. All PR/CI/deploy/later receipt evidence recorded separately.

## 13 October 2026 — One Piece Japanese reference-guide recovery from existing Cardmarket public feeds (release acceptance separate)

Measured a new high-yield, independent regional source match instead of assigning English prices to Japanese cards. An actual **read-only replay** of 3,931 Japanese/English official One Piece base references against current first-party Cardmarket game-18 downloads identified **1,424 unique positive-priced Non-English/Asia-region marketplace products** across EB01–03 and OP01–14. Every match requires an exact official printed set code/card number/rarity, unique English label counterpart in official release, independently Non-English market expansion and one exact marketplace product; no pricing to ambiguity, parallels/reprints/promos or incorrect language. Source provenance is `MIXED_NON_ENGLISH_REFERENCE`, `physical_language_confirmed=false`, `physical_valuation_eligible=false` and displayed as "Non-English regional guide (Japanese language not verified)", **not a confirmed Japanese sold value**.

This reuses the existing One Piece Cardmarket importer, immutable `tcg.reference_market_prices`, shared account-level catalogue view and maintenance worker revision **9**, without another data provider, scraping, paid API, database migration, marketing workflow, physical inventory/ownership/Store Price or Shopify changes. Baseline before production: 69,538 global card references / 31,586 with positive GBP quote or guide; Japanese One Piece **0/4,480** priced, physical copies 613 / 327 valued. **The 1,424 read-only matches are potential additions, not live production coverage until an actual revision-9 refresh and readback.** The official public guide does not guarantee Japanese-only prices or license public commercial redistribution; confirm Cardmarket display rights. See docs/JAPANESE_ONE_PIECE_REGIONAL_PRICE_BACKFILL_20261013.md. All final CI/deploy/post-write evidence in PR release notes; ambiguity and remaining 37k+ unpriced records remain Action Required.

## 13 October 2026 — Price-engine source integrity hardening (PR release status separately)

Hardened existing v4 FastAPI/GBP algorithm without schema/provider/Shopify/ownership changes: reject invalid, stale, future and duplicate market observations; require UK eBay **SOLD** / regional Cardmarket non-ACTIVE price anchors; count independent source sale IDs instead of claimed sample size; fail closed on contradictory IDs, missing physical-language/condition, nonfinite policies and active-only price data; detect volatility across sales inside a single eBay source. Reference guides remain labelled estimates; no guide/active-only automatic publishing even when multiple sources agree. Include `ruleset_revision=2026-10-13-source-integrity-1` in future calculation evidence while preserving database-compatible `algorithm_version=drop-rate-market-v4`. Local price-engine and 4,096 deterministic adversarial stress cases pass. Live acceptance requires exact-head backend/DB CI, successful Railway deploy/readiness, unchanged owner/Store Price/status fingerprints and no mass repricing. This does **not** raise existing 31,581/69,538 reference GBP guide coverage by itself; missing exact data remains a separate issue. Details: docs/PRICING_SOURCE_INTEGRITY_20261013.md.

## 12 October 2026 — Measured Cardmarket coverage recovery and quota discipline (release verification pending)

Read-only public-provider replay against 90 existing **One Piece EB-03 Heroines Edition English** catalogue references: **0 → 44** uniquely proven Cardmarket product matches, all 44 with a published trend quote, English expansion 6449 only; the remaining 46 are ambiguous or unmatched. This repairs the exact EB03 release-name mismatch without relaxing printed set-code, product-category, full name/collector number, language, regional or multiple-variant checks. The existing reference maintenance revision increases to 8 to run the public-source refresh at the next normal worker pass. **44 is a replay candidate count, not yet a verified production row-count increase.** The prior 69,538-card global denominator and 286 missing physical inventory values remain the baseline until production readback.

The non-business-critical social eBay sold-data probe is now opt-in (`DROP_RATE_SOCIAL_SOLD_PROBE_OPT_IN=1`), preventing unrelated production deployments from burning exhausted Trawl provider credits. Actual eBay pricing/429 backoff remains unchanged. No new provider, paid subscription, Collectr price redistribution, secrets, n8n, ownership, Store Price, settlement, Shopify publication or database migration. See docs/ONE_PIECE_EB03_REFERENCE_PRICE_REPAIR_20261012.md; CI, deployment and live daily receipt verification are separate gates.

## 12 October 2026 — Remaining market-source gaps: global triage (no invented prices)

Read-only reference audit reconfirmed 69,538 card records, 31,537 with current positive GBP value or labelled guide, and 38,001 without one; sealed 2,726 / 3,879. At least **14,873** of the missing card references belong to Japanese One Piece (4,480), Japanese Fusion World (3,227), Naruto Legacy (4,487) or Kayou (2,679), for which no connected approved exact market GBP price feed currently exists. Daily reference-price jobs had completed; missing market data cannot be fixed through account-specific copying or arbitrary AI estimates.

This bounded release extends the existing source-independent catalogue coverage API with explicit `SOURCE_ACCESS_REQUIRED`, `missing_by_reason`, `by_status` and per-game status totals so owners/admins can distinguish licensing gaps from exact matching, quote-unavailable, stale and US-context-only records. Strictly positive fresh market references alone count as covered. No data mutation, external API expense, paid provider, migration, new workflow/service or Shopify publication. Commercial source evaluation and actual 100%-pricing ambition remain **blocked on permitted sources and real market observations**; see docs/MARKET_SOURCE_GAP_TRIAGE_20261012.md. Merging, CI and Railway verification need separate release evidence.

## 12 October 2026 — Seller manual search shared market follow-up (PR; deploy/acceptance tracked separately)

Corrected the existing owner card-correction search to read the same catalogue market selector as the global browser and scanner; exact unmapped provider references now return eligible GBP guides from already-persisted source rows, with source/freshness/identity checks and explicit "Shared guide" labelling. Both owners see the same underlying reference or the same unavailable status; their ownership and asking prices remain private and unchanged. No new feed, provider, data backfill, schema, service or Shopify write. This does **not** close the 38,001-card genuine source-coverage gap. See docs/OWNER_SEARCH_SHARED_MARKET_20261012.md. Exact-head CI, deploy and physical signed-in tests are separate evidence.

## 12 October 2026 — Shared reference market values across accounts (implementation; final release checks pending)

- Read-only database audit: 69,538 reference cards, 613 owned inventory items, 464 canonical products. 31,537 references have a positive GBP reference or guide; 38,001 do not. Guide availability is not verified exact-condition/sold value. Daily market and coverage jobs already run.
- Scanner previously only read canonical snapshots; 35 earlier unmapped provider candidates could have used existing positive reference quotes. This patch reads eligible owner-independent exact provider-print reference prices with source/identity/freshness checks and labels estimates as guides. Signed-in catalogue coverage API now returns global missing/priced counts.
- Zero-coverage card families include JP One Piece, JP Dragon Ball Fusion World and both Naruto systems. Truly verified 100% exact-value coverage needs permitted market observations; no placeholder, cross-language borrowing, unlicensed scraper or owner asking-price substitute. No database migration, new service, n8n workflow, Shopify changes, automated listing approval, ownership or financial writes.
- See docs/SHARED_CATALOGUE_MARKET_COVERAGE_20261012.md. An implementation entry is not evidence of deployment or signed-in multi-owner acceptance.

## 12 October 2026 — Scanner video regressions (implementation; release evidence in PR)

Bounded repair of existing raw/toploader/slab/sealed journey: server-side slab suggestion corroboration rather than bare-number first match; strict displayed-grade normalization with literal evidence preserved; explicit unverified manual certificate fallback when PSA API is unconfigured; shared authenticated reference artwork; manual capture/removal latch, same-item replacement photos, immutable save retries, cleared stale slab evidence and shared request deadline; readable candidate metadata and iPhone-sized form inputs. No model/provider/service, migration, data/price/ownership/finance write or Shopify publication. Missing translated catalogue aliases, reference images and valuation evidence remain unresolved rather than guessed. See `docs/SCANNER_VIDEO_REGRESSIONS_20261012.md`. CI/deployment and physical iPhone acceptance must be recorded separately; this entry alone proves neither.

## Current correction — automatic retail recommendation summary (12 October 2026)

## 12 October 2026 — Existing journey bug-fix QA (release verification in PR)

- Reproduce/fix late-account request replay and response/profile races in both hubs; preserve same-account token refresh and backend authorization.
- Fix stuck reopened imports, stale commit/resume/search completions and session-expiry cleanup without resetting real batches or changing idempotency.
- Use shared exact-profile artwork/market/recommendation reads in Channels as well as inventory; reflect unchanged eBay scope rather than displaying unsupported sync controls.
- Restore untouched retail suggestions after condition round trips; preserve manually chosen prices and collection-first intent.
- Add actual-script Chromium/WebKit race regressions, extend restricted PostgreSQL/signed test HTTP channel consistency checks, run existing Business and shipping/pooling safety suites. No production data/price/ownership/publication writes.
- See `docs/JOURNEY_REGRESSION_QA.md`. Full real-phone/scanner/checkout and signed-in production acceptance are NOT claimed by this pass. Release status requires exact-head CI and Railway/served-source verification recorded in the PR.


Recommendations now reuse the same eligible algorithm snapshot as the shared market value, rather than an empty per-copy cache. Overview sums recommendations independently of saved asking prices, with explicit copy/guide coverage; item details show and prefill eligible suggestions without overwriting chosen prices or publishing. Null/stale/wrong-profile evidence never becomes a guessed recommendation. Existing daily catalogue jobs already run; no new provider, scheduler, service, migration, rate-limit bypass or stock/price/ownership/finance backfill. #609 shared imagery and #608 collection-first intent are preserved. See docs/AUTOMATIC_RETAIL_RECOMMENDATIONS.md; exact tests, deployment and live readback belong in the release comment. This entry alone is not acceptance evidence.

## Current work — shared inventory references (12 October 2026)

Owner-independent catalogue image/value resolution is being consolidated for founder and seller inventory, details and current totals. Read-only response enrichment reuses existing catalogue snapshots/media, matches exact language/condition/grader/grade/seal, labels guides and stale/missing evidence, and preserves own costs, selling prices, history and physical photo privacy. No migration, provider/service, account merge, stock reconciliation, image approval or Shopify publication. Implementation/tests and deployment must be distinguished; exact release evidence is recorded on the associated PR after verification. See `docs/SHARED_INVENTORY_REFERENCES.md`. Unresolved exact artwork and missing market evidence remain explicit exceptions, not fabricated completion.

# Drop Rate — Live Build Status

## 11 October 2026 — Collection-first confirmation / separate selling (implementation; release evidence pending)

The existing scanner now saves a confirmed selection immediately, without a second whole-queue save or waiting for uncertain neighbours. Newly added scan/manual/CSV physical copies explicitly start DRAFT / PERSONAL_COLLECTION. Missing raw condition, acquisition cost, selling price or market value does not block collection admission. Canonical language is reused with conflict checks; owner/request locking and retry receipts prevent duplicate submissions. Pricing is no longer awaited inside the scan save transaction.

Seller inventory keeps selling fields and channel controls under an optional List for sale disclosure. Raw condition can be supplied in that explicit versioned listing request; existing raw/slab selling review and channel publication guards remain. Approved sealed selling is unchanged. No account merge, existing-row rewrite, overlapping-import reconciliation, media-policy relaxation, channel activation, product/theme publication, migration, new service or n8n flow. The existing overlapping Draft import and explicit hold remain separate work. #607 shared-artwork loading is preserved.

See docs/COLLECTION_FIRST_INTAKE.md. Source checks, real restricted PostgreSQL/signed HTTP, mocked browser tests, exact deployment/readback and real physical-device acceptance are distinct. PR release comment must record actual results; this entry is not evidence that deployment or signed-in production acceptance passed.


## 11 October 2026 — Shared inventory artwork delivery (implementation; release verification pending)

Founder HQ and Seller Hub now use the same bounded authenticated image route for provider-hosted inventory artwork. Catalogue artwork is selected by exact catalogue identity, independent of the uploading owner; physical photos remain restricted to the exact owned copy. Seller images load near the viewport, use trusted CDN fast paths, and fall back through the shared route/reference endpoint without forwarding credentials to providers. An additive SELECT-only policy covers approved shared CANONICAL_PRODUCT media, matching the already shared card-art concept. No inventory, import, price, ownership, listing or finance write. See docs/SHARED_INVENTORY_IMAGES.md. Real database and browser tests, migration, deployment, live source checks and real signed-in acceptance are separately reported.

## 11 October 2026 — Founder-only Business area (implementation; release evidence pending)

The user selected the Seller Hub visual approach with a dedicated Business area for the three verified founder accounts only. The first bounded release replaces the existing Accounts presentation with Overview, Sellers, Stock ownership and recorded Sales & payouts. Search active accounts by name/username and inspect their exact physical inventory; retain IDs, owners, history and private API/RLS boundaries. Ordinary sellers get no Business entry or API access; generic admin/metadata claims do not bypass the verified founder roster.

Reuses existing founder account APIs, adds explicit Business capability/guard and richer read-only stock fields. No new service, database migration, role enrollment, account merge, ownership change, import commit, publishing, money movement or n8n workflow. Counts are labelled stock records, not a deduplicated portfolio valuation; known overlapping Draft imports remain unreconciled. Existing founder tools remain linked with their existing scope. See `docs/FOUNDER_BUSINESS_AREA.md`; exact-head CI, deployment and real-session acceptance are separate evidence categories. Account consolidation and further editing functions remain later work.

## 11 October 2026 — Immediate recognised Seller Hub intake (implementation branch; release verification pending)

New explicit founder decision supersedes the all-rows-reviewed/manual-whole-batch rule: an intentional collection upload adds eligible >=95% matches directly to individually owned **Draft** inventory; uncertain rows remain for explicit confirmation and are added independently when confirmed. No Shopify publication, invented values, automatic owner transfer or financial changes.

The first admission method is unique complete exact catalogue identity, recorded as a deterministic rule result, NOT an empirically calibrated probability. No fuzzy/AI/CSV confidence is trusted. Grade, language, variant and physical safety checks remain. Replays/partial imports use the existing candidate receipts and unique physical source keys. One incremental Collectr snapshot per owner remains open until exceptions are confirmed/skipped; newer files cannot bypass it.

Fixes include narrow batch-processing column grants, replacing the invalid ownership-row lock with a transaction advisory lock, shared physical-copy insertion, clearer source/added/review counts and immediate inventory refresh. Existing pending real previews are not imported by deployment; their owner must explicitly choose Import/Add recognised cards. See `docs/IMMEDIATE_OWNER_IMPORTS.md` and #599. Exact-head CI, migration/deployment readback and authenticated production acceptance are separate gates; do not mark them passed merely from this entry.

## 11 October 2026 — Automatic owner NET Shopify shipping charge policy (in development)

- Founder confirmed **seller sees ONLY net shipping charge**. For customer-paid shipping (UK Tracked48 below £50, paid Tracked24, paid EU/international), Drop Rate retains checkout shipping and absorbs the carrier postage; seller postage debit **£0**. For **free UK Tracked48 at £50+**, actual verified Royal Mail label cost is deducted automatically from the responsible seller, no per-order consent button. Unknown actual label cost displays *Pending automatic charge*. No customer/label amounts disclosed to seller. Final carrier label purchase remains disabled until reliable carrier receipt journal/custody/FO split pilot.
- Added immutable company-only `tcg.shopify_delivery_accounts` (one true paid customer checkout charge/order), `tcg.shopify_delivery_refunds` (unique refund evidence), and `tcg.shopify_postage_actual_costs` (unique verified carrier cost and owner net charge), all restricted by platform-admin RLS, audit triggers and immutability triggers. `tcg.owner_net_shopify_postage` SECURITY DEFINER returns only one member's actual net charge/status.
- New `orders/paid` Shopify webhook classifies discounted real delivery + GB/Tracked48/service and net merchandise, creating **no owner SHIPPING_REVENUE**. Legacy existing orders retain their original accounting. Verified founder postage reconciliation automatically posts owner SHIPPING_COST only on eligible free UK Tracked48; company pays customer-paid labels, zero owner postage debit. Partially refunded/cancelled orders cannot add new seller postage cost.
- Seller Hub Fulfill displays one Net shipping charge, £0 for paid or pending automatic fee for qualifying free delivery until verified; no per-order seller approval. This change needs migration-first deployment, full CI and safe pilot. See [shipping finance policy](docs/SHOPIFY_AUTOMATIC_OWNER_NET_SHIPPING.md).

## 11 October 2026 — Seller Hub collection CSV/TSV Import

- User requested **Inventory → Import** menu supporting Collectr, Holodex and Other. Reviewed existing founder bulk CSV importer and found it already had deterministic Collectr snapshot deltas, candidate preview, exact-file fingerprint, manually resolved/skip rows and Draft physical item commit, but all import routes were founder-admin-only and its UI was never included in Seller Hub.
- Added an independent Seller Hub import menu + mobile-friendly lazy modal, per-format CSV/TSV upload, optional column mapping and game/language defaults, full paginated candidate preview, exact catalogue search and resolve/skip, owner-scope versioned commit, resume history and refresh inventory. Reuses the existing PostgreSQL import tables and business functions, not a new uploader.
- New **OWNER-only** `/api/v1/owner/imports` allowlist uses `require_owner_portal_request`; original founder `/api/v1/imports` and enrichment remain platform-admin. Collectr unmatched canonical identities are held for human review for Seller Hub users; no restricted seller can create a shared canonical card silently. Skipped new Collectr rows are excluded from future snapshot baseline to prevent false duplicate/imported quantities.
- Every committed physical copy remains owned by the importing account with a unique Inventory ID, state **DRAFT**, identity unconfirmed. No listing/Shopify sync, market valuation override, settlement payment, external seller activation, DB migration or automation created. Holodex formats may require manual header mapping; XLSX and remote account sync are not claimed. See [CSV import operating note](docs/SELLER_CSV_IMPORTS.md).
- Tests: owner authorization, Collectr re-export/duplicate/baseline behaviour, role-scoped catalogue creation, CSV/TSV mapping, live DOM import/review flow, existing real PostgreSQL and dashboard suites. CI/deployment pending before marking live.

## 11 October 2026 — Verify discounted Shopify delivery payment in seller shipping preview

- Corrected the owner shipping breakdown to read `ShippingLine.discountedPriceSet` (buyer delivery payment **after** shipping promotions) and `Order.currentShippingPriceSet` (current price **after discounts and refunds**), validating against Shopify's refunded total and each current shipping line. `Order.totalShippingPriceSet` can retain an original higher rate and must not be assumed to be what was paid when Standard becomes free from £50.
- Added regressions for free shipping discounted from a £3.95 original rate to **£0**, as well as mismatched current order/shipping line values blocking review. No carrier label, seller deduction, checkout setting or automated fulfilment was changed.

## 11 October 2026 — Seller Fulfill shipping cost visibility

- Founder's instruction: sellers must **see the amount they are being charged**, while customer shipping may have been paid at checkout. Added an owner-authenticated read-only preview that fetches **actual Shopify order shipping price/refunded price/service** and the seller's exact allocated `SHIPPING_REVENUE` / `SHIPPING_REFUND` ledger share. It displays a **verified** carrier expense and net shipping adjustment only if the existing postage reconciliation is complete; otherwise shows **Pending — not approved**, never £0 or a guessed carrier quote. Supports UK Tracked 48 free from £50, paid Tracked 24, paid Europe and paid selected International without hard-coding customer fees.
- In Seller Hub `Fulfill`, seller sees customer's whole checkout delivery charge separately from **their allocated share** (one Shopify shipping payment is not copied to multiple owners), alongside true verified label cost or Pending. Pure finance / SQL owner-scope / browser tests cover free/paid, mixed owners, partial refund and missing postage.
- **No new seller deductions, carrier label purchasing, new Shopify orders, payments or quote provider.** Shopify Shipping's supported Admin API does not provide a guaranteed upfront merchant label-price quote: this remains a transaction gate. Existing ledger rules may produce a postage shortfall on customer-paid orders with multiple senders; business policy for platform-funded shortfalls and seller charges on free-delivery orders requires explicit founder approval before changing settlement behaviour. See [seller dispatch design](docs/SELLER_DISPATCH_REVIEW_V1.md).

## 11 October 2026 — Seller Hub Fulfill wizard and Shopify packing slip (print stage)

- Founder requested **Fulfill** next to each seller's Shopify order, then printing both an official Shopify Shipping label and a Shopify-based packing slip, followed by dispatch. Added `Fulfill` to existing Sales → To Ship, displaying a four-stage mobile-friendly wizard (verify the exact Shopify paid order/allocated copy, print owner-only Shopify packing slip, Shopify carrier label, confirm dispatched). This reuses FastAPI, existing Shopify Admin credentials and Supabase physical allocations; no new primary navigation or service.
- `GET /api/v1/fulfilment/to-ship/{order_item_id}/packing-slip` rechecks current Shopify Order.lineItems and open remaining FulfillmentOrder quantities, queries only the active seller's exact physical order lines and constructs a **Shopify-order-derived** print document. Native Shopify Admin's packing-slip PDF is **not publicly exposed through the supported API**, so the document is generated by Drop Rate from Shopify order identity/title/SKU without buyer addresses or other sellers' inventory. Browser prints the document directly, with no unsafe HTML interpolation.
- **Important incomplete phase:** Shopify carrier-issued label purchasing, printing label PDF, post-print dispatch confirmation/tracking and verified postage allocation are still disabled. The native shipping label purchase API is integrated internally but cannot safely expose company-funded purchases before real rate/charge reconciliation, seller custody verification, durable duplicate-purchase protection and mixed-owner FulfillmentOrder split pilot. Printing the packing slip alone never alters Shopify or pays for a label.
- Add backend and UI tests for paid/refunded/closed/mixed-owner cases, one-of-two pooled variant physical owner, cross-owner privacy, print-generated DOM escaping, and duplicate identities; full CI and production proof pending. No database mutation, label purchases, Shopify orders, seller balances, auto-synced fulfilments, themes or n8n flows were changed by this phase.

## 11 October 2026 — Direct Shopify Shipping integration: live order verification and guarded label adapter

- Founder confirmed native Royal Mail labels are purchasable inside **Drop Rate Shopify Admin**, so selected **Shopify Shipping** (no separate carrier integration). The backend already uses Shopify Admin API **2026-07**; the ChatGPT connector's older 2026-01 GraphQL schema does not expose label purchasing. Official `shippingLabelPurchase` / `ShippingLabelPurchaseResult` adapter is implemented and unit-tested **without any public purchase route**.
- New owner-authenticated `GET /api/v1/fulfilment/shopify-status` checks the backend Shopify app credentials, store, scopes and API version. New exact-item `GET /api/v1/fulfilment/to-ship/{order_item_id}/shopify` verifies paid/cancel status and exact remaining Shopify FulfillmentOrder lines against the owner's PostgreSQL allocations; mixed-owner FO, same pooled variant sharing, partial refunds, invalid location and physical custody are blocked. No buyer address, secret, or other owner's data is exposed.
- Existing Seller Hub **Sales → To ship** gains real **Verify Shopify** and per-card **Check Shopify** actions with authenticated read-only API, no fake Buy label or Dispatch action. A real historical Shopify order was independently read as REFUNDED/CLOSED/0 remaining; no current live PAID orders exist to perform a purchased-label pilot. More validations in [dispatch design](docs/SELLER_DISPATCH_REVIEW_V1.md).
- **Purchase, print, tracking write and seller postage ledger remain disabled.** Shopify label purchase is an actual charge, async and may duplicate on blind retry; the Shopify Shipping label object has no auditable direct postage price. Need per-owner custody/origin, quoted-cost confirmation, persisted idempotent purchase journal, label PDF access permissions, split-owner fulfillment tests and real-order pilot before any billing or seller settlement change. CI must be green and production deployment independently verified. No Supabase schema migration, new Railway service, n8n activation or Shopify theme changes.

## 10 October 2026 — Shopify owner dispatch review v1 (PR in progress)

- Added owner-scoped read-only **Sales → To ship** queue inside existing Seller Hub. It lists exact paid or partly refunded Shopify physical order items from the canonical `orders → order_items → inventory_items → shopify_order_item_links` path, scopes every row to the active owner membership, and does **not** expose buyer shipping addresses or customer details.
- Every candidate remains **REVIEW_REQUIRED** or **AWAITING_DISPATCH_SETUP**; missing exact Shopify line, partially refunded order or inconsistent physical SOLD status creates explicit review blockers. A physical storage location does not prove dispatch custody. No fake Buy label, Dispatch, PDF or tracking action; public API capabilities are explicitly false until carrier, seller identity and remote Shopify FulfillmentOrder preflights are implemented.
- Current live database has **no eligible paid Shopify orders** (2 cancelled / 1 refunded); real end-to-end dispatch and mobile acceptance are still unverified. Adds pure blocker tests, fake owner-scoped SQL/PII tests and responsive Sales UI guard tests. No new DB migration, provider, Railway service, n8n workflow or storefront theme. See [seller dispatch v1](docs/SELLER_DISPATCH_REVIEW_V1.md).
- Future phase: custody/address policy, carrier-issued label quote/purchase, private PDF, verified tracking/partial Shopify fulfillment, exact postage reconciliation and controlled real-order pilot. **Do not mark full fulfilment complete** until those gates pass.

## 10 October 2026 — Launch shipping tariff agreed, Shopify API blocked

- Founder superseded the former **free UK shipping from £10** idea: launch target is **UK Standard £3.95 below £50 and FREE from £50**, UK Express £6.99, EU £14.99 and existing International £23.99, with *no free international threshold initially*. Shopify remains the sole source of buyer checkout rates. The £50 UK free condition and paid international options already exist.
- Attempted an exact UK-only `deliveryProfileUpdate` (4.99 → 3.95, preserving all other rates). Shopify rejected the write: `This method definition cannot be updated because it uses new configurations that are only available through Shopify's updated APIs.` The connected schema exposes legacy fields only. **No Shopify price was changed**: live UK Standard still **£4.99**, free from £50, Express £6.99, EU £14.99, International £23.99, confirmed by full independent readback. Admin/updated-API edit and UK £49.99/£50 checkout tests remain mandatory.
- Added pure multi-seller/postage examples to existing deterministic finance tests. Seller-funded *actual* label expense is assigned only to the verified physical sender; customer shipping revenue is allocated once; a missing invoice blocks settlement. The shown Royal Mail 50g/£2.95 calculator is illustrative, not an approved packing weight/quote: 25×2.3g cards alone are 57.5g. No carrier labels/accounts, addresses, owner deductions, payments, production database, shipping configurations or new automation were changed. See [shipping plan](docs/SELLER_WHATNOT_AND_SHIPPING_FULFILLMENT_PLAN.md).

## 10 October 2026 — Seller Hub quantity-control video bug: proposed count and actual save

- In the supplied 9.6s signed-in iPhone recording, the OP17 group shows saved Qty 2. Tapping + or − only swaps a confirmation message; the central number remains 2, looking broken. Root cause: `owner-inventory.js` renders `copies.length` as immutable text and never shows the proposed adjustment. The confirmation routes exist, but this presentation hid the pending state.
- Fix the existing item dialog (no new API/DB): + previews **3, not saved**, − previews **1, not saved** for two owned copies; opposite arrow or Cancel returns to **2** with no network mutation. Exactly **one** separately tracked physical copy is changed per confirmation. Save returns from the owner-scoped existing `POST /copies` or `POST /withdraw`, then re-fetches saved quantity. Failed/ambiguous saves re-read actual owner stock and preserve the existing idempotent add-copy retry key.
- Newly added copies remain separate **DRAFT / PERSONAL_COLLECTION** items awaiting per-copy approval; quantity **on Shopify does not rise merely by pressing +**. The details view distinguishes awaiting approval from approved physical units, and Shopify stock is still governed by existing publication verification. Withdrawal continues through sale-intent protection and Shopify/other-channel reconciliation, not a guessed counter decrement.
- Unit/JSDOM, Android-sized and iPhone-sized Chromium fixture cases cover immediate preview, cancel/undo, no request until confirmation, owner-specific physical withdrawal, after-save server reread, no duplicate POST and failure replay. No live physical stock, Shopify inventory, payments, other owners, theme or settings are mutated during testing. Exact-head CI and deployment/read-back are separate acceptance gates.

## 10 October 2026 — Fresh Phase 2 system audit and shipping API boundary

- Updated the existing [Phase 2 production system map](docs/PHASE2_SYSTEM_MAP.md) rather than creating a duplicate: seven Railway services; 90 `tcg` Supabase base tables; 511 tracked physical items, 327 stored valuations and 507 PUBLISHED physical Shopify links. Both PSA-labelled prototype services remain retained per the founder's previous decision; diagnostics are not silently deleted.
- Independently verified the OP17 Shopify quantity-two listing at £10 with distinct preserved owner/inventory IDs and historic variant aliases. Reconfirmed UK delivery at £4.99 Standard, £6.99 Express, and free Standard at **£50 (not yet £10)**. The connected Shopify API is not suitable for a safe legacy-condition in-place change; documented a UK-only settings/API gate with £9.99/£10.00 checkout acceptance. No production state, customer orders, delivery zones, payouts or storefront publication changed.

## 10 October 2026 — Customer-paid delivery and actual seller postage allocation

- Founder confirmed: Shopify sets the customer's delivery charge; under £10 orders pay delivery, and when shipping is free the **actual carrier label price** is deducted from the responsible seller's proceeds. Customer-paid shipping contributes `SHIPPING_REVENUE` and actual label costs `SHIPPING_COST`, never a duplicate flat £4.99 debit. Existing deterministic finance functions already support this model; new pure regression tests cover free, paid, multiple-owner, shared-vs-separate parcels and still-unreconciled postage.
- Read-only Shopify live audit: General profile, UK Standard **£4.99**, Express **£6.99**, free Standard **currently £50**; EU **£14.99**, other international **£23.99**. **£10 threshold NOT live**. Shopify rejected the narrow `deliveryProfileUpdate` condition edit, and no shipping rates have been changed; UK versus worldwide applicability requires user confirmation before another live attempt.
- Shopify's stable API 2026-07 adds official asynchronous `shippingLabelPurchase` support, but the connected Shopify GraphQL schema does **not** expose the mutation; merchant terms, label purchase permission, shipping origin/custody and cost-before-purchase controls remain unsatisfied. The Seller Hub carrier-issued label and Shopify fulfilment workflow is still **NOT IMPLEMENTED** and must not be presented as operational. No address exposure, label charge, fulfilment mutation or vendor app installation occurred.
- Details in [shipping and Whatnot integration design](docs/SELLER_WHATNOT_AND_SHIPPING_FULFILLMENT_PLAN.md); no new DB tables, secrets, n8n workflows or inventory changes in this policy/test release.

## 10 October 2026 — Whatnot seller-account connection correction and shipping decision gate

- Removed the misleading Seller Hub Whatnot **Set up** action pointing to the Shopify app for the **company's unified Drop Rate store**. Owners must eventually authorise **their own Whatnot accounts** via seller-specific OAuth. Official Seller API is developer preview and does not accept new applicants; no credentials or merchant API access are available. Current state reports `DEVELOPER_ACCESS_REQUIRED`, `SELLER_OAUTH`, `sync_enabled=false`, with honest `Not available yet` UI. No fake connected listings or user credentials collected.
- Completed a read-only Shopify/DB shipping audit: Shopify grants `write_merchant_managed_fulfillment_orders`/read scopes, ownership and order-item allocation are deterministic in Supabase; however, there is **no owner shipment/label ledger**, no UK label provider/credentials on Railway, no approved label cost bearer, and no independent custody/dispatch policy for seller-held vs Drop Rate-held consignments. Real label purchase, PDF printing, carrier tracking and Shopify partial fulfilment remain **NOT IMPLEMENTED** and must not be presented as operational.
- The Phase 2 storefront-first launch/efficiency gates still apply; any activated shipping integration requires provider, payer, owner custody, permissions, quotes, refund/duplicate testing and explicit pilot authorisation. Plan: [seller Whatnot and shipping fulfilment design](docs/SELLER_WHATNOT_AND_SHIPPING_FULFILLMENT_PLAN.md). No new Railway service, automation, DB schema, Shopify theme or third-party owner activation.

## 10 October 2026 — Set artwork coverage audit and backend identity contract

- PR #577 previously corrected Seller Hub set-tile layout and removed the random-card-image fallback. A 10 October read-only Supabase audit still found only **161 / 1,449 provider/language set records** with matching exact-title logos: Pokémon English 159/220, Japanese 0/186, CardTrader unknown-language 0/459, One Piece 2/201, Dragon Ball 0/302, Naruto 0/81. These are catalogue *source records*, not deduplicated physical releases. The generic Eevee Grove A3b title image is due to a missing TCGdex logo mapping, despite external official artwork.
- The follow-up adds a registry mirroring existing permitted TCGdex and checked-in publisher set images, a deterministic backend set-artwork resolver, typed catalogue responses, and founder-only `/api/v1/catalogue-browser/set-artwork-coverage` diagnostics. New indexed images still require explicit set/game/language matching. Unknown assets fail safely to the game mark/Drop Rate placeholder. Original source/provenance is **not** a commercial licence grant. No DB, Shopify, inventory, theme, payout or new provider changes.
- The existing TCGdex refresh updates both backend registry and browser lookup; parity, RBAC, URL safety, no-card-preview and UI regressions have added tests. The source-by-source backlog, especially Japanese Pokémon, One Piece, Dragon Ball and Naruto, remains **open**, not falsely claimed complete. Eevee Grove's archived official logo is listed for rights review rather than silently embedded from a fair-use host. See [coverage and sourcing record](docs/CATALOGUE_SET_ARTWORK_COVERAGE.md).
- The unrelated two-identical-OP17-packs issue is still tracked separately in #576; quantity pooling must not be simulated by archiving a Shopify product without deterministic Supabase/order allocations. This work does not modify OP17.
- The Brand Redesign publishing gate remains in place. CI, production deployment/readback and signed-in handset checks remain required for the new continuation.

## 10 October 2026 — Two OP-17 packs published and branding verified

- Both requested Japanese OP-17 packs are **ACTIVE and published to Online Store**, at **£10 each**, with available/on-hand quantity **1 per exact listing** and zero committed. Shopify readback confirms the original product/variant IDs and SKUs, the single approved official image, and Sealed/One Piece collection membership. Backend links and the automatic worker are COMPLETE / PUBLISHED, with zero publication failures.
- The original copy remains `d715b0e9-b3c4-451b-a909-5fa233f8a0e5`; the one explicitly requested additional copy is `55fe97fc-7bfa-4a73-a269-664ec56d3004`. Both remain with owner `cba99d5c-fedf-4544-86aa-ab9a2785860f`, with unknown cost/storage preserved. The 509 unrelated inventory records retain fingerprint `b6c8fdfacd3b3c5b2890f44ec4adcf8e`.
- PR #574 merged as `a5adc8d46a7b0e0b3c144a6668c9d3714ad7ebc2` after all five exact-head CI jobs passed, including actual SQL publication/owner/actor tests. Migration `20261010154057_shopify_publication_actor` is applied with runtime execute retained and anonymous execute denied. Railway `000c5590-7fba-4ecb-bc6f-b51f2ffa2069` reached SUCCESS at 15:42:03 UTC; pre-deploy passed **5,070 tests** and readiness returned 200.
- The [listing brand standard](docs/SHOPIFY_BRAND_STANDARD.md) matches existing sealed-product copy and image presentation. Publication rejects changed copy/SEO/markup and any missing or unexpected image. The exact artwork was visually reviewed against representative existing products; no whole-store visual-audit claim is made.
- **Remaining setup:** Drop Rate Backend lacks Shopify `write_files`. Existing approved associations are safely reused; automatic attachment of new files requires a merchant permission grant and otherwise records PERMISSION_REQUIRED. No permission was silently granted, no new services or theme launch occurred, and no fresh signed-in phone acceptance is claimed. Full [publication evidence](docs/SELLER_HELD_SEALED_PUBLICATION.md) retains the failures and repairs.

## 10 October 2026 — Seller publication actor correction

- PR #573 deployed as `6062f10aae62067056b4a1048011329070c68b66`; all six CI jobs passed, Railway `6c1afe0d-755e-4942-a2f4-5f61dd5798bf` reached SUCCESS at 15:32:37 UTC, 5,070 pre-deploy tests passed and readiness returned 200. The exact OP-17 drafts now pass remote brand/stock verification with the approved image, £10 and quantity one.
- Persistence then correctly refused the founder actor under an obsolete rule requiring a PLATFORM_ADMIN membership inside the seller's owner account. The existing platform authority deliberately requires a founder to have exactly one founder membership, so adding a seller membership would invalidate it.
- Align both draft/published link functions with `tcg.is_platform_admin()` and require the supplied actor to equal the authenticated `tcg.current_user_id()`. Retain exact item/owner/version/sale-intent, remote product identity, event authorization and audit guards. No memberships, owners, RLS policies, grants or historical links change.
- Extend the disposable PostgreSQL gate to reproduce the original failure and exercise actual link functions as `tcg_api`, including cross-owner founder publication, spoofed actors, disabled founders, wrong owners, stale versions, changed intent, wrong remote IDs, retries and audits. Migration application and final publication remain pending. See [evidence](docs/SELLER_HELD_SEALED_PUBLICATION.md).

## 10 October 2026 — Approved-image retry and Shopify permission diagnosis

- PR #572 is deployed as `fb952da10921d26b8766aa8e4753af56887cf6c2`; all eight CI jobs passed, Railway `96921431-1654-488d-a929-ae3a82b89415` reached SUCCESS at 15:22:10 UTC, pre-deploy passed 5,063 tests and readiness returned 200. Branding uses the shared existing copy template and an exact approved-gallery check, including Shopify-equivalent HTML serialization.
- The resumed two-pack attempt exposed a separate missing permission: installed **Drop Rate Backend** lacks `write_files`. The explicitly approved file was attached to both existing drafts through the authorized Shopify connection and read back with its original media ID. No new products/copies or backend permission grants were made.
- Publication now reads existing product-media associations before writing. An exact existing association is reused; a missing association still requires `write_files`, otherwise the worker records `PERMISSION_REQUIRED` / `MISSING_WRITE_FILES_SCOPE` and remains incomplete. Exact full-gallery and copy readback still gate publication. This does not grant or bypass the missing scope; automatic attachment of new media needs the merchant to grant it.
- Follow-up tests/deployment and final two-pack publication remain pending. See [release evidence](docs/SELLER_HELD_SEALED_PUBLICATION.md).

## 10 October 2026 — OP-17 release resumed; automatic collection repair

- The seller requires strict consistency with existing Shopify products. Compared the OP-17 title/copy and exact artwork with live sealed-product references; preserve the shared template and clean product-led imagery. Add a durable [listing brand standard](docs/SHOPIFY_BRAND_STANDARD.md) and reject any unexpected Shopify gallery media, in addition to the existing title/description/SEO checks. Regression cases cover copy drift and missing/additional images.
- PR #571 merged as `5759a8b4a7b28ba68f6f3045a0570421d943e628`; all five CI gates passed. Migration `20261010145452_seller_held_sealed_publication` is applied. Railway `80f7bf34-ee2d-4c9f-9cb0-c308828b9e1f` reached SUCCESS; pre-deploy passed 5,050 backend tests, readiness returned 200 and live Seller Hub HTML/JS matched the release.
- Registered the exact READY OP-17 official catalogue image for the requesting seller. Added only the missing second physical copy under a persisted receipt; both are APPROVED / FOR_SALE at 1000p with unknown acquisition costs/storage retained. The exact-product shipping profile records a **15 g nominal product-weight estimate**, including measurement-source URLs and its exclusion of mailing packaging.
- The first live sync created two drafts but Shopify rejected manual assignment to the rule-based Sealed/One Piece collections. Those drafts remain unpublished, have zero stock, and are reused by deterministic handles on retry. Repair collection discovery to identify automatic collections and leave membership to Shopify; the existing draft/final readback must still verify every required collection. Heartbeats now report incomplete publication passes rather than healthy price-only results.
- Regression coverage includes automatic versus manual collections, missing automatic membership failing before publication, existing draft reuse and publication failures reflected in the heartbeat. Release/readback for this follow-up remains pending. No extra physical copies, store-price changes, unrelated seller activation or theme launch. See [evidence](docs/SELLER_HELD_SEALED_PUBLICATION.md).

## 10 October 2026 — Seller-held sealed publication correction

- The seller explicitly confirmed two Japanese OP-17 packs at the saved £10 price and reuse of the exact Seller Hub image. Replace warehouse-intake review with owner-scoped self-approval for verified intact sealed consignments; retain exact physical ownership, identity, media readiness and sale intent.
- Unknown acquisition cost/location remain unknown. Shopify omits cost; a restricted database exception preserves NULL in the immutable sale snapshot, and finance reports unknown profit without changing commission or payout proceeds. No historical financial records are rewritten.
- All 5,050 backend tests and 24 inventory UI scenarios pass locally. Exact-head CI, real PostgreSQL finance/owner checks, migration, deployment and two-copy publication remain pending. The exact official image is READY in Shopify; the owner/product shipping configuration is still being resolved. See [scope and evidence](docs/SELLER_HELD_SEALED_PUBLICATION.md).
- The Brand Redesign hold and other sellers remain unchanged.

## 10 October 2026 — Seller inventory controls deployed and verified

- The reported seller Inventory screen was read-only: no item details, price/approval actions or stock controls. Add an accessible detail dialog from grid/list views, exact reference artwork fallback, seller price editing, sale approval/review requests and the existing Shopify sync action. Keep founder-only physical approval and listing-media checks intact.
- Quantity changes create separately tracked unapproved copies with persisted retry receipts or withdraw the exact selected copy through existing channel protection before reducing active stock. Reject stale versions, cross-owner access and sold/reserved edits; never duplicate graded certificates or delete history.
- The pictured OP-17 Japanese pack has no assigned media, selling price, acquisition cost or storage location. An idempotent profile-only migration attaches the inspected official single-pack reference image; it does not approve a listing photo. Readiness blockers are visible in the detail view.
- PR #569 merged as `a40b733b7b0ab8d741840bcf5d57d2c965d1545b`. All five exact-head CI jobs passed: **5,030 backend tests**, full dashboard UI (23 new inventory scenarios), n8n image, real PostgreSQL/RLS and Chromium at 430px/1440px. Railway `ed11d7e3-3f23-4558-ac56-d9e881a88cb5` reached SUCCESS at 14:18:49 UTC, including the unchanged pre-deploy gates. Same-account token refresh preserves inventory reload; logout/account changes discard stale responses.
- The reviewed artwork migration is recorded as `20261010141736_inventory_op17_reference_artwork`. The exact live reference query now returns the official Japanese single-pack image. After release, all **510** physical items retain the same ownership/Store Price/status/sale-intent fingerprint; **447** media approvals remain unchanged. Health/readiness and page/assets return 200; deployed JS/CSS exactly match the release, and unauthenticated detail/artwork requests return 401.
- The reported copy still requires a selling price, intake review and an approved listing photo before publication. Browser checks used isolated fixtures; no fresh signed-in iPhone acceptance or real inventory mutation is claimed. See [scope and release evidence](docs/SELLER_INVENTORY_CONTROLS.md). No new service/provider or theme publication.

## 10 October 2026 — Market continuation deployed and verified

- PR #567 merged as `926745d2186ea37429601fa48c9c78fc8e6df257`. Railway `01247982-7743-422c-929f-9d5faf9c1bd2` reached SUCCESS at 13:29:36 UTC; readiness is 200 and unauthenticated catalogue coverage is rejected with 401. All four exact-head CI workflows / six jobs passed, including three real PostgreSQL suites. CI and unchanged pre-deploy gates passed **4,995 backend tests**; all dashboard suites passed.
- Revision 7 completed at 13:32:37 UTC with zero provider failures: all 23,770 English Pokémon, 4,527 English One Piece and 13,362 English Dragon Ball references were rechecked. Live coverage is **31,537 / 69,538 cards** (up 1,686) and **2,725 / 3,879 sealed references**. The actual Seller Hub catalogue query returns the recovered guides on four previously unpriced, unowned example cards. All reference identity fields remain complete.
- Physical valuation completed at 13:33:05 UTC: 244 guide bases across 463 canonical products, zero provider calls and zero Store Price updates. Exact before/after comparison finds **327 / 510 inventory items valued**, three newly valued copies, zero ownership/Store Price/status changes and zero changes to previously valued amounts or recommended prices. The receipt's 76 inventory updates include refreshed existing evidence, not 76 newly valued copies.
- The Shopify worker is healthy. Fresh remote checks of eight active listings across all four games match their exact linked variant/SKU and approved Store Price; the database records no selling-price differences. Daily refresh remains at 03:00 Europe/London, with immediate processing after seller For Sale approval and the minute recovery sweep.
- Remaining: **38,001 card references and 183 inventory copies lack usable values**; missing exact printing/language/grade sources, unsupported Japanese/Naruto references and eBay quota remain explicit. No fresh signed-in iPhone acceptance is claimed. The Brand Redesign launch hold, financial controls and seller asking-price policy remain intact. See [verified continuation evidence](docs/CATALOGUE_MARKET_CONTINUATION.md).

## 10 October 2026 — Market continuation: numbered and supplemental Dragon Ball releases

- Verified the previous handoff: PR #566 (`2267946`) is live on Railway `d6001a3d-c949-4254-8f10-8df8b347aa4c`, SUCCESS. Revision 6 finished at 12:53:20 UTC with no provider failures; coverage is **29,851 / 69,538 card references** and **2,725 / 3,879 sealed references**. All reference identity fields are present. Physical inventory remains 324/510 valued. The latest Shopify receipt is healthy, with no recorded approved Store Price differences.
- Fixed omitted `Series N Booster` names and full-release joins through ordinary Dragon Ball booster/box packaging. Added explicit Fusion World Manga/Story release/code parsing with reference-only physical guards. A full read-only replay finds **1,686 additional priced references** (1,587 Masters, 99 Fusion), retaining every one of the existing 1,841 Dragon Ball matches with identical marketplace IDs. No Story Booster increase is claimed.
- Coverage now rejects changed-identity bulk guides using the same condition as Seller Hub. Revision 7 resumes the existing daily worker using persisted detailed-cache progress. No new provider, service, migration, seller asking-price policy or storefront publication.
- Local verification: **4,995 backend tests**, all dashboard suites (39 catalogue scenarios), and the current first-party export/ECB replay passed. Exact-head CI, real PostgreSQL and production read-back remain required at this checkpoint. See [continuation evidence](docs/CATALOGUE_MARKET_CONTINUATION.md).

## 10 October 2026 — Starter references and full-catalogue catch-up

- A further read-only replay identifies 214 English One Piece and 86 Masters starter-card references omitted by booster-only release matching. Extend exact full-release/category matching for starter catalogues; duplicate expansions, regional products, alternate printings and incorrect numbers remain blocked. Starter guides explicitly stay outside physical valuation authority because deck finish distributions differ.
- Reference job revision 6 adds those matches. Successful bounded pages continue on the next worker tick rather than waiting the failure backoff; actual provider failures and interrupted work still wait an hour. Previously completed revision-3 card checks are reused after deployment.
- Follow-up exact-head CI and production read-back are required; the preceding database-wide deployment and measured checkpoint remain documented below.

## 10 October 2026 — Database-wide reference fix live

- PR #565 deployed as `5b991e959a25ecd2912e4da892dc7d1a61a67849`, Railway `ad6fb48b-897c-4771-a69c-14e3c8f63c7a` SUCCESS at 12:23 UTC. All six exact-head checks passed, including three real PostgreSQL jobs. CI and unchanged Railway pre-deploy gates each passed **4,929 backend tests**; dashboard UI includes 39 catalogue scenarios.
- The independent direct pass checked **all 23,770 English Pokémon references** and cached **9,258 guides**. Live total card-reference pricing rose **24,928 → 29,185 of 69,538**, including **4,257 newly priced references**. These counts describe the shared database, not inventory. All 69,538 card references and 3,879 sealed references have complete identifying/source fields in the full coverage receipt.
- Readiness is 200, the deployed catalogue JavaScript exactly matches the tested source and is served with `no-store`, and unauthenticated coverage access is rejected with 401. The new guide table has forced RLS and no anonymous/authenticated reads or API deletes; security findings are unchanged. No Railway changes remain staged.
- The revised detailed TCGdex pass is still RUNNING; 2,600 revision-3 checks had persisted at read-back. Do not claim the full detailed backfill is finished. Live read-only provider replay recovered labelled unlimited/stamped Charizard, Pikachu and Servine references. The existing eBay sold probe still reports a provider credit/rate limit.
- All owner/Store Price/status fields retain fingerprint `7db86dd9fbdb662b3f766ea08c14cee8`. Daily schedules, Shopify approval gates and the unpublished theme are unchanged. **40,353 card references still lack a GBP guide at this checkpoint**; unsupported sources, unresolved printing mappings and digital Pocket references remain explicit. See [full evidence and scope](docs/DATABASE_WIDE_REFERENCE_PRICING.md).

## 10 October 2026 — Entire reference catalogue pricing correction

- The acceptance scope is all 69,538 card references and 3,879 sealed references, independent of inventory. All card references have provider/printing/set/name/number/source fields; baseline GBP coverage is 24,928 cards. The 463 canonical products are not the whole database.
- Add independent daily Cardmarket Pokémon catalogue guides for unique names in complete matching releases, plus named TCGdex variant references. Preserve original source/FX evidence, separate physical pricing authority, immutable history and RLS. The complete English source replay finds 9,258 guides, including 4,257 previously unpriced references; deployment read-back remains required.
- Product Details exposes card/set references, marketplace IDs and variant labels. An authenticated full-catalogue coverage read reports every game/language, including unsupported and stale records. Existing eBay/physical valuation, Store Prices, Shopify approval gates and unpublished Brand Redesign are unchanged.
- Verification and exact-head CI/deployment gates are in progress. See [database-wide reference pricing](docs/DATABASE_WIDE_REFERENCE_PRICING.md) for matching rules, tests and the remaining Japanese/Naruto/digital-reference limits.

## 10 October 2026 — Pricing repairs verified in production

- PRs #562 and #563 are merged. Final application `6248f03f1820ad8485dfb0b47297f837f1c61860` is live on Railway `38d759f7-4cf4-4216-b284-015fab10e0f2` (SUCCESS, readiness 200). All four follow-up CI workflows passed, including actual PostgreSQL; both CI and pre-deploy passed **4,893 backend tests**. Infrastructure configuration and original financial/social checks are unchanged, with nothing staged.
- Cardmarket revision 4 completed at 01:24:35 UTC: 463 canonical products checked, 241 guide bases, eight further shared snapshots and six additional inventory estimates. Overall inventory coverage improved **251 → 324 of 510** (73 newly valued copies). Exact comparison confirms zero owner/Store Price/status changes across all 510 and zero value/recommended-price/snapshot changes among all prior 251 or the intermediate 318 valued copies.
- Reference pricing has **24,928 priced card references**, including 1,823 One Piece and 1,755 Dragon Ball. Sealed revision 3 completed at 01:24:55 UTC: all 3,878 sealed references checked, **2,717 priced**, including 246 Masters and 66 Fusion World, zero provider failures. The complete 73,416-reference coverage audit followed at 01:25:01 UTC.
- **186 physical copies remain pending:** One Piece 139, Masters 16, Fusion World 6 and Pokémon 25. Exact printing/grade/language mappings, source quotes and eBay sold-feed capacity remain gaps; no universal-pricing claim. Guides retain the existing v4 calculation and explicit Cardmarket estimate label, original source dates, no invented sold transactions and no automatic publication eligibility.
- Daily refresh remains at 03:00 Europe/London with recovery; approved seller Shopify processing is unchanged. No new paid service, selling-price change or theme publication. No fresh signed-in iPhone acceptance is claimed. See [complete release evidence](docs/CARDMARKET_MULTIGAME_REPAIR.md).

## 10 October 2026 — Multi-game prices live; sealed follow-up in review

- PR #562 deployed as `377c571a262332d962c5b9a3bf07b179c0b5f3fc` on Railway `25a62932-d944-428d-bbd8-423e9696682f` (SUCCESS, readiness 200). All five exact-head CI workflows passed, including PostgreSQL; CI and Railway each passed 4,874 backend tests. The additive migration is applied with SECURITY INVOKER, fixed search paths and no anonymous/authenticated execute grant. Security findings are unchanged from baseline.
- The reference refresh completed at 01:15:51 UTC: **1,823 One Piece, 1,124 Masters and 631 Fusion World references priced**, with zero provider failures. The full 463-product Cardmarket calculation completed at 01:16:15 UTC: 233 guide bases, 69 new snapshots, **67 newly valued inventory copies**, zero provider calls and zero Store Price updates.
- Inventory is now **318/510 valued**, up from 251. All 510 owner/Store Price/status fields and all 251 prior value/recommended-price/snapshot fields are identical in an exact row comparison. The remaining 192 copies are One Piece 145, Masters 16, Fusion World 6 and Pokémon 25; this is not universal pricing coverage.
- Follow-up repairs the existing sealed worker's Dragon Ball exclusion using already-saved explicit CardTrader/Cardmarket IDs, matching packaging categories and one shared game-13 download. A source replay finds 312 guides; production read-back is still required. Repeated matching collector numbers in imported card titles are normalized for comparison only; conflicting numbers, edition qualifiers and duplicate printing candidates remain blocked. No canonical identity is edited.
- Daily refresh remains 03:00 Europe/London with recovery. Seller prices/publication gates are unchanged, with no new paid provider, service or storefront launch. See [repair evidence and limits](docs/CARDMARKET_MULTIGAME_REPAIR.md).

## 10 October 2026 — Multi-game pricing repair: release candidate

- Confirmed Pokémon-only physical Cardmarket fallback, excluded older One Piece checklists and absent Dragon Ball bulk-price ingestion. Extend the existing daily pipeline with full-release/unique-print checks and separate normal/foil fields. Preserve One Piece rarity from existing full-pack downloads.
- Source replay finds 1,823 One Piece and 1,755 Dragon Ball reference guides. Physical estimates stay limited to exact supported English printings and confirmed ungraded Near Mint stock, with existing eBay priority. Ambiguous variants, Japanese translation/mapping gaps, slabs and inconsistent imported finishes remain unknown.
- Add a SECURITY INVOKER reference-cache/identity guard and enforce review mappings across providers. Original EUR/ECB evidence, zero-sale guide labels, owner isolation and seller Store Prices remain intact. No new service, paid plan or theme publication.
- Targeted and full backend tests passed locally before the final added foil-rarity guard; final CI, real PostgreSQL, migration, deployment and live read-back are release gates. See [multi-game repair evidence](docs/CARDMARKET_MULTIGAME_REPAIR.md).

## 10 October 2026 — Recorded catalogue repair deployed and verified

- PR #560 is merged as `e64a41122dc01c7862d19a0fbe4a1135ee5df070`. Railway deployment `b569a463-a4c8-4d53-991a-ec69dbbc30ca` is SUCCESS; readiness is 200 and the deployed browser asset matches the repository. Four current-head CI workflows passed, including real PostgreSQL; CI and Railway each passed 4,842 backend tests. Catalogue UI coverage is 37 scenarios, with 2,048 generated price-identity collision cases in the backend suite.
- Official discovery completed at 00:23:09 UTC: 520 printings across OP-15/EB04, OP-16 and OP-17, adding 365 missing English references. Daily reference pricing completed at 00:23:19 UTC with 316 Cardmarket guides and no provider failures. Per-set priced counts are 122/196, 97/155 and 97/169. Database-wide reference scope is 69,538 cards plus 3,878 sealed products.
- The recorded `Eb04 007` query now returns three English and two Japanese Zoro printings without the unrelated Bonney. The English SP has a £277.01 Cardmarket reference (product 904150, expansion 6492), independently of inventory. Ambiguous variants remain unavailable. Original EUR, source time and ECB conversion are preserved.
- Inventory stays 510 copies / 251 valued, with owner/Store Price/status fingerprint unchanged at `ab62e1122c7e51df7a2288288a3c3005`. The existing daily Pokémon worker refreshed 95 guide snapshots for the new UTC day; an audit confirms zero amount or quote-evidence changes. No new service, paid plan, schema migration or theme publication occurred.
- Image payloads sampled are 71–82% smaller; loaded nodes persist during pagination. The available browser remains signed out, so fresh iPhone end-to-end timing is outstanding. Older One Piece, Dragon Ball, Naruto and ambiguous printing mappings remain explicit pricing work. See [production evidence and limits](docs/CATALOGUE_MOBILE_REPAIR.md).

## 10 October 2026 — Recorded catalogue failures: release candidate

- Reproduced the two iPhone recordings against matching Railway request logs: reference images had a 1,728 ms median, the English EB04-007 Zoro printings were absent, and the newest reference rows had no pricing source. The earlier Pokémon price fill is now COMPLETE: 11,910 English and 9,440 Japanese references priced.
- Fixes preserve images on pagination, add bounded authenticated WebP thumbnails and shared HTTP connections, discover released OP-15+ English boosters, accept promo numbers and make full collector-number search exact. Rarity is searchable. Daily Cardmarket reference pricing now has an unambiguous release/printing matcher and protects against changed identities.
- Live source dry run: 520 official printings across three sets, 316 unambiguous Cardmarket matches, including the English Zoro SP. These are not yet production-refresh counts. Images tested are 71–82% smaller; cold mobile timing still requires deployed verification.
- Local full backend/UI suites pass, including 2,048 generated identity/collision cases and 37 catalogue UI scenarios. Current-head CI, real PostgreSQL and production read-back remain required before claiming release. No inventory/Store Price changes, new service, schema migration or theme publication are intended. See [recorded catalogue repair](docs/CATALOGUE_MOBILE_REPAIR.md) for evidence and the remaining multi-game price gaps.

## 9 October 2026 — Cardmarket fallback released and verified

- PRs #557 and #558 are merged. Final application commit `2d3d519e6624195581a56d191e5f15d1eb73e25a` is live on Railway deployment `526cd73a-947d-4aaa-a06a-c9b4153c8e8c` with SUCCESS status and readiness 200. Current-head backend/UI and real PostgreSQL checks passed, as did all 2,759 pre-deploy tests and the original financial checks. Original infrastructure configuration remains intact and nothing is staged.
- Revision 2's CARDMARKET_VALUES receipt completed at 20:10:23 UTC: all 463 canonical products checked, 164 exact guide bases/snapshots saved, 95 inventory copies updated, zero provider calls and zero Store Price updates. Current inventory coverage is **251/510**, up from 156/510. Shared catalogue evidence now covers 224 distinct products across both sources; guides remain independent of ownership.
- All 156 previously valued copies retained the same amounts and snapshot IDs (fingerprint `0f4f76adfd4a711cd0e1735c8ab66e4b`). All 510 copies retain owner/Store Price/status fingerprint `ab62e1122c7e51df7a2288288a3c3005`. The 95 new estimates have zero sold observations, no automatic publication, confidence 0.4904, matching current catalogue digests and valid shared-snapshot links. Their original source times remain 09:52 UTC, not the calculation time. The 164 new public observations retain unspecified source language/condition and are PRICE_GUIDE evidence.
- Pending physical copies remain **259**: One Piece 199, Dragon Ball Super 29, Pokémon 25 and Fusion World 6. Other-game mappings, grades, unsupported finishes and missing exact guides remain explicit gaps. The cache contains Cardmarket guides for 11,910 English and 4,590 Japanese Pokémon references plus 2,403 sealed references. The expanded reference fill is still incomplete after deployment interruption; its existing hourly continuation remains scheduled.
- Daily maintenance remains due at 03:00 Europe/London; approved For-sale Shopify processing retains its immediate wake-up and minute recovery pass. Cardmarket changes did not change seller asking prices or trigger price publication. Shopify read-back confirms Brand Redesign UNPUBLISHED and Horizon MAIN. No fresh signed-in/iPhone acceptance is claimed. See [Cardmarket release evidence](docs/CARDMARKET_VALUATIONS.md).

## 9 October 2026 — Cardmarket production permission correction

- PR #557 deployed successfully as `b0e9668` on `999d9e89-b8fd-4c45-be4c-8b172531a5bd` after all four current-head workflows, 2,759 backend tests and UI suites passed. The migration is applied, readiness is 200 and Brand Redesign remains UNPUBLISHED.
- The first calculation exposed a fixture/production grant mismatch: a catalogue `FOR SHARE` requires UPDATE, while canonical products are read-only to the API. The first product transaction rolled back; inventory remains 156/510 valued and there are zero committed Cardmarket catalogue snapshots. The failed receipt is retained.
- Revision 2 retains inventory locking and adds a catalogue ID/digest condition to the final owner/version-checked update, without expanding permissions. The real PostgreSQL fixture now uses production-style limited grants and checks a printing changed between selection and saving. The corrected head still requires CI, deployment and actual coverage read-back.

## 9 October 2026 — Cardmarket valuation fallback implementation

- The founder requested Cardmarket as an additional valuation source. The existing v4 engine now receives exact cached Cardmarket printing/finish guides through a catalogue-wide calculation and a labelled physical-inventory fallback. Fresh exact eBay values take priority; slabs, worn/unknown-condition copies, mismatched languages, ambiguous references and pending provider mappings are excluded. No new paid API, canonical approval or Store Price change.
- Cardmarket guides retain EUR/ECB provenance, mixed-language/condition limitations and original dates. They have zero sold transactions, confidence capped at 0.60 and automatic publication disabled. Public catalogue snapshots remain independent of inventory. Cached intake/manual recalculation works without another provider request, and daily receipts make coverage explicit.
- Inventory rows and portfolio totals label/count Cardmarket estimates. The source-labelled catalogue reader is security-invoker; the prior eBay helper remains intact. A pre-release read-only match check found 165 candidate catalogue guides before the final rarity check; actual post-deploy inventory coverage must be measured separately.
- Focused and full backend tests plus 34 catalogue UI scenarios pass locally. Expanded real PostgreSQL CI covers both workers, unowned products, stale updates, owner isolation, retry deduplication and immutable history. Current-head CI, migration, deployment and live read-back remain release gates. See [Cardmarket valuations](docs/CARDMARKET_VALUATIONS.md).

## 9 October 2026 — Catalogue refresh release verified

- PRs #551–#555 are merged. Final application commit `18c5a4e2272f948962840581337335037aa753de` deployed successfully as `4280c6a4-87b7-4a6a-9ea3-ba59c2fa159b`. Current-head Backend checks, Catalogue maintenance persistence and Independent catalogue valuations passed. Railway pre-deploy passed 2,728 tests; readiness returned 200 in deployment logs. Original financial/social checks and infrastructure configuration remain intact, with no staged changes.
- The revision-2 shared calculation completed at 19:16:47 UTC: 463 canonical products checked, 129 valued products/bases, 334 without sufficient current exact evidence, zero inventory rows read and zero provider calls. The 125 raw/sealed catalogue identities available before activation exactly matched the new reader's identities (zero lost). After that verification, `activate_catalogue_reference_values` was applied from `20261009185130_activate_catalogue_reference_values.sql`.
- Live function read-back uses shared snapshots and contains no inventory lookup. Forced RLS remains enabled; anonymous/authenticated Supabase roles cannot call the helper, and the API role cannot update/delete snapshots. Original provider-check timestamps remain 8–9 October, not the recalculation clock. All 510 physical inventory rows retain owner/Store Price/status fingerprint `ab62e1122c7e51df7a2288288a3c3005` (colon-delimited fields, pipe-delimited rows).
- All eight scheduled catalogue sources have a COMPLETE latest receipt. Current scope is 69,173 card references, 1,447 provider sets and 3,878 sealed references, all sealed references with artwork URLs. Current cached GBP guides cover 11,910 English and 2,510 Japanese cards, plus 2,403 sealed products. These are reference guides, not five-sale physical eBay valuations. The first expanded Pokémon fill was interrupted by deployment and is due to resume after its one-hour backoff; no claim of a completed full price backfill.
- Daily work remains due at 03:00 Europe/London; seller-approved For-sale transactions wake Shopify processing after commit, with the minute sweep for recovery. The latest idle Shopify receipt completed without candidates/failures; no new publication was manufactured. Brand Redesign remains UNPUBLISHED and Horizon remains MAIN. The current browser session is signed out, so this final release has backend/database/automated UI evidence, not fresh signed-in or iPhone acceptance.
- Remaining universal-pricing gaps are explicit: exhausted Trawl capacity, insufficient exact sold depth, missing product/finish/language mappings and a catalogue-only external eBay acquisition path. The new independent calculation reuses saved evidence; external eBay collection is still inventory-driven. TCGplayer exact-variant parsing is tested, including a read-only live response, but the production quote cache still contains zero TCGplayer rows until the expanded fill reaches eligible English references. No paid upgrade, asking-price change or eBay listing activation occurred. See [valuation review](docs/CATALOGUE_VALUATION_REVIEW.md).

## 9 October 2026 — Legacy catalogue evidence-basis compatibility

- PR #554 deployed successfully as `9777749` on `de7415b5-1687-4704-9b8d-063b05177faa`. All three current-head checks passed; the additive snapshot migration is applied. The reference-helper activation is deliberately held until coverage read-back is satisfactory.
- The first shared pass checked all 463 canonical products but only produced three values: 330 legacy products have no canonical language although their exact sold evidence has one. Keep canonical identity unchanged and use the independently verified observation language as an explicit valuation basis; conflicting known languages still fail. Also recognize the existing exact sealed-pack ingestion rule. Revision 2 rechecks the prior pass.
- The corrected sealed import completed 703 sets / 3,878 products. Its price pass checked 3,414 supported packaging references and priced 2,403 (2,134 Pokémon, 269 One Piece), with zero provider failures; unmatched/unsupported references remain unknown.
- The real PostgreSQL fixture now has an unspecified canonical language and no inventory table, verifies the English quote basis, and proves the canonical language stays null. No bulk identity correction is performed.

## 9 October 2026 — Inventory-independent catalogue valuations

- Daily canonical valuation now reads public exact eBay observations and successful provider-check receipts, not physical inventory or owner pricing policies. Every canonical product is checked; five matching recent sales feed the existing v4 engine, with separate physical bases and immutable catalogue snapshots.
- The reference helper uses the shared catalogue snapshot and checks current printing identity, language and original provider freshness. Selling/removing the last held copy no longer removes a valid catalogue value. Recalculation does not refresh the provider timestamp.
- Public Cardmarket feed fixtures also confirm its Pokémon Display and One Piece Preconstructed Decks labels; explicit packaging equivalents avoid guessing categories. The guide revision triggers a corrected pass after the cross-ID repair.
- Release uses additive schema first, deployment and verified CATALOGUE_VALUES receipt second, then the reference-helper migration. Actual PostgreSQL checks prove valuation with no inventory table, retry/identity/language/freshness guards and forced RLS. Current-head CI and live read-back remain gates.

## 9 October 2026 — Live provider cross-ID contract correction

- PR #552 deployed successfully as `1a42ef8` on `ab9869e7-585d-4de2-9a61-1045f4e8cddc`; full backend/UI and PostgreSQL persistence CI passed and the evidence migration is applied. Existing 11,910 public quotes were retained in immutable history.
- The live sealed pass exposed zero cross-IDs from the older scalar example. Current CardTrader documentation specifies `card_market_ids` arrays. Revision 4 accepts one unambiguous positive ID, supports the old scalar form and rejects multiple/conflicting/malformed IDs. The earlier revision remains journalled.
- Added current-contract fixtures and ambiguity checks. Actual sealed price coverage still requires post-deploy read-back; no catalogue or inventory identity is inferred from a name.

## 9 October 2026 — Catalogue-wide price evidence extension

- Audited v4, actual provider evidence, catalogue scope and channel behavior; see [valuation review](docs/CATALOGUE_VALUATION_REVIEW.md). Daily reference work now includes Japanese Pokémon, exact-variant TCGplayer US context and ID-matched Cardmarket packaging guides. These remain separate from physical five-sale eBay UK values and seller Store Price.
- Full-reference coverage receipts make unmapped/unsupported/stale evidence visible; append-only quote history preserves provenance and deduplicates retries. Bounded daily-slot continuation avoids reprocessing completed parts of the first fill. No paid plan or new service is added.
- PR #551 is deployed as `bb7dabf`, Railway deployment `299992fa-c3a6-46ea-9748-b830c9200c0c` SUCCESS. Its immediate approval trigger passed full backend/UI and PostgreSQL CI. Brand Redesign remains unpublished.
- This extension still requires current-head CI, migration, deployment and live coverage read-back before release completion. eBay capacity and exact mappings remain real coverage gaps, not zero values.

## 9 October 2026 — Immediate approved-stock Shopify trigger

- The founder requested prompt Shopify sync when a seller approves stock for sale, while keeping Brand Redesign unpublished. Successful approval/edit/For-sale transactions now wake the existing sync worker after commit; it re-reads exact inventory/owner/version through the existing publication gates. No new service, queue type, schema change or eBay publication is introduced.
- Coalesced signals preserve approvals arriving during a pass. The existing minute sweep recovers after restarts or other-replica writes. Draft, personal, sold, unapproved and archived stock retain their existing boundaries; provider processing is asynchronous, not instant.
- Focused tests cover committed versus failed transactions, idle wake-up, in-flight wake-up, duplicate signals and disabled workers. Current-head CI, deployment and live read-back remain release gates.

## 9 October 2026 — Recurring refresh deployed and checked

- PRs #548 and #549 are merged. Live API commit `c269f6d`, deployment `4a3e46b4-dc01-4c12-b0df-466f12c404c3`, reached SUCCESS at 15:23 UTC after 2,712 tests and all original financial/social pre-deploy checks. Current-head GitHub backend/UI and PostgreSQL integration passed. The original pre-deploy command is restored; no staged infrastructure changes remain.
- Both recurring jobs are enabled on the existing always-on API, using the authorized founder actor. Daily source/price work is due at 03:00 Europe/London; eligible inventory and asking-price sync checks run each minute. Existing publication and seller-sync switches are enabled. No new Railway service, n8n scope or paid provider plan was added.
- Both required migrations are applied. Forced RLS on sealed references/operational receipts and denied anonymous/authenticated execution of the existing price functions were read back. Shopify recorded a COMPLETE heartbeat at 15:21 UTC with zero publication candidates, zero price candidates and zero failures; this verifies an idle pass, not a manufactured new live publication.
- The initial source catch-up remains in progress. Masters completed 90 sets / 9,002 references (previously 8,982), and official OP16 completed 155 references. Interrupted source attempts remain journalled and resume after backoff; a transient TCGdex request stopped its first pass after 306 sets / 27,884 records, with the next two public set endpoints subsequently responding 200. No full-source completion is claimed.
- Signed-in Search verified 23/23 available Seel images and labelled Cardmarket reference values; One Piece sets show exact-set card previews. Inventory is still 510 copies, 512 media assets and 505 published links, with no inventory changes since 08:01 UTC. Store-price reconciliation has zero due changes.
- Corrected sealed importer started at 15:28 UTC. The first read-back showed 920 products across 210 provider sets, all 920 with artwork URLs, spanning Pokémon, One Piece, Masters and Fusion World. Live Sealed search returned Elite Trainer Boxes and cases with 30 nearby images loaded; six below-fold images remained lazy. Physical language remains unconfirmed and reference-only sealed prices remain pending. This is measured partial coverage while the initial import continues.
- Our eBay UK v4 coverage remains 156/510 copies. Exhausted free Trawl credits block further supported refreshes until renewal/approved capacity; 269 copies also lack five exact sold matches, and three need identity/taxonomy work. Cardmarket references are separate from inventory valuation; TCGplayer is not an active quote feed. No paid upgrade is authorized.

## 9 October 2026 — Live refresh activation corrections

- PR #548 is deployed as `9079848` (deployment `5eaab097-e5d8-4de4-a441-afdf0de7751e`, SUCCESS); 2,711 backend tests, all UI suites and actual PostgreSQL/RLS CI passed. The additive daily-maintenance migration is applied and the two new jobs are enabled. Reference imports began on production; these are live observations, not a claim of full source completion.
- The first live pass exposed prefixed CardTrader category names (for example `Pokémon Booster Box`) missing from older fixtures. Importer revision 2 normalizes only the matching game prefix, retains exact category matching, excludes accessories and separates shared-game Fusion World expansions from Masters. Revisioned receipts permit this corrected importer to run without rewriting the prior failed attempt.
- Existing Shopify publication/seller-sync switches are now enabled for the requested automatic pipeline. The first check identified an unapplied existing dependency, `20260930124000_shopify_price_reconciliation.sql`. No new copies or price candidates were eligible. Added real PostgreSQL coverage of that dependency's selection, stale-version rejection, finalization and audit before applying it live.
- A bounded read-only provider taxonomy probe ran alongside all original pre-deploy checks; the original pre-deploy configuration has been restored. No credentials were logged. Remaining gates are current-head CI, dependency migration, corrected sealed import and durable Shopify heartbeat.

## 9 October 2026 — Daily catalogue and eligible Shopify sync

- User explicitly requested daily cards/sets/values and automatic customer-inventory Shopify updates. Added opt-in tasks to the existing API: reference imports/price cache due at 03:00 Europe/London and eligible Shopify checks each minute. No new service, n8n workflow or paid subscription.
- Added CardTrader sealed packaging references, separate from canonical inventory, with explicit game/category scope, required physical language during draft intake, exact-reference image delivery and no auto-approval. Real migration/query/RLS and publication-selection integration is included.
- Source and job receipts, restart checks, advisory locks, bounded batches and retry backoff make results observable. Daily Cardmarket references stay separate from the existing eBay UK inventory algorithm; its exhausted sold-data quota remains a limitation.
- Shopify reuses exact Inventory ID/owner/version publication and price-sync rules. All 505 currently approved For-sale copies are already linked/published; three drafts and two inspection copies remain outside automatic publication. Market refresh never sets an asking price.
- PR #547 is live as `cae67e3` on deployment `6e450418-5d8b-4614-8edf-0ccd4ed03d06` SUCCESS. Signed-in browsing now shows Seel reference prices across multiple sets and all 23 available Seel images; the visible sealed tab returns the three existing products, including OP17 at £8.66. Wider sealed imports and recurring jobs require this release's migration, CI and activation/read-back. See [daily maintenance](docs/DAILY_CATALOGUE_MAINTENANCE.md).

## 9 October 2026 — Catalogue speed and price-request repair

- Fixed the unencoded browser market-price POST body, which the real hub transport forwarded directly to fetch. Existing source/finish/freshness rules and eBay valuation gates remain intact.
- Added bounded account-lifetime artwork reuse, direct delivery for known restricted official artwork, nearby-image loading, and immediate recent catalogue rendering with background revalidation. First-load phone latency is not claimed to be zero.
- Added visible Cards / Sealed products controls and exact-set, language-safe card previews when set logos are unavailable. Only three sealed products currently exist; worldwide sealed coverage remains incomplete.
- Focused backend tests and 31 catalogue UI scenarios pass; the paginated preview query ran read-only against production. Full suites, current-head CI and live deployment verification remain release gates. See [catalogue loading repair](docs/CATALOGUE_LOADING_REPAIR.md).
- Previous artwork release is complete: PR #546 / `1a914fa`, production deployment `9945c126-3e5b-42e2-aab8-f462858aa08c` SUCCESS after 2,704 tests. The audited repair restored all 3,981 targeted Japanese links, the original pre-deploy configuration was restored, and signed-in English/Japanese One Piece images loaded. Inventory identities, ownership, Store Prices and media registry fingerprints were unchanged.

## 9 October 2026 — Catalogue artwork import repair

- Traced 3,981 missing Japanese One Piece images to the lightweight provider index. All 26 affected full pack records passed source validation. Future imports now read exact-print artwork; sparse imports retain existing artwork and provenance only for unchanged identities.
- Added a bounded, explicit, admin-only reference artwork backfill and disposable PostgreSQL persistence checks. The repair has no inventory, valuation, canonical media approval or publication writes.
- Corrected misleading image placeholders and bumped both app shells' catalogue script version. Signed-in desktop inspection confirmed existing Pokémon and Dragon Ball images load; some Pokémon records have no source artwork. No iPhone-wide reproduction is claimed.
- Reproduced the blank English One Piece grid: official images send `Cross-Origin-Resource-Policy: same-site`. Added authenticated exact-reference image delivery using the existing scanner image loader, bounded fetching, normal catalogue access checks and cleanup on account/navigation changes. No arbitrary client URLs are fetched.
- The full backend and UI suites pass locally. Current-head CI, the one-off live backfill, configuration restoration and post-deploy read-back remain release gates at this checkpoint. See [catalogue artwork repair](docs/CATALOGUE_ARTWORK_REPAIR.md).

## 9 October 2026 — Comparable weekly history

- The full eBay refresh exposed a reporting error: weekly movers could compare new sold values with old import/floor snapshots. Restrict both ends to v4 eBay-backed evidence with five sales, matching snapshot owner and catalogue. Historical rows remain untouched; insufficient comparable history shows no movement.
- Expanded the real PostgreSQL integration to prove imported, floor, Cardmarket, insufficient-sale and wrong-owner baselines are excluded while a valid older eBay snapshot produces a mover. It also checks the current-snapshot gate and owner-scoped portfolio totals.
- PR #544 is live as `604cc461f7d4e06562ff5f65f0984309227e55f3` on deployment `536193f3-a8e3-4c65-ab32-abed35b60c5f`. The 500-group pass stopped safely on HTTP 429 after the provider reported zero remaining monthly credits. Across both passes, 380 identities / 427 copies were checked and 155 copies updated. Including the already-valued OP17 pack, 156 of 510 copies now have eBay values; 269 lack five exact sales, three need print/sealed identity details, and 82 unvalued copies remain unchecked. This is partial coverage, not completion of every price.
- Read-back retained all 510 inventory rows and the exact owner/Store Price/status fingerprint `731a328f655ed1023fb2ebbe14f0f3f4`. Historical snapshots increased from 871 to 1,026 and observations from six to 646. No historical row was deleted. The partial verified portfolio totals 81,209p; this is not a complete collection valuation.
- The existing API no longer sleeps between visits so the refresh loop can continue. Provider checks pause for 24 hours after the cap; the Free account resets on 1 November. A provider upgrade requires explicit spending approval and does not guarantee five exact sales for sparse prints. No subscription was purchased.

## 9 October 2026 — Live refresh release and provider capacity

- PR #543 merged as `ea36320601b6cc5f5a0990368be2e163ec4f24eb`; production deployment `350b2453-d2dd-4d9f-9171-46e1aaca2d57` reached SUCCESS after 2,683 tests. The real PostgreSQL integration and full UI suite passed. Migration/read-back confirmed current-snapshot lookup and server-only function access; readiness returned 200 and deployed catalogue JavaScript matched Git.
- The bounded ten-identity live pass updated three graded copies through v4, retaining their exact five sold records. Seven identities remained pending, including two unverified sealed types. The provider reports Free-tier capacity of 250 monthly credits, with 228 remaining. Full-inventory coverage is not yet complete.
- The follow-up reuses identical searches across finishes within a pass while validating each finish separately. It reduces credit use without changing the algorithm, identity gates or source. No provider upgrade or additional purchase was made. Full-pass results remain to be verified.

## 9 October 2026 — Live eBay UK inventory valuation repair

- The founder explicitly requested all market values use our sold-market algorithm. Found the old batch only selected missing Store Price; 506 copies were still on imported/floor snapshots, two had v4 values and two had no value.
- Added a bounded task in the existing API: exact physical grouping, five recent eBay UK sales, existing v4 calculation, immutable observations/snapshots and durable refresh attempts. It preserves Store Price, ownership, publication and history. Old benchmark values cease to count as live market values.
- Current-snapshot catalogue lookup and visible Cardmarket reference labels prevent source confusion. No new providers, services, n8n workflows or automatic selling-price changes.
- Focused matching/transaction tests and the full backend suite pass locally. Current-head CI, production release, refresh coverage and provider quota evidence are still required before claiming completion. See [Live eBay market refresh](docs/LIVE_EBAY_MARKET_REFRESH.md).


## Read this with the full history

The complete build log through the marketing installation checkpoint is preserved unchanged in [BUILD_STATUS.history-through-20261004.md](BUILD_STATUS.history-through-20261004.md). Its Git blob is `bf3fa9436687cae18357ca2b124bbc9dff35174e`, identical to BUILD_STATUS.md at production commit `a0432bb82694868026c804d5b0af57cda9c128bd`. No historical entry was deleted or rewritten; the archive remains at repository root so its relative links keep their original meaning.

This page records current continuation checkpoints, not a replacement for the full backlog, CLAUDE.md, the master project instructions, or either operating manual. Read the historical log and relevant docs before resuming another area. Old unresolved work is not implicitly complete.

## 8 October 2026 — Catalogue market release and sealed-comparable repair

- PR #541 is live as `ade06f8` on API deployment `ae2816c0-564a-4618-bca0-dc72f8c5545d`, which passed 2,647 backend tests and readiness. Its final reference basis is Cardmarket EUR via TCGdex, with historical GBP conversion and explicit finish mapping.
- Recovered one previously unvalued, confirmed Seel Normal inventory item from its exact Cardmarket reference using `drop-rate-market-v4`. Added immutable observation/snapshot evidence and checked the inventory version/owner/identity. Market value is 3p; Store Price remains £1 and automatic publication is blocked. No ownership, ledger or media changes occurred.
- The read-only sealed probe found actual multi-pack lots passing the single-pack matcher. Tightened set-code, quantity, language and sealed-state exclusions and expanded the bounded query to two pages. The five exact sold-comparable minimum and owner/version guards remain intact. Diagnostic results were not written as prices. See [sealed market repair](docs/SEALED_MARKET_REPAIR.md).

## 8 October 2026 — Seller Hub catalogue market data repair

- Connected the existing TCGdex card-detail prices omitted by checklist imports. English Pokémon raw references now use explicit finish/product IDs, dated ECB conversion and a PostgreSQL cache; product details show finish prices and their source/date. Broad references show a range where finishes differ.
- Price requests run after card rendering, retain recent values during provider outages, reject stale search/session responses and leave open intake forms intact. Forced RLS and existing browser access checks remain in place. This display cache does not write inventory prices, approve mappings/media, change ownership or publish stock.
- Added a bounded read-only sealed-provider diagnostic. Full backend and UI suites pass; live public-provider checks returned real Seel and Umbreon quotes. The additive cache migration, RLS/role checks and normal/value-sorted database read-back are verified. Other games, Japanese/graded cards and missing sealed evidence remain separate coverage work. Current-head CI, deployment and HTTP read-back remain release gates at this checkpoint. See [market reference repair](docs/SELLER_HUB_MARKET_REFERENCES.md).

## 8 October 2026 — Game navigation and appearance settings

- Replaced the dashboard colour-selector row with real game catalogue shortcuts. All games resets previous filters; normal Search navigation retains them.
- Moved colour themes into More → Settings → Appearance for sellers and founders, preserving the saved device preference. Added seller Settings routing and mobile touch targets; no changes to inventory, finance, identity or permissions.
- The new integration test loads both real script bundles and verifies catalogue requests, Settings navigation, theme persistence and filter reset. Local UI and focused backend checks pass. CI/deployment/device validation remain distinct release gates. Details: [Collector Hub design](docs/COLLECTOR_HUB_DESIGN.md#8-october-2026--separate-game-navigation-from-appearance).

## 8 October 2026 — Seller Hub image and valuation display

- Fixed the image policy for the existing Dragon Ball, Naruto and CardTrader hosts, including CardTrader's observed `www` redirect. Added same-product approved artwork fallback and cache-version updates.
- Diagnosed missing valuation coverage separately: stored prices still return, but unlinked catalogue references and the inspected unvalued seller item have no verified market value. Owner totals now expose coverage and show “Value pending” when all active items are unvalued; no prices or ownership were changed.
- Targeted backend checks and the full browser interaction suite passed. Current-head CI, deployment and live-header verification are remaining release gates at this checkpoint. See [Seller Hub display repair](docs/SELLER_HUB_DISPLAY_REPAIR.md).

## 8 October 2026 — Storefront mobile arrow rendering

- Updated the unpublished **Drop Rate — Brand Redesign** theme (`202073866587`) to render the homepage diagonal arrows as a shared decorative SVG. This prevents iPhone emoji substitution while preserving the diagonal direction, inherited link colours, relative icon size and existing spacing.
- Covered hero CTA/featured caption, discovery search/game links, editorial CTA and set links. No changes to link destinations, settings, merchandising, products, checkout or backend services; Horizon remains the live theme.
- Shopify accepted all five files with no user errors. A separate read-back matched every deployed file byte-for-byte to the implementation. The nine existing homepage/brand tests passed, as did Shopify Liquid validation for all five changed files (existing cross-section CSS warnings only; the repository is a partial theme overlay).
- Browser visual verification was blocked by the storefront password screen. No real-device or authenticated desktop visual pass is claimed. This icon repair does not satisfy or reopen the broader publication gate.
- Implementation and rollback notes: [Storefront launch QA](docs/STOREFRONT_LAUNCH_QA.md#8-october-2026--mobile-diagonal-arrows).

## 5 October 2026 — Gunko post metrics baseline (read-only)

- PR #525 merged as `14722ade1f93667a1730275206087b07e168c4f7` and added a strictly read-only Buffer metrics reader for the two already-delivered Gunko pilot posts. It has no post mutation, schedule, database write or recurring analytics job.
- Fresh API deployment `505da5fb-2ae6-4594-902a-d5ad059ead2b` passed **2,560 tests** and readiness 200. Its bounded live probe read the exact Instagram/TikTok post IDs and channel identities already recorded by the publishing pilot.
- Instagram metrics were available with `metricsUpdatedAt=2026-10-05T00:03:34.559Z`; Buffer reported Reactions 0, Comments 0, Engagement Rate 0, Views 0, Shares 0, Saves 0, Follows 0 and Reach 0.
- TikTok metrics were available with `metricsUpdatedAt=2026-10-05T00:06:35.657Z`; Buffer reported Reactions 0, Comments 0, Engagement Rate 0, Video Views 0, Shares 0 and Reach 0, plus provider values **Watch Time (min) 0.02** and **Avg. Watch Time (sec) 1.89**. Preserve those provider labels/units as returned; do not derive extra conclusions from the early baseline.
- The temporary metrics diagnostic was removed after the read. The live API pre-deploy command is back to the normal compile/test/Stripe self-test chain, with no staged Railway changes. Recurring metrics collection/analysis remains off.

## 5 October 2026 — YouTube video pilot contract prepared (not live)

- PR #526 merged as `06886af5bb812619d5c818bd5417484fd95d2f38`; API deployment `03005678-d39f-4b6c-9a58-29d655d5e12b` reached SUCCESS after **2,589 tests** and readiness 200. The release emitted no Buffer readiness/metrics/publish diagnostic lines; the contract is inactive validation code only.\n- Added a separate fail-closed contract for the future YouTube Shorts pilot after channel readiness was verified. It is intentionally **not** a FastAPI route and contains no Buffer credential or GraphQL mutation, so it cannot publish.
- The future approved asset must be one HTTPS Shopify Files `video/mp4`, exact 9:16, at most three minutes, with exact SHA-256/byte count plus affirmative approved-audio/narration/caption declarations. The contract binds the verified Buffer organization/channel IDs and founder approval metadata.
- Added pure construction of the future immediate/automatic Buffer YouTube input and deterministic channel/post validation. Subscriber notifications are disabled for the bounded pilot; public/not-for-kids and AI-disclosure fields are explicit rather than provider defaults.
- Media preflight streams the file without redirects, caps the pilot at 512 MiB, requires exact MIME/length/hash and an MP4 `ftyp` marker. It does not pretend to infer narration/caption quality from bytes; the exact hash binds runtime bytes to the human-approved media revision.
- Tests cover strict manifest parsing, approval/URL/aspect/duration/audio/caption gates, exact provider input, channel binding, media integrity and YouTube delivery URLs, plus an explicit no-route/no-Buffer-mutation assertion. See [YouTube video pilot contract](docs/YOUTUBE_VIDEO_PILOT_CONTRACT.md).
- Still blocked: no approved narrated/captioned MP4 has been supplied. Do not add/activate the live route or n8n YouTube publishing workflow until that exact asset and its title/description/category are approved.

## 5 October 2026 — Buffer YouTube channel readiness verified

- PR #521 merged as `29a089b61d123888bdd4097b32fdc93800484f2d` with a read-only Buffer YouTube readiness probe. Clean API deployment `f25b668f-3bbd-46b7-b937-688475273b1f` passed **2,550 tests** and readiness 200 before the live diagnostic.
- The first config-only redeploy did not prove that the newly configured probe executed, so no readiness claim was made from it. PR #522 merged as `2ff4689e4d97070d9b37997593d7037c6470cdaf` to flush operator evidence; fresh source deployment `2132c13b-d699-4afa-ad87-1d449f668146` then passed **2,550 tests**, ran the read-only Buffer channels query and returned readiness 200.
- Buffer returned exactly one YouTube channel for organization `6ac1a59ca59739d7c3e08601`: channel `6ac1a694ea19ca0bde6c8ba3`, service `youtube`, provider-returned name/display name `Drop Rate ` (trailing space preserved), timezone `Europe/London`. It is not disconnected, locked or queue-paused, and `scheduleUpdates` is allowed. The readiness result is **READY** with no blockers.
- No Buffer mutation occurred: no post was created, edited, queued, scheduled or deleted, and no database write or recurring n8n schedule was introduced. Future YouTube identity must bind to the exact channel ID/organization ID rather than the mutable display name.
- Immediately after evidence capture, the temporary diagnostic was removed from Railway: the original API pre-deploy command was restored, the temporary timeout was cleared to the default, and no staged changes remain.
- YouTube delivery is **not** yet proven. Publishing remains blocked until an explicitly approved narrated/captioned video is bound to a separate immutable YouTube pilot manifest and the live path passes provider delivery read-back plus intentional duplicate-trigger replay without a second upload. See [YouTube publishing readiness](docs/YOUTUBE_PUBLISHING_READINESS.md).

## 4 October 2026 — Gunko social publishing pilot completed

- PR #519 merged as `5191cba757382618ae8ed2335a1997f371f2625d`. The subsequent bounded live Gunko pilot completed through the real n8n → signed FastAPI → Buffer path for Instagram and TikTok. This is execution evidence for the explicitly approved one-off pilot, not activation of the general six-agent or recurring marketing system.
- API deployment `e79cb45d-ed35-420f-8667-caf81fa60102` reached SUCCESS after **2,539 tests** and readiness 200. Read-only n8n deployment `4fc66826-3262-4c92-87a0-6211e71c5372` then returned `READY` for both intended Buffer accounts, including the hosted-image validation that had previously blocked publication.
- Real publish deployment `4a4d523b-6e37-442a-8bf5-273614363eb3` submitted the approved manifest `880123ba424f5a109a023be5f385b160208e53b51897957e2811cf9da2aac94d`. Instagram @dropratetcg produced Buffer post `6ac29d1f6ae9cbb01a564d9f`; TikTok @dropratetcg produced Buffer post `6ac29d1ffe1389e4133cde22`. A separate real status read-back on n8n deployment `603f2c64-2164-41cf-b1b2-deaa4b9fe004` returned `DELIVERED` for both with platform URLs.
- Idempotency is live-verified for this pilot. Intentional repeat publish deployment `85abd755-81d2-4355-9a4e-8a907c4e2f4f` returned `DELIVERED`, `replayed: true` and the **same post IDs/URLs**. PostgreSQL then still contained exactly **2 intents, 2 claims, 2 submissions and 2 observations**—one per channel—with **0 Action Required** items for this pilot. No duplicate provider submissions or journal records were created.
- Cleanup is complete. n8n's temporary pre-deploy command was removed and its timeout restored; `TCG_APPROVED_SOCIAL_PILOT` was cleared after the replay. Cleanup API deployment `4bc47f07-0379-49b0-b6fd-ddf2bccc32b3` reached SUCCESS, again passed 2,539 tests and returned readiness 200. Daily/recurring publishing and the generic preparation specialists remain off.
- Verification boundary: delivery was re-read from Buffer and recorded in PostgreSQL, but independent public visual/audio inspection of the returned social URLs was not completed, so `public_visibility_verified` remains false. The Umbreon/Goku price posters remain pending source/FX checks, and YouTube still requires the approved narrated/captioned video. This pilot does **not** prove general campaign intake, autonomous content production, arbitrary-post approval or daily scheduling.

## 4 October 2026 — Colour metadata compatibility (live-test repair)

- PR #518 merged as `d21706869daff13e5974fd29127ccb61b5e563d8`; Backend `37222469633` and Marketing integration `37222469535` passed. API deployment `08fe2c4e-b248-412f-9c38-ce2e36839223` reached SUCCESS after 2,533 tests and readiness 200.
- The actual n8n check on deployment `a5291b63-49ef-4db7-b133-2f7f6e2c1e9a` then returned PILOT_MEDIA_COLOUR_METADATA_CHANGED for both channels. It did not publish. The conservative validator rejected colour/EXIF metadata before reaching pixel comparison; no claim of exact live pixel verification yet.
- Replace blanket ICC/EXIF rejection with bounded real colour management: valid embedded profiles are converted to sRGB and the resulting pixels must equal the exact approved SHA-256. Harmless EXIF with identity orientation is allowed; changed orientation, invalid/oversized profiles, nonstandard unprofiled gamma, altered pixels and prior size/format/alpha/frame checks still fail closed. No name-only profile trust or pixel tolerance.
- The selected source PNG contains no colour profile, and local sRGB-to-sRGB conversion preserves every pixel of both publication copies. Added six metadata/transform regressions. Manifest hash, media, caption, accounts and approval are unchanged. Current-head CI and next live check remain separate gates. See [Colour-profile validation](docs/SOCIAL_PILOT_COLOUR_VALIDATION.md).

## 4 October 2026 — Live connection reached; lossless media repair

- PR #517 merged as `fbf4033ffacb2857cf6d72c50bdbe45bed3c7c6c`. The actual n8n runner now reaches signed production FastAPI commands and Buffer's two expected accounts. On deployment `6cad92a0-8a72-4279-92c6-6c200ae4e00e`, the check returned BLOCKED / PILOT_MEDIA_CHANGED for Instagram and TikTok. This is evidence that channel validation passed, not successful publication. No publish operation was selected and prior journal reads contained no claims.
- Aligned the disposable operator process with its tested env-access/crypto settings and the existing public HTTPS API URL. Persistent n8n configuration/workflows and the volume are unchanged. Multiple settings were aligned together; do not infer a single root cause from the old generic diagnostic.
- The prior JPEG file-byte fingerprints did not match the CDN response. Added lossless PNG copies with exact dimensions and SHA-256 of every decoded RGB8 pixel. Compression/text metadata can differ; even a one-value pixel change is rejected. ICC/EXIF changes, unexpected transparency, animation, excessive dimensions/bytes and invalid images fail closed. No perceptual tolerance or skipped approval check.
- Same selected Gunko design, same caption/accounts/pilot ID, new format-only manifest revision: `880123ba424f5a109a023be5f385b160208e53b51897957e2811cf9da2aac94d`. Previous `2b0560...` revision is retained in Git history, not silently accepted. No existing publication intent/claim is overwritten. Both PNGs are hosted on the existing verified Drop Rate Shopify Files CDN, without product/theme changes.
- Fixed diagnostic classification to read actual n8n resultData.error, not guard strings embedded in the dumped workflow source. Earlier HASH_NOT_CONFIGURED classification is not conclusive root-cause evidence.
- Code, exact workflow revision, adapter/media tests, actual n8n CI fixture, docs and status are in the same repair PR. Deployment, exact live pixel read-back and delivery still require execution. See [Lossless pilot media](docs/SOCIAL_PILOT_LOSSLESS_MEDIA.md). Keep publishing/daily schedules off until the read-only check reports READY; remove the temporary operator command after the pilot.

## 4 October 2026 — Pilot runtime diagnosis (continuation)

- PR #516 merged as `dc57859c84d5e947121004161f6bd6fa07eabb12` after Backend checks `37219010958` and Marketing integration `37219010950` passed. Existing API deployment `f2bbf92c-3c2b-4da8-8725-ad390cc0e403` and n8n deployment `79c9d5cf-9b60-4ca6-8d05-cf2b891956b5` reached SUCCESS. API pre-deploy passed 2,501 tests and readiness returned 200.
- Read-only live check first failed before runner output with shell-style assignments in the Docker exec command. Using explicit `env NAME=value ... node ...` started the runner, but it returned RUN_UNVERIFIED. No successful live preflight or social delivery is claimed by those results; no publish operation was selected.
- Added fixed phase and allowlisted failure categories to the existing pilot runner. Raw stdout/stderr, environment values, signatures, provider messages and URLs remain excluded from diagnostic output. This does not change the approved manifest, HMAC, submission, duplicate protection, or production n8n database.
- Tests exercise the actual JavaScript classifier, known failures, unknown input, and redaction. Existing actual n8n check/submit/status fixture remains the integration gate. Live retry is check-only until verified readiness; inspect the durable journal before any publishing recovery.
- See [Pilot runtime diagnostics](docs/SOCIAL_PILOT_RUNTIME_DIAGNOSTICS.md). Current-head CI/deployment and the next actual run are separate gates. Preserve the earlier healthy deployment, remove temporary operator commands after testing, and leave daily scheduling off.

## 4 October 2026 — Approved Gunko publishing pilot (implementation checkpoint)

- The founder approved the latest posters for an immediate one-off n8n publishing test. Start with the Gunko story on Instagram and TikTok. The price posters still need separate source/FX checks; YouTube needs the approved narrated/captioned video, not a substituted silent slideshow. No daily activation.
- Recovered exact latest Gunko image, preserved the whole design in Instagram's 4:5 navy-padded JPEG and TikTok's same-ratio JPEG, and hosted both on the verified Drop Rate Shopify Files CDN. No product/theme changes. The manifest stores original and hosted hashes, exact captions, channel identities and approval source.
- Added a narrow signed FastAPI command with check/publish/status, exact manifest binding and expiry. It verifies actual channels and media bytes, then uses immediate automatic Buffer submission. Existing PostgreSQL automation_runs provides append-only intent/claim/submission/observation records; no new migration, database or service.
- Stable unique claims prevent duplicate/ambiguous retries. Provider failures become UNKNOWN and require reconciliation; failed records create owner-scoped Action Required. No caller-supplied media/copy/provider URLs and no broad publishing permission.
- Committed the actual inactive manual n8n export and explicit temporary-database runner. It is packaged separately, never invoked by normal startup, and does not alter persistent n8n workflows or enable the six preparation agents. This tests the publishing leg using approved assets, not autonomous research/design.
- Added adapter, signed-route, real PostgreSQL journal and network-isolated actual n8n fixture tests. Initial local adapter tests passed 27 cases; current-head CI, deployment, live preflight, real submission and separate delivered/public-visibility evidence remain required. The accompanying PR must record actual results rather than infer them from source or deployment success.
- Technical/approval details, sources, operating sequence and rollback: [Approved social pilot](docs/APPROVED_SOCIAL_PILOT.md). Remove any temporary n8n operator command and disable its API publication flag after the test. Preserve all journal/history and provider content.

## Verified installation — PR #514, 4 October 2026

- PR #514 merged as `a0432bb82694868026c804d5b0af57cda9c128bd` after Backend checks `37206549614` and Marketing integration `37206549593` passed.
- Supabase migration `20261004133308_marketing_specialists_v1` is applied. Marketing job/run tables have forced RLS; the latest read-only check returned zero jobs and zero runs.
- API deployment `f93752ea-4f97-4d40-9bd9-2496685a177c` and n8n deployment `eb2e1e84-3c29-469e-afb5-9b877b3a37bc` reached SUCCESS. API pre-deploy passed 2,453 tests and readiness returned 200. n8n logged all seven inactive imports while preserving previous workflows.
- Installed roles: research, briefs, copywriting, design instructions, deterministic blocked publishing, and supplied-metrics analysis, plus the preparation coordinator.
- Both specialist flags remain absent/default-off. Installation is not a real model run. Research still consumes supplied evidence; design does not render finished media; social management does not collect metrics or send replies.
- Final installation evidence is on PR #514. Earlier draft/not-deployed entries in the history describe older checkpoints.

## Marketing terminal attention repair — released PR #515

- PR #515 merged as `bd9be18373a42343bb0fadec8046bcc6f9ef660a`. API deployment `6a412a5c-7898-48e1-9917-b64158072b97` and n8n deployment `c6968707-c2d6-417d-8bef-d39a8380970f` succeeded; API pre-deploy passed 2,465 tests and readiness returned 200. Final evidence is on PR #515.
- Branch: `fix/marketing-run-attention-20261004`. The prior runtime could save FAILED/UNKNOWN/NEEDS_REVIEW without a corresponding Action Required item. Stale RUNNING recovery was also silent.
- Added actor-scoped Action Required creation in the same database transaction as a terminal marketing state. Owner identity comes from verified platform-admin membership, not model output or caller metadata. The existing OWNER entity and AUTOMATION category are used; no schema change.
- A stable per-persisted-run dedupe key and ON CONFLICT DO NOTHING prevent duplicate or reopened resolved alerts. Alert text/metadata contain identifiers and fixed status only, not provider/model/source text. An alert failure rolls back the state transition.
- Added focused unit checks and extended the existing local-only PostgreSQL smoke for failure/review states, no success/media-wait alerts, actor isolation, duplicate/late results, resolved-alert replay and transactional rollback. Those isolated checks passed; no production marketing job was implied.
- This repair does not fix the shared accountless DR90 control route, provide external email/Slack delivery, or add a background watchdog. Abandoned runs are discovered only when the existing claim path executes. Details: [Marketing run attention](docs/MARKETING_RUN_ATTENTION.md).

## Remaining general marketing gates

- The six-agent preparation chain still needs one actual authenticated job, saved-output reuse and live error visibility. The previously safety-blocked broad live-probe harness is not present and must not be recreated as a workaround.
- The approved single-image pilot above is a distinct, manually initiated publishing test. It does not complete generic asset revision approval, automatic content creation, arbitrary campaigns, recurring scheduling or YouTube production.
- Rejected Buffer validation drafts remain excluded. Never substitute them for the approved media. Earlier design feedback alone was not final publication approval.
- Current chat discovery exposes no Buffer actions despite the earlier custom plugin. The existing Railway Buffer credential is preserved; unattended backend access uses a runtime reference, not a key copied to chat. The pilot does not depend on the chat plugin.
- Railway's coding agent hit its existing usage limit; no increase is authorised or applied. Direct repository/infra tools are separate from that agent. No new services, public n8n endpoint, paid plan, stock, ownership, pricing, settlement or live money changes are included.

## Standing controls

PostgreSQL is authoritative; FastAPI enforces business rules; n8n coordinates. Keep authentication, signed commands, RLS, immutable history, provider terms, approval and duplicate protection. No recurring marketing release is implied. Unique unmerged work in #512/#513 is preserved; neither is silently superseded. Other frozen workstreams remain governed by the manuals and their explicit user decisions.

Rollback after a repair release is a code revert to the previous successful API build with flags disabled. Preserve marketing jobs/results, Action Required history, n8n's persistent volume and prior social content; never reset or delete them as a shortcut.


## Seller comics/manga intake and reference pricing revision 19 — 2026-10-13

User explicitly requested the remaining price recovery plus adding Marvel/DC comics, graded comics and manga to Seller Hub. Implemented an owner-bound book form from Inventory and Scan: publisher/series, issue or volume, edition/year, printing, cover/artist, language and ISBN/barcode; raw book condition or grader/grade/certificate; optional cost, selling price and copy notes. Each new copy is an unconfirmed PERSONAL_COLLECTION DRAFT. Seller-entered identities are NEEDS_REVIEW, never automatically verified or published. Existing canonical COMIC tables support both comics and manga; manga and other-comic system registry rows are additive. Restricted insert policies allow only self-attributed unreviewed book identities. Existing owner RLS, admin-only identity updates and certificate uniqueness remain enforced. Inventory detail exposes book metadata without another submitter's user ID. No automated book certificate lookup, photo recognition or book pricing provider is claimed.

Pricing revision 19 preserves the printed Pokémon delta symbol while normalising Cardmarket's redundant “δ Delta Species” label, and corroborates the exact XY Kalos Starter Set from its three published theme-deck names. Complete-checklist, exact-release and ambiguity checks still apply; these are reference guides, never automatic physical-copy or Store Price changes. Offline replay found 150 newly matched positive Delta Species guides and 34 Kalos identities; production net coverage must be read after deployment.

Validation: unit/contract suite and existing dashboard tests; signed local-JWKS HTTP with actual PostgreSQL physical guards, restricted role, owner isolation, concurrent replay, edition separation and duplicate slab protection; real Chromium/WebKit book form checks at 390/1440 px with intercepted fixture API calls. CI and production verification are required before reporting the feature live. Migration: database/migrations/20261013222139_seller_comics_manga.sql (filename generated by Supabase CLI).

Live verification completed: PR #633 merged as `dc3f8951ac4913af53aa1a0ad93c23f6bb5bea13`; all nine applicable CI workflows passed, with 5,776 local backend tests passing. Railway deployment `153c2c40-94f4-41ef-9c0a-87d50428f907` succeeded. Seller Hub HTML and four book/inventory/portal assets returned HTTP 200 and matched the committed bytes; readiness is healthy and the book intake endpoint rejects unauthenticated writes with HTTP 401. Supabase applied `seller_comics_manga` as `20261013224334`; migration staging records that version instead of replaying the canonical file. No production book or physical copy was created for testing. The fresh 614-item/327-valued stock baseline and ownership/Store Price/status fingerprint were unchanged across deployment. Details: [live book intake receipt](docs/SELLER_BOOKS_LIVE_RESULTS_20261013.md).

Reference revision 19 completed at **2026-10-13 22:49:51.645823 UTC** with zero provider failures. Source-aware coverage rose by **176** to **39,204/69,538** card references, for **5,232** recovered across these passes. English physical Pokémon is **20,648/21,290 (97.0%)**. **27,854 physical references remain without eligible prices**, plus 2,480 digital Pocket records where physical resale pricing is not applicable. Automatic book market pricing is not included. The remaining exact identities and source-evidence requirements are documented in the [updated pricing receipt](docs/PRICING_RECOVERY_LIVE_RESULTS_20261013.md); no claim of complete pricing is made.

## Comic and manga grading choices — 2026-10-13

User clarified the required Seller Hub choices: **CGC for Marvel, DC and other comics; CGC or BGS for manga**. Replaced the generic grading dropdown with category-specific choices and bumped the book script version. A company change clears the old grade/certificate, including switching BGS manga to a comic, so certificate data cannot silently move to a different company. Existing records and the general intake API remain compatible. Extended the existing browser and disposable PostgreSQL fixtures for both manga graders and certificate handling; 49 focused unit/contract checks and JavaScript/Python syntax checks passed locally. This changes entry options, not market-data provider connections or grading authentication.


### 30 October 2026 — R2 catalogue, current prices and artwork

- PRs 814–816 repair publication value-query transport and authenticated
  reference-image leases. Production delivery is gated by all eight parity cases.
- Add independent, content-verified R2 copies of the four shared price caches,
  with atomic freshness invalidation and bounded default/search/owned/sealed
  page delivery. Existing SQL still validates exact identity and expiry.
- Extend private reference image coverage to existing Naruto and CardTrader
  sources with matching application and RLS policies. No owner data is exported,
  no source rows are deleted, and no store/Shopify media approvals change.
- Local unit and disposable SQL checks cover corrupted/partial uploads,
  generation races, owner separation, stale prices and authenticated image
  receipts. Production publication and copy progress still require readback.


### 30 October 2026 — R2 production readback and safe value routing

- Market publication verified: 91,054 records, 366 parts, 103,799,009 raw bytes;
  price generation 1 published at 14:15:14 UTC. Both market feature gates enabled.
- Keep full-catalogue value sorting on its existing SQL query. Remove the large
  R2 array transport and diagnostic EXPLAIN that stalled a production connection.
  Compare every catalogue identity before publishing; report SQL value delivery
  explicitly alongside the seven R2 page/navigation comparisons.
- Market publication precedes catalogue proof. Only the offline source baseline
  has a 30-second comparison budget; live request limits stay unchanged.
- Canonical migration filenames match the production registry, including the
  CardTrader filename fix. One stalled read-only connection was cleared; the
  waiting migration completed and no lock queue remained.
- Whole-catalogue delivery remains pending the new production parity readback.
  Artwork copying continues automatically; no source catalogue or inventory rows
  were deleted.
## 1 November 2026 — Comic seller preparation and photo review (In review)

- Recovered the unfinished `Resume Fixes Scanning Last` workflow. Draft PR #868 adds owner-scoped comic holding/dispatch, actual purchase cost, measured parcel details, first-party Shopify Files photo intake, and staff-only approval/retake with written reasons. Signed upload tokens and pending media cannot approve or publish a product.
- Local focused API (118) and full dashboard UI tests passed. Full Python suite stalled at an unrelated existing HTTP guard test; GitHub CI and production migration/RLS verification remain release gates. No production database changes, physical inventory approvals, Shopify products or theme publication occurred. See `docs/COMIC_SELLER_REVIEW_HANDOFF_20261101.md` for exact diagnosis and remaining gates.
## 1 November 2026 — Scoped comic media RLS applied after founder approval (Verified for release pending CI/deployment)

- Supabase project `ozrxenrdladkooixutmm`: `platform_comic_photo_review` migration applied successfully, recorded as version `20261101203926`. Policy readback confirms the **additional cross-owner review** `SELECT`/`UPDATE` is admin-only for matching consignment comic media; existing owner-scoped access remains intact. The media identity immutability trigger is present. No production inventory or Shopify product was changed.
- PR #868 passed 7/7 GitHub workflows at `114aa714434c15f4a90ed78c7ea6a62a8bd5a572`; aligning the tracked migration filename to the actual Supabase history now requires a new exact-head CI receipt. No pending physical consignment comic photos exist to exercise real actor review until seller uploads one. Railway deployment, authenticated phone flow and Shopify Files capability/readback remain unverified.

## 3 November 2026 — Optional seller purchase cost and active Collection (local verification)

- The user's current rule makes purchase cost optional across approval, Shopify/eBay preparation, pooling, reservation and paid/manual sale allocation. Blank costs remain NULL; entered zero remains zero. Commission snapshots and ledger calculations remain unchanged: the configured consignor default is 10% of item revenue after discounts. Unknown purchase cost leaves profit unknown, without reducing seller proceeds.
- Added CLI-generated migration `20261103184836_optional_seller_purchase_cost.sql` to allow nullable reservation costs and extend the existing nullable sale-cost guard to approved managed stock of every physical type. Owner, identity, sale status and dispatch checks remain enforced. The exact seller-held sealed exception is unchanged; existing sale, commission and audit records are not rewritten.
- The default Collection, facets, overview totals, actionable state counts, grouping and page/value ordering now include active copies only. Removing a copy closes its detail after server readback and refreshes the Collection. Removed and sold records remain available for history; Sold is an explicit UI filter. The last empty page returns to a valid page, and obsolete saved Removed filters reset to the active view.
- Local checks: focused backend/API suites, 74 inventory interactions, nine Collection control/pagination scenarios, six real Chromium Collection layouts, and actual PostgreSQL migrations/triggers across 42 type/owner/cost combinations passed. Disposable SQL verifies unchanged revenue commission, nullable reservations, exact-owner/dispatch guards, retained history and active Collection totals. CI, the approved database migration workflow and deployment remain release gates. No production data was mutated for these tests.

## 7 November 2026 — Graded Shopify capture-context guard (review pending)

- Reproduced a shared media-selector gap: raw captures could satisfy graded
  front/back requirements. Require GRADED_SLAB before selecting physical candidates
  for graded cards/comics; preserve existing rights, approval and identity gates.
- 428 focused Shopify/media/eBay tests passed. Regression fails on old code and
  passes after correction. Full CI pending; no production listing impact claimed.
- UI and production records unchanged. No merge/deployment. See
  `docs/SHOPIFY_SLAB_CAPTURE_CONTEXT_FIX.md`. PR #991 and native PR #511 separate.
