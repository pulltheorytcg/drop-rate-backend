# R7c live: the free scanner's own recipe in the app

R7c is the recipe that passed the pre-registered test scoring 2 on 12 Dec 2026. Its registration (v2):

- point (k 200, floor 0.3, margin 0.05);
- rules 1, 2, 4 and 6;
- list `vector_k200_u_t`;
- today's free reader answers first.

Before this work, R7c lived only in the scan bench (`tools/picture_benchmark_readonly`). It reaches the live app in separate parts. Each part has its own switch, off by default.

| Part | What | Switch |
|---|---|---|
| 1 | Reader indexes that survive a restart | `TCG_R7C_READER_INDEXES` |
| 2 | The recipe in the backend, shared with the bench (`backend/app/r7c.py`) | none (pure code, nothing calls it live) |
| 3 | Silent shadow after the answer is sent | `TCG_R7C_SHADOW` |
| 4 | Founders' health card for the shadow | none (read only) |

Parts 5 (late read) and 6 (rendered and camera checks) come after the shadow has run for a while.

## Part 1: reader indexes that survive a restart

The recipe's first stage is the reader's nearest library pictures over one game's whole gallery (`tools/ocr_reader/nearest.py`). The reader held those indexes in memory only, and only the bench built them, so a restart lost them.

- **Reader** (`nearest.py`, `ocr_reader_service.py`):
  - `POST /v1/features/indexes` takes `{"indexes": [{"name", "urls"}], "persist": true}`. The games are queued and built one after another in one background thread.
  - A game already READY for exactly the same pictures (same sorted list) is kept, not rebuilt.
  - The request is accepted or refused whole. A bad name or list, too many indexes or rows, or a build already running refuses it and changes nothing.
  - With `persist`, each game's list is saved under `OCR_FEATURE_DIR/nearest-indexes/<GAME>.urls.json` (written to a temporary file, then renamed) before its build starts. When the reader starts, it rebuilds every saved game in the background.
  - Nothing is saved unless a caller asks, so a reader nobody asked starts exactly as before. The bench's single-game `POST /v1/features/index` never saves.
  - Each index's status also gives:
    - `digest` (of its picture list);
    - `paused_s` (time it stood aside for live reads);
    - `persisted`;
    - `restored`.
- **Backend** (`backend/app/reader_indexes.py`, founder only):
  - `GET /api/v1/founder/recognition/reader-indexes` (read only) gives each game's library picture count beside the reader's state:
    - READY;
    - STALE (READY for a different count);
    - QUEUED;
    - BUILDING;
    - FAILED;
    - MISSING.

    It also gives `all_ready`.
  - `POST …/reader-indexes` (needs `TCG_R7C_READER_INDEXES`) reads every game's list with the bench's own SQL (`GALLERY_URLS_SQL`, games from `VOTE_GAMES_SQL`) in a read-only snapshot. It closes the transaction, then sends the lists to the reader with `persist`.

**Risks**

- **Memory:** six games and about 68,300 pictures today (Pokémon 33,752). The final matrices are about 50 MB at float16. A build briefly holds its vectors twice, about 26 MB more for Pokémon. The reader's limits (6 indexes, 160,000 rows) refuse a request that would pass them.
- **Per search:** each search turns its game's matrix to float32 for the product, about 52 MB for Pokémon. This is unchanged from the bench, and is kept so that similarities match the bench exactly.
- **Builds stand aside while live reads run:** under steady scanning a build can stall. `paused_s` shows it. Searches on a game are refused (`INDEX_NOT_READY`) until its build is READY.
- **Rebuilds:** rebuilding a game with a changed list replaces its READY index at once, so that game has no search until the rebuild ends.
- **Saved lists can go stale:** they are the library as it was when sent. Send them again after library changes; the GET shows STALE.

**Tests:** `tests/test_reader_indexes_persist.py`.

**To switch on (the lead):**
1. Set `TCG_R7C_READER_INDEXES=true` on the API (set on `drop-rate-api-live` on 20 Dec 2026, with `TCG_R7C_SHADOW`).
2. `POST` the route once: the founders page card "Scanner picture indexes" → Check → Build picture indexes (`founder-reader-indexes.js`, 20 Dec; Build is offered only when the switch is on, the reader answers, nothing is queued or building and a game is not READY).
3. Watch the GET (Check) until `all_ready`.
4. Restart the reader once and check that it reports `restored: true` and READY again.

## Part 2: the recipe in the backend (`backend/app/r7c.py`)

One module, imported by the live app and by the bench. It holds the decision code from the scored bench commit c1c8389, moved verbatim from `recipes.py` (number, name and set agreement; `r2_decide`) and `vector_recipe.py` (candidates, shortlist, the OCR tail, the vetoes, and the game vote's pure parts). Its own live composition sits at the end:

1. `candidates()`: the reader's nearest k200, then today's text candidates, then rule 4's union.
2. `live_agreement()`: agreement is scored only on the reader's top 60 plus every text and union candidate.
3. `r7c_list()`: `vector_k200_u_t`, with rule 2's rescoring, then the top-60 rule.
4. `decide()`: `r2_decide` at (200, 0.3, 0.05), then `rule_veto` with rules 1 and 6.
5. `answer()`: today's free reader first; R7c fills its silences.

The module is pure: no database, network or clock. Nothing calls it live until part 3.

**Never drifting**
- `tests/fixtures/r7c_golden.json` holds the decision the scored bench files themselves made on 240 generated scans (`tests/r7c_replay_cases.py`, fixed seed), through the bench's test path with top-60 scoring (`side_path(top_scored_only=True)`).
- `tests/test_r7c_recipe.py` checks that:
  - the module gives every one of those decisions;
  - the inputs are unchanged (digest);
  - every verbatim definition is byte for byte the scored one (a digest per definition).
- The cases cover today answering, silences, both vetoes (contradiction, no number), answers from vector, text and union candidates, the OCR tail, and the top-60 rule (41 cases decide differently under full scoring).
- The bench branch imports these names from `app.r7c` instead of keeping its own copy. Its replay test runs the same cases through the bench's own path.

**Not real scans:** the bench never writes a scan's read text out, and test-side scans are never looked at, so the replay inputs are generated. The bench branch adds an optional dump of dev-side inputs (`BENCH_R7C_DUMP`) that the same comparison can replay locally. Those files are never committed.

**Risks:** these are the inputs, not the decision.
- Live similarities for text and union candidates come from the reader's stored float16 vectors. The bench embedded those pictures itself with the same pinned model.
- Live sees only the game it votes for, while the bench used the true game.

Part 3 records which game was used and how, so the health card can show both.

## Part 3: the silent shadow (`TCG_R7C_SHADOW`, off)

`backend/app/r7c_shadow.py` runs after a founder or test account's scan answer has been sent, as a background task queued after the free reader's shadow. It keeps `provider_evidence.r7c_shadow`:

- `by`: `today` / `r7c` / null;
- `answer` (number, name, printing, game, source, reader rank, similarity);
- `number`;
- `confirmed_by`: `today:<branch>`, or the check that carried R7c's choice (number / name / set);
- `game` and `game_by`;
- `veto`;
- `reason`: why it is silent;
- `today_known`;
- `ms` and `ms_parts`;
- `error`.

It is never shown, never changes the answer, never raises, and stores no read text.

**Every account (`TCG_R7C_SHADOW_ALL_ACCOUNTS`, off; 20 Dec 2026, owner).** On, the shadow runs after every account's scan, not only founder and listed test accounts, and records `account`: `listed` (founder or test) or `seller`.
- Only this shadow widens. The live pre-read, free-first answers, kept scan photos, the paid check and the stream probe keep the founder/test rule (`live_pre_read.pre_read_allowed`); a test asserts no other module reads the switch.
- A seller sees nothing and no answer changes. The shadow stores what it stored before: no photo and no read text.
- The health card shows "Founder and test accounts" beside "Other seller accounts" once a seller scan is answered. The gate counts every account, so a careless seller confirmation can count as a wrong; the split shows where wrongs come from.
- Reader load: one more whole-card read (about 1.7 s of reader CPU) per shadowed scan, in the one shadow slot, refused while a live read runs (`READER_BUSY`).
- **A busy reader is tried again (20 Dec 2026).** An open scan camera sends the reader a pre-read frame about every 0.4 s, so a live read is running about half the time; with one try, 35 of the owner's 65 test shadows were `READER_BUSY`. Each reader call of the shadow now waits and tries again (0.3 s, 0.5 s, 0.8 s, 1.2 s, 2 s, 3 s, then every 5 s) for at most 60 s over the whole shadow. At most 6 shadows wait at once; past that, and past 60 s, the shadow is `READER_BUSY` as before. Only a busy reply is tried again. The record gains `busy` (`retries`, `waited_s`, and `gave_up`: `TIME` or `QUEUE_FULL`). The reader service is unchanged: live reads still go first. The answer was sent before the shadow runs, so no seller waits.

**Steps** (each as `scan_bench` did them):
1. **Today first.** The live free record, or the stored `free_reader_shadow`. When today answered, that is the answer and nothing else runs.
2. **The read.** Today's whole strip and name texts, kept in memory only (`free_read` → `_texts`, dropped by `run_shadow` before it stores). Without a live record, the strip, name and lower cuts are read again. Plus the reader's new `card` cut: the guide-framed card read at detector 2000, the bench's whole-card read. `all_text` = name | strip | whole.
3. **Text candidates and union rows.** Today's text candidates (`PRINTINGS_SQL` for the first three numbers read, `NAME_SEARCH_SQL` for the name's three longest words), and the clean numbers' printings in every game.
4. **The game: number, then vote** (the lead's choice; the bench used the true game). `r7c.vote_game` decides by, in order:
   1. a clean number of one game;
   2. a set-code prefix;
   3. a clean name line;
   4. the card's own words;
   5. the pictures.

   For the pictures, one reader call embeds the photo once and searches every game's index. A picture vote with a margin under 0.05 (the most cautious threshold the bench measured) leaves R7c silent (`GAME_UNCERTAIN`).
5. **The voted game's nearest k200** in one reader call. The same call returns the photo's similarity to every text and union candidate (`sims_for`, from the same stored vectors).
6. **The decision.** `r7c.candidates` with top-60 agreement, then `r7c.answer`.

**Reader additions:**
- `card` cut;
- `shadow` lane: one slot, never a live lane, refused at once with `BUSY_LIVE` while any live read runs;
- nearest's `indexes` (several games, one embedding) and `sims_for` (up to 400 URLs).

**Risks**
- **The game is voted, not known.** Scoring 2 used the true game. `game_by` lets the health card split by how the game was chosen. An uncertain picture vote is silent, never a guess.
- **Inputs differ from the bench's:**
  - text and union candidates' similarities come from the stored float16 vectors (the bench embedded those pictures itself with the same model);
  - a candidate whose picture is not in the store is dropped, as the bench dropped one it could not fetch.
- **Reader load:** a whole-card read at detector 2000 is about 1.7 s of reader CPU per silent founder scan. It starts only while no live read runs, but a live read arriving during it shares the CPU.
- **Readiness:** the reader indexes from part 1 must be READY (`NEAREST_NO_INDEX` / `NEAREST_INDEX_NOT_READY` otherwise).
- **API memory:** the name cache holds about 66,000 fingerprint ids by (game, name), refreshed every 6 hours.

**Tests:** `tests/test_r7c_shadow.py`.

## Part 4: the founders' health card

The founders' page has a "Free scanner R7c (shadow)" card, loaded on request from `GET /api/v1/founder/recognition/r7c-shadow-health?since=YYYY-MM-DD` (`backend/app/r7c_health.py`). The route is founder only and read only.

- **Counted:** a shadowed scan counts when its latest feedback confirms our own suggestion or search (CONFIRMED_TOP / CORRECTED_TO_CANDIDATE / CORRECTED_BY_SEARCH, provenance OUR_MODEL_SUGGESTION / OUR_SEARCH), with a catalogue card and no CardSight assist. This is the bench's tier-A rule, so a CardSight answer is never measured against.
- **Agreement:** at card level, as the bench judged R7c: the same collector number (padding ignored) and names that do not disagree (different scripts are compared on the number).
- **Shown:**
  - agreed / answered with the Wilson 95% interval;
  - the split by branch (today first / R7c fill-in) and by how R7c's game was chosen;
  - silences by reason;
  - every wrong (run, date, what the shadow said, what was confirmed);
  - the gate line.
- **The gate:** the lower bound must be at least 98%. That takes 188 answered with 0 wrong, 279 with 1 and 360 with 2 (exact Wilson figures).
- **Every account:** the test accounts are other owners, so the card reads through `tcg.r7c_shadow_health_rows` (migration `20261219235500`). That function is for platform admins only, read only, and covers shadowed runs only. It returns the shadow and the latest feedback's confirmed card, and names no owner or person. Until the migration is applied, the card reads the founder's own accounts and says so.

**Tests:** `tests/test_r7c_health.py`, `tests/ui/founder-r7c-health.cjs`.

## Part 5 (19 Dec 2026): the trained number reader as an extra read (off)

The strip-training pilot (#1481) beat stock RapidOCR by 39.6 points on strips cut from **library pictures**. On real phone photos it has never been measured. Part 5 lets it be measured silently, and used only as one more read inside the shadow.

**Reader (`tools/ocr_reader/trained_strip.py`).** Loads only when both `OCR_TRAINED_STRIP_MODEL` (a file on the reader's volume) and `OCR_TRAINED_STRIP_SHA256` (the training report's `model.sha256`) are set and the bytes match. Anything else leaves it unloaded; reader start and reads never fail because of it. A cut that asks `"trained": true` (strip, lower, card and strip variants only) gets `trained_lines` for the same boxes RapidOCR detected, beside the unchanged `lines`, or `trained_error`. `/healthz` shows `trained_strip` (loaded, error, first 12 hex of the checksum) only when configured.

**API (`TCG_R7C_TRAINED_STRIP`, default off; needs `TCG_R7C_SHADOW`).** The shadow asks for the trained read on the strip and lower cuts and records `version: r7c-v2+t1`.
- Both reads hold a clean full number and share none → silent, `READS_DISAGREE` (fail closed).
- Otherwise the trained text is added as one more line of text: its clean numbers widen rule 4's union, and rule 1 checks against both reads.
- Reader without the model → decision identical to v2; `trained.error` says why.
- Only clean numbers are stored (`trained.stock_numbers`, `trained.numbers`), never the read text.

**Health card.** `by_version` splits answers by recipe version. `trained_number_reads` counts, on confirmed scans only, how often each reader held the confirmed card's number (`stock_number_right`, `trained_number_right`, `gained`, `lost`, `trained_wrong_number`, `reads_disagreed`). This is the real-photo replay the pilot never recorded, gathered from normal founder and test scanning.

**Offline replay (no shadow needed).** `TCG_BENCHMARK_MODE=TRAINED_STRIP_READER` (`tools/picture_benchmark_readonly/trained_strip_replay.py`, read only) replays every kept scan with an answer through both readers and reports per split (held_out, tuning, the 7 Dec phone test) and per game. Use the **tuning** split for any decision; held_out is reported, not tuned on; the scan bench's locked test side is not touched by this mode. Run it where the private object store and database are reachable (the picture-benchmark image):

```
TCG_BENCHMARK_MODE=TRAINED_STRIP_READER TCG_BENCHMARK_ACTOR_USER_ID=<founder user id> \
TCG_TRAINED_STRIP_JOB_STATE=strip-reader-pilot-export \
python tools/picture_benchmark_readonly/picture_benchmark_readonly.py
```

**Switch-on order.** (1) Run the offline replay; go on only if `trained` beats `rapidocr` on the tuning split with no more wrong numbers. (2) Copy the exported model to the reader's volume and set the two `OCR_TRAINED_STRIP_*` variables; check `/healthz`. (3) Set `TCG_R7C_TRAINED_STRIP=true` (with `TCG_R7C_SHADOW=true`). (4) Read `by_version` and `trained_number_reads` on the health card.

**Tests:** `tests/test_r7c_trained_strip.py` (three reader tests need OpenCV, present in the reader image), `tests/test_trained_strip_replay.py`.
