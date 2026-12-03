# Stock pictures whose Shopify file was gone (3 Dec 2026)

## What happened

A Pikachu (Base Set 58, English) copy was APPROVED and For sale, its old Shopify
listing ARCHIVED, and Sell was pressed on 3 Dec. Since #1232 the background
Shopify pass prepares the stock picture before it publishes. Both at Sell and
in the pass the log said only
`STOCK_IMAGE_PREPARE_FAILED ... type=ShopifyApiError`, and the publish was
refused (`REVIEW_OR_RETRY_REQUIRED`, 422: "exact storefront-allowed canonical
front image").

The card's only stock picture row (`tcg.media_assets`, CANONICAL_CARD,
APPROVED, rights VERIFIED, TCGdex `.../base1/58/high.webp`) had
`shopify_file_status = 'PROCESSING'` since 28 Sep 2026 and a stored Shopify file
id.

## The exact error

`stock_listing_image._stage` treats PROCESSING with a file id as "ask Shopify
how the file is doing" (`ShopifyAdminClient.get_file`). Read-only checks on
3 Dec:

- `node(id: "gid://shopify/MediaImage/58773330100571")` returns `null`: Shopify
  no longer has that file. A READY file from the same day on the same store
  returns normally, so it is the right store.
- `get_file` turns a `null` node into
  `ShopifyApiError("Shopify file could not be found")`.

So every Sell and every pass asked about a file that no longer exists, failed
with that message (logged only as the type), and never stored anything. The
picture stayed PROCESSING and the card could never go back on sale.

The source picture is fine (HTTP 200, `image/webp`). WebP is not the problem:
171 READY stock pictures come from `.webp` sources, and two of the stuck ones
are PNGs.

## Why it was never re-checked

- Nothing re-checks a PROCESSING or UPLOADED picture after the first few
  seconds of polling at Sell. All 5 stuck rows were created in one sync run on
  28 Sep (19:24 to 19:37 UTC); Shopify later dropped those files.
- When a picture is next needed, `_stage` only asks about the stored id; a
  "not found" answer raised instead of making the file again.
- A FAILED picture was final: `_stage` returned it as it was and never tried
  the approved source again, even when the failure was temporary (one row:
  "Media source returned HTTP 503 during Shopify ingestion", 28 Sep).
- The failure log carried only the exception type, and the Sell/sync
  transaction rolls back after a refused publish, so nothing durable said why.

## How many (production, read-only, 3 Dec)

Approved, rights-verified stock pictures (CANONICAL_CARD): 455 READY,
5 PROCESSING, 1 FAILED. All 6 non-ready file ids return `null` from Shopify.

| Card | Stored state | Listing |
| --- | --- | --- |
| Pikachu, Base Set (Unlimited) 58, EN | PROCESSING | ARCHIVED (the one that cannot list) |
| Eevee, Crimson Haze 078/066, JP | PROCESSING | PUBLISHED (PSA 10; slab photos) |
| Swinub, Battle Partners 106/100, JP | PROCESSING | PUBLISHED (PSA 10; slab photos) |
| Nico Robin OP01-017 (Premium Card Collection) | PROCESSING | PUBLISHED |
| Monkey.D.Luffy ST10-006 (3rd Anniversary) | PROCESSING | PUBLISHED |
| Krokorok, Phantasmal Flames 065/094, EN | FAILED (HTTP 503 at ingestion) | PUBLISHED |

The five published products each show a picture on Shopify already, so only
Pikachu is blocked today. The others would hit the same error the next time
their stock picture is prepared (a re-sale or relist of that printing).

## The fix

`backend/app/stock_listing_image.py`, `backend/app/shopify_client.py`,
`backend/app/shopify_pipeline.py`:

1. `get_file` raises `ShopifyFileNotFound` (a `ShopifyApiError`, status 404)
   when Shopify has no such file.
2. `_stage`: for a PROCESSING or UPLOADED picture whose file is gone, the file
   is created again from the same approved, rights-verified stock source (the
   row's own `public_source_url`, with the usual 500px enlargement attempt) and
   polled as usual. Logged as `STOCK_IMAGE_FILE_MISSING`.
3. `_stage`: a FAILED picture is made again from its source once the failure is
   more than an hour old (`FAILED_RETRY_AFTER`), logged as
   `STOCK_IMAGE_FAILED_FILE_RETRY`. A fresh failure is returned as before.
4. When Shopify reports FAILED, its own `fileErrors` (code and message) are
   saved in `media_assets.shopify_error` and logged
   (`STOCK_IMAGE_SHOPIFY_FILE_FAILED`); a READY or PROCESSING answer clears the
   column.
5. `STOCK_IMAGE_PREPARE_FAILED` now logs `detail=` with the error message (our
   own fixed wording or Shopify's user error, at most 300 characters), not only
   the type.
6. The founder media sync route (`POST /media-assets/{id}/sync`) makes a
   missing PROCESSING/UPLOADED file again in the same way
   (`SHOPIFY_MEDIA_FILE_MISSING`).

Unchanged rules: only approved, rights-verified stock pictures of the exact
printing and language; never a scan photo; rejected pictures stay rejected;
graded slabs are left alone; nothing is marked READY unless Shopify says READY;
any failure still returns FAILED/PREPARING and the publish refuses (fail
closed). No migration, no new column, no grant change (`shopify_error` was
already written by the same UPDATE).

Idempotent: once the new file is READY, later calls reuse it and do nothing.
A file Shopify is still processing is polled, never made twice. The pass retries
an INCOMPLETE item at most every 6 hours, and a failed picture at most once an
hour, so a broken source cannot flood Shopify Files.

Note: Sell and the background pass run picture preparation and publish in one
transaction. If the publish is still refused, the new file id is rolled back
and the next attempt creates another file (as for a brand-new picture). The
log line is the durable record of the reason.

## After deploy

Pikachu is still a candidate for the background pass (APPROVED, For sale,
ARCHIVED link, Sell pressed after it was archived). Its last attempt (14:05 UTC
on 3 Dec) was INCOMPLETE, so the pass tries again 6 hours later, or straight
away if Sell is pressed again. That attempt finds the file missing, makes it
again from the TCGdex picture (600x825, no enlargement needed), and publishes
once Shopify reports it READY within the Sell polling window (about 6 seconds).
If Shopify is slower, the answer is PREPARING and the next pass finishes it.

Tests: `tests/test_stock_listing_image.py` (missing file made again for
PROCESSING and UPLOADED, then idempotent; missing file that cannot be made again
fails closed and logs the real message; message logged for other Shopify errors;
a file still processing is not made twice; old FAILED retried, fresh FAILED not;
Shopify's failure reason saved on the row; graded slab untouched; client raises
`ShopifyFileNotFound` for a `null` node and asks for `fileErrors`).
