# CardSight as the scanner's first suggestion, while we build our own (3 December 2026)

Owner decision, 3 Dec 2026: use CardSight (cardsight.ai, a commercial card-recognition
API) as a live stopgap in the in-app scanner first (later Live Check), while our own
model is built. For the games it covers it gives the **first suggestion** in the seller's
review. Our own engine still runs on every scan: its suggestions are the alternatives, it
is the fallback whenever CardSight can't help, and it is measured in the background
("shadow mode"). The seller always confirms; nothing is auto-confirmed.

Terms checked on 3 Dec 2026 (not legal advice): <https://cardsight.ai/terms>,
<https://cardsight.ai/tdm-policy>. Comparison with Ximilar: `Drop Rate - Documents/
CARDSIGHT-VS-XIMILAR-TERMS-2026-12-03.md` (owner's documents folder, not in this repo).

## Switching it on (owner)

1. Apply migration `database/migrations/20261203090000_recognition_label_provenance.sql`
   (additive; see below). **CardSight stays off until it is applied**, because every
   answer must record where its label came from.
2. In Railway (`drop-rate-api-live`), set:

   | Variable | Value | Notes |
   |---|---|---|
   | `TCG_CARDSIGHT_API_KEY` | (already set) | Never printed, logged or sent to the phone. |
   | `TCG_CARDSIGHT_ENABLED` | `true` | The master switch. `false` (or unset) turns it off at once; the scanner is then exactly as before. |
   | `TCG_CARDSIGHT_MONTHLY_ALLOWANCE` | `5000` | Default. The plan's included calls a month; resets on the 1st. |
   | `TCG_CARDSIGHT_ALLOW_OVERAGE` | `false` | Default. When the included calls are used, stop calling CardSight (no surprise charges). `true` allows paid calls beyond the plan (charged per call). |
   | `TCG_CARDSIGHT_REQUESTS_PER_SECOND` | `5` | Default. Leaves headroom under the plan's rate limit. |

   Everything else has a safe default (table at the end).
3. After the deploy, check the live connection: `GET /api/v1/recognition/cardsight/health`
   (founder only). It should say `reachable: true`, `key_accepted: true`, `active: true`,
   and show calls used this month. Optionally identify one test photo with
   `POST /api/v1/recognition/cardsight/test-identify` (below).

## How a scan works now

1. Our AI reading names the game (unchanged).
2. If the switch is on, a key is set, the migration is applied, the item is a card (not
   sealed, not a book) and the game is covered (`TCG_CARDSIGHT_GAMES`, default Pokémon,
   One Piece, Magic), CardSight is asked **alongside** our own evidence lookups.
3. **Only the card is sent**: the photo is re-encoded (all metadata, including location,
   is dropped), cut to the card's shape in the centre of the frame and scaled to at most
   1024 px. No seller, owner, user or scan id is sent. CardSight may train on the images we
   send (terms §8(b)), which is why only the card goes.
4. CardSight's best card is **mapped onto our catalogue**: one of our own suggestions with
   the same collector number (and set total when both have one), an agreeing name, the same
   language and the same parallel; otherwise exactly one printing from our reference
   library (the existing lookup). Never one parallel for another; ambiguous or missing
   means no CardSight suggestion.
5. The seller's review shows that card **first**, labelled "Suggested by CardSight · check
   it", with our own suggestions after it. It is never pre-selected; when it disagrees
   with our own exact match, nothing is pre-selected. All review rules are unchanged.
6. Any CardSight problem (off, no key, uncovered game, timeout, error, breaker open,
   allowance used, low confidence, nothing mapped) means our own scanner, exactly as
   before. The seller never sees a CardSight error.

## Never fails a scan

- **Timeout:** each call has a strict timeout (`TCG_CARDSIGHT_TIMEOUT_SECONDS`, 3.5 s) and
  at most **one** quick retry on 429, 5xx or timeout (a `Retry-After` longer than 1 s is
  respected by not retrying). Once our own result is ready the scan waits at most
  `TCG_CARDSIGHT_SCAN_WAIT_SECONDS` (1.5 s) more; a late answer is dropped.
- **Circuit breaker:** after `TCG_CARDSIGHT_BREAKER_FAILURES` (5) failures in a row,
  CardSight is skipped for `TCG_CARDSIGHT_BREAKER_COOLDOWN_SECONDS` (300 s), then one probe
  call decides whether to close it again. In-process state; logged as
  `CARDSIGHT_BREAKER state=OPEN|HALF_OPEN|CLOSED`.
- **Pacing:** calls are spaced to `TCG_CARDSIGHT_REQUESTS_PER_SECOND` (5). A call that
  would wait more than 1 s is skipped (our own scanner), never queued.
- **Allowance:** usage is read from `GET /v1/subscription/` (every 15 min, and before the
  first call of the process or month) and every call is counted by us **before** it is
  made, so our count is never below CardSight's. With overage off, when the included
  calls are used CardSight is not called again until the 1st. If usage cannot be read at
  all, CardSight is paused (it does not call blind) and an alert says so. A 402, or a
  403/429 that mentions quota/limit/credit, is read as CardSight refusing: paused until
  the next usage check.
- **Founder alerts** (Action Required, category AUTOMATION, raised as the maintenance
  actor, resolved automatically when it recovers):
  `CARDSIGHT_ALLOWANCE_80` and `CARDSIGHT_ALLOWANCE_95` (share of included calls used;
  `TCG_CARDSIGHT_ALERT_THRESHOLDS=0.80,0.95`), `CARDSIGHT_ALLOWANCE_EXHAUSTED` (included
  calls used with overage off, or CardSight refused), `CARDSIGHT_OVERAGE_STARTED` (paid
  calls began; overage on), `CARDSIGHT_UNAVAILABLE` (breaker open),
  `CARDSIGHT_USAGE_UNKNOWN` (usage could not be read; paused). Logged as
  `CARDSIGHT_EVENT` / `CARDSIGHT_ALERT`.
- **Master switch:** `TCG_CARDSIGHT_ENABLED` is read on every scan.

## Why a CardSight answer was not shown (fix 4, 3 Dec 2026)

On 3 Dec CardSight answered all three covered scans within milliseconds and none was
shown, and we had stored no reason. Now, when a CardSight answer is not shown, the scan
records **one reason code of ours** in `provider_evidence.assist.drop_reason`, and the log
line `CARDSIGHT_SUGGESTION_NOT_SHOWN run_id=<scan id> reason=<code> candidates_reason=<code>`
is written. Never CardSight's name, number, set, parallel or confidence word.

| Code | Meaning |
|---|---|
| `NO_CARD` | CardSight identified no card |
| `LOW_CONFIDENCE` | below our minimum confidence (Medium) |
| `INCOMPLETE` | its card had no number or no name |
| `NOT_ASKED` | we did not send it (breaker open, allowance used, pacing, crop failed) |
| `FAILED` | the call failed or was not back within the scan's wait |
| `NO_NUMBER_MATCH` | none of our printings has that collector number (and set total) |
| `NAME_MISMATCH` | same number, but our name is not alike enough (below 0.85) |
| `LANGUAGE` | same number and name, but only in another language |
| `PARALLEL` | printing type disagrees (we never put one parallel in place of another) |
| `AMBIGUOUS` | more than one of our printings fits |
| `NOT_COVERED` | our reference library returned nothing for it |
| `MAPPING_ERROR` | our mapping code raised |

`drop_reason` is the last step tried (the reference library when our own suggestions gave
nothing); `candidates_drop_reason` is added when the step on our own suggestions failed
for a different reason. The mapping codes describe **our** matcher, which is what needs
debugging.

**Not for measuring CardSight.** CardSight's TDM policy forbids using its results to train,
test or measure any model. So: no report, dashboard, count or export of these codes. They
are for looking at one scan at a time. `recognition_label_policy.export_provider_evidence`
removes the whole `assist` marker before a scan is copied into
`recognition_learning_examples`, and `tests/test_cardsight_drop_reasons_foil.py` fails if
any other module starts reading `drop_reason` or if a code could carry CardSight text.

## Printing type: plain "Foil"/"Holofoil" is the ordinary card (fix 6, 3 Dec 2026)

Live data (read-only, 3 Dec): catalogue One Piece cards are `Foil` 148 / `Normal` 119;
Pokémon `Reverse Holofoil` 84 / `Normal` 80 / `Holofoil` 34; a few rows hold a provider id
as the variant (`OP12-020_p3`, `me05-048`). Reference cards have no `finish` at all;
One Piece parallels are only marked by a `_p1`, `_p2`… (reprints `_r1`) provider id, and
for Punk Records (2,859 such rows) by nothing else. The matcher counted neither `Foil` nor
`Holofoil` as ordinary, so a CardSight answer with any printing label failed on most of
our holo cards. Kyros OP10-046 (catalogue variant `Foil`) is reproduced in the tests.

CardSight's public OpenAPI (read 3 Dec): `parallelSuggestions` is a beta list of
`{id, name, confidence?, …}`, "omitted when there is nothing to suggest"; names are
free text (examples are sports parallels such as "Gold Refractor"); the schema never uses
the words foil, holo or reverse. So an ordinary card usually has no parallel, and if one
comes, its name is free text.

Rule now (`recognition_cardsight.py`):
- In **Pokémon and One Piece**, `Foil`, `Holofoil`, `Holo`, `Holo Foil`, `Holographic`,
  `Holo Rare` count as the ordinary printing, on our rows and in CardSight's answer, as
  do `Normal`, `Base`, `Standard`, `Regular`, `Non-foil`, `None` and no word at all.
- In **Magic**, foil and non-foil are separate printings of one number, so `Foil` stays a
  specific printing that must agree.
- **Reverse holo is its own printing** and is never ordinary; CardSight's "Reverse Holo"
  must match our `Reverse Holofoil`, and CardSight's plain "Holo" no longer matches our
  `Reverse Holofoil` (it used to, by substring).
- A row whose provider id or variant ends `_p<n>` or `_r<n>` is a parallel/reprint,
  whatever its text says.
- A specific parallel named by CardSight (alt art, SP, manga, parallel…) must still agree
  with our row's words; one parallel is never put in place of another.

## What CardSight's terms allow, and how the code keeps to them

| Term | What we do |
|---|---|
| Results may be shown in our app | Shown as the first suggestion; the seller decides. |
| Short-term caching only; no database of results (terms §3(b)(xiii)-(xiv)) | The suggestion lives only in the API process's memory, at most `TCG_CARDSIGHT_SUGGESTION_TTL_SECONDS` (2 h; capped at 24 h), purged every 10 minutes by a scheduled loop. CardSight's raw answer is dropped as soon as it is mapped. A restart or a second process loses it (the seller then sees our own suggestions). |
| No training, testing, building **or measuring** with results, not as labels or ground truth, also for our own photos (TDM §1, §2, §4, §5) | Nothing CardSight said is written to the database or logs: not to `recognition_candidates`, not to `provider_evidence`, not as history. The scan row keeps only `provider_evidence.assist = {provider: CARDSIGHT, consulted, suggestion_shown}` and, when nothing was shown, **our own** reason code (`drop_reason`, below). The `assist` marker is stripped from every learning-example copy. Each seller answer records its **label provenance** (below); every training, evaluation, benchmark and replay path excludes CardSight's labels. No CardSight accuracy is ever computed. |
| CardSight may train on images we send (§8(b)) | Only the cropped, metadata-free card image is sent. |
| No competing product (§3(b)(ix)) | Open question for CardSight in writing (see the terms comparison). |
| US-hosted, no UK GDPR DPA offered | Seller wording added (below); the store privacy policy on Shopify should say the same (owner). |

## Label provenance (migration 20261203090000)

Every new answer to a scan (`tcg.recognition_feedback`) records `label_provenance`:

| Class | Meaning | Label source | Train/test our model? |
|---|---|---|---|
| `OUR_SEARCH` | The seller found the card with our catalogue search. | ours | yes |
| `OUR_MODEL_SUGGESTION` | The seller picked one of our own engine's suggestions. | ours | yes |
| `OUR_STOCK_PHOTO` | Our own stock photo, identity confirmed by us (reserved; nothing writes it yet). | ours | yes |
| `OUR_REJECTION` | The seller rejected every suggestion. | ours | yes |
| `CARDSIGHT_ACCEPTED` | The seller accepted CardSight's suggestion (directly, or via the reference step for a reference printing). | CardSight | **never** |
| `CARDSIGHT_CORRECTED_BY_SEARCH` | CardSight suggested; the seller chose a different card with our search. | ours (`OUR_SEARCH`) | yes |
| `CARDSIGHT_UNRESOLVED` | A CardSight suggestion was shown but its short-lived record is gone (expired, restart), so we can't tell whether it was accepted. Fails closed. | CardSight | **never** |

Plus `assist_provider` (`CARDSIGHT` when CardSight was consulted; never what it said),
and our own engine's guess next to the answer: `engine_top_catalogue_id` and
`engine_top_candidate_id`. Rows from before the migration have `NULL` provenance and are
our own labels (CardSight had never been called). The existing `outcome` values are
unchanged.

**The one policy flag:** `TRAINING_ALLOWED_LABEL_SOURCES` in
`backend/app/recognition_label_policy.py` (`OUR_SEARCH`, `OUR_MODEL_SUGGESTION`,
`OUR_STOCK_PHOTO`, `OUR_REJECTION`). Every export uses it:

- learning examples (`recognition_learning.materialize_learning_example`, and the
  feedback route skips them with `LABEL_SOURCE_NOT_TRAINABLE`);
- evaluation sets (`recognition_evaluation.load_recognition_evaluation_examples`);
- the vision benchmark candidates, including kept scan photos (`recognition_benchmark_api.candidates_sql`);
- the offline replay (`backend/scripts/recognition_replay.py`: CardSight labels are left
  out, and an export without the `label` field is refused unless
  `--pre-provenance-export`);
- the shadow report (below).

`tests/test_cardsight_label_policy.py` fails if a CardSight-accepted example can reach any
of these, and if any new module reads scan labels without going through the policy.

**Widening it** is allowed only with CardSight's signed, written permission (TDM policy §7:
no plan tier changes it). Then: add `"CARDSIGHT"` to `TRAINING_ALLOWED_LABEL_SOURCES`,
record the permission (date, signatory, scope) in this document, and update the test that
pins the set. Nothing else needs to change.

## Shadow mode: our own engine's accuracy (founder only)

`GET /api/v1/recognition/shadow-accuracy?days=30`: how often our engine's first suggestion
was the card the seller finally chose, split by game and language. Counted **only** on
scans labelled `OUR_SEARCH`, `OUR_MODEL_SUGGESTION` (including CardSight-corrected-by-search)
or `OUR_STOCK_PHOTO`. CardSight-accepted and unresolved scans are left out entirely, and
no CardSight figure is computed or shown. Note the bias: once CardSight is on, the scans
counted lean towards the ones where CardSight was absent or wrong.

## Founder check routes

- `GET /api/v1/recognition/cardsight/health`: `GET /health/auth` (key accepted?) and
  `GET /v1/subscription/` (usage), neither an identification. Shows `enabled`,
  `key_present` (yes/no only), `active`, `reachable`, `key_accepted`, calls used vs the
  allowance, overage setting, breaker state. Works while the switch is off.
- `POST /api/v1/recognition/cardsight/test-identify` with
  `{"confirm": "CHECK_CARDSIGHT", "image_data_url": "data:image/jpeg;base64,...", "game": "Pokemon"}`:
  one billed identification of one test photo (allowance, pacing and breaker still apply);
  shows CardSight's answer and the reference printing it maps to. Stores nothing (no scan,
  no candidate, no feedback, no suggestion cache) and so never reaches an export.

## Seller wording

Scan page (both scan panels in `owner.html`): "To suggest a match, the card part of a
photo may be sent to a card-recognition service in the US." The store's privacy policy
(Shopify, outside this repo) should mention the US processor too (owner).

## The migration (not applied)

`20261203090000_recognition_label_provenance.sql`: adds to `tcg.recognition_feedback`
`label_provenance` (checked list above), `assist_provider` (only `CARDSIGHT`),
`engine_top_catalogue_id`, `engine_top_candidate_id` (foreign keys), a consistency check
(a CardSight class always names CardSight; an assisted label always has a class), three
partial indexes and column comments. Additive; RLS, policies and the validation trigger
unchanged; `tcg_api` already has table-level INSERT/SELECT (grants fixture unchanged).
Until it is applied, CardSight is never called (`CARDSIGHT_SKIPPED
reason=PROVENANCE_NOT_READY`) and feedback is written exactly as before. The check is
cached (10 min when present, 1 min when not), so applying it needs no redeploy.

## CardSight API: confirmed vs. to confirm

Confirmed from the OpenAPI document (<https://api.cardsight.ai/documentation/json>) and
<https://cardsight.ai/documentation/api-reference> on 3 Dec 2026: base URL
`https://api.cardsight.ai`; `POST /v1/identify/card` (automatic game detection), header
`X-API-Key`, multipart field `image`, JPEG/PNG/WebP up to 20 MB; response `success`,
`requestId`, `detections[]` with `confidence` High/Medium/Low and `card` {`id`, `name`,
`number`, `setName`, `releaseName`, `fields[]` with `CARD_LANGUAGE` (ISO code),
`parallelSuggestions[]`}; errors `{error, code}`; 401 invalid key; 429 with `Retry-After`;
optional `X-RateLimit-*` headers; `GET /v1/subscription/` (`calls`); `GET /health/auth`;
per-plan rate limits of 4-10 requests/second.

To confirm on the live account (use the health and test-identify routes):

- How an exhausted allowance or overage is answered (no 402 in the docs; we treat 402, or
  403/429 mentioning quota/limit/credit, as refused) and whether overage is billed
  automatically.
- The exact shape of `GET /v1/subscription/` (is `calls` this month's count? where is the
  plan limit?). We use `TCG_CARDSIGHT_MONTHLY_ALLOWANCE` as the limit; if `calls` cannot be
  read the health route shows `usage_read: false` and CardSight stays paused (overage off).
- Number formats per game (Pokémon `064/084` or `64`; One Piece `OP14-033`), and whether
  `name` is English for Japanese cards. A mismatch only means "no suggestion".
- Whether `GET /health/auth` needs the key (assumed) and is free.
- Japanese One Piece coverage; Yu-Gi-Oh! is "coming soon" (add it to
  `TCG_CARDSIGHT_GAMES` when it is live). No Dragon Ball Super or Lorcana.

## Not done / known limits

- No card detector: the crop is the card-shaped centre of the frame (the scanner frames
  one card). A card far off-centre may be cut.
- The suggestion lives in one process's memory: after a restart, or if Railway runs more
  than one API process, an open review shows only our own suggestions and the label is
  `CARDSIGHT_UNRESOLVED` (excluded from training: safe, but those labels are lost to us).
- Live Check is not wired yet.
- Live provider suggestions (not from storage) keep their collector number only in
  `signals`, not in the snapshot, so CardSight is never mapped onto them (`NO_NUMBER_MATCH`
  on that step); it is mapped onto catalogue rows and the reference library instead.
- Names with web codes ("Kid &amp; Killer") used to fail the name check (`NAME_MISMATCH`); fix 5 decodes names before comparing (`html_text.decode_entities`), so they now match.
- Kept scan photos of CardSight-accepted scans stay under the normal retention; they are
  never benchmark candidates (the label is excluded).

## All settings

| Variable | Default | |
|---|---|---|
| `TCG_CARDSIGHT_ENABLED` | `false` | master switch |
| `TCG_CARDSIGHT_API_KEY` | none | |
| `TCG_CARDSIGHT_GAMES` | `Pokemon,One Piece,Magic: The Gathering` | covered games |
| `TCG_CARDSIGHT_MONTHLY_ALLOWANCE` | `5000` | included calls a month |
| `TCG_CARDSIGHT_ALLOW_OVERAGE` | `false` | allow paid calls beyond the plan |
| `TCG_CARDSIGHT_ALERT_THRESHOLDS` | `0.80,0.95` | founder alerts |
| `TCG_CARDSIGHT_REQUESTS_PER_SECOND` | `5` | pacing |
| `TCG_CARDSIGHT_MAX_PACING_WAIT_SECONDS` | `1.0` | longer waits are skipped |
| `TCG_CARDSIGHT_TIMEOUT_SECONDS` | `3.5` | per call (0.5-15) |
| `TCG_CARDSIGHT_MAX_RETRIES` | `1` | 0 or 1 |
| `TCG_CARDSIGHT_SCAN_WAIT_SECONDS` | `1.5` | extra wait after our own result |
| `TCG_CARDSIGHT_BREAKER_FAILURES` | `5` | |
| `TCG_CARDSIGHT_BREAKER_COOLDOWN_SECONDS` | `300` | |
| `TCG_CARDSIGHT_MIN_CONFIDENCE` | `Medium` | `Low`, `Medium` or `High` |
| `TCG_CARDSIGHT_USAGE_CHECK_SECONDS` | `900` | usage re-read |
| `TCG_CARDSIGHT_SUGGESTION_TTL_SECONDS` | `7200` | capped at 86400 (24 h) |
| `TCG_CARDSIGHT_BASE_URL` | `https://api.cardsight.ai` | https only |

Code: `backend/app/cardsight.py` (REST client, breaker, pacing, allowance),
`recognition_cardsight.py` (crop, mapping, short-lived suggestions, provenance, alerts),
`recognition_label_policy.py`, `recognition_shadow_report.py`,
`recognition_cardsight_api.py`, `scanner-flow.js` (`assistSuggestion`). Tests:
`tests/test_cardsight_stopgap.py`, `tests/test_cardsight_label_policy.py`.
