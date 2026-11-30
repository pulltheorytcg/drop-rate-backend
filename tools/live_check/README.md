# Live Check offline tools

Plan 21 (`plans/21-live-auction-scanner-build-instructions.md`) and its guide 21b. This folder is
outside `backend/` and `tests/` on purpose: nothing here redeploys the API, and the API test run
(`testpaths = ["tests"]`) does not collect these tests.

## Private data stays outside the repository

The captured footage has sellers' faces in it. Frames, spans, labels, the card export and run
records all live in the private benchmark folder, by default
`C:\Users\daiya\Documents\Drop Rate\live-check-benchmark\` (next to the repo checkout; set
`LIVE_CHECK_BENCH_DIR` to move it). Every tool that writes private data goes through
`paths.private_dir()`, which refuses a folder inside the repository. `.gitignore` here and at the
repo root are a second guard. **Never commit or upload anything from that folder.**

## What is here (WP-A, the benchmark)

| File | Job |
|---|---|
| `capture/frame_receiver.py`, `capture/capture_snippet.js` | The 30 Nov 2026 capture method. Capturing needs a fresh yes from the owner for that session (plan 21 0.4). |
| `capture/sheet.py` | Contact sheet of evenly spaced frames from one folder. |
| `bench/extract_appearances.py` | Proposes "a card is being shown" spans per folder: `spans/<folder>.csv`. Hand-made spans for showings it misses go in `spans/<folder>.manual.csv` (`first_frame,last_frame,note`) and are merged in on every run. |
| `bench/span_sheet.py` | Review sheets: one tile per span, a timeline, or a zoom into one span. |
| `bench/build_card_export.py` | Assembles the local card list for the search box from one read-only export (the SQL is in its docstring). |
| `bench/label_server.py` + `bench/label.html` | Local labelling page on 127.0.0.1 only; saves to `labels/<folder>.jsonl`. |
| `bench/labels.py`, `bench/add_labels.py` | The label record and its checks; batch append with the same checks. |
| `bench/score.py` | The scoreboard: plan 21 0.3 table, by folder, game, what is shown and tag. |
| `bench/engines/dummy.py` | An engine that always says "Not sure"; also documents the engine interface. |
| `tests/` | Unit tests on tiny generated pictures; no footage needed. |

## Commands (Windows, from the repo root)

```powershell
$py = "C:\Users\daiya\Documents\Drop Rate\drop-rate-backend\.venv\Scripts\python.exe"
& $py tools/live_check/bench/extract_appearances.py
& $py tools/live_check/bench/label_server.py            # then open http://localhost:8766/
& $py tools/live_check/bench/score.py --engine engines.dummy --split tuning
& $py -m pytest tools/live_check/tests -q -p no:cacheprovider --basetemp "$env:TEMP\lc-pytest"
```

## Splits and the final score

Tuning: `s1`, `s2`, `s5`, `s7`, `s8`, `s10`, `s11` and the first half (by time) of `s4`. Held back:
`s3`, `trial`, `s6`, `s9`, the second half of `s4`, and any later footage not yet assigned (daily `d<date>-…` folders included). `s6` is held back rather than `s11` because `s11` is a collector showcase, not an auction. `score.py --split heldout` refuses to run without `--final`,
and every final run is written to `runs/` in the private folder and never overwritten. A tuning
run never feeds the engine a held-back frame.

## Label rules in one paragraph

A span is labelled with what is shown, the true card (`ref_key` from the export) only when the
video settles the exact printing, otherwise candidates and `needs_owner` with a plain question;
"not in Drop Rate" only when sure. Every label carries `labelled_by` and a confidence. The labels
file is append-only and the last line for a span wins, so the owner's confirmation supersedes a
first-pass label without erasing it.
