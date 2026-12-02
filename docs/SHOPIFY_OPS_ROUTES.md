# Running the SEO text re-sync and the small-picture fix from the web app

Two one-off jobs need production's database and Shopify credentials, which only
the Railway service has. Each is now also a pair of signed-in admin routes
(`backend/app/shopify_ops.py`) that run the same module code as the script:

| Job | Module | Script (still works) |
| --- | --- | --- |
| SEO title/description re-sync | `shopify_seo_resync.py` | `backend/scripts/resync_shopify_seo_text.py` ([docs](SHOPIFY_GOOGLE_SEO_TEXT.md)) |
| Enlarge small main pictures | `listing_image_backfill.py` | `backend/scripts/fix_small_listing_images.py` ([docs](SMALL_LISTING_IMAGES_20261202.md)) |

## Rules the routes keep

- Platform admin only. Anyone else gets 403 before anything runs.
- The two **report** routes write nothing anywhere: a read-only database
  snapshot and Shopify reads only.
- The two **apply** routes need the exact `confirm` word and a list of Shopify
  product ids from the report (SEO: up to 50; pictures: up to 10, no repeats).
  An id that is not a live Drop Rate listing refuses the whole request (422,
  nothing changed). Only the named products are touched.
- Time limit: no new product is started after 40 seconds. Anything not reached
  is listed in `not_reached_product_ids` and counted in `remaining`; call again.
  A product already started is always finished and read back.
- Each apply writes an audit row (`tcg.audit_events`, entity type
  `SHOPIFY_OPS_RUN`) **before** anything changes and one after with the
  outcome; both share `audit_run_id`. If the first row cannot be written the
  request fails with nothing changed.
- Nothing is scheduled. Title, handle, price, stock and publication are never
  changed (the modules read every product back to check).
- Running an apply twice changes nothing the second time (`UNCHANGED` /
  `ALREADY_OK`).

## Setting up (once per browser tab)

Sign in to Founder HQ, open the browser's developer console on that tab and
paste:

```js
const s = JSON.parse(sessionStorage.getItem("drop_rate_hub_session"));
const api = (path, body) => fetch(path, {
  method: body ? "POST" : "GET",
  headers: {Authorization: `Bearer ${s.access_token}`, "Content-Type": "application/json"},
  body: body ? JSON.stringify(body) : undefined,
}).then(async r => ({status: r.status, body: await r.json()}));
```

If a call answers 401 the session has expired: reload the page and paste again.

## 1. SEO text re-sync, in order

1. **Dry run** (first page, up to 25 products that would change):
   ```js
   r = await api("/api/v1/shopify/seo-resync/report?limit=25"); r
   ```
   Read `counts`, `results[].before` / `results[].after` and
   `would_change_product_ids`. `published_products` is the total. While
   `remaining` is above 0, carry on with
   `api("/api/v1/shopify/seo-resync/report?limit=25&after=" + encodeURIComponent(r.body.next_after))`
   (leave `after` out if `next_after` is null).
   `SKIPPED` rows (copies disagree, product not ACTIVE, SKU differs) are never
   written; they need a person.
2. **Small first apply** (one product from the report):
   ```js
   await api("/api/v1/shopify/seo-resync/apply",
     {confirm: "RESYNC_SEO_TEXT", product_ids: ["gid://shopify/Product/<id>"]})
   ```
   Expect `counts: {UPDATED: 1}`. Check the product in Shopify admin (Search
   engine listing) and that title, price and stock are as before.
3. **The rest**, 50 ids at a time from `would_change_product_ids`:
   ```js
   await api("/api/v1/shopify/seo-resync/apply",
     {confirm: "RESYNC_SEO_TEXT", product_ids: ids.slice(0, 50)})
   ```
   Repeat with the next 50, and again with any `not_reached_product_ids`.
   If `stopped` is `READ_BACK_MISMATCH` or `SHOPIFY_ERRORS_IN_A_ROW`, stop and
   look at the `MISMATCH` / `ERROR` row before sending more.
4. **Check**: run step 1 again; every product should be `UNCHANGED`.

## 2. Small listing pictures, in order

1. **Dry run**:
   ```js
   r = await api("/api/v1/shopify/small-images/report"); r
   ```
   Read `counts`, `sample`, `needs_attention`, `would_change_product_ids` and
   `ebay_listings_probably_showing_old_picture` (live eBay listings that were
   built from the old small picture; this job never calls eBay). While
   `remaining` is above 0, carry on with
   `api("/api/v1/shopify/small-images/report?after=" + encodeURIComponent(r.body.next_after))`.
   Collect `would_change_product_ids` from every page (about 25 products
   expected on 2 Dec; six pre-release pictures show as `HELD_FOR_CHECK`).
2. **Small first apply** (one product):
   ```js
   await api("/api/v1/shopify/small-images/apply",
     {confirm: "ENLARGE_SMALL_IMAGES", product_ids: ["gid://shopify/Product/<id>"], include_held: false})
   ```
   Expect `counts: {FIXED: 1}`. Look at the product in Shopify: one picture,
   500px or more on the short side, same card.
3. **The rest**, 10 ids at a time, `include_held: false`. Repeat with any
   `not_reached_product_ids`. A `FAILED` product is left as it was or can be
   re-sent; re-sending reuses a picture already made.
4. **Pre-release pictures**: only after a person has checked that each of the
   six held pictures shows the exact printing, send those ids with
   `include_held: true`.
5. **Check**: run step 1 again; fixed products show `ALREADY_OK`.
6. **eBay** (separate, owner-approved step, not done by these routes): see
   "eBay" in [SMALL_LISTING_IMAGES_20261202.md](SMALL_LISTING_IMAGES_20261202.md).

## Audit

```sql
select occurred_at, actor, action, entity_id as run_id, new_values
from tcg.audit_events
where entity_type = 'SHOPIFY_OPS_RUN'
order by occurred_at desc;
```

## Tests

`tests/test_shopify_ops_routes.py`: non-admin refused on all four routes,
wrong/missing confirm and over-limit refused, reports write nothing, apply
touches only the named products, unknown ids refused, audit failure stops
before Shopify, time budget and paging, second apply changes nothing, held
pictures need `include_held`. Fakes only; no live Shopify call.
