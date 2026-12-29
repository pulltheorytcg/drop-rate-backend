# eBay shop: categories and branding (29 Dec 2026; switch off)

Owner request (29 Dec): the eBay shop subscription is paid for; "make it look like a shop. Sort out
the categories and where each card should go"; "we need our logo/branding on the featured shop".

## What is built

`backend/app/ebay_shop_categories.py`, behind `TCG_EBAY_SHOP_CATEGORIES_ENABLED` (default off; off =
publishing, repricing and reconnecting behave exactly as before).

**Layout** (eBay allows three levels, 35 characters a name):

| Category | Sub-categories | Live listings that go there (read only, 29 Dec) |
| --- | --- | ---: |
| Pokémon | English, Japanese | 92 + 1 |
| One Piece | English, Japanese | 74 + 80 |
| Dragon Ball | none | 5 |
| Graded Cards | none | 0 |

**Where a card goes** is decided by the backend from the card's own record: game, language, and
whether it is graded. A graded card is listed under its game and under Graded Cards (eBay allows a
listing two shop categories). A card the layout does not cover (another game, another language, a
sealed product) is not filed and is reported; it is never put in a nearest category. Titles are
never read.

**Three steps, all platform-admin only:**

| Call | What it does |
| --- | --- |
| `GET /api/v1/ebay/shop-categories` | Read only. The layout and what the shop has of it. |
| `POST /api/v1/ebay/shop-categories/setup` `{"dry_run": true}` | Adds the layout's missing categories. Dry run by default. Never renames, moves or deletes a category. Safe to run again. |
| `POST /api/v1/ebay/shop-categories/file-listings` `{"dry_run": true, "limit": 25, "offset": 0}` | Files live listings in batches of up to 50. Dry run by default: reads our records and the shop's category tree, changes nothing, returns the count per category and the cards not covered. |

A real `file-listings` run re-reads each offer from eBay, sends it back unchanged apart from its
shop categories, and reads it back: the listing must still be live with the same price and
quantity. Each filed listing gets an `EBAY_SHOP_CATEGORY_SET` row in `tcg.marketplace_audit_events`
(old and new categories). A listing already filed is left alone. Follow `next_offset` until it is
null.

**New listings** are filed when published, once the switch is on, eBay is reconnected and the
category exists on the shop. If any of those is not true, or eBay cannot be read, the listing is
published without a shop category, as today. Repricing keeps a listing's category (it sends back
every field eBay returned).

## eBay's rules this follows

- Stores API, `https://api.ebay.com/sell/stores/v1/store/categories` (read, add) and
  `/store/tasks/{id}`; scope `https://api.ebay.com/oauth/api_scope/sell.stores`.
- eBay adds a category in the background and refuses another change while one is pending. Each
  category is therefore added one at a time and read back before the next (up to 30 seconds each).
- A listing names its shop categories in the Inventory API offer field `storeCategoryNames`, as
  full paths (`/Pokémon/English`).

## To switch on (owner steps, in order)

1. Set `TCG_EBAY_SHOP_CATEGORIES_ENABLED=true` in Railway and deploy.
2. **Reconnect eBay once** from Founder HQ. The consent screen now also asks for the shop
   permission. The stored connection does not hold it, and eBay refuses a token refresh that names
   a permission the seller never granted, so the old connection is never asked for it and keeps
   working until the reconnect.
3. Run `setup` as a dry run, then for real.
4. Run `file-listings` as a dry run, check the counts, then for real in batches.

If eBay's consent page refuses the reconnect (the eBay application may not be allowed the shop
scope), set the switch back to off and reconnect as before; nothing stored is changed by a refused
consent.

## Branding (owner uploads in eBay Seller Hub)

eBay accepts a shop's logo, billboard and description only through Seller Hub: Seller Hub → Store →
Edit store. The public APIs do not write them. Files are in `docs/ebay-shop-branding/`, made from
the existing Drop Rate logo (`backend/app/static/brand-assets/`), at eBay's stated sizes:

| File | Use | eBay's size |
| --- | --- | --- |
| `ebay-shop-logo-600.png` (or `-300`) | Store logo | 300 × 300 |
| `ebay-shop-billboard-1280x290.png` | Billboard (main image) | 1280 × 290, under 12 MB |

Shop description (eBay allows 1,000 characters):

> Drop Rate is a UK trading card shop selling single cards from Pokémon, One Piece and Dragon Ball,
> in English and Japanese. Every card is listed with its set, card number and condition. Browse by
> game and language using the shop categories.

Also in Seller Hub, by hand: featured listings and featured categories (each featured category
takes a 300 × 300 picture; none made here, since they would need game artwork we hold no rights
to use as shop decoration).

## Tests

`tests/test_ebay_shop_categories.py` (26): where a card goes; uncovered cards; graded; eBay's
limits; bad tree data; dry run; parents first, one change at a time; retry; existing categories
kept; failed and unconfirmed eBay task; provider failure; publish gate (switch, scope, category on
shop, eBay down, bad data); tree cache; filing keeps every other field; second run changes nothing;
sold, ended and uncovered listings skipped; one failure does not stop the rest; price changed on
read-back is an error; batches by offset; refused when off or not reconnected; unreadable tree
stops before any listing; scopes on refresh, consent and reconnect fallback.

## Not done

- Not deployed; variable not set; eBay not reconnected. **No call has been made to eBay's Stores
  API**, so field names and behaviour are from eBay's documentation, not observed.
- Whether the eBay application is allowed the `sell.stores` scope is unknown until the reconnect.
- No button in Founder HQ: the three calls are made directly.
- Creating the categories is logged (`EBAY_SHOP_CATEGORIES_CREATED`), not written to the audit
  table, whose entity types are listing-level only. No schema change.
- No per-set categories (One Piece spans 34 sets on eBay today, most with a few cards). Football and
  comics get a category when the first one is listed on eBay.
