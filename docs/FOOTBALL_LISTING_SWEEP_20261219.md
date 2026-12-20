# Football listing sweep (19 Dec 2026)

Switch `TCG_FOOTBALL_LISTING_SWEEP_ENABLED` (default off), share of the day
`TCG_FOOTBALL_LISTING_SWEEP_DAILY_CALLS` (default 300, at most 1,500), migration
`20261219140000_football_listing_observations.sql` (not applied). Code: `backend/app/football_listing_sweep.py`.

## Why

The football library has 130,378 checklist rows and no price. Asking eBay about one card costs one
search and up to six item details (`catalogue_asking`), a price lasts three days, and the whole
allowance is 4,500 calls a day for every product line. That path can keep about 3,000 cards priced
at once (2 to 3% of the library) even if football took the whole allowance.

One Browse search returns 200 live listings. This job asks about a product line and season
("2024-25 Topps Chrome UEFA Club Competitions"), pages through the results (eBay serves the first
10,000 of a search) and names the exact checklist card each listing is for. 300 calls a day read up
to 60,000 listings a day.

## What is stored

`tcg.football_listing_observations`: one row per live UK fixed-price listing per day: checklist
card (`sportscardchecklist:<id>`), season, line, subset, player, number, parallel, print run,
rookie / autograph / memorabilia flags, grade (slabs with one stated company and grade), price,
postage, hashed seller, eBay item id, title. Append-only. Asking prices, not sold prices.
Nothing is displayed from this table by this job. It is the football input for the own-price
estimator; `tier_summary` shows the per-tier spread (line, subset, parallel, print run, card kind)
the estimator can use where a card has too few listings of its own.

## Identity rule (title only, so strict)

Season and the full product line name written; no longer sister line named; a checklist player
named; the card number written and equal; every colour / finish / insert / autograph word in the
title explained by the card's own subset or by exactly one known parallel of that subset; a print
run in the title equal to that card's or that parallel's. More than one card left means nothing is
stored. Lots, stickers, reprints, packs and digital cards are refused. Club and badge cards are
never matched. Known cost: titles that shorten the line name ("UCC") or leave the number out are
not used.

## Budget and failure

Each call is reserved on the shared asking ledger before it is made (the database's 4,500 ceiling
applies); the job holds the asking collector's lock while it runs; at most 30 calls a pass and 10 a
line. An eBay error or an invalid answer stops the pass with a receipt
(`tcg.reference_asking_runs`, `report->>'job' = 'FOOTBALL_LISTING_SWEEP_V1'`); pages already saved
stay and the next pass continues from the saved offset. The same listing on the same day is stored
once. Lines are taken in this order: part-swept, never swept (newest season first), then the
longest since a full sweep; a line swept in full rests seven days.

## Not known until it runs

How many cards get three or more sellers. Read it from the first week's rows:
`select count(*) from (select provider_card_id, parallel from tcg.football_listing_observations
where grade_company is null group by 1,2 having count(distinct seller_hash)>=3) q`.

## Release order

Deploy with the switch off (nothing happens). Apply the migration. Turn the switch on. Switch on
before the migration: the job answers `MIGRATION_MISSING` and asks nothing. Rollback: switch off;
the migration's rollback block drops only its two tables.

## 20 Dec 2026: eBay's own day, cards first, cool-down after 429

What happened: eBay's Browse allowance is 5,000 calls per window that resets at 08:00 UTC
(midnight Pacific; the card collector's analytics read shows `reset 2026-12-20T08:00:00Z`). The
ledger's day starts at 00:00 UTC. From 19 Dec 08:00 to 20 Dec 02:37 the ledger holds 5,126 calls
(cards 3,644, book asking 1,000 = 500 at 18:54 and 500 again at 00:06, football 411, book context
46, figures 24, graded 1). After UTC midnight the book job and this sweep spent 711 calls that
eBay's window no longer had: eBay answered 429 at 02:17 and 02:37, and the card collector stopped
on its 500-call headroom from 00:15 onwards. The sweep then retried every 20 minutes.

Now (code in `football_listing_sweep.py`, no migration, no new setting):
* Each pass first reads eBay's real allowance (analytics rate-limit answer; not a Browse call),
  validated by the card collector's own reader. Unreadable: `SKIPPED BROWSE_QUOTA_UNREADABLE`, no call.
* `plan_budget`: the share is counted inside eBay's window (`USED_SQL` from the window start), spread
  across it (about one loop's worth a pass, at most 30), and the pass may never take eBay's
  remaining calls below `max(500, (limit - share) x share of the window left)`: what every other
  consumer gets at a level pace. Otherwise `CARDS_FIRST`, `PACED` or `DAILY_CALLS_USED`, no call,
  no receipt. Allowance the others leave unused near the reset is picked up then.
* 429: the receipt carries `resume_after` = now + Retry-After (at least 60 s) if eBay sent one, else
  eBay's reset, else the next 08:00 UTC. Until then a pass answers `COOLING_DOWN` and asks nothing.
  Pages saved before the 429 stay; the next pass continues from the saved offset.
* A line read to 1,000+ listings with under 1 match in 200 is rested as swept (seven days). Seen on
  19-20 Dec: Panini FIFA Prizm World Cup 2026 and World Cup Stickers 2026 (0 of 10,000 each, 50
  calls each). The matching rule is unchanged.

Checklist crawl (`football_checklist.py`): a block now rests the crawl 1, 2, 4, 8, 16, then 30 days
(doubling per block in a row) instead of only the rest of the UTC day; staged seasons still publish
meanwhile. A run that stops on our own request budget is no longer recorded as a block.
