# Plan 30 package B: readable listings (12 Dec 2026)

Why: Google Merchant Center suspended the store for "Misrepresentation" on 3 Dec 2026. Every
product address was a code (`/products/drop-rate-inv-<hex>`), the page heading showed only the
card name, and descriptions ended in internal text (Inventory ID, media-policy sentence).

## What changed

- **Address** (`shopify_completeness.product_handle`): `name-number-set-language[-grade]-shortid`,
  e.g. `basil-hawkins-op07-029-prb02-one-piece-card-the-best-vol-2-japanese-0570a3`. The short id is
  the first 6 hex characters of the inventory code, so copies of one card never clash. Sealed items
  end `-sealed-<id>`. The old address is `legacy_product_handle(code)`.
- **Finding a listing** (`shopify_pipeline.find_remote_listing`): readable address, then the old
  address, then the link row's product id (a renamed product is not found by its old address in
  Admin search; Shopify search can also lag). The product's `drop_rate.inventory_id` is still checked
  before it is updated. An update whose address changes sends `redirectNewHandle: true`, so Shopify
  keeps a 301 from the old address.
- **Heading** (`product_title`): `Name Number [Finish] – Set – Language – Condition or Grade`
  ("Japanese", not "JP"; "Normal" finish left out). The live theme's H1 shows the text before the
  first ` · `; titles no longer contain one, so the H1 is the whole heading.
- **Description**: what the card is (rarity, set, series, game), a facts list (game, series, set,
  number, rarity, finish, language, condition in plain words) and a closing note. Graded cards: "one physical
  card: this exact copy, posted from the UK". Ungraded singles (since 30 Dec 2026): the picture may be
  the official reference picture, then "one physical card in the condition stated". No inventory id or policy text; the id stays in `drop_rate.inventory_id`.
  The promo/pre-release reference-image notes are kept.
- **Google condition**: metafield `mm-google-shopping.condition` = `new` only for factory-sealed
  products, `used` for every opened single and graded slab (Google: "used" = original packaging
  opened). Not part of `verify_remote_product` (that reads the `drop_rate` namespace only).
- **Copy groups** (`shopify_copy_groups`): `drop_rate.copy_handles` now lists each product's live
  handle (one Shopify lookup), because the theme's `all_products[handle]` does not follow redirects.

## Re-syncing live listings (founder routes, platform admin only)

1. `GET /api/v1/shopify/listing-resync/report?limit=50` (dry run; `resume_after` pages on).
2. `POST /api/v1/shopify/listing-resync/apply` with `{"confirm":"RESYNC_LISTING_TEXT","product_ids":[…≤25]}`.
   Writes title, description, SEO text, handle (+redirect) and Google condition, reads every field
   back, and stops at the first mismatch. Price, stock, media, tags, status and collections must read
   back unchanged. One audit row per linked item (`SHOPIFY_LISTING_TEXT_RESYNCED`).
3. `POST /api/v1/shopify/copy-groups/refresh` with `{"confirm":"REFRESH_COPY_GROUPS","catalogue_ids":[…≤20]}`
   for the `copy_group_catalogue_ids` each apply returns.

Description only (30 Dec 2026): `GET …/listing-resync/report?scope=description&limit=50` (pass the returned
`resume_after` as `after`), then `POST …/listing-resync/apply` with
`{"scope":"description","confirm":"RESYNC_LISTING_DESCRIPTION","product_ids":[…≤25]}`. Only `descriptionHtml` is
sent; every other field must read back unchanged. `facts_change: true` means more than the closing sentences
would change. `POOLING_NEEDS_CURRENT_DESCRIPTION` means the live text is one pooling still recognises, so it is
left alone. No copy-group refresh is needed. Audit action: `SHOPIFY_LISTING_DESCRIPTION_RESYNCED`.

Pooled listings take the address of the copy whose inventory id the product carries. A pooled product's
`drop_rate.inventory_id` holds the anchor copy's inventory UUID (single listings hold the INV code), so
the re-sync matches either (fix of 12 Dec: 19 pooled listings were skipped as `REMOTE_INVENTORY_ID_NOT_LINKED`).
