"""Measure the 21b 6.2 finder gate on the hand-checked GATE frames (tuning sellers, never trained on).

    python gate_finder.py --model "G:\\My Drive\\Drop Rate - Live Check\\work\\finder\\model\\finder.onnx"

For every gate frame in <bench>/labels/corners.jsonl:
  * found: each labelled card (front, back or slab) is matched by a detection whose quad overlaps it
    by at least IOU_FOUND (area overlap / union); reported for all frames and for steady frames
    (21b: "found in at least 95% of steady frames"), by seller and by kind (sleeve, toploader, slab ...);
  * corner error: for found cards, the largest corner distance as a share of the frame diagonal;
  * back called front: labelled card backs whose matching detection says card_front or slab
    (21b: less than 1 in 100);
  * empty frames: frames with no labelled card where the finder reports a card_front or slab. This is
    the raw rate per frame; 21b's "less than once a minute" is measured after the background
    memory (lot_tracker), which these single frames cannot show. Frames whose labels say cards in a
    display wall were left unlabelled are reported apart (a detection there may be a real card).
The rule finder (finder.py, raw outlines and fixed windows, no inset) is scored the same way for
comparison: a card counts as found if ANY of its proposals overlaps it.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from engine import finder  # noqa: E402
from engine.finder_net_onnx import TrainedFinder, quad_iou  # noqa: E402
from engine.recognise import read_frame  # noqa: E402

DEFAULT_BENCH = Path(r"C:\Users\daiya\Documents\Drop Rate\live-check-benchmark")
IOU_FOUND = 0.5


def gate_rows(bench: Path, which: str = "gate") -> list[dict]:
    latest = {}
    for line in (bench / "labels" / "corners.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            latest[r["frame"]] = r
    return [r for r in latest.values() if r["set"] == which]


def score_frame(row: dict, dets: list[tuple[str, np.ndarray]], diag: float, wh) -> dict:
    """dets: [(cls, quad in pixels)], best first."""
    w, h = wh
    out = {"objects": [], "fp": 0}
    used = set()
    for o in row["objects"]:
        q = np.array(o["corners"], np.float32) * [w, h]
        best, bi = 0.0, None
        for i, (_, d) in enumerate(dets):
            v = quad_iou(q, d)
            if v > best:
                best, bi = v, i
        rec = {"cls": o["cls"], "iou": best, "found": best >= IOU_FOUND, "pred_cls": None, "corner_err": None}
        if bi is not None and best >= IOU_FOUND:
            used.add(bi)
            rec["pred_cls"] = dets[bi][0]
            d = finder.order_corners(dets[bi][1])
            rec["corner_err"] = float(np.linalg.norm(finder.order_corners(q) - d, axis=1).max() / diag)
        out["objects"].append(rec)
    out["fp"] = sum(1 for i, (c, _) in enumerate(dets) if i not in used and c in ("card_front", "slab"))
    return out


def summarise(results: list[dict]) -> dict:
    objs = [(r, o) for r in results for o in r["score"]["objects"]]
    steady = [(r, o) for r, o in objs if r["steady"]]
    backs = [o for _, o in objs if o["cls"] == "card_back" and o["found"]]
    empty = [r for r in results if not r["objects"]]

    def rate(xs):
        return round(sum(1 for _, o in xs if o["found"]) / len(xs), 4) if xs else None

    by = defaultdict(list)
    for r, o in steady:
        by[("seller", r["folder"])].append((r, o))
        by[("kind", r["kind"])].append((r, o))
        by[("game", r["game"])].append((r, o))
    errs = [o["corner_err"] for _, o in objs if o["corner_err"] is not None]
    return {
        "frames": len(results), "cards": len(objs), "steady_cards": len(steady),
        "found_all": rate(objs), "found_steady": rate(steady),
        "found_steady_by": {f"{k[0]}:{k[1]}": {"n": len(v), "found": rate(v)} for k, v in sorted(by.items())},
        "corner_err_median": round(float(np.median(errs)), 4) if errs else None,
        "corner_err_p90": round(float(np.quantile(errs, 0.9)), 4) if errs else None,
        "backs_found": len(backs), "backs_called_front": sum(1 for o in backs if o["pred_cls"] in ("card_front", "slab")),
        "empty_frames": len(empty),
        "empty_frames_with_card": sum(1 for r in empty if r["score"]["fp"]),
        "empty_frames_plain": sum(1 for r in empty if not r["ignored_background_cards"]),
        "empty_plain_with_card": sum(1 for r in empty if not r["ignored_background_cards"] and r["score"]["fp"]),
        "ms_p50": round(float(np.median([r["ms"] for r in results])), 1),
    }


def run(bench: Path, model: Path | None, threads: int, which: str = "gate") -> dict:
    rows = gate_rows(bench, which)
    tf = TrainedFinder(model, threads) if model else None
    out = {"trained": [], "rules": []}
    for row in rows:
        rgb = read_frame(bench / row["frame"])
        h, w = rgb.shape[:2]
        diag = float(np.hypot(w, h))
        if tf:
            t0 = time.perf_counter()
            found = tf.detect(rgb)
            ms = (time.perf_counter() - t0) * 1000
            dets = [(d.cls, np.array(d.corners, np.float32) * [w, h]) for d in found]
            out["trained"].append({**row, "ms": ms, "score": score_frame(row, dets, diag, (w, h)),
                                   "dets": [(d.cls, round(d.score, 3), d.corners) for d in found]})
        t0 = time.perf_counter()
        rules = [("card_front", q) for q in finder.edge_shapes(rgb, finder.MAX_EDGE)] + \
                [("card_front", q) for q in finder.fixed_windows(w, h)]
        ms = (time.perf_counter() - t0) * 1000
        sc = score_frame(row, rules, diag, (w, h))
        sc["fp"] = None
        out["rules"].append({**row, "ms": ms, "score": sc})
    res = {"set": which, "iou_found": IOU_FOUND}
    if tf:
        res["trained"] = summarise(out["trained"])
        res["trained_misses"] = [{"frame": r["frame"], "kind": r["kind"], "iou": [round(o["iou"], 2) for o in r["score"]["objects"]],
                                  "dets": r["dets"]} for r in out["trained"]
                                 if any(not o["found"] for o in r["score"]["objects"])]
    rs = summarise(out["rules"])
    for k in ("empty_frames_with_card", "empty_plain_with_card", "backs_called_front"):
        rs[k] = "n/a (no classes)"
    res["rules"] = rs
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bench", type=Path, default=DEFAULT_BENCH)
    ap.add_argument("--model", type=Path)
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--set", default="gate", choices=("gate", "train"))
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    res = run(args.bench, args.model, args.threads, args.set)
    text = json.dumps(res, indent=1, default=str)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    brief = {k: v for k, v in res.items() if k != "trained_misses"}
    print(json.dumps(brief, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
