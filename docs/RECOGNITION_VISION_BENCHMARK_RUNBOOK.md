# Vision benchmark on confirmed past scans (founder runbook)

Added 2 Dec 2026. Use it to choose faster AI-reading settings for the scanner from real evidence, without changing anything live.

## What it is

The scan spends ~16 of its ~20 seconds on the AI vision reading. Task 17c (PR #1209) made those settings tunable (image detail, output tokens, reasoning effort, optional fast first-pass model) and added a measuring harness. Only the production service has the provider key and the stored scan photos, so three founder-only routes run that same harness there:

| Route | What it does | Cost |
|---|---|---|
| `GET /api/v1/recognition/benchmark/profiles` | Lists the profiles, what each changes, and the server's current settings. | Free |
| `GET /api/v1/recognition/benchmark/candidates?limit=N` | Confirmed past scans usable as ground truth, newest first, with a count per game. Ids and card identity only. | Free, read-only |
| `POST /api/v1/recognition/benchmark/run` | Reads up to 20 of those photos with one profile and scores each answer. | One provider call per photo (two when a fast first-pass model is tried) |

**It only measures.** No setting is changed (the profile applies to that measurement alone), and nothing is written to recognition, media, inventory or settings tables. Each run writes two audit rows (`RECOGNITION_BENCHMARK_STARTED` / `_FINISHED`, entity type `RECOGNITION_BENCHMARK`) with the profile, settings, photo count and totals.

All three routes need a platform admin. The run also needs the confirm word `RUN_VISION_BENCHMARK`, refuses while another run is going (one at a time), never runs where `CI` or `GITHUB_ACTIONS` is set, and refuses before calling the provider if the audit migration is not applied.

## Before the first run (one-off, owner's yes for each)

1. Merge the PR and confirm the Railway deployment is SUCCESS.
2. Apply migration `database/migrations/20261202200000_recognition_benchmark_audit.sql` through the Supabase migration gate (dry run, then apply). It only adds one function, `tcg.record_recognition_benchmark_audit`. Until it is applied, `POST /run` answers 503 and nothing is sent to the provider. Rollback: `drop function tcg.record_recognition_benchmark_audit(text, uuid, text, jsonb);`.

## What counts as ground truth

A scan is a candidate only when all of these are true:

- the seller's **latest** answer on it is `CONFIRMED_TOP` (they confirmed the top result) or `CORRECTED_BY_SEARCH` (they found the right card by search). A later "none of these" removes it, and a later correction replaces an earlier answer;
- the photo the scan read is still stored. The scanner saves the same bytes as an inventory photo, so the photo's `content_sha256` equals the scan's `source_image_sha256`. Revoked, rejected or failed photos don't count;
- the selected catalogue product is a card in a scan game with a printed number and a name. The language is checked only when the catalogue has one.

The same photo scanned twice counts once. You only see scans of owners you belong to, because the founder's normal database access and row security apply.

Saved scan photos are Shopify Files. When the database row has no CDN address yet, the route asks Shopify for it (a read-only `node` query) and downloads it from `cdn.shopify.com` only. The address is never stored or returned. Each result row has `photo_matches_scan`: true when the downloaded bytes are exactly the ones scanned. If Shopify served a re-encoded copy it is false, but the photo is still the same physical card. The photo is then prepared exactly as the scanner sends it (at most 1500 px, JPEG quality 88).

**Today's set is small.** A read-only count on 2 Dec 2026 found **4** usable scans (3 One Piece, 1 Dragon Ball Super Fusion World) out of 15 confirmed ones. The rest were never saved with a photo. Four photos cannot separate the profiles. The set grows each time a seller confirms a scan and saves the card with its photo. Check `/candidates` first, and treat any comparison on fewer than ~15 photos as a smoke test, not a decision.

## How to run: "today" against two or three candidate profiles on the same photos

Run these from the browser console on a signed-in **Founder HQ** page. Founder HQ's `app.js` provides `apiRequest(path, options)`, which adds your sign-in token, refreshes it if it has expired, and returns the parsed JSON:

```js
const api = (path, body) => apiRequest('/api/v1/recognition/benchmark' + path,
  body ? {method: 'POST', body: JSON.stringify(body)} : {});
```

1. **See what's available (free):**
   `await api('/profiles')` then `await api('/candidates?limit=20')`. Write down the `run_id`s and `count_by_game`.
2. **Baseline, "today":**
   `const today = await api('/run', {confirm: 'RUN_VISION_BENCHMARK', profile: 'today', limit: 20})`
   Keep `today.photos.map(p => p.run_id)` as **the set**. Every later profile must use the same ids so the comparison is fair.
3. **Candidate profiles on the same set,** one at a time and each after the previous one finishes:
   ```js
   const ids = today.photos.map(p => p.run_id);
   const lowEffort = await api('/run', {confirm: 'RUN_VISION_BENCHMARK', profile: 'low-effort', run_ids: ids});
   const autoLow   = await api('/run', {confirm: 'RUN_VISION_BENCHMARK', profile: 'auto-low-effort', run_ids: ids});
   const minimal   = await api('/run', {confirm: 'RUN_VISION_BENCHMARK', profile: 'minimal-effort', run_ids: ids});
   ```
   To try a combination that isn't listed, use `profile: 'custom'` with `overrides`, e.g. `{image_detail: 'auto', reasoning_effort: 'low', max_output_tokens: 1500}`. To try a fast first-pass model, add `overrides: {fast_model: '<model name>'}`.
4. **Time budget.** A run stops sending new photos once less than 20 s of its ~90 s budget is left. With the default `concurrency: 4`, 20 photos at ~16 s each fit. If some don't, `not_run` lists them and `message` says so. Run again with `run_ids: <not_run>` to finish the set and combine the two results. A photo already sent can take up to the provider timeout (45 s), so a response can come back a little after 90 s. Keep the same `concurrency` for every profile you compare.

Cost: each run is one provider call per photo. Four runs on 20 photos are 80 calls (more with a fast first-pass model). Check the `summary.tokens` totals after the first run.

## How to read the result

Each response has:

- `settings` and `models_used`: exactly what was measured;
- `summary.all_correct_rate`: the share of photos where game, printed number, name and (when known) language were all right. **This is the number that must not drop;**
- `summary.field_accuracy`: per field. The printed number (`card_number`) is the most sensitive to lower image detail;
- `summary.request_ms`: `mean`, `p50`, `p90`, `max` of the provider time per photo. **This is the speed number** (p50 is the typical scan, p90 is the slow tail a seller notices);
- `summary.tokens`: input, cached input, output, reasoning and total tokens across the run (cost);
- `summary.errors` and per-photo `error`: provider failures or `PHOTO_NOT_FOUND`. Don't compare runs that have errors on different photos;
- `photos[]`: per scan, the expected card, what was read, each check, the time and the tokens. Look at every photo a candidate profile got wrong that "today" got right.

**Choosing:**

1. Drop any profile whose `all_correct_rate` is below "today"'s, or that gets a printed number wrong that "today" got right. A wrong number means a wrong printing, which a seller has to catch.
2. Among the rest, prefer the lowest `request_ms.p50`, then the lowest p90.
3. Re-run the winner and "today" once more on the same ids. Provider times vary run to run, so a speed difference under ~2 s is noise on a small set.
4. Make sure every game in `count_by_game` was represented. A profile proven only on One Piece is unproven for Pokémon.
5. Write the chosen values down. Changing production is a separate step with its own yes: set `TCG_RECOGNITION_IMAGE_DETAIL`, `TCG_RECOGNITION_MAX_OUTPUT_TOKENS`, `TCG_RECOGNITION_REASONING_EFFORT` (and `TCG_RECOGNITION_FAST_MODEL` if used) on Railway, then confirm the deployment and do a phone scan test. The benchmark never sets these.

The audit rows (`select occurred_at, action, new_values from tcg.audit_events where entity_type='RECOGNITION_BENCHMARK' order by occurred_at desc`) keep each run's settings and totals for later comparison. Per-photo results are only in the response, so save the JSON.

## What it does not measure

Only the vision step. Database lookups, catalogue matching and picture comparison (the other ~4 s) are not included. A reading that's "all correct" here still goes through the scan's normal decision rules, which this doesn't change.

## Code

- `backend/app/recognition_benchmark.py`: routes, candidate query, photo loading, time budget, audit.
- `backend/app/recognition_vision_benchmark.py`: profiles, scoring, summary and the measuring loop, shared with the CLI `backend/scripts/recognition_vision_benchmark.py`.
- `database/migrations/20261202200000_recognition_benchmark_audit.sql`: the audit function.
- Tests: `tests/test_recognition_benchmark_routes.py` (fake provider, storage and database), `tests/recognition_benchmark_postgres.py` (real candidate SQL, row security and audit function in PGlite; runs in `ci.yml`).
