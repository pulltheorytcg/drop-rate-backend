# Small listing pictures: 500x500 minimum for Google (2 Dec 2026)

## Why

Google Merchant Center rejects product images under 500x500 px from 31 Jan 2027.
On 2 Dec 2026, 25 live Dragon Ball Super listings had a main picture under that
(Shopify readback, read-only). Owner decision, 2 Dec 2026: fix them all. The
"SAMPLE" watermark on One Piece pictures is **out of scope** (owner, 2 Dec 2026:
"leave that, we'll deal with it later"); see "One Piece SAMPLE findings" below.

| Cards | Live | Main picture now | After fix |
|---|---|---|---|
| BT13 Supreme Rivalry | 9 | 251x350 (CardTrader original) | 500x698 (2.0x) |
| BT18 Dawn of the Z-Legends | 7 | 313x437 (CardTrader original) | 500x699 (1.6x) |
| BT20 / BT23 / BT24 | 3 | ~470x656 (CardTrader original) | 500x698 (1.06x) |
| BT13-131, BT18-004/018/025/043/044 pre-release | 6 | 260x364 (Bandai card list) | held for a person's check |

## Image sources measured (2 Dec 2026)

| Source | Resolution | Watermark | Exact printing |
|---|---|---|---|
| CardTrader blueprint original, DBS Masters BT13 / BT18 | 251x350 / 313x437 | none | yes (existing exact blueprint match) |
| CardTrader blueprint original, DBS BT20–BT24 | 470x656 | none | yes |
| CardTrader blueprint original, DBS BT28+ and Fusion World | 715x1000 and larger | none | yes |
| Bandai dbs-cardgame.com card list | 260x364 | none | card number only; pre-release stamp not proven |
| Bandai onepiece-cardgame.com card list (EN and JP) | 600x838 | **"SAMPLE"** | yes |
| CardTrader blueprint original, One Piece | 600x838 (some 470x656, 868x1212) | **"SAMPLE"** on every one of 137 live English printings checked | yes for a single base or single parallel |
| TCGdex (Pokémon) | 600x825 | none | yes |

No free source we already use has a Dragon Ball BT13–BT24 picture at 500px.
The fix therefore enlarges the **same** exact-printing picture (no crop,
border, text or other change; at most 2x; shorter side exactly 500 px). The
original source URL stays recorded on the row, and the note records the
original and new size and the new content hash.

## What changed

- `backend/app/listing_image_size.py`: measure, enlarge (at most 2x), upload bytes to Shopify Files.
- `backend/app/stock_listing_image.py` (Sell time): a stock picture under 500px is enlarged before upload,
  so new listings can be offered to Google. See "Sell-time safety" below.
- `backend/app/listing_image_backfill.py` + `backend/scripts/fix_small_listing_images.py`: dry-run-first
  backfill for live listings (below).
- `backend/app/shopify_client.py`: read a product's pictures with sizes, make a picture the main one,
  remove one picture from one product, find an image file by name (read-only); `get_file` now returns width
  and height.

## Sell-time safety (review of this PR, 2 Dec 2026)

The picture is prepared inside the Sell request, which holds a database connection from a small pool. It
cannot be released for this step: the stock-picture row is created and approved in the same, still
uncommitted transaction as the publish that needs it. So the step is kept short instead:

- Only once per printing: a picture already READY in Shopify returns straight away, as before.
- **No download when the size is already known to be 500px or more**: from an earlier check in this
  process, from the reference-picture cache (the app usually showed the seller this picture moments
  before), or by reading only the first 64 KB of the file (2 s limit). `media_assets` has no stored
  width/height column, so there is nothing to read from the row. A picture known to need more than 2x is
  not downloaded either.
- Small or unknown size only: download (3 s), enlarge, staged upload (4 s). The whole attempt stops after
  **6 s** (`SELL_BUDGET_SECONDS`); before this review it could take 15 s + 45 s. Only Shopify's final
  "create file" call runs outside that limit, so a file Shopify created is never lost track of.
- **Fallback, always**: if anything goes wrong (time limit, download, unreadable, upload refused,
  Shopify cannot process the enlarged copy, even on a later Sell), the original picture is used exactly as
  before, so a listing never ends up without a picture because of this change. The row's
  `source_status_note` gets `ENLARGE_PENDING_V1: <reason>`, the log says `STOCK_IMAGE_KEPT_SMALL`, the
  #1162 rule keeps that product off Google, and the backfill reports it (`sell_time_fallback: true`).
- **No duplicate files**: the uploaded file's name ends in the source picture's hash and the new size. A
  retry (next Sell, or a backfill re-run) first looks for a READY file with that name, that size and that
  tag in its URL, and reuses it. This covers an upload that reached Shopify Files but was never recorded
  (Shopify slow to finish, or the database save failed). Nothing is deleted from Shopify Files.

## eBay (not changed by this PR)

eBay is never called by this code. An eBay listing's pictures were taken from the stock picture's Shopify
link when it was published, and eBay keeps its own copy, so **a live eBay listing for a fixed product will
most likely keep showing the old small picture**. The old Shopify file is only removed from the product,
not deleted, so nothing on eBay breaks.

The dry run lists, per product, `ebay.live_listings` and `ebay.old_picture` (`PROBABLY` or
`NO_LIVE_EBAY_LISTING`), read-only from `tcg.ebay_inventory_links`, plus a summary
`ebay_listings_probably_showing_old_picture`. Refreshing them would be a separate step, needing its own
owner yes: for each listed eBay listing, re-send the inventory item with the new Shopify picture link
(`ebay_sales` builds `imageUrls` from the approved stock picture, which after `--apply` is the new one)
and read the listing back. It changes live eBay listings, so it is not part of this PR and was not
built. Not checked: what eBay currently shows for these listings (that needs an eBay read).

Never touched: price, stock, title, description, Online Store publication, graded slabs (PSA/ACE keep their
own photos), real photos, products with more than one picture. The old stock-picture row is kept, marked
REJECTED/REVOKED with the reason; nothing is deleted.

## How to run it (after the PR is merged and deployed)

Each of steps 1, 2 and 3 needs **its own yes from the owner**; a yes for one is not a yes for the next.
The eBay refresh (above) is a fourth, separate decision and is not built.

Run inside the live API service, the same way as other one-off scripts (Railway SSH from an authenticated
workstation; never copy production credentials elsewhere). `<founder uuid>` is the founder's own user id.

1. **Dry run** (owner yes 1), which changes nothing anywhere:

   ```sh
   railway ssh -p 9329767b-b092-495c-bf18-75cf69c28536 \
     -e 6f00816c-b630-4d0b-bcc1-26ac71fa712d \
     -s 6aa92310-153f-4fc9-9e22-dc338282605b -- \
     env PYTHONPATH=backend python backend/scripts/fix_small_listing_images.py --actor-user-id <founder uuid>
   ```

   Expected: `WOULD_FIX` 19, `HELD_FOR_CHECK` 6, everything else `ALREADY_OK` or `SKIPPED_GRADED`.
   `needs_attention` lists anything that will not be fixed, with a plain reason.
   `ebay_listings_probably_showing_old_picture` lists live eBay listings for these products (eBay is
   not changed by any step here). The owner reads this report before step 2.

2. **Apply** (owner yes 2, given after reading the dry run): the same command with `--apply` added at
   the end. Expected: `FIXED` 19, each with `google_channel: OFFERED_TO_GOOGLE`. The six held
   pre-release cards stay `HELD_FOR_CHECK`.

3. **Pre-release cards** (owner yes 3, only after a person has checked the six held pictures against
   the real cards and confirmed each shows the exact pre-release printing): run step 2 again with
   `--include-held`. If any does not match, do not run it; they stay on the shop and off Google.

4. Running it again is safe: fixed products report `ALREADY_OK`. If a run stops half way (`FAILED`
   entries), just run it again; it reuses any picture it already made.

Exit code 1 means at least one product reported `FAILED`.

## From the signed-in app (founder routes, no Railway SSH)

The same backfill runs inside the API with the server's own Shopify credentials
(`backend/app/shopify_one_off_jobs.py`). Platform admin only; the change is recorded as the signed-in
founder (no `--actor-user-id`). Each step is a separate call and still needs **its own yes from the
owner**. Nothing runs on its own or on a schedule. A call stops starting new products (or upload/swap
steps) after about 35 s and says what is left, so call again rather than waiting.

1. **Set up the console helper.**

   Open the signed-in Drop Rate app as the founder, open the browser's developer console, and paste this
   once (it uses the app's own sign-in; nothing else is needed and no key is copied anywhere):

   ```js
   const call = (path, body) => fetch(path, {
     method: body ? "POST" : "GET",
     headers: {"Content-Type": "application/json",
               Authorization: `Bearer ${window.PullTheoryHubSession.read().access_token}`},
     body: body && JSON.stringify(body),
   }).then(async r => ({status: r.status, body: await r.json()}));
   ```

2. **Dry run** (owner yes 1), changes nothing anywhere:

   ```js
   await call("/api/v1/shopify/small-images/report")
   ```

   Same report as the script (`counts`, `sample`, `needs_attention`,
   `ebay_listings_probably_showing_old_picture`), plus `product_ids_to_fix` and `product_ids_held`.
   If `resume_after` is set, more products are left to check: call again with
   `?after=<resume_after>` until `products_not_checked` is 0, and collect the ids from each page.

3. **First apply, a small batch** (owner yes 2, after reading the dry run), e.g. one or two ids from
   `product_ids_to_fix`:

   ```js
   await call("/api/v1/shopify/small-images/apply",
     {confirm: "ENLARGE_SMALL_IMAGES", product_ids: ["gid://shopify/Product/..."], include_held: false})
   ```

   Expect each in `results` as `FIXED` with `google_channel: OFFERED_TO_GOOGLE` and
   `audit_recorded: true`. Check the product page in Shopify.

4. **The rest** (same yes or a further one, as the owner says): up to 10 ids per call. Send
   `remaining_product_ids` again if the time budget left any. A second apply to fixed products reports
   `ALREADY_OK` and changes nothing.

5. **Pre-release cards** (owner yes 3, only after a person has checked the six held pictures): the same
   call with the ids from `product_ids_held` and `include_held: true`.

Refused without changing anything: anyone not a platform admin (403), a missing or different
confirmation word, more than 10 ids, or any id that is not a live Drop Rate listing (422). Each product
the apply step changed or tried to change gets one `tcg.marketplace_audit_events` row per linked
inventory item (`SHOPIFY_LISTING_IMAGE_ENLARGED` or `SHOPIFY_LISTING_IMAGE_ENLARGE_FAILED`), recorded as
the founder; the stock-picture rows are audited by their own table trigger as before.

## One Piece SAMPLE findings (not fixed, for later)

- Bandai's English and Japanese card lists stamp "SAMPLE" across every card (600x838).
- CardTrader's One Piece pictures are the same stamped images: 135 of 137 live English printings were
  pixel copies of Bandai's (mean difference ≤1.6/255); the other 2 were different crops, still stamped.
- 22 further English printings (promos, reprints, cards with two or more parallels) have no exact single
  CardTrader match. Japanese has no clean source at all (CardTrader art is English; §9).
- Not tested: PokéWallet's free image endpoint (needs its key).

## Tests

`tests/test_listing_image_size.py`, `tests/test_listing_image_backfill.py`, `tests/test_stock_listing_image.py`.
