# Stored picture index for the scanner (plan 24-C, step 3 parts 1 and 2)

**What it is.** The scanner compares a photo with reference pictures using a
fingerprint (`fingerprint_version` `dhash16-multicrop-rotate-v1`). On 4 Dec only
4,506 reference cards had a stored fingerprint (One Piece from 1 Oct, a few
Dragon Ball, no Pokémon), so most scans download candidate pictures while the
seller waits. This job stores the same fingerprint for every reference card with
a picture on a trusted host, in `tcg.recognition_provider_reference_fingerprints`.

**What it does not change.** The scan path is untouched: it still downloads
pictures it has no stored fingerprint for and still compares 8 candidates.
Removing the downloads and comparing every candidate (24-C step 3 parts 3–4)
wait for the coverage read-back below. No migration.

## Founder calls

Start (or continue) a run. Answers at once; the run works in the background.
```
POST /api/v1/recognition/reference-fingerprints/index
{"confirm": "INDEX_REFERENCE_PICTURES", "resume": true,
 "max_rows": 20000, "time_budget_seconds": 7200}
```
Optional: `"system_code": "POKEMON_TCG"`, `"language": "English"`,
`"resume": false` to start again from the beginning (retries earlier failures).

Read coverage:
```
GET /api/v1/recognition/reference-fingerprints/status
```

Script (same job, from a shell with production settings):
```
PYTHONPATH=backend python backend/scripts/reference_fingerprint_index.py \
  --actor-user-id <founder user id> --confirm INDEX_REFERENCE_PICTURES --max-rows 20000
PYTHONPATH=backend python backend/scripts/reference_fingerprint_index.py --actor-user-id <id> --status
```

## How a run behaves
- One run at a time (advisory lock); platform admin only.
- Batches of 200 in a fixed order; the cursor is saved after every batch in
  `tcg.reference_sync_runs` (source `reference_fingerprint_index`), so a run cut
  by a deploy continues where it stopped.
- Skips rows already current (same picture URL and fingerprint version) and TCG
  Pocket printings (digital; the scan never offers them).
- Polite: at most two requests at a time per picture host, 0.25 s between
  starts; a host that fails 5 times in a row is left alone for the rest of the
  run (its rows stay for the next run).
- Stops at the row cap, the time budget, or before a batch that would take the
  table past 100 MB (about 870 bytes a row today, so roughly 60 MB when full).
- Reasons (ours): `UNTRUSTED_HOST` (never requested), `DOWNLOAD_FAILED`
  (host down, HTTP error, wrong type, too large or too small: the shared
  download does not say which), `IMAGE_UNREADABLE`, `HOST_PAUSED`, `NOT_WRITTEN`.
- The fingerprint is computed by the scan's own code (`_fingerprints` after the
  shared bounded download); a test asserts it equals `reference_image_hashes`.

## New cards
After a reference source loads successfully in the daily catalogue sync,
`index_after_reference_sync` fingerprints one batch of at most 100 unindexed
cards of that game, newest sets first, within 30 s. No second scheduler; it does
nothing while a founder run holds the lock and never fails the import.

## Known gap
Japanese Pokémon pictures from `www.pokemon-card.com` are not on the scan's
trusted-host list, so they are counted as `UNTRUSTED_HOST` and not fetched.
Adding that host changes what the scan downloads; it is left for the owner's
decision with the step 3 read-back.

## 4 Dec fix: the Pokémon run
- **Cause:** the "next 200 cards" query joined the fingerprint table and ordered
  by a different column order than the primary key; for Pokémon the planner
  joined 33,430 cards through a non-unique index and hit the 15 s statement limit
  after one batch (run FAILED, `TimeoutError`). The first batch was also CardTrader's
  180 px `preview_` thumbnails, which the scan's decoder (200 px minimum) cannot
  read; five in a row paused cardtrader.com for the whole run (91 rows skipped).
- **Now:** cards are paged in primary-key order (index range reads, about 40 ms)
  and already-indexed cards are found by the fingerprint table's unique key. Only
  failed downloads pause a host, and only for a while (30 s, doubling, at most
  10 minutes; a 429/503 waits for its Retry-After and the row is asked again); a
  host is left for the next run only after four pauses or when a pause would
  outlast the run. A receipt left RUNNING by a deploy is closed by the next run.
  Cursors from before this change are not resumed (different order).
- **Unchanged and known:** CardTrader 180 px thumbnails (1,148 Pokémon rows) are
  undecodable by the scan's own hashing too, so they stay `IMAGE_UNREADABLE`;
  Japanese Pokémon on `www.pokemon-card.com` stays `UNTRUSTED_HOST`.
