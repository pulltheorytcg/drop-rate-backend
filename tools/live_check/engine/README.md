# Live Check engine: the plain-logic parts

Plan 21 WP-B, plan 21b section 7. The rule modules in the first table hold the rules only: no model, no
picture files, no database, no network, standard library only. The picture side (finder, library search,
benchmark runner) is in the second table below.

| File | Rule it holds |
|---|---|
| `decide.py` | 21b 7.2: EXACT / ARTWORK / UNSURE / NO_CARD / NOT_IN_CATALOGUE / WAIT, the two-looks rule, T_accept / T_gap / T_reject / T_sure (no defaults: they must come from the WP-A tuning split) |
| `textmatch.py` | 21b 7.4: card numbers (Pokémon `014/162`, `GG47/GG70`, promos; One Piece `OP05-119`, `P-112`) and names read by the device |
| `slab_label.py` | 21b 7.5: reading a slab label; an unknown grader such as "PG Grading" is "Graded – grade read, no graded price" |
| `lot_tracker.py` | 21b 7.3: background memory, new / steady / changed, warm-up, resting, 90 s clear |
| `verdict.py` + `verdict_cases.json` | 21b 10.4: max bid and under / over / about right; the JSON cases are shared with the web, iPhone and Android code |

It lives outside `backend/` and `tests/`, so it never redeploys the API. Run the tests from the repo root:

```powershell
& "C:\Users\daiya\Documents\Drop Rate\drop-rate-backend\.venv\Scripts\python.exe" -m pytest tools/live_check/engine/tests -q -p no:cacheprovider
```

## The picture side (needs numpy, OpenCV and onnxruntime: the Live Check environment)

| File | What it does |
|---|---|
| `finder.py` | 21b 6.2, first version: card-shaped outlines (edges) plus four fixed card-shaped windows; the baseline the trained finder is measured against |
| `finder_net_onnx.py` | 21b 6.2, trained finder at run time: onnxruntime + numpy decode (card_front / card_back / slab, four corners each); `Recogniser(..., trained=TrainedFinder(path))` sends only its best front/slab crop to the picture model |
| `library.py` | 21b 7.1: loads the library, exact cosine top-k, and near-twin artwork groups (`T_twin`) so reprints and same-art printings are one answer |
| `recognise.py` | one look end to end (finder, model, search, `decide.Look`); also a `bench/score.py` engine |
| `run_bench.py` | scores the engine on the WP-A benchmark, sweeps the thresholds on the tuning split, and runs the held-back split once (`final --final`, recorded in `runs/`) |
| `thresholds.json` | the thresholds chosen on the tuning split (written by `run_bench.py sweep`) |
| `RESULTS-20261202.md` | the first scores (tuning and held-back) |

```powershell
$py = "C:\Users\daiya\Documents\Drop Rate\live-check-venv\Scripts\python.exe"
& $py -m unittest discover -s tools\live_check\engine\tests -p "test_finder_library.py"
& $py tools\live_check\engine\run_bench.py analyse --split tuning   # model runs; cache on Google Drive
& $py tools\live_check\engine\run_bench.py sweep                    # no model; writes thresholds.json
& $py tools\live_check\engine\run_bench.py final --final            # held-back, once, recorded
```

`run_bench.py` imports the benchmark's own rules from `tools/live_check/bench/` (WP-A branch); before the two
branches are merged it finds them in the `dr-21a` worktree, or set `LIVE_CHECK_BENCH_CODE`.

## The reference library (`tools/live_check/index/`)

`build_index.py` reads each launch-game card picture once from Drop Rate's own Supabase Storage (private bucket
`drop-rate-private`, `drop-rate/private-media/` only, through a dedicated read-only login, at most 8 at a time),
checks it against its recorded SHA-256, and writes a versioned library (signatures, card list, thumbnails, manifest)
to Google Drive. Cloudflare is not used (removed from the stack on 1 Dec 2026). `export_card_list.sql` and
`make_card_list.py` make its card list from a read-only export. Tests use the standard library:

```powershell
& "C:\Users\daiya\Documents\Drop Rate\live-check-venv\Scripts\python.exe" -m unittest discover -s tools\live_check\index -p "test_*.py"
```

## Training the finder (`tools/live_check/train/`, needs torch: CPU wheels in the Live Check environment)

| File | What it does |
|---|---|
| `corners.py` | hand-checked card corners on tuning frames only: sample, contact sheets, answers, snap, check; label format in its docstring (`labels/corners.jsonl` beside the footage) |
| `finder_net.py` | the network: torchvision MobileNetV3-Small (BSD-3-Clause, ImageNet weights) + a small centre-and-corners head (Drop Rate's own code). No Ultralytics/YOLO (AGPL) |
| `train_finder.py` | trains on the hand-checked "train" frames plus made-up scenes, exports ONNX, checks the export against the original (corners within 2% of the diagonal) |
| `gate_finder.py` | the 21b 6.2 gate on the hand-checked "gate" frames (never trained on), against the rule finder |

```powershell
& $py tools\live_check\train\train_finder.py --steps 3000 --cards 2000
& $py tools\live_check\train\gate_finder.py --model "G:\My Drive\Drop Rate - Live Check\work\finder\model\finder.onnx"
& $py tools\live_check\engine\run_bench.py analyse --split tuning --finder-model <finder.onnx>
& $py tools\live_check\engine\run_bench.py sweep --finder-model <finder.onnx>
& $py tools\live_check\engine\run_bench.py final --final --finder-model <finder.onnx>
```
Model weights and training frames stay on Google Drive (`Drop Rate - Live Check\work\finder`), never in the repo.

## Number-and-language rerank (`tools/live_check/rerank/`)

After the library search, the picture model's top 20 are reordered using what is read off the card:
the language it is printed in (a sure Japanese read pushes English printings down, and the reverse) and
its collector number (a read number lifts the candidates that carry it). Artwork groups then never mix
English and Japanese printings (`Library.split_languages`). The rule is `rerank.py`; the readers sit
behind `readers.py` (`LanguageGuess`, `NumberRead`) so Drop Rate's own models, or the phone's text
reader, can replace today's ones.

Today's readers are CardCorpus's Apache-2.0 language classifier and number reader (`cardcorpus.py`),
loaded without their package (ONNX + numpy; safetensors read by `safetensors_np.py`, never pickle).
Weights stay on Google Drive (`Drop Rate - Live Check\third_party\cardcorpus`); licences and credits are
in `tools/live_check/THIRD_PARTY_NOTICES.md`. `quaddet.py` rebuilds their card detector only to measure
it against our finder.

```powershell
& $py -I tools\live_check\rerank\export_cardcorpus.py                       # number reader -> ONNX (once)
& $py -I tools\live_check\rerank\measure.py read --split tuning --finder-model <finder.onnx>
& $py -I tools\live_check\rerank\measure.py tune --finder-model <finder.onnx>   # writes rerank\chosen.json
& $py -I tools\live_check\rerank\measure.py final --final --finder-model <finder.onnx>
& $py -I -m unittest discover -s tools\live_check\rerank\tests
```
