"""Measure the number-and-language rerank on the WP-A benchmark (plan 21), reusing the trained finder's
cached looks (run_bench.py's seen_<split>_<finder>.jsonl) so the finder and DINOv2 matcher are exactly
the ones scored before.

  read   For every look frame in a split: re-cut the finder's crop, run the language reader and the
         number reader on it (free read + a constrained fit for each top-20 candidate's number), and
         re-run DINOv2 on the same 320 x 448 crop so cards can be pulled in by number. Cached in
         --work as reads_<split>_<finder>.jsonl (small JSON lines; no pictures).
  tune   (tuning only) Readers' own accuracy; choose the rerank weights (most top-1 on tuning looks)
         and then the decide thresholds (run_bench.sweep rules, 1-in-100 limit) with the rerank on.
         Writes chosen.json beside this file.
  final  (held-back only, needs --final) read + one replay with chosen.json, recorded in runs/.

    python -I tools/live_check/rerank/measure.py read --split tuning --finder-model <finder.onnx>
    python -I tools/live_check/rerank/measure.py tune --finder-model <finder.onnx>
    python -I tools/live_check/rerank/measure.py final --final --finder-model <finder.onnx>
"""
from __future__ import annotations

import argparse
import itertools
import json
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from engine import run_bench  # noqa: E402
from engine.decide import Thresholds  # noqa: E402
from engine.library import Library  # noqa: E402
from rerank.readers import LanguageGuess, NumberRead  # noqa: E402
from rerank.rerank import OFF, Params, build_number_index, number_key, rerank  # noqa: E402

CHOSEN = HERE / "chosen.json"
ALIGNED = ((-0.008, 0, 0.008), (0,), (0.92, 1.12))
NATIVE_MIN, NATIVE_MAX = 448, 1200


def reads_path(work: Path, split: str) -> Path:
    return work / f"reads_{split}_{run_bench.finder_version()}.jsonl"


def native_crop(rgb, corners):
    """The finder's quad warped at about the card's own pixel height (the readers need the small print)."""
    from engine.finder import order_corners, warp

    h, w = rgb.shape[:2]
    q = order_corners(np.array(corners, np.float32) * [w, h])
    ch = int(max(np.linalg.norm(q[3] - q[0]), np.linalg.norm(q[2] - q[1])))
    ch = max(NATIVE_MIN, min(ch, NATIVE_MAX))
    return warp(rgb, q, int(round(ch * 63 / 88)), ch), q


# ------------------------------------------------------------------ read

def read(root: Path, split: str, work: Path, library: Path, model: Path, threads: int) -> Path:
    from engine.finder import warp
    from engine.recognise import Seen, read_frame
    from index.build_index import OnnxEmbedder, letterbox, to_input
    from rerank.cardcorpus import CardCorpusLanguage, CardCorpusNumber

    lib = Library.load(library)
    cache = run_bench.load_cache(run_bench.cache_path(work, split))
    plan = run_bench.plan_looks(root, split)
    out = reads_path(work, split)
    have = set(run_bench.load_cache(out))
    todo = sorted({p for _, looks in plan for _, p in looks if p in cache} - have)
    print(f"{split}: {len(todo)} frames to read")
    lang = CardCorpusLanguage(threads=threads)
    box = CardCorpusNumber(threads=threads)
    aligned = CardCorpusNumber(threads=threads, grid=ALIGNED)
    embed = OnnxEmbedder(model, threads)
    t0 = time.time()
    with open(out, "a", encoding="utf-8") as fh:
        fh.write("\n")
        for n, rel in enumerate(todo, 1):
            seen = Seen.from_json(cache[rel])
            b = seen.best
            rec = {"frame": rel}
            if b >= 0:
                rgb = read_frame(root / rel)
                crop, q = native_crop(rgb, seen.corners[b])
                ms = {}
                t = time.perf_counter()
                small = warp(rgb, q)
                sig = embed(np.stack([to_input(letterbox(small))]))[0]
                ms["embed"] = (time.perf_counter() - t) * 1000
                t = time.perf_counter()
                g = lang.guess(crop)
                ms["language"] = (time.perf_counter() - t) * 1000
                numbers = sorted({lib.cards[int(i)]["number"] for i in seen.idx[b] if lib.cards[int(i)].get("number")})
                t = time.perf_counter()
                r_box = box.read(crop, numbers)
                ms["number_box"] = (time.perf_counter() - t) * 1000
                t = time.perf_counter()
                r_al = aligned.read(crop, numbers)
                ms["number_aligned"] = (time.perf_counter() - t) * 1000
                top_again = int(np.argmax(lib.signatures @ sig))
                rec.update({"lang": g.language, "lang_conf": round(g.confidence, 5), "lang_probs": g.probs,
                            "num_box": [r_box.text, r_box.votes], "fit_box": r_box.fits,
                            "num_aligned": [r_al.text, r_al.votes], "fit_aligned": r_al.fits,
                            "sig": np.round(sig, 4).tolist(), "same_top1": top_again == int(seen.idx[b][0]),
                            "crop_h": int(crop.shape[0]), "ms": {k: round(v, 1) for k, v in ms.items()}})
            fh.write(json.dumps(rec) + "\n")
            if n % 50 == 0:
                fh.flush()
                print(f"  {n}/{len(todo)}  {(time.time() - t0) / n:.2f} s per frame", flush=True)
    return out


# ------------------------------------------------------------------ apply

def reranked_cache(cache: dict, reads: dict, lib: Library, p: Params, grid: str, number_index: dict) -> dict:
    """A copy of the seen cache whose best proposal's top-20 is reranked (other proposals unchanged)."""
    from engine.recognise import TOP_K, Seen

    out = {}
    for rel, d in cache.items():
        r = reads.get(rel)
        if not r or "lang" not in r or p == OFF:
            out[rel] = d
            continue
        seen = Seen.from_json(d)
        b = seen.best
        g = LanguageGuess(r["lang"], r["lang_conf"], r.get("lang_probs", {}))
        text, votes = r[f"num_{grid}"]
        num = NumberRead(text, votes, r.get(f"fit_{grid}", {}))
        idx, sc = rerank(seen.idx[b], seen.scores[b], lib.cards, g, num, p, number_index,
                         np.array(r["sig"], np.float32), lib.signatures, keep=TOP_K)
        new_idx, new_sc = seen.idx.copy(), seen.scores.copy()
        new_idx[b], new_sc[b] = idx, sc
        out[rel] = {**d, "idx": new_idx.tolist(), "scores": new_sc.tolist()}
    return out


def look_ranks(plan, cache, lib: Library):
    """Per scored look: (game, rank of a right card in the best proposal's top-20 or None, truth language,
    top-1 language)."""
    from engine.recognise import Seen

    rows = []
    for app, looks in plan:
        ok = run_bench.acceptable(app)
        if not ok:
            continue
        langs = {lib.cards[lib.index[k]]["language"] for k in ok if k in lib.index}
        for _, rel in looks:
            if rel not in cache:
                continue
            seen = Seen.from_json(cache[rel])
            b = seen.best
            if b < 0:
                continue
            keys = [lib.cards[int(i)]["ref_key"] for i in seen.idx[b]]
            rank = next((r for r, k in enumerate(keys) if k in ok), None)
            top_lang = lib.cards[int(seen.idx[b][0])]["language"]
            rows.append((app["game"], rank, next(iter(langs)) if len(langs) == 1 else None, top_lang, rel))
    return rows


def rank_summary(rows) -> dict:
    out = {}
    for g in sorted({r[0] for r in rows}) + ["ALL"]:
        rs = [r for r in rows if g == "ALL" or r[0] == g]
        n = len(rs)
        wrong_lang = [r for r in rs if r[1] != 0 and r[2] and r[3] != r[2]]
        out[g] = {"looks": n, "top1": sum(r[1] == 0 for r in rs) / n, "top5": sum(r[1] is not None and r[1] < 5 for r in rs) / n,
                  "wrong_language_top1": len(wrong_lang),
                  "jp_shown_as_en": sum(1 for r in wrong_lang if r[2] == "Japanese"),
                  "right_card_in_top5_not_top1": sum(1 for r in rs if r[1] is not None and 0 < r[1] < 5)}
    return out


# ------------------------------------------------------------------ reader accuracy

def reader_accuracy(plan, reads, lib: Library) -> dict:
    """Language and number readers against the labels, per game, on looks of known cards."""
    by = defaultdict(Counter)
    for app, looks in plan:
        ok = run_bench.acceptable(app)
        cards = [lib.cards[lib.index[k]] for k in ok if k in lib.index]
        if not cards:
            continue
        langs = {c["language"] for c in cards}
        nums = {number_key(c["number"]) for c in cards}
        for _, rel in looks:
            r = reads.get(rel)
            if not r or "lang" not in r:
                continue
            c = by[app["game"]]
            c["looks"] += 1
            if len(langs) == 1:
                truth = next(iter(langs))
                c["lang_n"] += 1
                c[f"lang_n_{truth}"] += 1
                said = {"en": "English", "ja": "Japanese"}.get(r["lang"], "other")
                c["lang_right"] += said == truth
                c[f"lang_right_{truth}"] += said == truth
                for th in (0.8, 0.9, 0.95):
                    if r["lang_conf"] >= th:
                        c[f"lang_sure{th}"] += 1
                        c[f"lang_sure{th}_wrong"] += said != truth
            if app["kind"] == "card" and len(nums) == 1:
                truth_n = next(iter(nums))
                c["num_n"] += 1
                for grid in ("box", "aligned"):
                    text, votes = r[f"num_{grid}"]
                    for v in (1, 10, 20):
                        if text and votes >= v:
                            c[f"{grid}_read{v}"] += 1
                            c[f"{grid}_right{v}"] += number_key(text) == truth_n
                    fits = r.get(f"fit_{grid}", {})
                    truth_raw = cards[0]["number"]
                    if truth_raw in fits:
                        c[f"{grid}_fit_asked"] += 1
                        best = max(fits, key=fits.get)
                        c[f"{grid}_fit_best_right"] += number_key(best) == truth_n
    return {g: dict(c) for g, c in by.items()}


# ------------------------------------------------------------------ choose weights on tuning

def choose_params(plan, cache, reads, lib, number_index):
    """Staged grid (language, then number, then pull-in), most top-1 on tuning looks; ties: smaller weights."""
    def score(p, grid):
        rows = look_ranks(plan, reranked_cache(cache, reads, lib, p, grid, number_index), lib)
        return sum(r[1] == 0 for r in rows), sum(r[1] is not None and r[1] < 5 for r in rows)

    log = []
    best = (score(OFF, "box"), OFF, "box")
    log.append({"params": OFF.to_json(), "grid": "box", "top1": best[0][0], "top5": best[0][1]})
    for conf, pen in itertools.product((0.6, 0.8, 0.9, 0.95), (0.03, 0.06, 0.1, 0.2, 0.5)):
        p = Params(lang_conf=conf, lang_penalty=pen)
        s = score(p, "box")
        log.append({"params": p.to_json(), "grid": "box", "top1": s[0], "top5": s[1]})
        if s > best[0]:
            best = (s, p, "box")
    lang_p = best[1]
    for grid, votes, bonus, fmin, fbonus in itertools.product(("box", "aligned"), (3, 10, 20), (0.0, 0.03, 0.06, 0.1),
                                                              (-0.5, -2.0), (0.0, 0.03, 0.06)):
        if grid == "aligned" and votes == 20:
            continue
        p = Params(lang_p.lang_conf, lang_p.lang_penalty, votes, bonus, fmin, fbonus)
        s = score(p, grid)
        log.append({"params": p.to_json(), "grid": grid, "top1": s[0], "top5": s[1]})
        if s > best[0]:
            best = (s, p, grid)
    num_p, grid = best[1], best[2]
    for inj in (10, 20, 30):
        p = Params(**{**num_p.to_json(), "inject_votes": inj})
        s = score(p, grid)
        log.append({"params": p.to_json(), "grid": grid, "top1": s[0], "top5": s[1]})
        if s > best[0]:
            best = (s, p, grid)
    return best[1], best[2], log


def decisions(plan, cache, lib, split_languages: bool, thresholds: Thresholds | None = None, twin: float | None = None):
    lib.split_languages = split_languages
    if thresholds is None:
        rows, sure = run_bench.sweep(plan, cache, lib)
        pick = run_bench.choose(rows)
        if pick is None:
            return None, None, None, rows
        thresholds = Thresholds(pick["accept"], pick["gap"], pick["reject"], pick["sure"])
        twin = pick["twin"]
    else:
        rows = None
    res = run_bench.replay(plan, cache, lib, thresholds, twin)
    return thresholds, twin, res, rows


def speed_summary(reads: dict) -> dict:
    ms = [r["ms"] for r in reads.values() if r.get("ms")]
    if not ms:
        return {}
    return {k: {"p50": round(float(np.median([m[k] for m in ms])), 1), "p95": round(float(np.quantile([m[k] for m in ms], .95)), 1)}
            for k in ms[0]}


def fmt_dec(res) -> dict:
    return {g: {k: s[k] for k in ("gate_right", "gate_cards", "gate_wrong", "confident_appearances", "confident_errors",
                                  "top1", "top5")} | {"not_in_drop_rate": s["not_in_drop_rate"], "negative": s["negative"]}
            for g, s in list(run_bench.by_game(res).items()) + [("ALL", run_bench.summary(res))]}


# ------------------------------------------------------------------ main

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=("read", "tune", "final"))
    ap.add_argument("--split", default="tuning", choices=("tuning", "heldout"))
    ap.add_argument("--final", action="store_true")
    ap.add_argument("--bench", type=Path)
    ap.add_argument("--library", type=Path, default=run_bench.DEFAULT_LIBRARY)
    ap.add_argument("--model", type=Path, default=run_bench.DEFAULT_MODEL)
    ap.add_argument("--work", type=Path, default=run_bench.DEFAULT_WORK)
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--finder-model", type=Path, required=True)
    ap.add_argument("--out", type=Path, help="write the JSON report here as well")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    common, _ = run_bench.import_bench()
    root = (args.bench or common.bench_root()).resolve()
    meta = args.finder_model.with_suffix(".json")
    run_bench.FINDER_VERSION = json.loads(meta.read_text())["version"] if meta.exists() else "trained"

    if args.step == "read":
        if args.split == "heldout":
            print("Refusing: the held-back split is read only by the 'final' step.", file=sys.stderr)
            return 2
        read(root, "tuning", args.work, args.library, args.model, args.threads)
        return 0

    lib = Library.load(args.library)
    number_index = build_number_index(lib.cards)

    if args.step == "tune":
        plan = run_bench.plan_looks(root, "tuning")
        cache = run_bench.load_cache(run_bench.cache_path(args.work, "tuning"))
        reads = run_bench.load_cache(reads_path(args.work, "tuning"))
        t_before, twin_before = run_bench_thresholds()
        before_ranks = rank_summary(look_ranks(plan, cache, lib))
        _, _, res_before, _ = decisions(plan, cache, lib, False, t_before, twin_before)
        p, grid, log = choose_params(plan, cache, reads, lib, number_index)
        new_cache = reranked_cache(cache, reads, lib, p, grid, number_index)
        after_ranks = rank_summary(look_ranks(plan, new_cache, lib))
        t, twin, res_after, rows = decisions(plan, new_cache, lib, True)
        # the rerank with the old thresholds too, to see the score shift alone
        report = {"chosen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "split": "tuning",
                  "finder": run_bench.finder_version(), "library": lib.version,
                  "readers": {"language": "cardcorpus-language-classifier", "number": f"cardcorpus-number-reader ({grid} grid)"},
                  "params": p.to_json(), "grid": grid,
                  "thresholds": None if t is None else {"accept": t.accept, "gap": t.gap, "reject": t.reject, "sure": t.sure,
                                                        "reject_looks": t.reject_looks, "twin": twin},
                  "reader_accuracy": reader_accuracy(plan, reads, lib),
                  "same_top1_as_cache": Counter(r.get("same_top1") for r in reads.values() if "lang" in r),
                  "ranks_before": before_ranks, "ranks_after": after_ranks,
                  "decisions_before": fmt_dec(res_before),
                  "decisions_after": None if res_after is None else fmt_dec(res_after),
                  "speed_ms": speed_summary(reads), "param_log": log}
        if rows is not None:
            curve = defaultdict(lambda: (0, 0))
            for r in rows:
                k = r["accept"]
                if r["right"] > curve[k][0] or (r["right"] == curve[k][0] and r["errors"] < curve[k][1]):
                    curve[k] = (r["right"], r["errors"])
            report["accept_curve_best_right_errors"] = {str(k): v for k, v in sorted(curve.items())}
        text = json.dumps(report, indent=1, default=str, ensure_ascii=False)
        CHOSEN.write_text(json.dumps({k: report[k] for k in ("chosen_at", "split", "finder", "library", "readers", "params",
                                                             "grid", "thresholds")}, indent=1) + "\n", encoding="utf-8")
        print(text)
        if args.out:
            args.out.write_text(text, encoding="utf-8")
        return 0

    # final: held-back once
    if not args.final:
        print("Refusing: pass --final; the run is recorded in runs/ and cannot be taken back.", file=sys.stderr)
        return 2
    chosen = json.loads(CHOSEN.read_text(encoding="utf-8"))
    if chosen["finder"] != run_bench.finder_version() or not chosen.get("thresholds"):
        print("Refusing: chosen.json is for another finder or has no thresholds; run tune first.", file=sys.stderr)
        return 2
    read(root, "heldout", args.work, args.library, args.model, args.threads)
    plan = run_bench.plan_looks(root, "heldout")
    cache = run_bench.load_cache(run_bench.cache_path(args.work, "heldout"))
    reads = run_bench.load_cache(reads_path(args.work, "heldout"))
    p, grid = Params(**chosen["params"]), chosen["grid"]
    th = chosen["thresholds"]
    t = Thresholds(th["accept"], th["gap"], th["reject"], th["sure"], th.get("reject_looks", 3))
    t_before, twin_before = run_bench_thresholds()
    _, _, res_before, _ = decisions(plan, cache, lib, False, t_before, twin_before)
    new_cache = reranked_cache(cache, reads, lib, p, grid, number_index)
    _, _, res_after, _ = decisions(plan, new_cache, lib, True, t, th["twin"])
    runs = common.private_dir("runs", root=root)
    n = len(list(runs.glob("*_final.json"))) + 1
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    record = runs / f"{stamp}_run{n:03d}_rerank_final.json"
    report = {"engine": f"dinov2s-{run_bench.finder_version()}-finder+cardcorpus-rerank", "split": "heldout",
              "final_run_number": n, "params": p.to_json(), "grid": grid, "thresholds": th,
              "reader_accuracy": reader_accuracy(plan, reads, lib),
              "ranks_before": rank_summary(look_ranks(plan, cache, lib)),
              "ranks_after": rank_summary(look_ranks(plan, new_cache, lib)),
              "decisions_before": fmt_dec(res_before), "decisions_after": fmt_dec(res_after),
              "speed_ms": speed_summary(reads)}
    with open(record, "x", encoding="utf-8") as fh:
        json.dump({**report, "results": res_after}, fh, indent=1, ensure_ascii=False, default=str)
    report["recorded"] = str(record)
    text = json.dumps(report, indent=1, default=str, ensure_ascii=False)
    print(text)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    return 0


def run_bench_thresholds():
    from engine.recognise import load_thresholds
    return load_thresholds()


if __name__ == "__main__":
    raise SystemExit(main())
