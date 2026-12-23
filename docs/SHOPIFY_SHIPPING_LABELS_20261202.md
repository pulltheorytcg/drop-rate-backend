# Postage labels in the app (Shopify Shipping) - built, switched OFF

Owner decision 2 Dec 2026: build automatic labels with a "Print label" button. This replaces option b
(Drop Rate buys each label by hand in Shopify admin) once it is switched on. Until then nothing changes.

## What a seller sees

On a sold card they post themselves (Seller Hub, Sales, To prepare), one state at a time:

| State | What it means |
|---|---|
| **Get label** | One tap. The app buys the right Royal Mail label. Drop Rate pays. |
| **Getting label…** | Shopify is making it (a few seconds). The page checks by itself. |
| **Print label** | Opens the label. Printing again never buys again. |
| **Problem** | A plain reason and what to do next. "Mark as posted" still works. |

In the "to ship" API this state is the `shopify_label` key, sent only for Shopify lines and only while the
switch is on. The `label` key on the same item belongs to eBay uploaded labels (`order_labels.py`, table
`tcg.order_item_labels`): `null` for Shopify lines, the uploaded label for eBay lines. With the switch off the
response is exactly `main`'s (pinned in `tests/test_to_ship_label_coexistence.py`).

The first time, the seller is asked once for the address they post from (UK only). It is printed on the label
as the return address. Only that seller and Drop Rate can read it, and it is never written to logs or audit rows.

Founders get the same button for cards Drop Rate posts, under Founder HQ, Postage labels, with every label
bought and its cost.

## What Shopify's API does and does not offer (schema checked 2 Dec 2026)

- `shippingLabelPurchase` buys one label for one fulfilment order, asynchronously. Needs Admin API 2026-07+,
  `write_orders` and `write_merchant_managed_fulfillment_orders`, and the store must have accepted the
  Shopify Shipping terms. FedEx is not supported.
- **No rates or prices can be read before buying, and the bought label carries no price.** The app therefore
  asks for one exact carrier and service code. If Shopify does not offer it, Shopify refuses
  (`RATES_NOT_FOUND`) and nothing else is bought. The real charge is typed in by the founder from the Shopify bill.
  So **no per-label price limit can be enforced**: the per-service amount is an *estimate* (see Settings), and the
  hard limits are the daily label count and daily spend caps.
- **There is no API to void a label.** The founder voids in Shopify admin and records it in the app; the app
  reverses the cost only when Shopify shows the label itself voided (fulfilment display status `LABEL_VOIDED`).
  A fulfilment that was only cancelled does not count: its label is still paid for.
- Shopify's carrier and service codes for Royal Mail cannot be listed through the API. They are settings and
  stay empty (labels refused) until the owner confirms the real values.

## How a second purchase is made impossible

`tcg.shipping_label_purchases` (migration `20261202190000_shipping_label_purchases.sql`) holds one row per attempt:
`RESERVED → SUBMITTED → PURCHASED`, or `FAILED`, `UNKNOWN`, `VOIDED`. The row is committed as RESERVED before
Shopify is asked. The database allows one live row per Shopify fulfilment order and one per order + owner + who
posts, so a second tap, a retry or a second server finds the first row. A timeout or unclear answer becomes
UNKNOWN, which stays live: it is resolved by reading Shopify (the purchase result, or the label on the order's
fulfilment), or by the founder choosing "Not bought" after checking Shopify admin. It is never resolved by buying again.
"Not bought" itself reads Shopify first (the purchase result by id when the app has it, then every label on the
order's fulfilments): it only closes the attempt when Shopify shows no live label on those cards. If Shopify has
the parcel's label it is kept as bought (Get label stays locked); if Shopify shows a label the app cannot match,
or Shopify cannot be read, nothing changes. Shopify's purchase id is stored on the attempt whatever state it is in,
so a late answer is still resolved by that id. A row left RESERVED by a restart becomes UNKNOWN after 2 minutes
and is then resolved the same way, by reading Shopify.

## Rules

- Service: only from `posting_rules.required_service` (Tracked; Special Delivery when any card in the parcel sold
  for more than £75).
- Parcel: the seller's cards on one order that the same party posts. Weight and size from the shipping profile.
  Package type is always `ENVELOPE`: the shipping profile has no package-type field (only weight, size and an
  optional Shopify package id), so the app assumes a card mailer or padded envelope. Confirm on the first label.
  One graded slab, or up to 4 raw cards, per parcel; anything else needs weighing and goes by hand.
- Refused with a plain reason: refunded, cancelled or part-refunded orders; cards not sold or already posted;
  cards Drop Rate posts (for a seller); no posting address; service not set up; outside the UK; eBay orders.
- Cards from more than one sender on one order: refused unless `TCG_SHOPIFY_LABEL_SPLIT_ENABLED=true`, in which
  case the sender's lines are first moved to their own fulfilment order with `fulfillmentOrderSplit`, and the
  result is read back before anything is bought. Two pooled copies of one listing from different sellers that
  Shopify has already split one and one are refused (the app cannot tell which is whose).
- Money: the label cost is Drop Rate's. It is recorded once per label in `tcg.shipping_label_cost_entries`
  (founder only, append-only) and reversed only when Shopify shows the label voided. Nothing is written to the
  sellers' ledger.
- Printing: the label document is fetched by the server only from hosts listed in
  `TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS`. With none listed nothing is fetched; the seller is told Drop Rate will send
  the label, and the log line `SHIPPING_LABEL_DOCUMENT_HOSTS_NOT_SET` names the host Shopify used (never the link).
- Posting address screens answer only while the master switch is on, and say "not set up yet" (not an error)
  before the migration is applied.
- Founder alerts (Action Required): any FAILED or UNKNOWN purchase, a service that is not set up, an unexpected
  carrier on a bought label, a recorded cost above the estimate, and a Shopify purchase id that arrived after
  its attempt was closed.

## Settings (Railway variables on `drop-rate-api-live`)

| Variable | Default | Meaning |
|---|---|---|
| `TCG_SHOPIFY_LABELS_ENABLED` | `false` | Master switch. |
| `TCG_SHOPIFY_LABEL_CARRIER_CODE` | empty | Shopify's carrier code for Royal Mail. Empty = refuse. |
| `TCG_SHOPIFY_LABEL_TRACKED_SERVICE_CODE` | empty | Shopify's service code for Royal Mail Tracked. Empty = refuse. |
| `TCG_SHOPIFY_LABEL_SPECIAL_DELIVERY_SERVICE_CODE` | empty | Shopify's service code for Special Delivery. Empty = refuse. |
| `TCG_SHOPIFY_LABEL_BUYER_SERVICE_ENABLED` | `false` | With **no** codes set: buy the delivery method the buyer chose at checkout (see below). |
| `TCG_SHOPIFY_LABEL_CARRIER_NAME` | `Royal Mail` | Carrier name expected on the bought label (alert if different). |
| `TCG_SHOPIFY_LABEL_TRACKED_ESTIMATE_MINOR` | `500` | Estimated cost of a Tracked label, in pence (£5.00). Not a limit. |
| `TCG_SHOPIFY_LABEL_SPECIAL_DELIVERY_ESTIMATE_MINOR` | `1200` | Estimated cost of a Special Delivery label (£12.00). Not a limit. |
| `TCG_SHOPIFY_LABEL_DAILY_MAX_LABELS` | `10` | Most labels bought per day (UTC), all sellers together. |
| `TCG_SHOPIFY_LABEL_DAILY_MAX_SPEND_MINOR` | `5000` | Most spend per day (£50.00). |
| `TCG_SHOPIFY_LABEL_MAX_RAW_CARDS_PER_PARCEL` | `4` | Raw cards allowed in one labelled parcel. |
| `TCG_SHOPIFY_LABEL_SPLIT_ENABLED` | `false` | Allow splitting a shared fulfilment order per sender. |
| `TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS` | empty | Hosts label documents may be fetched from (comma list). Empty = Print label refuses. |

A cap or estimate that cannot be read counts as 0 and refuses. Because Shopify gives no price before buying, the
estimate is what is counted against the daily spend cap until the real cost is recorded, and a recorded cost above
it raises an alert; it cannot stop a purchase at a higher price. The hard limits are `DAILY_MAX_LABELS` (checked
under a lock before each purchase) and `DAILY_MAX_SPEND_MINOR`. No Shopify field returns the charged amount, so it
cannot be read back automatically; the founder records it from the bill.

## Buying without Shopify's codes (23 Dec 2026)

Shopify has confirmed it publishes no list of the carrier and service codes `preferredRateSelection` needs, and
the buyer's delivery method on the fulfilment order is a display name, not such a code. So the three code
variables cannot be filled in with confidence.

With `TCG_SHOPIFY_LABEL_BUYER_SERVICE_ENABLED=true` and all three code variables empty, the app sends no
preferred rate. Shopify then buys the delivery method the buyer chose and paid for at checkout. Before anything is
reserved or bought, the app reads that fulfilment order's delivery method and refuses (`SERVICE_NOT_SET_UP`, founder
alerted) unless it is a shipping method whose name plainly is the required service: "Royal Mail" and "Tracked" for
Tracked, "Royal Mail" and "Special Delivery" for a card over £75. A name mentioning both, a pick-up or local method,
or anything unreadable is refused. Every other rule is unchanged (one attempt, daily caps, estimate, carrier check
on the bought label). The attempt row stores `BUYER_CHOICE` in place of the two codes. If any code variable is set,
this mode is not used; half-set codes refuse.

Not proven until the first real label: that Shopify does buy the buyer's method when no rate is named
(Shopify's documentation says it uses its default rate selection).

## Before switching on (each needs the owner's yes)

1. Merge, then apply the migration through the Supabase migration gate.
2. In Shopify admin confirm: Shopify Shipping terms accepted; Royal Mail available with Tracked and Special
   Delivery; the app has `write_orders` and `write_merchant_managed_fulfillment_orders`
   (`GET /api/v1/fulfilment/shopify-status` shows `shopify_label_write_scopes_present`).
3. Either set `TCG_SHOPIFY_LABEL_BUYER_SERVICE_ENABLED=true` and leave the three code variables empty (see above),
   or get Shopify's exact carrier and service codes for those two Royal Mail services and set the three code variables.
   Check the Shopify names listed below against Shopify's Admin API schema for the API version in use.
4. First real label: set `TCG_SHOPIFY_LABEL_DAILY_MAX_LABELS=1`, then `TCG_SHOPIFY_LABELS_ENABLED=true`.
   On one real paid order of the founder's own stock: save a posting address, tap Get label, then Print label.
   Print label refuses until `TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS` is set: read the host from the
   `SHIPPING_LABEL_DOCUMENT_HOSTS_NOT_SET` log line, confirm it is Shopify's, set the variable, print again.
   Check in Shopify admin: the service and the package type (`ENVELOPE`) on the label, that a fulfilment with
   tracking exists, and whether the buyer was emailed. Within 15 minutes the card should show as posted.
5. Record the cost: Founder HQ, Postage labels, Record cost, from the Shopify bill.
6. To void it: in Shopify admin open the order and void the label (cancelling the fulfilment is not enough);
   then Postage labels, Record void. When Shopify shows the label voided the cost is reversed and the card can get
   a new label. Check that Shopify shows a voided label as `LABEL_VOIDED`; if it uses another status, Record void
   is refused and the code needs changing before voids work.
7. "Not bought": on an unclear test purchase, check it refuses while Shopify shows a label and keeps the label.
8. Raise the daily caps when happy.

## Shopify names the module uses (to check against Shopify's Admin API schema)

Not verified against Shopify's live schema from this branch; check before switching on.

- **Purchase:** mutation `shippingLabelPurchase(shippingLabelPurchase: ShippingLabelPurchaseInput!)` returning
  `shippingLabelPurchaseResult { id status }` and `userErrors { field code message }`. Input fields:
  `fulfillmentOrderId`, `shippingDatetime`, `totalWeight { value unit }`,
  `packageInfo.customPackage { weight { value unit } dimensions { length width height unit } type }`,
  `preferredRateSelection { carrierCode serviceCode }`, `notifyCustomer`, `originAddress` (`firstName lastName
  address1 address2 city zip countryCode`). Error codes used: `RATES_NOT_FOUND`, `CARRIER_NOT_SUPPORTED`.
- **Polling:** `node(id:) { ... on ShippingLabelPurchaseResult { id status done errors { code message }
  shippingLabels { id cancellable printed trackingInfo { number company url }
  shippingDocuments { documentType format url } } } }`; statuses `PENDING_PURCHASE`, `PURCHASED`, `PURCHASE_FAILED`.
- **Documents:** `shippingLabel(id:) { id cancellable shippingDocuments { documentType format url } }`;
  `documentType` `LABEL`; formats `PDF`, `PNG`, `ZPL`.
- **Void check and unclear purchases:** `order(id:) { fulfillments(first: 25) { id createdAt status displayStatus
  shippingLabel { id } trackingInfo(first: 3) { company number url }
  fulfillmentLineItems(first: 50) { nodes { lineItem { id } } } } }`; voided = `displayStatus` `LABEL_VOIDED`;
  cancelled fulfilment = `CANCELED`, `CANCELLED` or `FAILURE`.
- **Parcel and split:** `order { cancelledAt fullyPaid displayFinancialStatus displayFulfillmentStatus
  fulfillmentOrders(first: 40) { nodes { id status requestStatus orderId supportedActions { action }
  assignedLocation { location { id } } destination { countryCode } lineItems(first: 100) { nodes { id
  remainingQuantity requiresShipping lineItem { id } } } } } }`; mutation
  `fulfillmentOrderSplit(fulfillmentOrderSplits:)` with `fulfillmentOrderId` and `fulfillmentOrderLineItems { id quantity }`.

## Review of PR #1205 (2 Dec) and what changed

| # | Finding | Resolution |
|---|---|---|
| 1 | "Not bought" closed an unclear purchase without checking Shopify | Reads the purchase result and the order's labels first; adopts a label Shopify has; refuses if unclear or unreadable |
| 2 | A cancelled fulfilment counted as a void | Only `LABEL_VOIDED` counts; a known label Shopify does not list cannot be voided on the founder's word |
| 3 | The per-service "ceiling" was not a real limit | Shopify offers no price before or after purchase, so it is renamed an estimate (`*_ESTIMATE_MINOR`); the daily caps are the hard limits; alert when a recorded cost is above it |
| 4 | Shopify's purchase id could be dropped | Stored on the row in any state; founder alerted if the attempt was already closed |
| 5 | Posting address routes ungated, 500 before migration | Behind the master switch; "not set up yet" (503) before the migration |
| 6 | Any https host fetched when none configured | Fails closed: nothing is fetched until hosts are set |
| 7 | Package type fixed to ENVELOPE | The profile has no package type, so ENVELOPE stays, documented, checked on the first label |
| 8 | Missing tests | Unit tests for all of the above; the real-database journey adds Not bought adoption, stuck RESERVED after a restart, cancelled-not-voided |
| 9 | Shopify names unconfirmed | Listed above for checking; not changed |

## Not covered

- eBay orders: Shopify Shipping cannot label them, so they stay on the manual route. In-app eBay labels would
  need a carrier account the app can buy from (for example Royal Mail Click & Drop's API, or eBay's own label
  service if it is open to this account), plus sending the tracking back to eBay.
- The seller ledger rule in `finance.py` that deducts postage on free UK orders of £50 or more is older than
  the "Drop Rate pays" decision and is not called by this feature.
