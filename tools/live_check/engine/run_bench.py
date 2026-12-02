"""Score the recognition engine on the WP-A benchmark, and choose the decide thresholds.

Three steps, so the picture model runs once per frame and thresholds can be tried cheaply:

  analyse  For each labelled appearance in a split, take looks at 4 a second for its first 3 s and
           then one a second (at most MAX_LOOKS), run the finder + model + library search on each
           look's frame, and cache what was seen (top-20 per proposal; small JSON lines, no
           pictures) in --work.
  sweep    (tuning only) Replay the cached looks through decide.Decider for a grid of thresholds;
           keep the grid point with the most right answers whose confident errors stay within the
           plan 21 limit (no more than 1 in 100). Writes thresholds.json beside this file.
  final    (held-back only, needs --final) Analyse + one replay with thresholds.json, recorded in
           <bench>/runs/ (never overwritten), exactly like bench/score.py --final.

Judging uses bench/score.py's own rules (build_appearances, judge), so results mean the same as the
scoreboard's. One difference, said in every report: this replays sampled looks inside each labelled
appearance with the decider reset per appearance, not every frame of the whole folder.

Cards the owner could not tell (`owner_cannot_tell`, kept with their candidate printings) count as
right when a confident answer contains one of the candidates and wrong when it contains none; they
are reported apart from the cards known exactly.

    python run_bench.py analyse --split tuning
    python run_bench.py sweep
    python run_bench.py final --final
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from engine.decide import CARD_CLASSES, Decider, Look, Thresholds  # noqa: E402,F401
from engine.library import Library  # noqa: E402

DEFAULT_LIBRARY = Path(r"G:\My Drive\Drop Rate - Live Check\library\v20261201")
DEFAULT_MODEL = Path(r"C:\Users\daiya\Documents\Drop Rate\live-check-models\dinov2-small\model.onnx")
DEFAULT_WORK = Path(r"G:\My Drive\Drop Rate - Live Check\work")
LOOK_MS, FAST_FOR_MS, SLOW_MS, MAX_LOOKS = 250, 3000, 1000, 16
MAX_WRONG_RATE = 0.01      # plan 21 section 0.3: no more than 1 in 100 shown as certain and wrong


def bench_code_dir() -> Path:
    raw = os.environ.get("LIVE_CHECK_BENCH_CODE")
    if raw:
        return Path(raw)
    here = HERE.parent / "bench"                      # after both branches are merged
    if (here / "score.py").exists():
        return here
    return HERE.parents[3] / "dr-21a" / "tools" / "live_check" / "bench"   # the WP-A worktree beside this one


def import_bench():
    sys.path.insert(0, str(bench_code_dir()))
    import common  # type: ignore
    import score  # type: ignore
    return common, score


# ------------------------------------------------------------------ appearances and looks

def appearances(root: Path, split: str):
    """[(appearance, frames-in-window)] for one split, with bench/score.py's own joining rules."""
    common, score = import_bench()
    out = []
    for folder in common.all_folders(root):
        span_path = root / "spans" / f"{folder}.csv"
        frames = common.list_frames(root / folder) if span_path.exists() else []
        if not frames:
            continue
        mid = (frames[0].ms + frames[-1].ms) // 2
        spans = [s for s in common.read_spans(span_path) if common.split_of(folder, s["start_ms"], mid) == split]
        if not spans:
            continue
        labels = common.latest_labels(common.read_jsonl(root / "labels" / f"{folder}.jsonl"))
        apps, _ = score.build_appearances(spans, labels)
        lo, hi = frames[0].ms, frames[-1].ms + 1
        if folder == common.SPLIT_FOLDER:            # never let a tuning look see a held-back frame
            lo, hi = (lo, mid) if split == "tuning" else (mid, hi)
        for app in apps:
            out.append((app, [f for f in frames if lo <= f.ms < hi]))
    return out


def look_times(start_ms: int, end_ms: int) -> list[int]:
    t, out = start_ms, []
    while t <= end_ms and len(out) < MAX_LOOKS:
        out.append(t)
        t += LOOK_MS if t - start_ms < FAST_FOR_MS else SLOW_MS
    return out


def frame_at(frames, t_ms: int):
    """The latest frame at or before t_ms (what the screen showed then)."""
    best = None
    for f in frames:
        if f.ms <= t_ms:
            best = f
        else:
            break
    return best


def plan_looks(root: Path, split: str):
    plan = []
    for app, frames in appearances(root, split):
        looks = []
        for t in look_times(app["start_ms"], app["end_ms"]):
            f = frame_at(frames, t)
            if f is not None and f.ms >= app["start_ms"] - 500:
                looks.append((t, str(f.path.relative_to(root))))
        plan.append((app, looks))
    return plan


# ------------------------------------------------------------------ analyse (runs the model)

FINDER_VERSION = None      # set from --finder-model (the trained finder's version); None = the rule finder


def finder_version() -> str:
    from engine import finder
    return FINDER_VERSION or finder.VERSION


def cache_path(work: Path, split: str) -> Path:
    return work / f"seen_{split}_{finder_version()}.jsonl"


def load_cache(path: Path) -> dict[str, dict]:
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:   # a line cut off when the run (or Google Drive) stopped
                    continue
                out[d["frame"]] = d
    return out


def analyse(root: Path, split: str, library: Path, model: Path, work: Path, threads: int,
            finder_model: Path | None = None) -> Path:
    from engine.recognise import Recogniser, read_frame
    from index.build_index import OnnxEmbedder

    work.mkdir(parents=True, exist_ok=True)
    path = cache_path(work, split)
    have = load_cache(path)
    plan = plan_looks(root, split)
    todo = sorted({p for _, looks in plan for _, p in looks} - set(have))
    print(f"{split}: {len(plan)} appearances, {sum(len(l) for _, l in plan)} looks, {len(todo)} frames to analyse")
    if todo:
        trained = None
        if finder_model:
            from engine.finder_net_onnx import TrainedFinder
            trained = TrainedFinder(finder_model, threads)
        rec = Recogniser(Library.load(library), OnnxEmbedder(model, threads), trained=trained)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n")   # end any line a stopped run left half-written
            t0 = time.time()
            for n, rel in enumerate(todo, 1):
                seen = rec.analyse(read_frame(root / rel))
                fh.write(json.dumps({"frame": rel, **seen.to_json()}) + "\n")
                if n % 100 == 0:
                    fh.flush()
                    print(f"  {n}/{len(todo)}  {(time.time() - t0) / n * 1000:.0f} ms per frame", flush=True)
    return path


# ------------------------------------------------------------------ replay (no model)

def acceptable(app: dict) -> set[str]:
    """The ref_keys that count as right for an appearance (empty: nothing does)."""
    if app["kind"] == "card":
        return {app["truth"]}
    if app["kind"] == "unresolved":
        return set(app.get("candidates") or [])
    return set()


def replay(plan, cache, lib: Library, t: Thresholds, t_twin: float, memo: dict | None = None):
    """Judge every appearance; returns per-appearance results (bench/score.py judge + extras)."""
    from engine.recognise import Seen, look_from
    _, score = import_bench()
    results = []
    for app, looks in plan:
        dec = Decider(t)
        answers, ranks = [], []
        ok = acceptable(app)
        for t_ms, p in looks:
            key = (p, t_twin)
            if memo is not None and key in memo:
                seen, cands = memo[key]
            else:
                seen = Seen.from_json(cache[p])
                b = seen.best
                cands = lib.candidates(seen.idx[b], seen.scores[b], t_twin) if b >= 0 else None
                if memo is not None:
                    memo[key] = (seen, cands)
            b = seen.best
            look = look_from(seen, lib, t_twin, cands)
            if b >= 0:
                if ok:
                    best_group = {c.ref_key for c in cands if c.group_id == cands[0].group_id}
                    keys = [lib.cards[int(i)]["ref_key"] for i in seen.idx[b]]
                    rank = next((r for r, k in enumerate(keys) if k in ok), None)
                    any_hit = any(lib.cards[int(i)]["ref_key"] in ok for row in seen.idx for i in row[:10])
                    ranks.append((rank, any_hit, bool(best_group & ok)))
            d = dec.decide(look)
            if d.decision == "WAIT":
                continue
            answers.append({"t_ms": t_ms, "decision": d.decision, "ref_keys": list(d.ref_keys),
                            "group": list(d.ref_keys), "work_ms": seen.ms.get("total", 0.0),
                            "group_size": len(d.ref_keys)})
        res = {**app, **score.judge(app, answers), "looks": len(looks), "ranks": ranks,
               "group_sizes": [a["group_size"] for a in answers if a["decision"] in ("ARTWORK", "EXACT")]}
        if app["kind"] == "unresolved" and app.get("candidates"):
            conf = [a for a in answers if a["decision"] in ("ARTWORK", "EXACT")]
            if any(not set(a["ref_keys"]) & ok for a in conf):
                res["outcome"] = "wrong"
            elif conf:
                res["outcome"] = "right"
            elif any(a["decision"] in ("UNSURE", "NOT_IN_CATALOGUE") for a in answers):
                res["outcome"] = "not_sure"
            else:
                res["outcome"] = "missed"
        results.append(res)
    return results


def errors(results) -> int:
    return sum(r["outcome"] in ("wrong", "wrong_accept") for r in results)


def summary(results, gate_ms: int = 1500) -> dict:
    scored = [r for r in results if r["kind"] == "card" or (r["kind"] == "unresolved" and r.get("candidates"))]
    out = {"appearances": len(results), "by_outcome": dict(Counter(r["outcome"] for r in results))}
    for name, sel in (("known", lambda r: r["kind"] == "card"),
                      ("cannot_tell", lambda r: r["kind"] == "unresolved" and r.get("candidates")),
                      ("not_in_drop_rate", lambda r: r["kind"] == "not_in_drop_rate"),
                      ("negative", lambda r: r["kind"] == "negative")):
        rs = [r for r in results if sel(r)]
        out[name] = dict(Counter(r["outcome"] for r in rs), n=len(rs))
    gate = [r for r in scored if r["end_ms"] - r["start_ms"] >= gate_ms]
    out["gate_cards"] = len(gate)
    out["gate_right"] = sum(r["outcome"] == "right" for r in gate)
    out["gate_wrong"] = sum(r["outcome"] == "wrong" for r in gate)
    conf = [r for r in results if r.get("confident_answers")]
    out["confident_appearances"] = len(conf)
    out["confident_errors"] = errors(results)
    out["match_precision"] = (1 - out["confident_errors"] / len(conf)) if conf else None
    looks = [x for r in scored for x in r["ranks"]]
    out["looks_scored"] = len(looks)
    out["top1"] = sum(1 for rk, _, _ in looks if rk == 0) / len(looks) if looks else None
    out["top5"] = sum(1 for rk, _, _ in looks if rk is not None and rk < 5) / len(looks) if looks else None
    out["finder_hit"] = sum(1 for _, hit, _ in looks if hit) / len(looks) if looks else None
    out["group_top1"] = sum(1 for _, _, g in looks if g) / len(looks) if looks else None
    sizes = [s for r in results for s in r["group_sizes"]]
    out["answer_size_mean"] = float(np.mean(sizes)) if sizes else None
    times = []
    for r in results:
        if r["outcome"] == "right" and r.get("time_to_right_ms") is not None:
            times.append(r["time_to_right_ms"])
    out["time_to_right_p50_ms"] = float(np.median(times)) if times else None
    return out


def by_game(results) -> dict:
    groups = defaultdict(list)
    for r in results:
        groups[r["game"]].append(r)
    return {g: summary(rs) for g, rs in sorted(groups.items())}


# ------------------------------------------------------------------ sweep (tuning only)

GRID = {
    "twin": (0.95, 0.97, 0.99),
    "reject": (0.45, 0.55, 0.60, 0.65, 0.70),
    "accept": (0.70, 0.75, 0.80, 0.84, 0.86, 0.88, 0.90, 0.92, 0.94),
    "gap": (0.0, 0.02, 0.04, 0.06, 0.08, 0.10, 0.13, 0.16),
}


def t_sure_for(plan, cache, lib: Library, t_twin: float) -> float:
    """Smallest one-look line with no wrong tuning look above it (21b 7.2): the highest best score
    of any look whose best group misses every acceptable card, on appearances that have one, and
    the highest best score on any appearance that should get no card at all."""
    from engine.recognise import Seen
    worst = 0.0
    for app, looks in plan:
        ok = acceptable(app)
        judged = app["kind"] in ("card", "not_in_drop_rate", "negative") or (app["kind"] == "unresolved" and ok)
        if not judged:
            continue
        for _, p in looks:
            seen = Seen.from_json(cache[p])
            b = seen.best
            if b < 0:
                continue
            cands = lib.candidates(seen.idx[b], seen.scores[b], t_twin)
            top = cands[0]
            members = {c.ref_key for c in cands if c.group_id == top.group_id}
            if not (members & ok):
                worst = max(worst, top.score)
    return round(worst + 0.005, 3)


def sweep(plan, cache, lib: Library):
    rows, memo = [], {}
    sure_by_twin = {tw: t_sure_for(plan, cache, lib, tw) for tw in GRID["twin"]}
    for tw, rj, ac, gp in itertools.product(GRID["twin"], GRID["reject"], GRID["accept"], GRID["gap"]):
        if not rj <= ac:
            continue
        sure = max(sure_by_twin[tw], ac)
        t = Thresholds(accept=ac, gap=gp, reject=rj, sure=sure)
        res = replay(plan, cache, lib, t, tw, memo)
        s = summary(res)
        rows.append({"twin": tw, "reject": rj, "accept": ac, "gap": gp, "sure": sure,
                     "right": s["gate_right"], "gate": s["gate_cards"], "errors": s["confident_errors"],
                     "confident": s["confident_appearances"],
                     "correct_reject": s["not_in_drop_rate"].get("correct_reject", 0),
                     "size": s["answer_size_mean"]})
    return rows, sure_by_twin


def choose(rows):
    """Most right answers with errors within 1 in 100 of the gate cards; ties: fewer errors, then the
    stricter setting (higher accept and gap), then smaller answers, then more correct rejects."""
    allowed = [r for r in rows if r["errors"] <= MAX_WRONG_RATE * max(r["gate"], 1)]
    if not allowed:
        return None
    return max(allowed, key=lambda r: (r["right"], -r["errors"], r["accept"], r["gap"],
                                       -(r["size"] or 0), r["correct_reject"]))


# ------------------------------------------------------------------ report

def report(title: str, results, extra: dict | None = None) -> str:
    s = summary(results)
    lines = [f"## {title}", "",
             "Sampled looks inside each labelled appearance (4 a second for 3 s, then 1 a second, at most "
             f"{MAX_LOOKS}); decider reset per appearance. The set is small (12 sellers, about 2 hours, 30 Nov 2026).", ""]
    if extra:
        lines += [f"- {k}: {v}" for k, v in extra.items()] + [""]
    lines += ["| Game | Looks scored | Finder found it (top-10, any proposal) | Top-1 | Top-5 | Top-1 twin group | Gate cards right | "
              "Wrong shown as certain | MATCH precision | Not-in-Drop-Rate: correct reject / wrong accept | No-card: wrong accept |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]

    def p(v):
        return "n/a" if v is None else f"{100 * v:.1f}%"

    for g, gs in list(by_game(results).items()) + [("ALL", s)]:
        lines.append(f"| {g} | {gs['looks_scored']} | {p(gs['finder_hit'])} | {p(gs['top1'])} | {p(gs['top5'])} | {p(gs['group_top1'])} | "
                     f"{gs['gate_right']}/{gs['gate_cards']} | {gs['gate_wrong']} | {p(gs['match_precision'])} "
                     f"({gs['confident_appearances'] - gs['confident_errors']}/{gs['confident_appearances']}) | "
                     f"{gs['not_in_drop_rate'].get('correct_reject', 0)} / {gs['not_in_drop_rate'].get('wrong_accept', 0)} "
                     f"of {gs['not_in_drop_rate']['n']} | {gs['negative'].get('wrong_accept', 0)} of {gs['negative']['n']} |")
    lines += ["", f"Known exactly: {s['known']}", f"Owner cannot tell (candidates): {s['cannot_tell']}",
              f"Mean printings per confident answer: {s['answer_size_mean']}",
              f"Time from first look to right answer, median: {s['time_to_right_p50_ms']} ms"]
    return "\n".join(lines)


def speed(cache: dict) -> dict:
    ms = [d["ms"] for d in cache.values() if d.get("ms")]
    if not ms:
        return {}
    def q(key, qq):
        return round(float(np.quantile([m[key] for m in ms], qq)), 1)
    return {"frames": len(ms), "proposals_mean": round(float(np.mean([m["proposals"] for m in ms])), 2),
            "finder_ms_p50": q("finder", .5), "embed_ms_p50": q("embed", .5), "search_ms_p50": q("search", .5),
            "total_ms_p50": q("total", .5), "total_ms_p95": q("total", .95)}


# ------------------------------------------------------------------ main

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=("analyse", "sweep", "final"))
    ap.add_argument("--split", default="tuning", choices=("tuning", "heldout"))
    ap.add_argument("--final", action="store_true")
    ap.add_argument("--bench", type=Path)
    ap.add_argument("--library", type=Path, default=DEFAULT_LIBRARY)
    ap.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    ap.add_argument("--work", type=Path, default=DEFAULT_WORK)
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--finder-model", type=Path, help="trained finder (finder.onnx); default: the rule finder")
    ap.add_argument("--out", type=Path, help="write the report here as well")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    common, _ = import_bench()
    root = (args.bench or common.bench_root()).resolve()
    global FINDER_VERSION
    if args.finder_model:
        meta = args.finder_model.with_suffix(".json")
        FINDER_VERSION = json.loads(meta.read_text())["version"] if meta.exists() else "trained"

    if args.step == "analyse":
        if args.split == "heldout":
            print("Refusing: the held-back split is analysed only by the 'final' step.", file=sys.stderr)
            return 2
        analyse(root, args.split, args.library, args.model, args.work, args.threads, args.finder_model)
        return 0

    if args.step == "sweep":
        lib = Library.load(args.library)
        plan = plan_looks(root, "tuning")
        cache = load_cache(cache_path(args.work, "tuning"))
        rows, sure = sweep(plan, cache, lib)
        best = choose(rows)
        (args.work / "sweep_tuning.json").write_text(json.dumps({"rows": rows, "sure_by_twin": sure}, indent=0))
        if best is None:
            print("No grid point keeps errors within 1 in 100.")
            return 1
        t = Thresholds(best["accept"], best["gap"], best["reject"], best["sure"])
        res = replay(plan, cache, lib, t, best["twin"])
        payload = {"chosen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "split": "tuning", "library": lib.version, "rule": choose.__doc__.strip(),
                   "thresholds": {"accept": t.accept, "gap": t.gap, "reject": t.reject, "sure": t.sure,
                                  "reject_looks": t.reject_looks, "twin": best["twin"]},
                   "finder": finder_version(),
                   "tuning_summary": summary(res)}
        (HERE / "thresholds.json").write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
        text = report("Tuning split", res, {"thresholds": payload["thresholds"], "speed": speed(cache),
                                             "grid points tried": len(rows)})
        print(text)
        if args.out:
            args.out.write_text(text, encoding="utf-8")
        return 0

    # final: held-back, once, recorded
    if not args.final:
        print("Refusing: pass --final; the run is recorded in runs/ and cannot be taken back.", file=sys.stderr)
        return 2
    from engine.recognise import load_thresholds
    chosen_for = json.loads((HERE / "thresholds.json").read_text(encoding="utf-8")).get("finder", "rules-2")
    if chosen_for != finder_version():
        print(f"Refusing: thresholds.json was chosen for finder {chosen_for}, not {finder_version()}; run sweep first.",
              file=sys.stderr)
        return 2
    t, twin = load_thresholds()
    path = analyse(root, "heldout", args.library, args.model, args.work, args.threads, args.finder_model)
    lib = Library.load(args.library)
    plan = plan_looks(root, "heldout")
    cache = load_cache(path)
    res = replay(plan, cache, lib, t, twin)
    runs = common.private_dir("runs", root=root)
    n = len(list(runs.glob("*_final.json"))) + 1
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    record = runs / f"{stamp}_run{n:03d}_run_bench_final.json"
    with open(record, "x", encoding="utf-8") as fh:
        json.dump({"engine": f"dinov2s-{finder_version()}-finder", "split": "heldout", "final_run_number": n,
                   "thresholds": json.loads((HERE / "thresholds.json").read_text())["thresholds"],
                   "summary": summary(res), "by_game": by_game(res), "speed": speed(cache), "results": res},
                  fh, indent=1, ensure_ascii=False, default=str)
    text = report(f"Held-back split, FINAL run #{n}", res, {"speed": speed(cache), "recorded": str(record)})
    print(text)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
