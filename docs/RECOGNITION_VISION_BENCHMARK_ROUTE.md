# Scan-vision benchmark on real scans (task 17d, founder only)

Scans take about 20 s, about 16 s of it the AI vision call. Task 17c made the
vision call tunable (defaults unchanged) and added a command-line harness, but
the harness needs the provider key and real card photos, and both exist only in
the production service. These routes run the same measurement inside the
service, on scans a seller has already confirmed.

Code: `backend/app/recognition_benchmark_api.py` (routes),
`backend/app/recognition_vision_benchmark.py` (scoring core shared with
`backend/scripts/recognition_vision_benchmark.py`). Tests:
`tests/test_recognition_benchmark_api.py`.

## Routes (platform admin only)

| Route | What it does | Cost |
|---|---|---|
| `GET /api/v1/recognition/benchmark/profiles` | Named settings sets, what each changes, the live settings | none |
| `GET /api/v1/recognition/benchmark/candidates?limit=N` | Confirmed scans with a stored photo (kept scan photo or saved inventory photo), newest first, count per game (N up to 200) | none (one read) |
| `POST /api/v1/recognition/benchmark/run` | Reads up to 20 of those photos with one profile and scores them | one paid AI call per photo (two if a fast model is set and unsure) |

Run body:

```json
{
  "confirm": "RUN_VISION_BENCHMARK",
  "profile": "today",
  "overrides": {"image_detail": "auto", "max_output_tokens": 2000, "reasoning_effort": "low"},
  "limit": 20,
  "run_ids": ["...optional: pin the exact scans..."],
  "concurrency": 2
}
```

- `profile`: `today`, `auto-detail`, `low-detail`, `low-effort`, `minimal-effort`,
  `auto-low-effort`, or `custom` (starts from `today`).
- `overrides` (all optional): `image_detail` (`high`, `auto`, `low`),
  `max_output_tokens` (800-16000, the range the live setting accepts), `reasoning_effort` (`none`, `minimal`, `low`,
  `medium`, `high`, or `unset` to leave it out), `model`, `fast_model`. The model
  defaults to the live `TCG_RECOGNITION_MODEL`; no fast model unless named.
- `limit` above 20 is reduced to 20 (the answer says so). `run_ids` (up to 20)
  reads exactly those scans; any that are not usable are listed in
  `not_usable_run_ids`.
- `concurrency` 1-4 (default 2, the scanner's own limit today).

The answer has, per photo, which of game, number, name and language were right,
what the AI read, the request time and token counts; in total the all-correct
rate, accuracy per field, request time (mean, p50, p90, max), wall clock, summed
tokens, the settings and the model(s) actually used, `matches_live_settings`, and
`run_ids` (keep these to compare profiles on the same photos).

## What counts as a usable scan

- The seller's **latest** label on the scan is a confirmation: `CONFIRMED_TOP`,
  `CORRECTED_TO_CANDIDATE` or `CORRECTED_BY_SEARCH` (the set quick-sell trusts).
  A later rejection supersedes an earlier confirmation.
- The chosen catalogue product is a `CARD` with a printed number, in a game the
  scanner knows. Expected answer = that product's game, number, name and
  language (a language the scanner does not name is not checked).
- **The photo is still stored**, in one of two places (the kept photo is used
  when both exist):
  - a **kept scan photo** (from 2 Dec 2026, owner decision "Yes, keep them";
    see [Kept scan photos](#kept-scan-photos) below): the scan's own bytes in
    private storage, recorded in `tcg.recognition_scan_photos` with the scan's
    SHA-256 and not marked deleted;
  - a **saved inventory photo**: when the seller saves the scan as the item's
    physical photo, the scanner uploads the same bytes, kept in Shopify Files
    as an inventory media asset with the same SHA-256 (active, not rejected,
    file READY on `cdn.shopify.com`).
  Scans from before the kept photos started, whose photo was never saved,
  cannot be benchmarked here.
- One row per photo (a photo scanned twice counts once).
- Row security applies: a platform admin sees scans of the owner accounts they
  belong to (the founders' own scans).

## Safety

- Platform admin only (route dependency plus the check inside each database
  transaction). The run needs the confirm word `RUN_VISION_BENCHMARK`.
- Never in CI (`CI` or `GITHUB_ACTIONS` set). Refused when the provider key is
  not configured.
- One run at a time: a second request while one runs gets 409. Production runs
  one API process, so this lock covers it; if the service ever runs several
  processes or replicas, each could run one.
- About 90 seconds: a new photo is started only while the time left is more
  than the average reading so far (20 s before the first finishes). Photos not
  started are listed in `skipped_for_time` and not charged; run again with those
  `run_ids` to finish the set. A photo already being read finishes (the provider
  timeout is 45 s), so a run can take up to about 2 minutes 15 seconds.
- Reads the database in a read-only snapshot; never writes to recognition
  tables, inventory or settings. Two audit rows in `tcg.marketplace_audit_events`
  against the founder owner running it (the app role may not write
  `tcg.audit_events`; needs migration
  `20261202220000_marketplace_audit_recognition_benchmark.sql`, until then every
  run is refused before any paid call) (`entity_type = RECOGNITION_BENCHMARK`):
  `..._STARTED` before any paid call
  (if it cannot be written nothing runs) and `..._FINISHED` with profile, photo
  count, accuracy, timing and tokens.
- The answer contains ids, card identity and readings only: no photo, no photo
  address, no owner, no key.

## Kept scan photos

Code: `backend/app/recognition_scan_photos.py`, `S3ObjectStorage.put_scan_photo`
/ `read_scan_photo` / `delete_scan_photo` in `backend/app/object_storage.py`.
Migration: `20261202233000_recognition_scan_photos.sql` (not applied yet).
Tests: `tests/test_recognition_scan_photos.py`, `tests/recognition_scan_photos_postgres.py`
(CI: `.github/workflows/recognition-scan-photos.yml`).

- **When:** after a card or sealed scan has answered (`EXACT_CANDIDATE`,
  `NEEDS_REVIEW` or `NO_MATCH`; not failed scans, not book scans, not a replay
  of an earlier scan). It runs as a background task after the answer is sent,
  so the seller never waits for it. A failure logs
  `SCAN_PHOTO_KEEP_FAILED code=...` with the scan id only and changes nothing
  else.
- **Where:** the private Supabase Storage bucket the app already uses
  (`TCG_OBJECT_STORE_BUCKET`, through the `TCG_SUPABASE_STORAGE_*` S3
  settings), key `<TCG_OBJECT_STORE_PREFIX>/scan-photos/<owner id>/<run id>.<jpg|png|webp>`,
  `Cache-Control: no-store`. Never signed (`signed_media_url` refuses the
  prefix), never public, never on a CDN. The bytes are read back only by the
  benchmark, server-side with the service's storage credentials; no link is
  ever made. Requires `TCG_OBJECT_STORE_ENABLED=true`; otherwise nothing is
  kept.
- **Record:** one row per scan in `tcg.recognition_scan_photos` (key, type,
  size, SHA-256 equal to the scan's `source_image_sha256`). The seller's own
  session writes it (RLS: own owner account; a trigger checks the scan and
  hash). The app role has SELECT and INSERT only.
- **Retention** (hourly cleanup, `run_scan_photo_cleanup_loop`):
  kept while the seller's latest feedback is `CONFIRMED_TOP`,
  `CORRECTED_TO_CANDIDATE` or `CORRECTED_BY_SEARCH`; deleted when the latest
  feedback is `REJECTED_ALL` (`REJECTED`), when there is no confirmation 30
  days after the scan (`NOT_CONFIRMED_30_DAYS`), or when the owner account is
  no longer active (`ACCOUNT_CLOSED`). The reason is re-checked under a row
  lock when the row is marked (a scan confirmed meanwhile is kept); then the
  object is deleted; then `object_removed_at` is set. A failed removal is
  retried on the next run. Rows are never deleted, and every insert and update
  is copied to `tcg.audit_events` by a trigger (as order labels are).
- **Switches** (default on): `TCG_SCAN_PHOTO_KEEP_ENABLED` and
  `TCG_SCAN_PHOTO_CLEANUP_ENABLED`. The cleanup also needs
  `TCG_CATALOGUE_MAINTENANCE_ACTOR_USER_ID` (it runs as that platform admin).
  Switching keeping off leaves kept photos to the cleanup; switching the
  cleanup off stops deletions (photos then stay past 30 days).
- **Never on a listing:** listings use stock images only
  (`stock_listing_image.py`). No listing, Shopify, eBay or page code reads the
  table or the prefix (a test fails if one does).
- **Seller wording** (Scan page, `owner.html`): "Confirmed scan photos are kept
  privately to improve scanning; unconfirmed ones are deleted after 30 days."

## How to compare "today" with two or three candidate profiles

Calls are made as the signed-in founder (for example from the Founder HQ
session, whose request carries the sign-in token). Never paste the token into a
chat, file or URL. Each run of 20 photos is 20 paid vision calls; four profiles
is about 80 calls.

1. `GET .../profiles`. Note `live_settings`; if they differ from `today`
   (for example a fast model is set), use `custom` with overrides that match the
   live settings as the baseline.
2. `GET .../candidates?limit=50`. Check `per_game`: aim for a mix (Pokemon and
   One Piece at least, English and Japanese). Pick 20 `run_id`s with that mix;
   include a few hard ones (holo, small numbers) if you know them.
3. Baseline: `POST .../run` with `"profile": "today"` and `"run_ids": [the 20]`.
   If `skipped_for_time` is not empty, run again with just those ids and add
   the results together (keep the same profile).
4. Repeat step 3 with the same 20 ids for two or three candidates. Suggested
   order: `auto-detail`, `low-effort`, then `auto-low-effort`. Same
   `concurrency` every time.
5. Keep each JSON answer in Google Drive (not in this repository).
6. Choose:
   - Discard any profile whose **card-number accuracy** or **all-correct rate**
     is lower than `today`'s on the same photos (a misread number means a wrong
     card offered). With 20 photos, one photo is 5 points: treat a one-photo
     drop as a real drop unless a repeat run shows it was noise.
   - Discard any profile with more `errors` than `today`.
   - Of the rest, pick the lowest **p50 request time**; use p90 to break ties
     (the slow tail is what sellers feel on a batch).
   - If nothing is at least as accurate as `today`, keep `today`.
7. Owner's yes, then set the matching Railway variables
   (`TCG_RECOGNITION_IMAGE_DETAIL`, `TCG_RECOGNITION_MAX_OUTPUT_TOKENS`,
   `TCG_RECOGNITION_REASONING_EFFORT`) and do the phone test in
   [RECOGNITION_SCAN_SPEED.md](RECOGNITION_SCAN_SPEED.md) (1 card under 8 s,
   10 cards under 30 s).

## Not verified before merge

- Kept scan photos: the migration `20261202233000_recognition_scan_photos.sql`
  is not applied; until it is, every keep attempt logs
  `SCAN_PHOTO_KEEP_FAILED code=RECORD_...` and removes its uploaded object, the
  cleanup logs `SCAN_PHOTO_CLEANUP_LOOP_FAILED` hourly, and the candidate query
  fails (the benchmark routes answer 500) because the table does not exist.
  Apply the migration before or with the deploy. The PostgreSQL test runs in CI
  only (no local database was available when it was written).
- After applying: refresh `tests/fixtures/tcg_api_production_grants.json` with
  its query (the `tcg.recognition_scan_photos` entry was added by hand).

- The candidate query has only been checked by unit tests with a fake
  database (its conditions are asserted as text); it has not been run against
  the production schema. First call after deploy: `GET .../candidates` and
  check the count is plausible.
- How many confirmed scans have a saved photo (could be few if sellers rarely
  save the scan as the item photo).
- That `cdn.shopify.com` serves the saved photo to the server without a
  redirect (a redirect is refused and shows as `PHOTO_HTTP_3xx`).
- Real accuracy and timing per profile: that is what the routes are for.
