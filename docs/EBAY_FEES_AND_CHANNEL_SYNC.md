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
- **What the recorded fee includes:** whatever eBay puts in `totalMarketplaceFee`
  (final value fee on item + postage, fixed per-order fee, regulatory operating
  fee). **Not included:** promoted-listing (advertising) charges and monthly
  listing/insertion fees (billed separately by eBay, only in the Sell Finances
  API); currency-conversion fees (non-GBP orders are left for a person). The
  card's owner is not charged for those; Drop Rate pays them.
- **Hourly pass keeps moving** (`tcg.ebay_fee_checks`, migration
  `20261202170000_ebay_fee_checks.sql`): every check is remembered with its
  reason, the number of tries and the next try (1h, 2h, 4h, 8h, 16h, then every
  24h). Never-checked orders (new sales) are taken first, then the least
  recently checked. An order stops being tried after 20 tries while eBay has
  no fee, 4 tries when it needs a person (refunded, cancelled, unusual) or 12
  failed reads, and the founder gets one Action Required item
  (`EBAY_FEE_NOT_RECORDED`, category `CHANNEL`). Backfill apply by order id
  ignores the back-off. **Before the migration is applied** the pass takes the
  newest orders first (a new sale is always reached) and fees are not re-read.
- **Re-reading a recorded fee:** once a day for 30 days after it was recorded.
  A different eBay figure while no line of the order is released: an adjusting
  `PLATFORM_FEE` row per line (`ebay-fee-adjust:<order>:<line>:<n>`), the
  original row is never edited. After release: nothing written, founder alert
  `EBAY_FEE_CHANGED_AFTER_RELEASE`, re-reading stops. eBay shows a refund or
  cancellation: it is recorded (`ebay_refunds.py`, below); only if recording
  fails is the critical alert `EBAY_REFUND_NOT_RECORDED` raised (recording
  later closes it).
- **Refunds** (`ebay_fees.reverse_fee_after_refund`): when an eBay line is
  fully refunded (refunds at least the card's sale price) or the order is
  cancelled, the recorded fee is given back once (`ebay-fee-reversal:<order
  item>`, positive `PLATFORM_FEE`). If eBay's refunded order shows a lower fee,
  that is what eBay kept and only the rest is given back; otherwise it is
  given back in full and the founder is alerted (`EBAY_FEE_REVERSED_IN_FULL`).
  A part refund changes nothing and alerts the founder with the amounts
  (`EBAY_FEE_PARTIAL_REFUND`). Called by `refunds.py` (same bucket as the
  refund row it records, its existing rule) and by the daily re-read (PENDING
  before release, AVAILABLE after, the WP-C5 rule) through `ebay_refunds.py`.
- **eBay refunds and cancellations** (`backend/app/ebay_refunds.py`): read
  from getOrder (`orderPaymentStatus`, `cancelStatus.cancelState`,
  `paymentSummary.refunds[]` with `refundStatus`, `lineItems[].refunds[]`;
  the `sell.fulfillment` scope already held) and recorded for every card on
  the order, whoever owns it, from the order notification, the hourly fee pass
  and the daily re-read. Same conventions as `refunds.py` and the Shopify
  refund webhook: `refund_events` + `REFUND` (`refund:<item>:<reference>`; the
  commission trigger gives commission back), `SHIPPING_REFUND` for postage
  (`ebay-shipping-refund:<item>:<reference>`), order status, fee reversal.
  Before release the refund comes off PENDING (the line releases only what is
  left); after release off AVAILABLE, with `SELLER_BALANCE_NEGATIVE` if the
  owner then owes money. A cancelled card never posted goes to INSPECTION.
  - Full refund or cancellation: every line in full (`ebay:<order>:full`).
  - eBay names the line: that line, up to eBay's total for it
    (`ebay:<order>:<line>:to:<total>`).
  - One-card order: the order-level refund belongs to that card
    (`ebay:<order>:order:to:<total>`).
  - Several cards and no line detail, an unreadable amount, or a refund eBay
    is still processing: nothing guessed; critical `EBAY_REFUND_NEEDS_REVIEW`,
    written in the same transaction. While it (or `EBAY_REFUND_NOT_RECORDED`)
    is open the order is not released and no owner on it is paid out
    automatically. The founder puts the refund against a card with
    `POST /api/v1/finance/ebay/refunds/record-for-card`; the alert closes by
    itself once Drop Rate's refunds add up to eBay's.
  - Every amount is eBay's running total minus what is already recorded for
    the line (any route), so a replay or two passes at once write once.
  - A `refunds.py` refund event above the card's sale price is postage
    (that route takes card + postage in one amount) and counts against
    postage, so eBay's later full refund does not refund postage again; and
    `refunds.py` no longer lets postage already refunded as `SHIPPING_REFUND`
    be refunded again.
  - If Drop Rate has recorded more for the order than eBay shows (for example
    the founder put a refund on card A and eBay later names card B), nothing
    more is written and `EBAY_REFUND_NEEDS_REVIEW` opens.
  - eBay documents `paymentSummary.refunds` (OrderRefund) as not including
    line-item refunds, yet one refund can show in both. When the order and
    line totals are both non-zero and differ, the lines eBay named are
    recorded and the order is held for the founder (both totals in the
    alert).
  - Every line's release lock is taken before anything is decided, so a hold
    that writes no rows still waits for a release already running.
  - Refund watch (`watch_ebay_refunds`, in the hourly eBay stage): every eBay
    order not fully refunded is read about once a day (one 24th per hour)
    while a line is unreleased (orders under 180 days old) or was released in
    the last 90 days, independent of the 30-day fee re-read. 90 days after
    release (97 after delivery) covers eBay's Money Back Guarantee (30 days
    after delivery, or the seller's return period if longer, up to 60) plus
    return postage and an eBay case.
  - eBay's fee is recorded on a part-refunded order too (eBay's figure as it
    stands); the fee pass records the fee before the refund.
- **Release:** a seller's eBay line has its postage confirmed automatically as
  nil, the same owner rule as Shopify (Drop Rate pays the label; nothing is
  deducted from the seller; `sale_reconciliation.py`). Once its fee is
  recorded and it is delivered, `funds_release.py` releases it after 7 days.
  The founder's own eBay lines keep the manual routes, as on Shopify.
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
- `tests/ebay_fee_followups_postgres.py` (stuck orders, refunds, changed fees,
  automatic release; real PostgreSQL)
- `tests/ebay_refunds_postgres.py` (eBay refunds for seller and founder lines,
  release and payout hold; real PostgreSQL) and `tests/test_ebay_refunds.py`
- `tests/test_ebay_fee_recording.py` (reading eBay's figure, defaults, worked examples)
- `tests/test_ebay_channel_schema_drift.py` (the PostgreSQL tests' schema
  matches the production snapshot and the migrations)

## Discounts on eBay (multi-buy, coupon, sale)

eBay keeps `lineItemCost` and `deliveryCost` at the price before a discount. A sale is
recorded at `discountedLineItemCost` when eBay sends it, and postage has `deliveryDiscount`
taken off. Commission follows the recorded price, and postage and eBay's fee are shared
over the order by the price paid.

Do not run "get one free" offers on Drop Rate listings: the ledger refuses a card sold for
£0.00, so that order fails, raises an alert and is not recorded.

## An order that also holds items listed on eBay by hand

Not every listing in the eBay shop was made by Drop Rate. A buyer can put both
kinds in one order, so each eBay order line is sorted first
(`ebay_sales._split_managed_ebay_lines`):

- **Drop Rate's:** its listing number or SKU has ever been linked in
  `tcg.ebay_inventory_links`, whatever the state now. Recorded exactly as
  before, so a double sale, a listing number we do not hold, or more than one
  of a single physical card is still refused and alerted.
- **Listed by hand:** any other line. Nothing is recorded for it. The founder
  gets one `EBAY_UNMANAGED_ORDER_LINES` item per order naming what it was.
- **Nothing of Drop Rate's on the order:** no sale is recorded, the
  notification is accepted, and the same item is raised.

Money on a mixed order. Only the recorded cards' part is used:

- **Postage and eBay's fee** are shared by price over every line on the order.
  If the fee cannot be shared (a line or price is unreadable), it is left for a
  person. The founder's manual fee route takes the figure it is given, so enter
  only the recorded cards' part there.
- **A refund eBay puts against a by-hand line** is ignored.
- **A refund eBay does not place** is never assumed to be the recorded card's.
  It opens `EBAY_REFUND_NEEDS_REVIEW`, which holds the money. Put it against the
  card if it was the card's; dismiss the item if it was not. A dismissal stands
  until eBay's refund figures change.

The read-only shipping fulfilment preview still reports
`REMOTE_LOCAL_ORDER_LINES_MISMATCH` for a mixed order. It sends nothing to eBay.

A database refusal while recording an order now marks the notification FAILED
and raises `EBAY_ORDER_NOT_RECORDED`; before, it left no alert.
