"""The Live Check scoreboard (plan 21 section 0.3, plan 21b section 6.1 steps 3-5).

Replays every frame of each folder in time order through an engine, at most 4 looks a
second, exactly as the service would see them (the engine keeps its own session memory,
so the two-looks rule is the engine's), then judges each labelled appearance.

    python score.py --engine engines.dummy --split tuning
    python score.py --engine engines.dummy --split heldout --final   # recorded in runs/

Per appearance (one or more spans joined by same_as_previous):
    card with a known ref_key:   right | wrong | not_sure | missed
    "not in Drop Rate":          correct_reject | not_sure | wrong_accept | missed
    nothing / card back / not a card:  quiet | wrong_accept
    unresolved (needs the owner, no ref_key) and several_cards: counted, not scored.
"Confident" means EXACT or ARTWORK. A confident answer during the appearance that does
not contain the true card makes it `wrong`, even if a right answer also came. An EXACT
answer naming another printing of the same card is `wrong` too (CLAUDE.md section 9).

Honesty rules built in:
  * the held-back split runs only with --final, and every final run is written to
    <bench>/runs/ (never overwritten) with the count of earlier final runs;
  * every result says how small the set is.
Standard library only (the engine may use more).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import (  # noqa: E402
    GAME_BY_FOLDER, SPLIT_FOLDER, TAGS, all_folders, bench_root, hold_end, is_changed_only, latest_labels,
    list_frames, private_dir,
    read_jsonl, read_spans, split_of,
)

CONFIDENT = {"EXACT", "ARTWORK"}
DECISIONS = {"EXACT", "ARTWORK", "UNSURE", "NO_CARD", "NOT_IN_CATALOGUE"}
LOOK_EVERY_MS = 250          # 4 looks a second
GATE_MIN_HOLD_MS = 1500      # plan 21 0.3: cards held up for 1.5 s or more
NEGATIVE_SHOWN = {"nothing", "card_back", "not_a_card"}
SMALL_SET_NOTE = ("The benchmark is small: six sellers, about 45 minutes, captured 30 Nov 2026. "
                  "Do not claim a gate is met for good on this set alone (plan 21b 6.1).")


# ---------------------------------------------------------------- appearances

def build_appearances(spans: list[dict], labels: dict[str, dict]) -> tuple[list[dict], int]:
    """Join labelled spans into appearances. Returns (appearances, unlabelled span count)."""
    out: list[dict] = []
    unlabelled = 0
    prev_folder = None
    for sp in spans:
        label = labels.get(sp["span_id"])
        if label is None:
            unlabelled += 1
            prev_folder = None  # an unlabelled gap breaks any chain
            continue
        if label.get("same_as_previous") and out and prev_folder == sp["folder"]:
            app = out[-1]
            app["span_ids"].append(sp["span_id"])
            app["end_ms"] = max(app["end_ms"], sp["end_ms"])
            app["tags"] = sorted(set(app["tags"]) | set(label.get("tags") or []), key=TAGS.index)
            continue
        out.append(appearance_from(sp, label))
        prev_folder = sp["folder"]
    return out, unlabelled


def appearance_from(sp: dict, label: dict) -> dict:
    shown = label["shown"]
    if shown in ("card_front", "slab") and label.get("ref_key"):
        kind = "card"
    elif shown in ("card_front", "slab") and label.get("not_in_drop_rate"):
        kind = "not_in_drop_rate"
    elif shown in NEGATIVE_SHOWN:
        kind = "negative"
    elif shown == "several_cards":
        kind = "several"
    else:
        kind = "unresolved"  # needs the owner, or the owner cannot tell: counted, never scored as known
    card = label.get("card") or {}
    system = card.get("system_code") or ""
    if system:
        game = "ONE_PIECE" if "PIECE" in system else "POKEMON"
    else:
        game = GAME_BY_FOLDER.get(sp["folder"], "POKEMON")
    return {
        "folder": sp["folder"], "split": sp["split"], "span_ids": [sp["span_id"]],
        "start_ms": sp["start_ms"], "end_ms": sp["end_ms"], "kind": kind, "shown": shown,
        "truth": label.get("ref_key"), "candidates": label.get("candidates") or [],
        "tags": list(label.get("tags") or []), "game": game,
        "language": card.get("language") or ("Japanese" if "japanese" in (label.get("tags") or []) else ""),
        "labelled_by": label.get("labelled_by"), "confidence": label.get("confidence"),
    }


# ---------------------------------------------------------------- judging

def judge(app: dict, answers: list[dict]) -> dict:
    """Outcome for one appearance from the answers given during it.

    answers: [{"t_ms", "decision", "ref_keys", "work_ms"}] in time order (already limited
    to the appearance's time window by the caller)."""
    confident = [a for a in answers if a["decision"] in CONFIDENT]
    decisions = {a["decision"] for a in answers}
    res = {"outcome": None, "time_to_right_ms": None, "confident_answers": len(confident)}
    kind = app["kind"]
    if kind == "card":
        truth = app["truth"]
        wrong = [a for a in confident if not contains(a, truth)]
        right = [a for a in confident if contains(a, truth)]
        if wrong:
            res["outcome"] = "wrong"
            res["wrong_printing"] = any(a["decision"] == "EXACT" and truth in (a.get("group") or []) for a in wrong)
        elif right:
            res["outcome"] = "right"
            first = right[0]
            res["time_to_right_ms"] = first["t_ms"] + first.get("work_ms", 0.0) - app["start_ms"]
        elif "UNSURE" in decisions or "NOT_IN_CATALOGUE" in decisions:
            res["outcome"] = "not_sure"
        else:
            res["outcome"] = "missed"
    elif kind == "not_in_drop_rate":
        if confident:
            res["outcome"] = "wrong_accept"
        elif "NOT_IN_CATALOGUE" in decisions:
            res["outcome"] = "correct_reject"
        elif "UNSURE" in decisions:
            res["outcome"] = "not_sure"
        else:
            res["outcome"] = "missed"
    elif kind == "negative":
        res["outcome"] = "wrong_accept" if confident else "quiet"
    else:  # several_cards, unresolved: not scored
        res["outcome"] = "unscored"
        if kind == "unresolved" and app["candidates"] and confident:
            # still catch the certain errors: a confident card outside every candidate
            res["outside_candidates"] = any(not set(a["ref_keys"]) & set(app["candidates"]) for a in confident)
    return res


def contains(answer: dict, truth: str) -> bool:
    keys = answer.get("ref_keys") or []
    if answer["decision"] == "EXACT":
        return len(keys) == 1 and keys[0] == truth
    return truth in keys


# ---------------------------------------------------------------- replay

def load_engine(spec: str):
    """`engines.dummy` (module under bench/) or a path to a .py file; must define make_engine()."""
    if spec.endswith(".py"):
        path = Path(spec).resolve()
        mod_spec = importlib.util.spec_from_file_location(path.stem, path)
        module = importlib.util.module_from_spec(mod_spec)
        mod_spec.loader.exec_module(module)
    else:
        module = importlib.import_module(spec)
    engine = module.make_engine()
    for attr in ("reset", "look"):
        if not callable(getattr(engine, attr, None)):
            raise SystemExit(f"engine {spec} has no {attr}()")
    return engine


def looks(frames, t_from: int, t_to: int, changed_only: bool = False):
    """(frame, t_ms) pairs the device would look at, at most 4 a second.

    Evenly spaced capture: each frame at its own time, skipping any within 250 ms of the last look.
    Changed-only capture: a 250 ms clock; each look sees the latest picture while it still holds
    (common.hold_end), so a card held still for 3 s gives about 12 looks of one picture."""
    if not changed_only:
        last = None
        for fr in frames:
            if fr.ms < t_from or fr.ms >= t_to:
                continue
            if last is not None and fr.ms - last < LOOK_EVERY_MS:
                continue
            last = fr.ms
            yield fr, fr.ms
        return
    inside = [k for k, fr in enumerate(frames) if t_from <= fr.ms < t_to]
    if not inside:
        return
    i, t = 0, frames[inside[0]].ms
    while t < t_to:
        while i + 1 < len(inside) and frames[inside[i + 1]].ms <= t:
            i += 1
        k = inside[i]
        if t <= hold_end(frames, k, True):
            yield frames[k], t
            t += LOOK_EVERY_MS
        elif i + 1 < len(inside):  # nothing is known until the next picture arrives
            t = frames[inside[i + 1]].ms
        else:
            break


def replay(engine, frames, t_from: int, t_to: int, changed_only: bool = False) -> tuple[list[dict], list[float]]:
    """Feed the looks in [t_from, t_to) to the engine. Returns (answers, work_ms list)."""
    engine.reset()
    answers, work = [], []
    for fr, t_ms in looks(frames, t_from, t_to, changed_only):
        t0 = time.perf_counter()
        ans = engine.look(fr.path, t_ms)
        measured = (time.perf_counter() - t0) * 1000
        if ans is None:
            continue
        decision = ans.get("decision")
        if decision not in DECISIONS:
            raise SystemExit(f"engine answered an unknown decision {decision!r}")
        w = float(ans.get("server_ms", measured))
        work.append(w)
        answers.append({"t_ms": t_ms, "decision": decision, "ref_keys": list(ans.get("ref_keys") or []),
                        "group": list(ans.get("group") or []), "work_ms": w})
    return answers, work


# ---------------------------------------------------------------- summary

OUTCOMES = ("right", "wrong", "not_sure", "missed", "correct_reject", "wrong_accept", "quiet", "unscored")


def pct(n: int, d: int) -> str:
    return f"{100 * n / d:.1f}%" if d else "n/a"


def quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    vals = sorted(values)
    k = (len(vals) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def summarise(results: list[dict], work_ms: list[float]) -> dict:
    gate_cards = [r for r in results if r["kind"] == "card" and r["end_ms"] - r["start_ms"] >= GATE_MIN_HOLD_MS]
    right = sum(r["outcome"] == "right" for r in gate_cards)
    wrong = sum(r["outcome"] == "wrong" for r in gate_cards)
    times = [r["time_to_right_ms"] for r in results if r["kind"] == "card" and r["outcome"] == "right"]
    wrong_accepts = sum(r["outcome"] == "wrong_accept" for r in results)
    rejectable = sum(r["kind"] in ("not_in_drop_rate", "negative") for r in results)
    return {
        "appearances": len(results),
        "by_kind": dict(Counter(r["kind"] for r in results)),
        "by_outcome": dict(Counter(r["outcome"] for r in results)),
        "gate_cards": len(gate_cards), "right": right, "wrong": wrong,
        "wrong_printing": sum(bool(r.get("wrong_printing")) for r in results),
        "time_to_right_p50": quantile(times, 0.5), "time_to_right_p90": quantile(times, 0.9),
        "work_p50": quantile(work_ms, 0.5), "work_p95": quantile(work_ms, 0.95),
        "wrong_accepts": wrong_accepts, "rejectable": rejectable,
        "outside_candidates": sum(bool(r.get("outside_candidates")) for r in results),
    }


def gate_rows(s: dict) -> list[tuple[str, str, str, str]]:
    def ms(v):
        return "n/a" if v is None else f"{v / 1000:.2f} s"

    def wms(v):
        return "n/a" if v is None else f"{v:.0f} ms"

    def ok(cond):
        return "n/a" if cond is None else ("PASS" if cond else "FAIL")

    n = s["gate_cards"]
    t50, t90, w50, w95 = s["time_to_right_p50"], s["time_to_right_p90"], s["work_p50"], s["work_p95"]
    right_rate = s["right"] / n if n else None
    wrong_rate = s["wrong"] / n if n else None
    return [
        ("Quick", "steady to price: half within 1.0 s", ms(t50), ok(None if t50 is None else t50 <= 1000)),
        ("Quick", "steady to price: 9 in 10 within 2.0 s", ms(t90), ok(None if t90 is None else t90 <= 2000)),
        ("Quick", "server work per card: half within 150 ms", wms(w50), ok(None if w50 is None else w50 <= 150)),
        ("Quick", "server work per card: 95% within 300 ms", wms(w95), ok(None if w95 is None else w95 <= 300)),
        ("Accurate", "cards held >= 1.5 s: at least 90% right",
         f"{s['right']}/{n} = {pct(s['right'], n)}", ok(None if right_rate is None else right_rate >= 0.9)),
        ("Accurate", "wrong card shown as certain: at most 1 in 100",
         f"{s['wrong']}/{n} = {pct(s['wrong'], n)}", ok(None if wrong_rate is None else wrong_rate <= 0.01)),
        ("Honest", "never one printing's price as another's (wrong printing shown as exact)",
         str(s["wrong_printing"]), ok(s["wrong_printing"] == 0)),
        ("Honest", "not in Drop Rate / no card: no confident answer",
         f"{s['wrong_accepts']}/{s['rejectable']}", ok(None if not s["rejectable"] else s["wrong_accepts"] == 0)),
    ]


def breakdown(results: list[dict], key) -> dict[str, Counter]:
    out: dict[str, Counter] = defaultdict(Counter)
    for r in results:
        for k in key(r):
            out[k][r["outcome"]] += 1
            out[k]["n"] += 1
    return dict(sorted(out.items()))


def render(results, summary, split, engine, final_no=None) -> str:
    lines = [f"Live Check scoreboard · engine {engine.name} v{getattr(engine, 'version', '?')} · split {split}"
             + (f" · FINAL run #{final_no}" if final_no else ""), SMALL_SET_NOTE, ""]
    lines.append(f"Appearances: {summary['appearances']} ({', '.join(f'{k} {v}' for k, v in sorted(summary['by_kind'].items()))})")
    lines.append("Outcomes: " + ", ".join(f"{k} {summary['by_outcome'].get(k, 0)}" for k in OUTCOMES))
    lines += ["", "Plan 21 section 0.3", "| Promise | Gate | Measured | Result |", "|---|---|---|---|"]
    lines += [f"| {a} | {b} | {c} | {d} |" for a, b, c, d in gate_rows(summary)]
    cols = ("n", "right", "wrong", "not_sure", "missed", "correct_reject", "wrong_accept", "quiet", "unscored")
    for title, key in (("folder", lambda r: [r["folder"]]), ("game", lambda r: [r["game"]]),
                       ("what is shown", lambda r: [r["shown"]]), ("tag", lambda r: r["tags"] or ["(no tag)"])):
        lines += ["", f"By {title}", "| " + title + " | " + " | ".join(cols) + " |", "|---" * (len(cols) + 1) + "|"]
        for k, c in breakdown(results, key).items():
            lines.append(f"| {k} | " + " | ".join(str(c.get(x, 0)) for x in cols) + " |")
    if summary["outside_candidates"]:
        lines.append(f"\nAlso: {summary['outside_candidates']} unresolved appearance(s) got a confident answer outside every candidate.")
    return "\n".join(lines)


# ---------------------------------------------------------------- main

def git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, capture_output=True,
                              text=True, timeout=10).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def file_hash(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def score(root: Path, engine, split: str) -> tuple[list[dict], list[float], int, dict]:
    labels_dir = root / "labels"
    results, work_all, unlabelled = [], [], 0
    inputs = {}
    for folder in all_folders(root):
        span_path = root / "spans" / f"{folder}.csv"
        if not span_path.exists():
            continue
        frames = list_frames(root / folder)
        if not frames:
            continue
        mid = (frames[0].ms + frames[-1].ms) // 2
        spans = [s for s in read_spans(span_path) if split_of(folder, s["start_ms"], mid) == split]
        if not spans:
            continue
        label_path = labels_dir / f"{folder}.jsonl"
        inputs[folder] = {"spans": file_hash(span_path), "labels": file_hash(label_path)}
        apps, missing = build_appearances(spans, latest_labels(read_jsonl(label_path)))
        unlabelled += missing
        # The time window this split may see in this folder (the split folder is cut at its midpoint,
        # so a tuning run never feeds the engine a held-back frame).
        t_from, t_to = frames[0].ms, frames[-1].ms + 1
        if folder == SPLIT_FOLDER:
            t_from, t_to = (t_from, mid) if split == "tuning" else (mid, t_to)
        answers, work = replay(engine, frames, t_from, t_to, is_changed_only(folder, root))
        work_all += work
        for app in apps:
            window = [a for a in answers if app["start_ms"] <= a["t_ms"] <= app["end_ms"]]
            results.append({**app, **judge(app, window)})
    return results, work_all, unlabelled, inputs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Live Check scoreboard (plan 21 0.3)")
    ap.add_argument("--engine", required=True, help="engines.dummy, or a path to an engine .py")
    ap.add_argument("--split", required=True, choices=("tuning", "heldout"))
    ap.add_argument("--final", action="store_true", help="required for the held-back split; the run is recorded")
    ap.add_argument("--bench", type=Path)
    ap.add_argument("--json", type=Path, help="also write the per-appearance results here (private folder only)")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.split == "heldout" and not args.final:
        print("Refusing: the held-back split is for the final score only. Pass --final; the run will be "
              "recorded in runs/ and cannot be taken back.", file=sys.stderr)
        return 2
    if args.final and args.split != "heldout":
        print("--final is only for the held-back split.", file=sys.stderr)
        return 2
    root = (args.bench or bench_root()).resolve()
    engine = load_engine(args.engine)
    results, work, unlabelled, inputs = score(root, engine, args.split)
    summary = summarise(results, work)
    final_no = None
    record = None
    if args.final:
        runs = private_dir("runs", root=root)
        final_no = len(list(runs.glob("*_final.json"))) + 1
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
        record = runs / f"{stamp}_run{final_no:03d}_{engine.name}_final.json"
    text = render(results, summary, args.split, engine, final_no)
    if unlabelled:
        text += f"\n\nWarning: {unlabelled} span(s) in this split have no label and were left out."
    print(text)
    payload = {"engine": engine.name, "engine_version": getattr(engine, "version", None), "split": args.split,
               "final_run_number": final_no, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "code_sha": git_sha(), "inputs": inputs, "unlabelled_spans": unlabelled,
               "summary": summary, "gate": gate_rows(summary), "results": results}
    if record is not None:
        with open(record, "x", encoding="utf-8") as fh:  # never overwrite a recorded run
            json.dump(payload, fh, indent=1, ensure_ascii=False)
        print(f"\nRecorded: {record}")
    if args.json:
        target = Path(args.json).resolve()
        private_dir(root=target.parent)  # refuses a path inside the repository
        target.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
