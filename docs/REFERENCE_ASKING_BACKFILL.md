# Current-listing estimates for missing catalogue references

## Scope

The founder requested current-market evidence as well as sold prices and a
backfill toward 89% of physical reference cards. The 28 October 2026 22:04 UTC
baseline is 43,362/67,065 (64.66%); the threshold is 59,688. Digital Pocket
references are excluded and sealed products are reported separately.

This adds a catalogue-only asking-price estimate. It does not turn an asking
price into a sale or change physical inventory, store prices or settlements.
Existing supported reference prices and labelled guides take precedence.

## Evidence contract

The official eBay Browse API supplies fixed-price UK listings. The matcher
requires the same game, card, set/printing, explicit language, raw Near Mint or
Mint condition, and a positively identified finish. Slabs, lots, proxies,
auctions, unknown shipping and unresolved parallel identities are excluded.
An unresolved catalogue finish can receive an estimate for a clearly labelled
listing-finish group; finish groups are never mixed or written into identity.

At least three distinct sellers must remain after duplicate and outlier
removal. One seller contributes one comparable. The point estimate is the
median; quartiles and dispersion are retained as evidence. Low sample counts
remain low confidence. A fresh request is necessary to renew the three-day
expiry.

Calculated postage uses the existing configured shop postcode as a delivery
benchmark. It is labelled as such and is not an exact customer shipping quote.
The postcode is not exposed by the catalogue API or public evidence reports.

The cache is separate from the established reference-value tables. Historical
asking evidence is append-only; a cache write requires an identical snapshot
inserted by the same actor in the same transaction and generates an audit
event. Identity is rechecked immediately before writing.

## Backfill controls

The operator command defaults to planning. Network collection and applying
valid estimates are explicit choices. No scheduler, startup hook or pre-deploy
provider request is added. Resume uses a durable cursor rather than replaying
completed references. Request reservations commit before HTTP, including failed
requests. No database transaction is held across provider I/O.

The worker checks the application's actual eBay quota and every applicable
window, leaves headroom for existing features, and additionally caps this
backfill at 4,500 Browse attempts per UTC day (eBay's 5,000 less 500 headroom;
raised from 2,000 on 28 November 2026). An operator can request up to 4,500
eligible card checks in one run. This is a maximum number of searches,
not a promise of that many accepted prices. The worker scans up to 20,000
candidate references in 100-row pages and durably records each attempted card.

Collection remains sequential at no more than one request per second. The
worker refreshes provider quota every 100 attempts, preserves 500 requests of
headroom in every applicable window, and retains conservative quota accounting
across interruptions and new runs using the durable global reservation count.
Keep the reservation ledger: removing it would invalidate this accounting.
Failed and uncertain requests remain charged.
A 45-minute limit stops with a durable cursor; provider/auth/rate-limit errors
also stop collection. The existing 400,000,000-byte bulk-ingestion guard remains
in force. Requested batches can finish early because of quota, elapsed time,
UTC day rollover, candidate exhaustion, scan limits or provider failures.

Before deployment: pass the focused matcher/API/UI tests, the normal repository
CI and the disposable PostgreSQL contract test; apply the additive migration;
then verify the live release. Run a small collection batch, inspect acceptance
and rejection evidence, apply only validated candidates, and read back both
the persisted estimates and the complete coverage denominator.

## Sharing the daily allowance (plan 23 WP-B1, owner decision A2, 1 December 2026)

The allowance is unchanged: 4,500 Browse calls per UTC day, enforced by
`MAX_DAILY` in the collector and by the `tcg.guard_reference_asking_run`
trigger, with eBay's own 500-call headroom still checked. What changed is who
may spend it and in what order. The arithmetic is in `backend/app/ebay_budget.py`
(pure functions); the scheduler (`reference_asking_schedule.py`) applies it.

**One ledger for every call.** Every eBay Browse request in the application is
charged to `tcg.reference_asking_runs` before it is made:

| Caller | How it charges | `report.job` |
| --- | --- | --- |
| Asking collector (scheduled and operator runs) | its own run row, `SqlBackfillStore.reserve` | none (has `scope`) |
| Graded asking job | its own run row | `GRADED_ASKING_V1` |
| Book listing context (off by default) | `ebay_call_ledger` | `BOOK_LISTING_CONTEXT_V1` |
| Market adapter (active eBay listings) | `ebay_call_ledger` | `MARKET_ADAPTER_ACTIVE_V1` |
| Provider probe (admin page) | `ebay_call_ledger` | `PROVIDER_PROBE_V1` |
| UK/EU probe script | `ebay_call_ledger` | `UK_EU_MARKET_PROBE_V1` |

`ebay_call_ledger` writes one finished run row per call (opened, charged and
closed in one transaction that commits before the request). It runs as the
maintenance actor. A caller that cannot charge (day spent, calls held back, no
actor, database unavailable) makes no request. These callers may not use the
held-back calls described below. The book feature keeps its own smaller daily
limit as well. `tests/test_ebay_call_ledger.py` fails if a new Browse caller
appears without a reservation.

**Slots per run.** A run has up to 25 card slots, filled in this order. A
claim with nothing waiting passes its slots to the next one.

| # | Claim | Lines (system codes) | Share of the run |
| --- | --- | --- | --- |
| 1 | Stock | approved stock; a current Cardmarket guide under GBP 3 is still skipped | no cap |
| 2 | Asked-for | products a seller scanned or opened today (list arrives in a later package; empty now) | what is left after stock |
| 3 | No Cardmarket price | `NARUTO_KAYOU`, `NARUTO_BANDAI_LEGACY`, `SPORTS_CARDS`, `FIGURES` (Funko, LEGO) | 15% |
| 4 | Pokémon | `POKEMON_TCG` | 30% |
| 5 | One Piece and Dragon Ball | `ONE_PIECE_CARD_GAME`, `DRAGON_BALL_SUPER_MASTERS`, `DRAGON_BALL_SUPER_FUSION_WORLD` | 15% |
| 6 | Other card games | `MAGIC_THE_GATHERING`, `YUGIOH`, `DISNEY_LORCANA`, `RIFTBOUND` | 15% |
| 7 | Leftover | goes to claim 4; if Pokémon has nothing more waiting, to the other claims in order | |

Stock is never displaced: it is served first and pacing does not slow it.
Shares are of the run's size. Parts of a slot are carried from run to run
(15% of 25 is 3.75: three slots in one run of four, four in the others), so
the shares hold over the day. When stock and asked-for leave less room than
the shares add up to, every share shrinks in the same proportion. Inside a
claim the order is as before: highest Cardmarket guide first. Each claim
brings its own candidates to validation, so one line's high values cannot
push another line out.

Only the four games in `SYSTEMS` have a candidate source today, so claims 3
and 6 are empty and pass their slots on. Adding a line means adding its
candidate source; the claim and its share already exist.

**Hold-back.** 900 calls are kept for the asked-for claim until 20:00 UTC.
Before then, stock, rotation and the callers in the table above may not
reserve the last 900 calls (less what asked-for cards have already used); a
run with no asked-for cards gets a call limit that stops short of them. At
20:00 UTC what is left is open to everyone.

**Pacing.** Each run plans to spend `remaining calls / remaining runs`, so
the figure stays level and the allowance lasts to the last run of the day
instead of running out mid-afternoon. Before 20:00 UTC the calls outside the
hold-back are also spread over the runs up to 20:00. The call budget becomes
card slots using today's own calls per chosen card (from the ledger; four
until the first run of the day has finished, never more than seven). A run
that spends more or less than planned changes the next run's budget, not the
ceiling. Because a card costs three to four calls, a paced run usually holds
fewer than 25 cards.

**Receipts.** Each run row's `report.by_line` and the scheduler's log line
(`EBAY_ASKING_SCHEDULE`) give, per system code: `targets`, `requests`,
`searched`, `priced`, `insufficient` (searched but no price this time; the
reasons stay in `rejections`). The log line also has `slots` per claim. The
block is bounded (eight codes, then `OTHER`) and the review examples give up
the bytes it uses, so a receipt cannot be larger than it could be before.

**First live day: what to measure.** Per line: calls, cards searched and
cards priced (`by_line`). Stock cards searched must not be lower than the
day before. The allowance must not be exhausted before 20:00 UTC, and
`requests` per run should be roughly level through the day.

## Reporting and limitations

Existing coverage fields keep their original meaning. A separate combined
coverage target includes eligible asking estimates only where a stronger
supported reference value is missing. Digital records and overlaps do not
inflate the count. Sorting by existing market value is unchanged.

At baseline, Naruto accounts for 7,166 unknown-language records; Japanese
Fusion/One Piece account for another 5,154 missing records. English Fusion and
One Piece include thousands of indexed alternate prints. A successful API
request does not resolve these identities or guarantee an 89% result.

CardTrader whole-set price access is being evaluated using the existing
connection. Metadata availability alone is not pricing evidence. Its cheapest
25 offers per product are a limited asking sample, and shipping/currency,
language and printing still need explicit treatment before any import.

The original pilot ceiling was 500/day; the larger-batch ceiling was 2,000/day
and is 4,500/day from migration `20261128230000_reference_asking_budget_4500.sql`.
With a three-day evidence lifetime and one reference per request, this supports
at most roughly 6,000 current estimates sustainably at a 100% acceptance rate. Existing
guide refreshes, permitted bulk sources and exact mapping improvements must
cover the larger gap. Raising the request rate alone cannot solve it.

Recovery review on 28 October retained the full 67,065 denominator and confirmed
43,362 supported values. It recovered the missing disposable-database fixture,
completed the resumable worker, and added rejection tests for negated condition,
language, finish and printing evidence. No live price gain is claimed until
the applied batch receipt and database readback are recorded.

Rollback: stop the operator command. Prior deployed application code ignores
the additive asking tables. Retain historical evidence and audit records; do
not delete them to undo display behavior. Revert the display/integration code
if needed, leaving established market values untouched.

## Initial live pilot, 28 October 2026

PR #774 deployed at commit `b55f4ba3df1190435392fece8bdaf0b2134f58de` and
readiness returned HTTP 200 with the database connected. The backend suite
passed 8,104 tests (18 skipped), and all eight PR workflows passed. Migration
`20261028224708_reference_asking_prices.sql` was applied with forced RLS and
no anonymous or authenticated-user direct table reads.

Collection-only run `654de0b2-af23-4b67-8ef1-3e6fd1b46d6e` reserved and
completed ten One Piece English Browse searches. It scanned 586 references:
575 were rejected as unresolved parallels, one query exceeded the provider
length limit, and the ten executed searches returned zero item summaries.
No estimates, inventory changes or store-price changes were written. The run
stopped at its requested limit and retained its durable cursor and report.

The database readback remains 43,362 supported values plus zero asking
estimates out of 67,065 physical reference identities (64.66%). The 89%
threshold remains 59,688; the remaining gap is 16,326. Shortening retrieval
queries is the next pilot correction; exact-match acceptance checks must
remain intact.

Follow-up run `934c25c8-c2a2-4348-8d7a-953ba7221922` after PR #775 used
ten shorter queries and retrieved 205 summaries. It still wrote zero estimates:
112 listings lacked explicit matching language, 41 were multiple-item or
nonphysical listings, 25 failed the exact-set check, and the remainder failed
other identity checks. This confirms retrieval improved while acceptance
remained conservative. Twenty Browse requests total were used by these two
pilots; no physical inventory or store prices were changed.

A third collection-only Pokémon English run,
`74b1fdf8-247c-4489-bc29-d87d1ecff26c`, used ten requests and retrieved
205 summaries with zero accepted estimates. It rejected 77 graded listings
and 77 listings with unknown/mismatching language, among other identity
failures. Thirty Browse requests were used across the three pilots.

The separate, audited Black Bolt numbering repair recovered 92 existing-source
guides. Verified combined coverage is now **43,454/67,065 (64.79%)**, with
zero asking estimates and **16,234** additional records needed for 89%.
See [the live correction receipt](SV11B_NUMBER_RECOVERY.md).

## Larger-batch operation

Apply the additive budget migration before running a worker configured above
500 searches. It preserves all existing requests, history, audit records and
access controls; it does not reset today's usage. The database and Python
worker both enforce the daily ceiling (4,500 requests since the
`reference_asking_budget_4500` migration).

After CI and deployment verification, a controlled first batch is:

```sh
python backend/scripts/backfill_reference_asking.py --from-settings --run --apply --max-queries 1000 --language English --output /tmp/asking-batch-1000.json
```

Use a unique output path. Run the operator independently of application startup
or deployment hooks. Inspect its durable run receipt before retrying after a
connection loss. To continue, pass `--resume-run <run-id>` with the same scope
and apply mode and request only the remaining checks. Resume preserves the
cursor and charged requests. Never blindly launch a second batch when the
first process may still be running.

Verify acceptance/rejection counts, persisted evidence and total catalogue
coverage after the run. Larger batches do not weaken exact-printing, language,
condition, shipping or seller-diversity requirements, and they do not modify
physical inventory, Store Prices or ownership.

Validation for PR #778 passed 8,169 backend tests (18 skipped) and the real
PostgreSQL budget migration, concurrency and access-control checks. Applied
migration `20261028235621_reference_asking_budget_2000.sql` retained all three
existing runs and their 30 requests unchanged. The first larger live batch started on 29 October in a dedicated cloud worker.
See [the cloud runner receipt](REFERENCE_ASKING_CLOUD_RUNNER.md). No additional
price gain is claimed until persisted results are verified.
