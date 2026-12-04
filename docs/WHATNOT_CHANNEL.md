# Whatnot sales channel

> **4 December 2026: Whatnot is connected through Whatnot's own Shopify sales-channel app**
> (<https://apps.shopify.com/whatnot>), not the API channel below, which stays in the code,
> switched off, as a fallback. Those sales arrive as Shopify orders; see
> `backend/app/whatnot_shopify_channel.py` for how they are recognised (`tcg.sales_channel_identifiers`),
> how their money waits for Whatnot's fee, and the founder routes. To recognise them: when the first
> Whatnot order arrives, read its `app_id` / `source_name` from
> `GET /api/v1/founder/whatnot-shopify/recent-origins` (or the `SHOPIFY_ORDER_ORIGIN` log line) and add it with
> `POST /api/v1/founder/whatnot-shopify/identifiers`.

Status: **built, switched off, not proven against the real Whatnot API.** The migration
`20261204120000_whatnot_channel_v1.sql` is a file only and has not been applied.

Code: `backend/app/whatnot_client.py` (HTTP), `whatnot_sales.py` (publish, shared stock,
orders, webhook, reconciliation), `whatnot_fees.py` (fees). Tests: `tests/test_whatnot_channel.py`,
`tests/whatnot_channel_postgres.py`, `tests/whatnot_fake.py`.

## 1. What Whatnot's documentation says

Read on 3 and 4 December 2026 from <https://developers.whatnot.com> (the "Seller API", REST v2).
Every request the client sends carries a comment naming the page it came from, and
`tests/test_whatnot_channel.py` fails if the client calls an operation that is not in the list below.

| Subject | What the documentation says | Page |
|---|---|---|
| Base URL | `https://api.whatnot.com/seller-api/rest/v2`. **No sandbox or test environment is documented.** | [introduction](https://developers.whatnot.com/getting-started/introduction) |
| Credential | A personal access token the seller creates in Seller Hub. It starts `wn_pat_tk_` and is sent as `Authorization: Bearer`. The seller chooses its expiry (7, 30, 60 or 90 days, a custom date, or none). There is no refresh: an expired token is replaced by hand. | [authentication](https://developers.whatnot.com/getting-started/authentication) |
| Scopes | Chosen when the token is created: `read:inventory`, `write:inventory`, `read:merchandising`, `write:merchandising`, `read:orders`, `write:orders`, `read:shipments`, `write:shipments`, `read:reports`, `write:reports`, `read:customers`. | same |
| Rate limit | 10 requests a second for each seller and app. Over it: HTTP 429 with `Retry-After`. | [rate limits](https://developers.whatnot.com/getting-started/rate-limits) |
| Errors | RFC 9457 problem documents (`type`, `status`, `detail`). Every response has a request id. | [errors](https://developers.whatnot.com/errors), [request ids](https://developers.whatnot.com/request-ids) |
| Account | `GET /users/me` gives the seller id, `seller_currency` and `country_code`. | [users/me](https://developers.whatnot.com/api-reference/tag/users/get/users/me) |
| Products | `POST /products`, `GET /products`, `GET /products/{id}`, `PATCH /products/{id}`. A product has a title, description, taxonomy category, image URLs, our own `external_id` and a shipping dimension profile. **There is no lookup by `external_id` or SKU**: the only way to find one is to page through `GET /products`. | [create](https://developers.whatnot.com/api-reference/tag/products/post/products), [list](https://developers.whatnot.com/api-reference/tag/products/get/products), [get](https://developers.whatnot.com/api-reference/tag/products/get/products/product_id), [update](https://developers.whatnot.com/api-reference/tag/products/patch/products/product_id) |
| Variants | A new product has one variant. `GET` and `PATCH /products/{id}/variants` read and set its SKU and price. | [list](https://developers.whatnot.com/api-reference/tag/products/get/products/product_id/variants), [update](https://developers.whatnot.com/api-reference/tag/products/patch/products/product_id/variants) |
| Stock | `POST /inventory/set` sets a variant's available quantity; it takes an `idempotency_key`. | [inventory/set](https://developers.whatnot.com/api-reference/tag/inventory/post/inventory/set) |
| On sale | `POST /merchandising/products/{id}` puts a product on the seller's shop as buy-it-now; `GET` reads it back. | [set](https://developers.whatnot.com/api-reference/tag/merchandising/post/merchandising/products/product_id), [read](https://developers.whatnot.com/api-reference/tag/merchandising/get/merchandising/products/product_id) |
| Categories | Fixed taxonomy ids. Used here: Pokémon, Yu-Gi-Oh!, Magic, Dragon Ball, Digimon, One Piece, Lorcana. | [taxonomy](https://developers.whatnot.com/taxonomy) |
| Orders | `GET /orders` (newest first, 50 a page), `GET /orders/{id}`, `GET /orders/{id}/items`. Status is `pending`, `pending_fulfillment`, `completed`, `cancelled` or `failed`. An item carries the product id, variant id, our `external_id` and SKU, quantity and unit price. **An order has no fee field.** | [list](https://developers.whatnot.com/api-reference/tag/orders/get/orders), [get](https://developers.whatnot.com/api-reference/tag/orders/get/orders/order_id), [items](https://developers.whatnot.com/api-reference/tag/orders/get/orders/order_id/items) |
| Fees | Only in the `seller_financial_report`: ask for it with `POST /reports`, poll `GET /reports/{id}`, download a CSV. Its `ORDER_EARNINGS` rows have `commission_fee`, `commission_tax`, `processing_fee` and `processing_fee_tax` for each order and SKU. The report can be up to a day behind. | [reports](https://developers.whatnot.com/reports), [create](https://developers.whatnot.com/api-reference/tag/reports-and-statements/post/reports), [get](https://developers.whatnot.com/api-reference/tag/reports-and-statements/get/reports/report_id) |
| Shipping | `GET /shipping/dimension_profiles` lists the seller's parcel profiles; a product must name one. Label generation and tracking operations exist. | [dimension profiles](https://developers.whatnot.com/api-reference/tag/shipping/get/shipping/dimension_profiles) |
| Webhooks | The [Standard Webhooks](https://www.standardwebhooks.com) scheme: headers `webhook-id`, `webhook-timestamp`, `webhook-signature`; HMAC-SHA256 of `id.timestamp.body` with a secret that starts `wn_wh_`; five-minute tolerance. Topics used here: `orders.created`, `orders.updated`. Delivery is at least once and Whatnot waits five seconds for an answer. **The address and topics are set in Seller Hub only; there is no API to register them.** | [webhooks](https://developers.whatnot.com/getting-started/webhooks) |

### What the documentation does not say

These are stated plainly because nothing here could be tested against Whatnot itself.

- **No sandbox.** The first real call will be against the live seller account.
- **No fee on the order.** Fees come a day late from the report, so a Whatnot sale waits for its fee before funds are released.
- **The sign of the fee columns** (positive or negative) is not stated. The code takes the size of each figure and refuses a row that does not match the recorded sale exactly.
- **Whether the report's price columns equal the order's unit price** for a UK seller (VAT inclusive) is not stated. If they differ, no fee is written and the founder is alerted.
- **The host of the report download link** is not stated. The API token is never sent to it.
- **What `pending` means in time.** An order is recorded as a sale only at `pending_fulfillment` or `completed`.
- **Refund and return data** on an order beyond the `cancelled` status.
- **Anything specific to UK sellers** beyond `seller_currency`, `country_code` and `price_includes_tax` on an order item. UK carriers and label behaviour are not described.
- **Retry schedule for webhooks** and whether a missed webhook is ever sent again after the retries end.

## 2. What was built

### Publishing (`TCG_WHATNOT_PUBLISH_ENABLED`, default off)

- One approved, for-sale card becomes one Whatnot product at quantity 1. Identical copies are not pooled.
- The product's `external_id` and the variant's SKU are both the card's inventory code, the same exact link Shopify and eBay use.
- Raw Near Mint cards only. Graded cards are refused: a slab needs its own front and back photos, and this channel sends stock artwork only.
- Stock artwork only (`CANONICAL_CARD` media already hosted on Shopify's CDN), chosen by the existing `media_resolver`. A scan or seller photo is never sent. No stock picture means no listing.
- Founder only: `POST /api/v1/whatnot/listings/{inventory_id}` with the card's current version. One card per call; there is no bulk publish.
- Order of calls: create product, set SKU and price, set quantity 1, put on sale, then read all of it back. Anything that does not read back exactly is treated as a failure.
- Idempotent: a repeat finds the existing link and does nothing. A retry after a failure reuses the product already created (found by paging `GET /products` for the exact SKU; more than one match is refused).
- Fail closed: a stale version is refused before any call; the wrong owner gets a 404; if the card changes while it is being published, or any step fails, the quantity is set back to zero and the link is marked `ERROR`.
- Publishing also needs the stock switch on, so a card can never be listed where a sale elsewhere could not take it down.

### Shared stock (`TCG_WHATNOT_SELLER_SYNC_ENABLED`, default off)

- A card sold on Shopify or eBay, held by an unpaid Shopify order, moved to the personal collection or otherwise no longer for sale has its Whatnot quantity set to zero and read back.
- A held Shopify order that is cancelled puts the Whatnot listing back, only at the unchanged price.
- A Whatnot sale zeroes Shopify and withdraws eBay through the functions eBay sales already use (`_zero_shopify_for_ebay_sale`, `withdraw_ebay_for_inventory`). There is no second path.
- Safety net: every reconciliation pass (five minutes) takes down any Whatnot listing whose card is no longer for sale (`tcg.whatnot_links_needing_withdrawal`). A take-down that failed is retried there and its alert is closed when it goes through.
- With the switch off there is no Whatnot call and no query of the Whatnot tables, so the code is safe to deploy before the migration is applied (CI proves this).

### Orders

- `POST /api/v1/whatnot/webhooks`. The signature is checked on the raw body before anything is stored. Missing header, wrong secret, altered body or a timestamp outside five minutes: HTTP 401, nothing stored, nothing called. An unset secret also means 401.
- Idempotent on Whatnot's `webhook-id` (`tcg.whatnot_webhook_events`). The same id with a different body is refused.
- The webhook is only a prompt. The order and its items are fetched again from Whatnot before anything is recorded.
- The owner comes from the inventory link matched on product id, variant id and exact SKU. A title is never read.
- `tcg.record_whatnot_order` writes Order, Order item, Inventory id, Owner, commission and net proceeds in one transaction, as `tcg.record_ebay_order` does, with source `WHATNOT`.
- Refused, with an action-required item for the founder and nothing recorded: a card already sold elsewhere (the late webhook case; it is never sold twice), quantity above one, a currency other than GBP, a product Drop Rate does not manage, an unknown status.
- An order cancelled on Whatnot after it was recorded raises a critical alert and holds release and payout. Nothing is undone automatically.
- Reconciliation poll every five minutes: retries stored events and reads the newest 100 orders to catch a missed webhook.
- Posting, delivery and funds release use the existing flow. Postage is confirmed as nil, as for eBay.

### Fees (`TCG_WHATNOT_FEE_RECORDING_ENABLED`, default off)

- Read from Whatnot's financial report and matched by order id and exact SKU.
- Written once per order item as `PLATFORM_FEE` (key `whatnot-fee:<order>:<item>`).
- Nothing is written, and the founder is alerted, when the row is not GBP, not exactly one card, used a seller coupon, or its price is not the recorded sale price.
- Funds for a Whatnot sale are not released until its fee is confirmed.

### Seller's channel list

`GET /api/v1/owner/channels` now reports Whatnot's `connection_status` as `NOT_CONNECTED`,
`PUBLISHING_OFF` or `CONNECTED`. Only yes/no facts leave the server.

Front-end change still needed (not made here): `backend/app/static/owner-inventory.js` and
`owner.html` show fixed "not connected" wording for Whatnot. They should read
`connection_status` from the channels answer instead.

## 3. Not built

- Buying postage labels through Whatnot and sending tracking back to Whatnot.
- Automatic refunds and returns. The existing manual refund route works for a Whatnot order.
- Graded cards, sealed products and pooled quantities.
- Live-show listings and auctions: buy-it-now on the shop only.
- Registering the webhook: Whatnot only allows that in Seller Hub.

## 4. Decisions the owner should confirm

- No postage income is recorded for a Whatnot order (Whatnot handles postage itself).
- Delivery is assumed five days after posting, as for eBay.
- An order for something Drop Rate does not manage (for example an item sold in a live show) raises a founder alert each time.
- The Whatnot price is the store price plus `TCG_WHATNOT_PRICE_MARKUP_BPS` (default none).

## 5. Railway variables (names only)

| Name | What it is |
|---|---|
| `TCG_WHATNOT_API_TOKEN` | The personal access token from Seller Hub |
| `TCG_WHATNOT_WEBHOOK_SECRET` | The webhook signing secret from Seller Hub |
| `TCG_WHATNOT_SELLER_ID` | The account's seller id; a webhook for any other seller is refused |
| `TCG_WHATNOT_DIMENSION_PROFILE_ID` | The parcel profile used for a single card |
| `TCG_WHATNOT_SELLER_SYNC_ENABLED` | Shared stock, orders and reconciliation |
| `TCG_WHATNOT_PUBLISH_ENABLED` | Publishing |
| `TCG_WHATNOT_FEE_RECORDING_ENABLED` | Fee recording |
| `TCG_WHATNOT_PRICE_MARKUP_BPS` | Optional price uplift for Whatnot |

Token scopes needed: `read:inventory`, `write:inventory`, `read:merchandising`,
`write:merchandising`, `read:orders`; for fees also `read:reports` and `write:reports`.

## 6. Switching on, in order

1. Apply migration `20261204120000_whatnot_channel_v1.sql`.
2. Create the token in Seller Hub with the scopes above. Set `TCG_WHATNOT_API_TOKEN`, `TCG_WHATNOT_SELLER_ID` and `TCG_WHATNOT_DIMENSION_PROFILE_ID`.
3. In Seller Hub add the webhook address `https://<backend host>/api/v1/whatnot/webhooks` for `orders.created` and `orders.updated`. Set `TCG_WHATNOT_WEBHOOK_SECRET`.
4. Set `TCG_WHATNOT_SELLER_SYNC_ENABLED` to true. Open `GET /api/v1/whatnot/seller-status`: the currency must be GBP, the seller id must match and the parcel profile must be found.
5. Set `TCG_WHATNOT_PUBLISH_ENABLED` to true. Publish one low-value card and check it on Whatnot: title, price, picture, quantity 1.
6. End that listing from Drop Rate and check Whatnot shows quantity 0. Publish it again, buy it or sell a test card, and check the order, the owner, and that Shopify and eBay came down.
7. A day later download the financial report by hand, compare one row with the recorded sale, then set `TCG_WHATNOT_FEE_RECORDING_ENABLED` to true.

To stop everything at once, set `TCG_WHATNOT_SELLER_SYNC_ENABLED` to false. Listings already on
Whatnot then stay as they are and must be taken down in Seller Hub.

## 7. Not proven against the real API

Everything was tested against a fake built from the documentation. Not proven: that the token
and scopes work as read; the real shape of every response; that the webhook signature matches
Whatnot's real deliveries; the fee columns' signs and prices; rate limiting in practice; the
report download; how fast a Whatnot sale reaches Drop Rate (the gap in which the same card could
also sell elsewhere is closed by the late-order refusal and alert, not prevented).


## Listings reach Whatnot's Shopify sales channel (4 Dec 2026)

The owner connected Whatnot's Shopify app (account droprate). Shopify then has a publication "Channel Catalog 355266855259 for Whatnot", holding the products that existed at install. `autoPublish` is false, so new products are not added by the app.

- **Setting:** `TCG_SHOPIFY_WHATNOT_PUBLICATION_ID=gid://shopify/Publication/355266855259`. Unset means the publisher behaves exactly as before.
- **When a card is listed:** after the shop publication succeeds, the publisher puts the product on the Whatnot publication too. This also covers a relisted card on a shared listing and a copy joining a shared listing. The step is idempotent and reads the state back.
- **If that step fails:** it never fails or undoes the Shopify listing. The result carries our reason code, the failure is logged as `WHATNOT_PUBLICATION_FAILED`, and a founder Action Required item is raised (CHANNEL, `WHATNOT_PUBLICATION_FAILED`). The item closes when a later run succeeds.
- **Stop selling and sold:** the product is set to Draft or Archived, which takes it off every channel, Whatnot included. The shop publication is handled the same way.
- **Catching up existing listings (founder, platform admin):**
  - **Dry run:** `GET /api/v1/founder/shopify/whatnot-channel/report?limit=50` lists live products (ACTIVE and on the shop) missing from the Whatnot publication. It changes nothing.
  - **Apply:** `POST /api/v1/founder/shopify/whatnot-channel/apply` with `{"confirm": "PUBLISH_TO_WHATNOT", "product_ids": [... at most 50 ...]}` adds only the named products. Each is re-checked first: still ACTIVE, on the shop, and not already on Whatnot. Each is then read back. There is a 45-second budget per call.
- **Never changed:** product details, price and stock.
