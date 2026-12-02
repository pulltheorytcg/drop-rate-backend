# Live catalogue delivery from R2

## 28 November 2026 — Browse keeps the last published list while a republish is pending

**Owner decision (28 Nov):** keep catalogue pages fast during refreshes by
showing the last published card list until the new one is ready. Newly added
cards can appear a little later; prices and the owner's stock stay live.

**Before:** any change to the shared catalogue moves the publication row's
`generation` ahead of `published_generation`. The maintenance worker republishes
only after its pass ends. For that whole period every reader refused the older
list and catalogue pages fell back to 7–21 s SQL. On 27 Nov that lasted from the
first catalogue change of the refresh until 00:04:57 UTC. Adding one new product
to the catalogue has the same effect for everyone until the next publish.

**Now:** `catalogue_r2_live.read(connection, last_published_owner=...)` returns
the last published snapshot while the publication is behind, when all of these
hold. Anything else returns `None` and the page uses current SQL, as before.

| Rule | Why |
|---|---|
| Only the three browse endpoints opt in (`games`, `sets`, `products`). | Recognition and the reference library still need a current snapshot. |
| Only a page scoped to trading-card games. Never Sports, Figures, Comics or Manga, an unscoped page, or a saved-key selection. | A seller-entered Sports or Figures identity whose review is withdrawn must disappear at once. Book facts are validated by live rules. |
| Every product the signed-in owner holds stock in is in the snapshot. | A product created after publication is missing from the older list. Its owner gets the current-SQL page until the republish, so their quantities are never shown against an older list. |
| The publication has been behind for less than `TCG_R2_LIVE_CATALOGUE_LAST_PUBLISHED_SECONDS` (default 7200, maximum 86400), measured from when the process first saw it fall behind. | A publisher that keeps failing must not hide new cards indefinitely. |
| The snapshot is the verified one recorded in the publication row (same generation and manifest digest). | No other object set can stand in. |

What an older list can show, for at most the window: a card added since the
publish is missing; a card renamed or re-numbered since shows its previous
shared fields. Prices, ownership counts, media and history are live SQL overlays
on every page, and a price recorded against a changed identity does not match
the older identity, so it shows as unavailable instead of a wrong value.

**Logs:** `CATALOGUE_R2_LIVE_LAST_PUBLISHED_SERVED` and `..._EXPIRED`, at most
one line a minute each, with generations and seconds only.

**Turn off:** set `TCG_R2_LIVE_CATALOGUE_LAST_PUBLISHED_SECONDS=0`. No deploy,
migration or data change is involved.

## 1 December 2026 — Legacy SQL prices only the page it returns

`SOURCE_CTE` now has `entry_identities` (no prices) and `entries` (the same
price joins). Non-value pages pick their rows from `entry_identities` and price
only those through `entries`; the R2 indexed reader supplies `entry_identities`
for its shortlist and keeps its own price rules. Results are identical (frozen
old-vs-new test `tests/catalogue_price_after_page_postgres.py`; production
digests matched). Production, back to back: browse parity baseline 18.5 s →
6.6 s, owned 19.8 s → 2.5 s. Parity budget and checks are unchanged.

2 December 2026 follow-up (review): `entry_identities` is `not materialized`
and the selected rows are priced directly with the same price joins as
`entries` (`ENTRY_PRICE_JOINS`), not joined back on the computed key. Before
this a one-set page built all ~77k identities first (~690 ms against ~50 ms on
main). The R2 indexed reader rewrites the page to price through its own
shortlist `entries` (`shortlist_tail`), so its rules are unchanged; a reference
snapshot swaps the same price inputs for the page as for its source.

## 31 October 2026 — Filtered browse incident and bounded-path repair

The live 23:43–23:47 UTC mobile session reproduced long-loading catalogue
placeholders when a system/game filter or combined manga/COMIC selection was
active. Railway recorded the indexed shortcut declining the filter shape with
`ValueError`, followed by 7–42-second request abandonment or a 30-second
response after the full-catalogue SQL fallback. The current published snapshot
was intact. Healthy `/health/ready` alone did not reveal this regression.

The indexed newest-first path previously covered global unfiltered pages and
three isolated extended modes; it did not accept a plain game filter or
game-plus-type. The correction validates the *entire* generated SQL predicate
against a small allowlist: system, product type, language, set and provider.
It selects at most `offset + limit + 1` shared immutable entries in the same
newest ordering. Original SQL still reapplies the predicates and computes
current private ownership, dynamic value, images and history. Unexpected
predicates, text+number searches, owned-only, value sorts and unsupported
ordering fail closed to the existing SQL path. No invented identity matches or
catalogue-media claims are introduced.

Release gates: unit cases for all supported combinations and unsupported
shapes; two-owner native PostgreSQL equivalence including a Pokémon game and
Manga/COMIC filter; normal CI; Railway deployment/health; user-authenticated
HTTP timings for each tab. The fix is not considered live until those checks
complete. The separate heavy authenticated inventory-image requests require
additional optimisation, without weakening per-owner image access.

## Completion follow-up — 30 October 2026

PR #821 deployed successfully as Railway deployment
`4556fa82-d156-4048-a357-e678794bdc92` at 17:31 UTC. Readiness returned HTTP 200.

The reference queue now reserves four of each 20 places for the oldest due
retries, while new/changed sources fill the remaining places. Either queue can
use unused capacity. This prevents a retry from being lost among 40,000-plus
uncopied images for hours. Future retries and verified unchanged sources stay
excluded; a changed source starts with zero failures rather than inheriting its
old source's backoff. Download concurrency, batch size and capacity checks are
unchanged. A disposable 10,000-row SQL fixture verifies these behaviors and is
also run against native PostgreSQL 17 in CI. Read-only EXPLAIN ANALYZE of the
new selection on production completed in 868ms.

The failed configuration rollout was corrected by PR #820. Railway deployment
`db55407d-3af5-4744-98af-53dfbed43bd5` reached SUCCESS at 15:54 UTC. Both R2
publications remain current. The image worker continued during the interrupted
chat; 18,188 images were verified at 17:16 UTC.

A concrete retry defect was reproduced against CardTrader blueprint 153104:
its valid PNG is **180 × 250**, below the shared scanner's 200px minimum.
Exact HTTPS CardTrader `preview_` blueprint paths now use a 180px display/copy
minimum, including their same-provider www redirect. Both the original and
final URLs must qualify. All other sources, uploaded scans, recognition
fingerprints and approved storefront media retain the 200px default. The
existing raster, byte, pixel, redirect, exact-printing and source-URL checks
remain. No enlargement or generated replacement is used.

The actual source now downloads and converts to a 13,050-byte WebP at its native
dimensions. Twelve regressions cover the verified R2 receipt, preserved scan
and fingerprint rejection, hostile URLs, cross-provider redirect, undersized
images and invalid raster payloads. The complete suite passed **8,514 tests**
with production R2 gates enabled (18 optional PGlite tests skipped).

The price cache was compacted in one transaction with a 250ms lock-acquisition
limit and 15-second statement limit. A sorted digest of every complete row and
the count matched before and after. All **59,542** records were preserved;
`reference_market_prices` shrank from **65,716,224** to **43,876,352** bytes,
recovering **21,839,872 bytes**. No live prices, history, source records, audit
events or inventory were deleted. The database measured **360,795,283 bytes**
afterward; the existing 400MB worker pause is unchanged. Both publication
generations are still current and inventory remains at **616 rows**.

Missing source artwork is separate from migration: the two checked TCGdex
records `en/B2a-073` and `ja/M2a-001` still have no image in their official
detail response. They must not be filled using guessed assets. A signed-in
browser display check is still required; the available browser reaches login.

## Production checkpoint — 30 October 2026

The complete catalogue published at **14:45:25 UTC**, after independent R2
readback, a comparison of **all 75,492 catalogue entry identities**, and eight
matching production query comparisons. PR #818 passed all ten GitHub workflows
and merged as `a4b377d7c38fedb26524991f06c8bddcae04ac8c`. Railway deployment
`e497007a-3af7-4314-b409-b8bc51cdca54` reached SUCCESS.

| Publication | Generation | Contents | Verified objects | Uncompressed bytes |
| --- | --- | --- | ---: | ---: |
| Catalogue | 121595 | 69,546 cards; 1,456 sets; 3,893 sealed references; 2,055 products; 2,055 profiles | 161 | 29,375,905 |
| Current market caches | 1 | 59,542 market records; 27,626 catalogue guides; 3,886 sealed quotes; 0 asking records | 366 | 103,799,009 |

The 91,054 price-cache records overlap identities and include source
availability/expiry states. They are **not** a count of independently priced
cards; copying them does not establish complete current market coverage.

Catalogue delivery, navigation, indexed browse and extended browse were enabled
after publication. The old exact-set background warmer was disabled; its
fallback reader remains available. The configuration rollout hit an
environment-dependent unit-test mock; the following test-only fix isolates the
ordinary-SQL route tests from inherited production delivery flags. Final rollout
verification is recorded below when complete.

## What Drop Rate reads

R2 supplies shared catalogue identity/display fields for games, sets, browse,
search, owned filters, sealed products and book entries. Bounded pages also use
exact matching rows from the separate R2 price snapshot. Existing SQL enforces
printing identity, expiry, ownership, inventory and book-validation rules.

**Full-catalogue value sorts retain their existing PostgreSQL query.** An earlier
attempt bound the whole entry population in one message, leaving the production
connection waiting for client input. The released route avoids that transfer.
Canonical and asking-price resolvers also retain their live SQL decisions.
These paths are intentional and are not reported as R2 delivery.

Importers and provider schedules continue to update source tables. A source
write invalidates its publication generation in the same transaction. The
maintenance worker publishes prices before catalogue validation and checks for
updates on its normal cycle. Missing, changed or invalid snapshots use current
PostgreSQL. A cold process loads and verifies immutable R2 objects in the
background while requests retain SQL fallback. This is a continuously refreshed
feed, not a claim that providers supply real-time prices for every product.

## Production comparisons

These are query computation timings, not browser page load times. Each case
returned matching results for the same authorised actor. The complete identity
multiset comparison precedes these page checks.

| Case | Existing SQL (ms) | Released computation (ms) | Delivery |
| --- | ---: | ---: | --- |
| Games | 573.39 | 1.26 | R2 |
| Sets | 537.69 | 16.55 | R2 |
| Browse | 16,909.79 | 135.88 | R2 + market generation 1 |
| Search | 5,695.01 | 418.82 | R2 + market generation 1 |
| Books | 382.12 | 59.33 | R2 + market generation 1 |
| Sealed | 256.35 | 40.03 | R2 + market generation 1 |
| Owned | 5,620.45 | 124.23 | R2 + market generation 1 |
| Value sort | 8,059.32 | 6,750.02 | POSTGRES_DYNAMIC_VALUE |

Each read-only offline baseline has a bounded deadline
(`TCG_R2_LIVE_PARITY_CASE_SECONDS`, default 60, 10–120; 30 s until 1 Dec 2026).
A baseline that runs out stops the publication with `PARITY_TIMEOUT` naming the
case, and the worker retries an hour later. The whole live publication has its
own 420 s budget (the price publication keeps 180 s). Application request and
R2 query limits remain unchanged. Any mismatch, timeout, upload failure,
corruption or concurrent source change prevents publication.

**Value case (1 Dec 2026).** The check compares a value-sorted page only when
production would answer that page from the published set (the same gates as
`fetch`: extended browse on, no verified canonical links, a current price
generation and a shape `indexed_value_sql` accepts). The unfiltered value sort
in the table above is always answered by live PostgreSQL, so earlier runs
re-ran the same database query and compared it with itself. It is now recorded
as `compared: false, reason: R2_NOT_USED_FOR_THIS_PAGE` without running that
query (30 s+ on 1 Dec 2026).

## Artwork migration

The API worker copies exact-reference artwork in resumable batches of 20, with
four downloads at once and a single-writer advisory lock. Each object is
downloaded and hashed before its current provider/printing/source-URL receipt is
recorded. Every database lease uses the existing maintenance administrator
through the normal authenticated connection wrapper. This fixes earlier raw
leases that saw no source rows under RLS.

Source policies cover existing Pokemon, Dragon Ball and One Piece sources plus
the Naruto archive and CardTrader Pokemon paths, including parentheses in
filenames. Signed R2 delivery uses verified receipts with original-source
fallback. Failed downloads back off; restarts resume from durable receipts.

At 14:41 UTC, **2,838 reference images were VERIFIED**, with 90 awaiting retry.
Copying continues automatically. **62,605** of the card records have source
imagery; **6,941 have no source image**. A storage copy cannot fill that separate
completeness gap. Sealed-image metadata is included in the catalogue, but this
checkpoint does not claim that every sealed image binary has been mirrored.

## Storage, access and validation

Both publications use closed projections, private immutable objects,
SHA-256/size/count/schema checks, independent readback and generation-checked
publication. Owner responses, physical-copy details, Store Prices, payment data,
secrets and approval decisions are excluded. Source tables and indexes remain;
this delivery release does not itself reclaim Supabase disk space. Physical
inventory is unchanged at **616 rows**.

Production migrations:

- `20261030002930_live_catalogue_r2_publication.sql`
- `20261030141054_r2_live_market_data.sql`
- `20261030141056_r2_remaining_reference_artwork_hosts.sql`
- `20261030142942_r2_cardtrader_image_filenames.sql`

Forced RLS, restricted publication permissions and all 16 price invalidation
triggers were read back. No-op price updates do not invalidate a publication;
rollback also rolls back invalidation. Security advisories were unchanged. One
stalled read-only validation connection was terminated after cancellation failed,
allowing the pending artwork migration to complete and clearing the lock queue.

All **8,473 local backend tests passed**, with 18 optional SQL tests skipped; the
initial deployment repeated the suite successfully. Native PostgreSQL CI passed
the realistic 70,000-card / 50,000-price fixture, two-owner parity, expiry and
identity rules, generation invalidation/rollback, permission checks, failed
upload/concurrent-update rejection and unchanged inventory. Restricted-role
artwork receipt tests cover additional hosts and stale-source rejection.

The local PGlite whole-catalogue fixture has a known locale-dependent game-label
difference; native PostgreSQL and actual production comparisons are the release
evidence. A signed-in browser check remains needed in this session: the available
browser is at the login page.

## Backout

Set `TCG_R2_LIVE_CATALOGUE_DELIVERY_ENABLED=false` to restore ordinary catalogue
SQL after configuration rollout. Set `TCG_R2_MARKET_DELIVERY_ENABLED=false` to
restore PostgreSQL page-price inputs. Build flags can stop publication without
removing source data or verified objects. Keep image receipts and source
fallbacks. Archive and media workers have separate flags.
