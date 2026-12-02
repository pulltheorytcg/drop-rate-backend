# eBay fees and cross-channel stock sync

Owner requirement (2 Dec 2026): if a card sells on one channel it comes off the
others, and we record where it sold and what the fees were.

## Where a card sold

`tcg.orders.source` is `EBAY`, `SHOPIFY` or `MANUAL`. The owner portal and
founder finance sale rows say "Sold on eBay" / "Sold on Shopify" and list the
sale price, postage paid by the buyer, eBay fee, payment fee, commission and
what the owner gets.

## eBay's fee (`backend/app/ebay_fees.py`)

- **Source:** `totalMarketplaceFee` on eBay's Sell Fulfillment `getOrder`
  ("the cumulative fees accrued for the order and deducted from the seller
  payout"). Returned under the `sell.fulfillment` scope the connection already
  has. One total per order.
- **Not available without a new consent:** the split into final value fee,
  fixed per-order fee and regulatory operating fee, and fees eBay bills
  separately (promoted listings, monthly listing fees). Those are in the Sell
  Finances API (`sell.finances` scope, and signed requests for UK sellers).
- **Ledger:** one `PLATFORM_FEE` row per sold line (negative, `PENDING`),
  same owner / order / order item as the sale, source key
  `ebay-fee:<eBay order id>:<eBay line item id>`. The order total is split by
  sale price with `finance.allocate_minor`.
- **Once only:** unique source key, per-order advisory lock, and the line's
  `order_item_reconciliations.fees_reconciled_at`. A founder's manual figure
  (`POST /api/v1/finance/ebay/orders/{id}/fees`) is never overwritten.
- **Fee not known yet** (missing, `0.00`, or payment pending): nothing is
  written; the hourly pass asks again. **Refunded, cancelled, non-GBP or
  mismatched orders:** left for a person.
- **Switch:** `TCG_EBAY_FEE_RECORDING_ENABLED` (default off). When on, the fee
  is recorded straight after the sale notification and by the hourly pass
  (`funds_release.run_funds_release_loop`, stage `EBAY_FEES`, last 120 days).
- **Backfill (platform admin):**
  - `GET /api/v1/finance/ebay/fees/backfill-report` - dry run; reads eBay,
    writes nothing, lists each eBay sale without a fee and what would be recorded.
  - `POST /api/v1/finance/ebay/fees/backfill-apply` with
    `{"confirm": "RECORD_EBAY_FEES", "order_ids": [...]}` - records the fee for
    the named orders only. Owner-approved step.
- Nothing here moves real money or changes anything on eBay.

## Stock sync

| Event | What happens | Code |
| --- | --- | --- |
| eBay sale | card `SOLD`, eBay and Shopify links `SOLD` in one transaction; then Shopify quantity set to zero and read back | `_record_ebay_order`, `tcg.record_shared_ebay_order`, `_zero_shopify_for_ebay_sale` |
| Shopify order created (unpaid) | card `RESERVED`; eBay offer withdrawn (`SHOPIFY_RESERVED`) | `process_shopify_webhook`, `sync_ebay_after_shopify_result`, `withdraw_ebay_for_inventory` |
| Shopify order paid | card `SOLD`; eBay offer withdrawn (`SHOPIFY_SOLD`) | same |
| Shopify order cancelled | card back to `APPROVED`; eBay offer re-published if still ready and the price still matches | `restore_ebay_after_shopify_release`, `tcg.ebay_restore_ready` |

The database change always commits first; the call to the other channel
follows. If that call fails the webhook is answered with an error (the sending
channel re-sends it, and the re-send repeats the same idempotent step), the
listing is flagged, and the founder gets an Action Required item (category
`CHANNEL`, `backend/app/channel_alerts.py`) that closes when the re-send
succeeds.

### Same card bought on both channels

The card row is locked and must be `APPROVED` to be sold, so only one sale is
ever recorded. The second buyer's order is refused: an eBay order answers 409
and raises `EBAY_ORDER_CONFLICT` (critical); a Shopify order answers 500 and
raises `SHOPIFY_ORDER_NOT_RECORDED`. A person must cancel and refund the
second order on its channel; nothing does that automatically.

The window is the time between the first sale and the other channel's listing
actually coming down: the webhook delay plus one remote call. It cannot be
closed completely while two marketplaces each take payment on their own.

## Tests

- `tests/ebay_fee_recording_postgres.py`, `tests/cross_channel_sync_postgres.py`
  (real PostgreSQL, fake eBay and Shopify; `.github/workflows/ebay-channel.yml`)
- `tests/test_ebay_fee_recording.py` (reading eBay's figure, defaults, worked examples)
