# Football listing sweep (19 Dec 2026)

Switch `TCG_FOOTBALL_LISTING_SWEEP_ENABLED` (default off), share of the day
`TCG_FOOTBALL_LISTING_SWEEP_DAILY_CALLS` (default 300, at most 1,500), migration
`20261219130000_football_listing_observations.sql` (not applied). Code: `backend/app/football_listing_sweep.py`.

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
