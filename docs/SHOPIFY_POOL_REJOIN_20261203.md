# Putting an archived copy back on its pooled Shopify listing (3 Dec 2026)

## Problem

A raw card that was pooled (its link moved under `shopify-pool:<fingerprint>`
onto one shared Shopify product/variant, see [SHOPIFY_RAW_POOLING.md](SHOPIFY_RAW_POOLING.md))
and later taken off sale (Stop selling, refund, return) keeps an ARCHIVED link
that still points at the shared variant. #1232 made Sell and the background
Shopify pass relist ARCHIVED single-copy links, but deliberately not pooled
ones: single-copy publication would have written a one-copy product over the
shared listing. Sell said "Drop Rate has to put it back on that listing" and
nothing did, so such copies could never go back on sale.

Live on 3 Dec 2026 (read-only checks): 3 APPROVED + FOR_SALE copies have an
ARCHIVED link; **2 of them are pooled**, both founder-owned:

| Copy | Saved price | Pool now | What happens after the migration and deploy |
|---|---|---|---|
| Monkey.D.Luffy OP05-119 (`f974e11b…`) | £10.66 | DRAFT at 0 stock, £5.21 (its only other copy sold on 29 Nov) | Pool reactivated, price set to £10.66, stock 1, live |
| Uta OP13-023 (`1e4380d8…`) | £1.00 | ACTIVE, 5 copies live at £1.00 | Joins: stock 5 → 6 |

The third (`ac502969…`, `catalogue:` key) is a single-copy link, already handled by #1232.

## What it does

`backend/app/shopify_pool_rejoin.py`, called from `publish_inventory_to_shopify`
when the copy's link is ARCHIVED under a pooled key (after the usual
eligibility checks, before any single-copy product work). Because both Sell
(`quick_sell.py`) and the background pass (`catalogue_maintenance.shopify_pass`)
go through that publisher, both use it. `SHOPIFY_CANDIDATES` no longer excludes
pooled ARCHIVED links (still only when Sell was pressed after the archive).

1. Gates: `TCG_SHOPIFY_JOIN_EXISTING_POOL_ENABLED` on and the migration's
   functions installed; otherwise the old "Drop Rate has to put it back" reason
   (`POOL_REJOIN_UNAVAILABLE`). Same raw-card checks as a new pool join. The
   copy's pool fingerprint (card + language + condition) must still match the
   link's key, and the shop/location/publication must be the configured ones.
2. Per-pool advisory lock (same key the pool join uses), under the per-item
   publication lock. Busy → 503, retryable, nothing written.
3. `tcg.shopify_pool_rejoin_context` (SECURITY DEFINER) counts the copies live
   on the shared variant **across every owner** (a seller's RLS view would miss
   other owners' copies). Returns link ids, versions, prices and
   reserved/sellable flags only; no owners, costs or orders.
4. Reads the pooled product at Shopify.
   * **Gone** (Shopify answers `product: null`): if no copy is live on it, the
     copy is published as its own single listing by the normal path and its
     link is repointed with `tcg.relink_archived_shopify_link`
     (`inventory:<id>`, audited). Copies live on a missing product → refused.
   * **Present:** must have one variant with the same variant and inventory
     item, tracked stock, `DENY` (no overselling), the pool SKU, a recognised
     Drop Rate description, a readable price. Stock must equal the live count:
     lower → a checkout holds a unit, retry later; higher → never added to
     (could be an interrupted attempt), a person checks.
   * An ACTIVE product must be on the store publication. A DRAFT/ARCHIVED
     product is reactivated only when it was parked because its stock reached
     zero: no copy live on it, zero stock, and every check above passes.
5. **One price per pool.** Every copy on a shared variant sells at one price.
   * Other copies live: this copy's saved price must equal the live pool price
     (and every live copy's own price must agree with it). If not, it is
     refused (`POOL_PRICE_MISMATCH`, 409) with the pool price in the seller's
     reason and `pool_price_minor` in the Sell response. The shared price is
     never changed under other copies, and this copy's saved price is never
     changed silently. The seller can set the pool price and press Sell again.
   * No other copy live: the shared price only affects this copy, so it is set
     to this copy's saved price.
6. Writes, in order: price (only when no copy is live) → pooled description if
   needed → stock `+1` with compare-and-set (`changeFromQuantity` = live count,
   idempotency key per item and link version) → for a parked pool, status
   ACTIVE and publish on the store publication. Then a full read-back (status,
   stock, price, SKU, inventory item, publication) before the database:
   `tcg.rejoin_shopify_raw_pool_member` locks the copy, its link and every live
   member, refuses if the live set or any version or price changed, sets the
   link ARCHIVED → PUBLISHED on the same product/variant/inventory item and
   audits `SHOPIFY_RAW_POOL_MEMBER_REJOINED`. Other members' rows are only
   locked and checked, never changed (owners, priorities, prices).
7. Any failure after a Shopify write is undone in reverse (status, publication,
   stock back down with compare-and-set, description, price) and reported with
   a plain reason: `POOL_REJOIN_SHOPIFY_FAILED` (502, retried) or
   `POOL_CHANGED` (409, retried). After success: copy-group metadata sync, and
   the Google channel check for a reactivated product.

Idempotency: a retry after success sees a PUBLISHED link and returns
`ALREADY_LINKED` before anything is written; the SQL function also returns the
link unchanged. A double tap waits on the locks (503). Stock is only ever
raised from exactly the live count.

Orders, refunds and settlement are unchanged: the order processor already
allocates physical copies from all PUBLISHED links behind a variant by
allocation priority. The copy keeps its own link row, owner and priority.

## Archived single-copy links (Pikachu 58, same PR)

**Cause found (read-only, 3 Dec):** Pikachu Base Set 58 (`ac502969…`, `catalogue:` key, ARCHIVED link)
failed every background pass with HTTP 502 (`SHOPIFY_SYNC` receipts 14:44:45 and 14:59:58 UTC). Its own
Shopify product `10769188225371` still exists (DRAFT, stock 1, £8.13). Its gallery had two pictures: the
one it was first listed with (`MediaImage/58773330133339`, no longer an approved Drop Rate media row)
and the stock picture #1234 re-made (`MediaImage/59860470038875`, the only approved READY file). The
publisher attaches approved files and then requires the gallery to be *exactly* the approved set, so the
draft check failed with `remote media`: "Shopify draft did not match the Drop Rate product plan" (502).
The receipt kept only the status code.

**Fix:**
* When the publisher reuses this copy's own product (found by its deterministic handle, metafield =
  its Inventory ID) and that product is **not ACTIVE**, pictures no longer approved are taken off the
  product (`fileUpdate referencesToRemove`; the file stays in Shopify Files) after the approved files
  are attached. Only when at least one approved file exists. A live (ACTIVE) product is never trimmed.
  Verification is unchanged: the gallery must still equal the approved set.
* **Own product gone:** an ARCHIVED single-copy link whose product no longer exists at Shopify
  (handle lookup empty *and* `product(id)` returns null) gets a fresh single listing and the link is
  repointed with `tcg.relink_archived_shopify_link` (keeps its key and priority, audited
  `SHOPIFY_LINK_RELINKED`, refused if anything is live on the vanished product, retry is a no-op). If the
  handle search misses but the product still exists, it stays a 409 repair case (never a duplicate). If
  the migration is not applied, it is refused before any product is created.
* **Reasons logged:** the background pass stores our own message, blockers/missing and reason code in
  the `SHOPIFY_SYNC` receipt (`reason`, `reason_code`, ≤ 300 chars) and logs `SHOPIFY_SYNC_NOT_LISTED`.
  Sell logs the same for 5xx refusals too.

**Expect after deploy:** Pikachu lists on the next pass (receipts for a FAILED attempt back off 15
minutes) at **£8.13**, with only the stock picture. It needs no migration (the product exists).

## Seller wording (Sell)

`detail.seller_reason` is shown as it is:

* price differs: "Not on sale yet: other copies of this card are on sale together on one Shopify listing at £X. One listing has one price, so set this copy's price to £X to put it back on sale with them."
* needs a check: "…the shared Shopify listing for this card needs a check by Drop Rate…"
* busy: "…is busy (an order or another update is in progress). Drop Rate will try again automatically."
* Shopify failed: "…Shopify did not confirm the change, so Drop Rate undid it. It will try again automatically."

## Migration `20261203194500_shopify_pool_rejoin.sql` (not applied)

Additive: four SECURITY DEFINER functions (`shopify_pool_rejoin_actor`,
`shopify_pool_rejoin_context`, `rejoin_shopify_raw_pool_member`,
`relink_archived_shopify_link`), EXECUTE for `tcg_api` only. No table,
grant, RLS or row change. Actor rule as the other publication functions:
signed-in platform administrator or active member of the item's owner, or the
exact `inventory.approved` automation event. Until it is applied, pooled
copies keep the old reason and nothing is written.

**Order:** apply the migration, then deploy (the functions are unused by the
old code). If deployed first, the background pass records a refusal for each
copy and retries 6 hours later.

## Tests

* `tests/test_shopify_pool_rejoin.py`: exactly one unit added (compare-and-set),
  another owner's copy untouched, retry and publisher retry idempotent, double
  tap, stock above/below the live count, price mismatch (pool price shown,
  nothing written), members disagreeing on price, Luffy case (parked pool
  reactivated at the copy's own price), parked pool with a problem not
  reactivated, Shopify failure (clear reason, price/stock/status restored),
  publication failure after reactivation, database refusal after the stock
  write, switched off / migration missing, changed condition, missing product
  with live copies, missing product → own single listing (detach), copy-group
  sync, migration grants.
* `tests/shopify_pool_rejoin_pglite.mjs` (CI): the migration in PGlite: context
  counts every owner, missed member / stale version / wrong price / stale link /
  stranger refused, another owner's row byte-identical, retry no-op, detach
  refused while copies are live, audit rows.
* Updated: `test_quick_sell_endpoint.py`, `catalogue_maintenance_postgres.py`.

## Not covered

* A pooled copy whose card, language or condition changed since pooling
  (`POOL_IDENTITY_CHANGED`) needs a person.
* The Sell screen shows the reason; it does not yet offer a one-tap "use £X".
* The Luffy pool product's picture is the one it was created with
  (`INV-99EE….png`, 600 × 838, from the sold copy's original listing).
