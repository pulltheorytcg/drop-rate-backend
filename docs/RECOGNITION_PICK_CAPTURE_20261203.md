# Scan answers kept when the seller chooses (package 24-B, 3 December 2026)

## What was wrong

A scan's answer (`tcg.recognition_feedback`) was written only when "Add to collection" was pressed. Choosing a
suggestion or a search result changed the screen and nothing else, so a scanning session that ended without Add
left no record of what any card was. Graded slabs wrote no scan row at all, so slab accuracy could not be measured.
Without answers, no scanner change can be proven better or worse.

## What changed

| | Before | Now |
|---|---|---|
| Choosing a card in the review sheet | local only | saved at once: `POST /api/v1/recognition/runs/{id}/feedback` (the existing route), `notes` = `chosen from scan suggestions` or `chosen from search` |
| The same choice sent twice | two rows | one row (the route answers with the row it already has) |
| A different choice | a new row at Add | a new row at once, `supersedes_feedback_id` = the previous one |
| "Add to collection" | answer, then intake | intake only (the answer is already saved; a card the scanner matched by itself is answered at Add as before) |
| Removing a scan with nothing chosen | nothing | `REJECTED_ALL`, `notes` = `none of these: scan removed` (or `… after searching`) |
| Leaving without adding | everything lost | "N cards waiting to be added" next time, with **Add all** and **Discard** |
| Graded slab | no scan row | a `tcg.recognition_runs` row and feedback like a raw card, still review-required |
| Measuring | hand-written SQL | `GET /api/v1/recognition/scoreboard` (platform admins) |
| Comparing settings | newest 20 confirmed photos | fixed test set `v1`, up to 200 photos |

Nothing joins a collection without the seller pressing Add. `owner_recognition_intake` is unchanged: it still
refuses an item without an answer row, and still refuses a ruled-out row confirmed as the engine's own answer.

## Routes

- `POST /api/v1/recognition/runs/{id}/feedback` — unchanged contract. New: when the scan's current answer already
  is this outcome and card, nothing is written and the answer carries `feedback_replayed: true`. The scan row is
  locked first, so two identical requests at the same moment still write one row. A graded-slab scan's answer never
  becomes a picture-learning example (`SLAB_SCAN_NOT_TRAINABLE`).
- `GET /api/v1/recognition/waiting` — the caller's own card scans from the last 30 days whose current answer names a
  card and that have no inventory item (the seller intake stores the scan id in `source_record`, the founder intake
  in its notes). Read from the database every time; nothing is kept in the browser. Slabs and non-card products are
  not listed: they are added from their own review screens.
- `POST /api/v1/recognition/runs/{id}/discard` — stop listing one of the caller's own picked scans
  (`recognition_runs.intake_dismissed_at`). The answer is kept exactly as it was: it is still what the card was.
  Repeating it changes nothing. Another seller's scan is a 404. Refused (409) for a scan already in the collection
  or one with no saved choice, and until the migration is applied.
- `GET /api/v1/recognition/scoreboard?from=&to=` — platform admins, read-only. Dates like `2026-12-03` (a bare `to`
  date includes that whole day); default the last 30 days; at most 366 days.
- `POST /api/v1/recognition/test-set/freeze` with `{"confirm": "FREEZE_TEST_SET"}` — platform admins. Fixes test set
  `v1`. `GET /api/v1/recognition/test-set/v1` says how many scans it holds per game (no ids, no photos).
- `POST /api/v1/recognition/benchmark/run` accepts `"test_set": "v1"`: only scans of the fixed set are read, and up
  to 200 of them (20 otherwise). Still one run at a time, still the confirm word, still the 90-second budget per
  run: a 200-photo set takes several runs, each naming the scans the previous one reported as skipped.

## Scanner screen

- A choice shows "Saving your choice…" and then nothing. If it cannot be saved the card shows
  "Couldn't save your choice: <reason>." with **Retry**, the choice stays on screen, and that card cannot be added
  until the choice is saved. Other cards are not held back.
- Choices for one scan are sent one at a time in the order made, so the last one is the current answer.
- A library suggestion that is not yet a catalogue card is linked when it is chosen (the same server calls Add
  used to make), because an answer must name a catalogue card. A storage-catalogue printing that still needs its
  finish chosen is recorded at Add, as before.
- Removing a scan the seller had chosen a card for keeps that answer and discards the scan from the waiting list.
  Removing a scan the scanner matched by itself, which the seller never touched, records nothing.
- A slab's choice is recorded against the slab's own scan row. It never blocks adding the slab: grade and
  certificate are still confirmed by the seller on the slab sheet ("slab review required").
- The waiting line sits in the camera view where this session's scans will appear and gives way to them; it is
  repeated at the top of the review list. **Add all** reads the list again first (another tab or device may have
  added some), then calls the normal intake once per card with that answer's id as the idempotency key.

## Slab scan rows

`POST /api/v1/grading-certificates/scan` now also writes one `tcg.recognition_runs` row and returns its id as
`recognition_run_id` (null when it could not be written; the slab reading itself never fails because of it):
status and decision `NEEDS_REVIEW`, never a top card, `risk_flags` `["SLAB_REVIEW_REQUIRED"]`, and in
`ai_observation`: `object_type` `GRADED_CARD`, `scan_kind` `SLAB`, the label's card number and confidence where a
raw card's are, and the whole label reading under `label`. `provider_evidence.timings_ms.vision` holds the reading
time. The label suggestions shown for the slab are stored once as that scan's candidates, in the order shown.
The slab photo is not kept. No table check refused any of this, so there is no schema change for slabs.

## Scoreboard

Per game, raw card or graded slab, and sleeved or not (sleeved = the reading's notes match
`sleeve|toploader|top loader|holder`), plus a total, for scans made in the period:

- scans, failed scans, answered scans (the current answer names a card), "none of these";
- first suggestion was the card kept; kept card within the first three; kept card not offered;
- card number read with confidence (>= 0.8) and left blank;
- whole-scan and AI-reading time, p50 and p90 (`provider_evidence.timings_ms`: `pipeline_before_persist`,
  `vision`);
- photo-check refusals by reason and "Use anyway" (`provider_evidence.capture_quality`).

A kept card counts as offered when it matches a suggestion that was not ruled out, by catalogue id or by the
library printing id in the card's profile (`catalogue_product_profiles.attributes->>'provider_id'`), whatever the
answer's outcome. "First" means the first suggestion that was not ruled out.

The counts reproduce this reference query (checked on a fixture in
`tests/recognition_pick_capture_postgres.py`, which runs both against the same database):

```sql
with fb as (select distinct on (run_id) * from tcg.recognition_feedback order by run_id, created_at desc),
j as (select r.system_code g, (r.ai_observation->'notes')::text ~* 'sleeve|toploader|top loader|holder' sleeved,
  (select min(c.rank) from tcg.recognition_candidates c
     left join tcg.catalogue_product_profiles pr on pr.catalogue_id = fb.selected_catalogue_id
    where c.run_id = r.id and not c.hard_rejected
      and (c.catalogue_id = fb.selected_catalogue_id or c.provider_id = pr.attributes->>'provider_id')) sel_rank,
  (select min(c.rank) from tcg.recognition_candidates c where c.run_id = r.id and not c.hard_rejected) first_rank
  from fb join tcg.recognition_runs r on r.id = fb.run_id where fb.selected_catalogue_id is not null)
select g, sleeved, count(*) answered,
  count(*) filter (where sel_rank = first_rank) first_right,
  count(*) filter (where sel_rank <= first_rank + 2) top_three,
  count(*) filter (where sel_rank is null) not_offered
from j group by g, sleeved order by g, sleeved;
```

The route differs from that query in three deliberate ways: it is limited to the period asked for; it also
splits raw cards from slabs; and it applies the label policy below.

### Label policy

An answer is counted only when its provenance is in `recognition_label_policy.TRAINING_ALLOWED_LABEL_SOURCES`.
The scan's current answer is chosen first and the policy applied after, so an earlier allowed answer never stands
in for a later one that is not allowed. Answers taken from the outside recognition helper are left out, no figure
about that helper is computed, and the number of answers left out is not reported either. While the helper is
switched on, the answered scans are therefore not a random sample; the route's `note` says so. Timings and photo
checks cover every finished scan. The same policy decides which scans enter the test set.

### What the account can see

Row-level security shows a platform admin the scans of their own owner account only. The scoreboard, the test set
and the benchmark therefore cover the founder account's scans, not other sellers'. That matches how the test
session is run (the owner scans on the founder account).

## Fixed test set v1

Freezing takes, among the scans the admin can see, those whose current answer is a confirmed card under the label
policy and whose own photo is still kept privately (`tcg.recognition_scan_photos`, not deleted), and stores their
ids in `tcg.recognition_test_set_runs`. It happens once: a second freeze returns the same set and changes nothing.
Rows cannot be updated or deleted (trigger), and the app role has no UPDATE or DELETE on the table. Slabs are not
in it (no slab photo is kept). Photos stay private: nothing here signs or returns one, and retention is unchanged
(a kept photo of a confirmed scan is not due for deletion).

## Migration (apply through the Supabase migration gate, not by hand)

`database/migrations/20261204103000_recognition_pick_capture.sql`, additive (dated after the newest migration on `main`, so the gate applies it in order):

1. `tcg.recognition_runs.intake_dismissed_at timestamptz` (nullable). Covered by the existing UPDATE grant and
   `api_update` policy (own scans only) and the existing audit trigger.
2. `tcg.recognition_test_set_runs` (ids only), RLS on, SELECT and INSERT for `tcg_api` (platform admins only by
   policy), no UPDATE/DELETE/TRUNCATE, immutable and audited by the existing recognition trigger functions.

Until it is applied: picks are saved, the waiting list works without Discard, slab scan rows are written, the
scoreboard works; Discard, freezing and `test_set` answer 409. Order: apply the migration, then deploy (either
order is safe). Rollback, if never used: drop the table and the column (written at the top of the file).

## Tests

- `tests/recognition_pick_capture_postgres.py` (workflow `recognition-pick-capture.yml`): the real routes as
  `tcg_api` on the repo's own recognition migrations: duplicate pick (also two at once), supersede, wrong owner,
  pick-leave-return, added scans, discard (idempotent, audited, two at once), slab row and answer before the
  migration, scoreboard equal to the reference query, outside-helper answers left out, freeze once, RLS and
  immutability of the test set, benchmark reading exactly the set.
- `tests/test_recognition_pick_capture.py`, `tests/test_cardsight_label_policy.py` (tripwire extended),
  `tests/test_recognition_benchmark_api.py` (cap and `test_set`).
- `tests/ui/scanner-picks.cjs`: pick saved at once, retry, removal, waiting list, slab.

## Not verified here

Nothing was run against production or a real phone. The 200-photo benchmark was exercised with fakes only (it
makes paid AI calls). The waiting line's layout was checked in a desktop browser at phone sizes, not on a device.
