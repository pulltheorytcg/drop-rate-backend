# Scan speed (task 17c, 2 December 2026)

Measured on 29 Nov and 2 Dec 2026: a scan takes about 20 s, of which 15–16.5 s is
the AI vision reading; two photos are read at a time, so 4 cards take about 45 s
and 10 cards about 100 s. Goal: a clear card in under 8 s and 10 cards in under
30 s once the vision settings are tuned in production.

This change makes the slow parts tunable and measurable. **With every setting at
its default, a scan sends the same vision request and reaches the same decision as
before.** Nothing here can mark a match exact or select a card for the seller.

## What changed

| Area | Change | Files |
|---|---|---|
| Vision request | Image detail, output token limit and reasoning effort are settings. Reasoning effort is sent only to models that take it (o-series, GPT-5 onwards, not `-chat`); if the provider refuses it (a 400 whose error body names the `reasoning` parameter: `param` is `reasoning`/`reasoning.effort`, or code `unsupported_parameter`/`unsupported_value` with "reasoning" in the message), the same request is sent once without it, that is recorded, and the process stops sending that value. Any other 400 (bad photo, other parameter) is reported as before and changes nothing. | `recognition_vision.py`, `settings.py` |
| Faster first pass | Optional (off). With `TCG_RECOGNITION_FAST_MODEL` set, that model reads first; its reading is used only when it is "sure" (below), otherwise or on any error the main model reads the photo as today. | `recognition_vision.py` (`observe_with_first_pass`) |
| Telemetry | Each run's `provider_evidence->'vision_telemetry'->'settings'` records the model, detail, tokens, reasoning effort and the first-pass outcome; `provider_evidence->'reference_downloads'` and `'db_connections_per_scan'` record the limits used. | `recognition.py` |
| Quick guess | `POST /api/v1/recognition/quick-match` returns a suggestion from the reference-picture index alone, before the AI reading. Order: signed in → body size from `Content-Length` (and a streaming cap; same 12 MB image limit as `/resolve`; 413) → a per-seller quick-match slot (busy = `BUSY`, nothing done) → seller account resolved (same rule as a scan) → only then the photo is read, validated, decoded and scored. The scanner shows "Quick guess: … · checking…"; nothing can be added from it; the full reading replaces it and, if it disagrees, the seller sees "Corrected after full check" and why. | `recognition_speed.py`, `recognition.py`, `scanner-flow.js` |
| Shared hint lookup | The quick match and the full scan of the same photo share one fingerprint lookup (in-process, per user, 2 minutes). | `recognition_speed.py` |
| TCGdex | The finish lookups (normal, holo, reverse) run together (at most 3) and successful answers are kept in-process for an hour (256 entries); empty answers (no set, no card) only 5 minutes. 404s, rate limits and errors are never kept. Same evidence, fewer calls (6 → 2 for a three-finish Pokémon lookup). | `recognition_engine.py`, `tcgdex_client.py` |
| Picture downloads | A per-scan cap on reference-picture downloads (cache hits free). Default 24 = the most a scan could download before (8 + 8 + 8), so no change until lowered. Within each source (catalogue, provider) the likeliest candidates (current score) are downloaded first, so a lowered cap skips the least likely; the sources still share the cap as they run. Skipped pictures are named in `provider_evidence->'reference_downloads'->'skipped'` (candidate and URL, up to 24). | `recognition_images.py` |
| Paying twice | The scanner no longer sends `force_refresh: true` with every new photo (nor does the old batch capture). Only the explicit "Retry this photo" tap does. The same photo sent twice now returns the first reading instead of paying again; if that earlier run FAILED, the scanner reads it again once automatically (a failed run gave no answer, so a successful reading is never paid twice), and a second failure shows "Retry this photo". | `scanner-flow.js`, `owner-recognition.js` |
| Concurrency | The scanner reads `scan_settings.max_concurrent_scans` from `GET /recognition/status` (default 2) and the server refuses a seller's scans beyond a per-user cap with 429 before any work; the scanner waits 2 s and sends again. Time spent waiting does not count against the scanner's 70 s reading time limit. | `recognition_speed.py`, `recognition.py`, `scanner-flow.js`, `owner-recognition.js`, `recognition-scanner.js` |
| Database connections | Derived from the pool (below). One photo (its scan and its quick match together) holds at most C pooled connections at once; its five evidence lookups used to take up to four together. All scans and quick matches together hold at most the scan budget S. None opens a connection inside another, so they queue, never deadlock. No connection is held across the vision call. | `recognition_speed.py`, `recognition.py` |
| Counter | "N reading · N waiting · N to check · N ready" (plus "N added" and the known value) in every scan mode, from the real queue. "Waiting" (shown when not zero) is queued photos and photos waiting for a free reading slot. | `scanner-flow.js` |

## Settings (Railway variables)

| Variable | Default (= today) | Allowed |
|---|---|---|
| `TCG_RECOGNITION_IMAGE_DETAIL` | `high` | `high`, `auto`, `low` |
| `TCG_RECOGNITION_MAX_OUTPUT_TOKENS` | `3000` | 800–16000 |
| `TCG_RECOGNITION_REASONING_EFFORT` | empty (not sent) | empty, `none`, `minimal`, `low`, `medium`, `high` |
| `TCG_RECOGNITION_FAST_MODEL` | empty (off) | a model name; equal to `TCG_RECOGNITION_MODEL` = off |
| `TCG_RECOGNITION_FAST_MODEL_TIMEOUT_SECONDS` | `20` | 5–45 |
| `TCG_RECOGNITION_CLIENT_CONCURRENCY` | `2` | 1–6 (the scanner is told the lower of this and the cap) |
| `TCG_RECOGNITION_PER_USER_MAX_IN_FLIGHT` | `4` | 1–12, per API process; an upper bound, the pool may allow fewer (below) |
| `TCG_RECOGNITION_DB_CONNECTIONS_PER_SCAN` | `2` | 1–5; an upper bound, the pool may allow fewer (below) |
| `TCG_RECOGNITION_REFERENCE_DOWNLOADS_PER_SCAN` | `24` | 0–48 |
| `TCG_RECOGNITION_QUICK_MATCH_ENABLED` | `true` | boolean |

Invalid values stop the API at start-up with the variable's name (as every other
setting). Non-default vision settings add a suffix to the scan's idempotency key, so
a reading made with other settings is never replayed as if it were today's.

## Database pool budget (derived, not a setting)

The API request pool is `TCG_DB_POOL_MAX` = P connections per process (5 today).
Scans must never take all of it, so sign-in, pages and saving a sale always have a
reserve:

| | Formula | P = 5 (today) | P = 12 |
|---|---|---|---|
| Reserve for the rest of the app | R = max(2, ceil(P / 4)) | 2 | 3 |
| Scan budget (all scans and quick matches together, hard limit) | S = max(1, P − R) | 3 | 9 |
| Connections per photo (scan + its quick match) | C = min(`_DB_CONNECTIONS_PER_SCAN`, S) | 2 | 2 |
| Scans per seller at once | U = min(`_PER_USER_MAX_IN_FLIGHT`, max(2, S // C)) | 2 | 4 |
| Photos the scanner sends at once | min(`_CLIENT_CONCURRENCY`, U) | 2 | 2 (4 once the setting is raised) |

At P = 5 a seller reads two photos at a time, as on `main`, but scans can no longer
take every connection (on `main` two scans could ask for 8 of the 5). Raising
`TCG_DB_POOL_MAX` opens the budget automatically. Every run records the values used in
`provider_evidence->'scan_capacity'`.

All of this is per API process: each process has its own pool of P, so S holds per
process. Production runs **one uvicorn process on one replica** (start command
`uvicorn app.main:create_app --factory --app-dir backend`, no `--workers`,
`numReplicas: 1`; `CODE_IMPROVEMENTS.md` I2), so U is also the real per-seller limit.
With more processes a seller could have U per process. Not counted in S: a comic/book
scan's book-research connection (`book_recognition.py`, one at a time, after the
reading).

## Rules that decide "sure" and "quick guess"

**First pass is sure** only when all hold (the same cut-offs the scanner and the
decision rules already use): object is an ungraded card with confidence ≥ 0.90; a
supported game with confidence ≥ 0.90; language **English** with confidence ≥ 0.85; a
name with confidence ≥ 0.85; a printed number with confidence ≥ 0.85; set name or
printed set code with confidence ≥ 0.85; rarity, art treatment and finish confidence
each ≥ 0.85; art treatment empty or ordinary (base/standard/regular/normal/none); no
word suggesting another printing with the same number (alternate/alt, parallel, promo,
manga, SP, SEC, special, full art, secret, illustration, textured, serial, stamp,
prerelease, extended, borderless, showcase, anniversary, reprint, gold, treasure,
winner, judge, championship, tournament, event, etched, retro, signature/signed,
misprint, error) in the art treatment, rarity, finish, visible markers or notes; image
quality not POOR; no counterfeit concerns noted. Sealed products, books, graded slabs,
non-English cards and anything that may be a special printing always use the main
model. Magic finishes are left empty unless printed, so most Magic photos will go to
the main model too. Still off by default.

**Quick match** only when the best reference-picture match is against **approved
artwork** (VERIFIED fingerprint; PROVISIONAL is retrieval-only), has similarity
**≥ 0.94** (the bar the scoring code already sets for repeated human-verified scans to
count as exact-printing visual evidence; unrelated photos score about 0.5–0.65, and
0.90 is the code's "strong visual support"), and every other printing **the lookup can
see** is at least **0.10** behind (the decision rules' default runner-up margin).
Reprints and parallels that share artwork fall inside the margin when they are seen.

It is a **guess, not a guarantee**: the lookup reads the 10,000 most recently updated
reference fingerprints of every game (the game is not known before the AI reading,
and widening the window means scoring more rows in Python for every photo), so a
parallel or alt art outside that window cannot count as a runner-up. That is why the
API marks it `certainty: QUICK_GUESS` with `runner_up_scope:
RECENT_REFERENCE_WINDOW_ALL_GAMES`, the scanner says "Quick guess … checking…", it is
never selectable, and the full scan replaces it.

## How to run the measuring harness

`backend/scripts/recognition_vision_benchmark.py` reads each photo through the same
vision adapter a scan uses and reports, per photo and in total, whether game, printed
number, name and language were right, and the time per reading (mean, p50, p90, max,
wall clock). It does not touch the database.

1. Put 30–50 clear card photos in a folder (a fixed test set: the same photos for every
   run; mix games, languages, holo glare and a few hard ones).
2. Write `expected.csv` with the header `file,game,card_number,name,language`.
3. Run once per profile, same photos, same concurrency:

```
PYTHONPATH=backend python backend/scripts/recognition_vision_benchmark.py \
  --photos ./scan-test-set --expected ./scan-test-set/expected.csv \
  --profile today --call-provider --concurrency 4 \
  --out today.json --record today-answers.json
```

Profiles: `today`, `auto-detail`, `low-detail`, `low-effort`, `minimal-effort`,
`auto-low-effort`, or `custom` with `--detail`, `--max-output-tokens`,
`--reasoning-effort`; add `--fast-model <name>` to measure a first pass. It refuses
without `--call-provider` (it costs money) and always refuses when `CI`,
`GITHUB_ACTIONS` or `RAILWAY_ENVIRONMENT` is set. `--replay answers.json` re-scores a
recording with no network (what the tests do).

The same measurement can run inside the live service on seller-confirmed scans,
without copying photos or the key: see
[RECOGNITION_VISION_BENCHMARK_ROUTE.md](RECOGNITION_VISION_BENCHMARK_ROUTE.md).

## Production steps left for the owner's session (in order, each needs the owner's yes)

1. Merge and deploy this change (check no catalogue or price job is RUNNING first).
   With defaults, expect the same results; the scanner still reads two at a time; the
   quick match appears only where approved artwork matches strongly.
2. Raise the database pool: set `TCG_DB_POOL_MAX` to about 12 on Railway (and check
   Supabase's connection limit still has room: per replica = pool + job pool + 1).
3. Then raise `TCG_RECOGNITION_CLIENT_CONCURRENCY` to 4 (the per-user cap is already 4).
4. Run the harness on the fixed test set with `today`, then `auto-detail`,
   `low-effort`, `auto-low-effort` (and a fast model if one is chosen). Keep the photos
   and the JSON reports in Google Drive, not in this repository.
5. Choose the settings: the fastest profile whose all-correct rate and card-number
   accuracy are not lower than `today`'s. Set the matching variables on Railway.
6. Phone test: 1 clear card (target under 8 s) and 10 cards (target under 30 s); read
   `provider_evidence->'timings_ms'->'pipeline_before_persist'` and
   `->'vision_telemetry'->'settings'` for those runs.

## Not proven without the live provider

How fast and how accurate each setting is; whether the configured model accepts each
reasoning-effort value (a refusal falls back safely; each API process then stops
sending it, so it costs one refused request per process; only an error that names
the reasoning parameter counts, so if the provider words a refusal differently the
scan fails with "rejected" instead of falling back); whether `detail: low/auto` keeps tiny printed card
numbers readable; how often a fast model is "sure". The quick match's real hit rate
depends on how much approved artwork is fingerprinted.
