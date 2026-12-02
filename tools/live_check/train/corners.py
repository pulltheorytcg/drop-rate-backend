"""Hand-checked card corners for training and gating the trained finder (plan 21b sections 6.1 and 6.2).

Four steps, all on the TUNING split only (bench/common.py split rules; held-back frames are refused):

  sample   choose frames from labelled tuning spans, with a fixed share per seller, and assign each
           span to "train" or "gate" (the gate set is hand-checked and never trained on). Writes the
           frame list to <work>/corner_sample.json.
  sheet    draw numbered contact sheets (frames with a 10% grid and the rule finder's raw outlines)
           so a person can accept an outline, give rough corners, or say "no card".
  apply    read the person's answers (<work>/answers.txt, one line per sheet tile:
           "<tile>|<answer>[#mv][#bg]", see parse_answer; "skip" leaves a frame out), snap rough corners
           to the nearest strong outline, and append the result to <bench>/labels/corners.jsonl.
  check    draw the saved corners back onto the frames for a second look.

The label format (one JSON object per line in <bench>/labels/corners.jsonl; the latest line for a
frame wins):

  {"frame": "s7-onepiece-singles-resolvetcg/f000123_000045678.jpg",   # relative to the bench root
   "folder": "s7-onepiece-singles-resolvetcg", "span_id": "...:118", "set": "train" | "gate",
   "game": "pokemon" | "onepiece", "kind": "raw" | "sleeve" | "toploader" | "slab" | "stand" | "none",
   "objects": [{"cls": "card_front" | "card_back" | "slab",
                "corners": [[x, y], [x, y], [x, y], [x, y]]}],   # fractions of the frame, TL TR BR BL
   "steady": true, "ignored_background_cards": false,
   "how": "proposal" | "snapped" | "rough" | "none", "labelled_by": "...", "labelled_at": "..."}

Corners are the printed card's own outer corners, never the sleeve, toploader or slab case: for a
slab the object class is "slab" and the corners are the card seen through the case. Cards in a
display wall or binder far behind the seller are not labelled ("ignored_background_cards": true);
only cards being shown (held up, on a stand, in the middle of the frame) are. No printing is ever
guessed here: these labels hold geometry only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from engine import finder  # noqa: E402
from engine.run_bench import import_bench  # noqa: E402

DEFAULT_WORK = Path(r"G:\My Drive\Drop Rate - Live Check\work\finder")
LABEL_FILE = "corners.jsonl"
SHOWN_WITH_CARD = {"card_front", "card_back", "slab", "several_cards"}
SHOWN_EMPTY = {"nothing", "not_a_card"}
# frames per tuning seller (about 400 in all; One Piece, slabs and toploaders get a fair share)
QUOTA = {
    "s1-pokemon-singles-pokepharoh": 45,      # sleeved singles, Japanese
    "s2-pokemon-slabs-randhits": 55,          # slabs held up
    "s5-pokemon-vintage": 35,                 # raw cards and backs on a stand
    "s8-pokemon-slabs-primeslabs": 35,        # slabs on a stand
    "s10-pokemon-singles-nade": 50,           # toploaders
    "s4-onepiece-singles-aartoo": 65,         # One Piece, first half only (the second half is held back)
    "s7-onepiece-singles-resolvetcg": 55,     # One Piece
    "s11-onepiece-singles-mappychappy": 70,   # One Piece, toploaders, a few slabs
}
EMPTY_SHARE = 0.15
GATE_SHARE = 0.3


def game_of(folder: str) -> str:
    return "onepiece" if "onepiece" in folder else "pokemon"


def kind_of(label: dict) -> str:
    shown, tags = label.get("shown"), set(label.get("tags") or [])
    if shown in SHOWN_EMPTY:
        return "none"
    if shown == "slab":
        return "slab"
    for t in ("toploader", "sleeve"):
        if t in tags:
            return t
    if "on_stand" in tags:
        return "stand"
    return "raw"


def span_set(span_id: str) -> str:
    """'gate' for about three spans in ten, fixed by the span id (so re-sampling never moves a span)."""
    h = int(hashlib.sha256(span_id.encode()).hexdigest()[:8], 16)
    return "gate" if (h % 1000) / 1000 < GATE_SHARE else "train"


def tuning_spans(root: Path):
    """[(folder, span, label, frames-in-span)] for labelled tuning spans; held-back spans never appear."""
    common, _ = import_bench()
    out = []
    for folder in common.all_folders(root):
        span_path = root / "spans" / f"{folder}.csv"
        if not span_path.exists():
            continue
        frames = common.list_frames(root / folder)
        if not frames:
            continue
        mid = (frames[0].ms + frames[-1].ms) // 2
        labels = common.latest_labels(common.read_jsonl(root / "labels" / f"{folder}.jsonl"))
        for s in common.read_spans(span_path):
            if common.split_of(folder, s["start_ms"], mid) != "tuning":
                continue
            lab = labels.get(s["span_id"])
            if not lab:
                continue
            fr = [f for f in frames if s["first_frame"] <= f.number <= s["last_frame"]]
            if folder == common.SPLIT_FOLDER:
                fr = [f for f in fr if f.ms < mid]
            if fr:
                out.append((folder, s, lab, fr))
    return out


def sample(root: Path, quota=QUOTA, seed: int = 21) -> list[dict]:
    rng = np.random.default_rng(seed)
    by_folder = defaultdict(list)
    for folder, s, lab, fr in tuning_spans(root):
        by_folder[folder].append((s, lab, fr))
    picked = []
    for folder, n in quota.items():
        spans = by_folder.get(folder, [])
        full = [x for x in spans if x[1]["shown"] in SHOWN_WITH_CARD]
        empty = [x for x in spans if x[1]["shown"] in SHOWN_EMPTY]
        n_empty = min(len(empty), round(n * EMPTY_SHARE))
        for group, k in ((full, n - n_empty), (empty, n_empty)):
            if not group or k <= 0:
                continue
            # spread k frames over the spans in proportion to the square root of their length
            w = np.array([np.sqrt(len(fr)) for _, _, fr in group])
            per = np.maximum(1, np.floor(w / w.sum() * k)).astype(int)
            while per.sum() > k:
                per[int(np.argmax(per))] -= 1
            extra = k - per.sum()
            for i in rng.permutation(len(group))[:max(0, extra)]:
                per[i] += 1
            for (s, lab, fr), m in zip(group, per):
                m = min(m, len(fr))
                if m <= 0:
                    continue
                # skip the first and last few frames of a span (cards coming and going)
                core = fr[2:-2] if len(fr) > 6 else fr
                idx = np.linspace(0, len(core) - 1, m + 2)[1:-1].round().astype(int) if m < len(core) else range(len(core))
                for i in sorted(set(int(v) for v in idx)):
                    f = core[i]
                    picked.append({"frame": f"{folder}/{f.path.name}", "folder": folder, "span_id": s["span_id"],
                                   "set": span_set(s["span_id"]), "game": game_of(folder), "kind": kind_of(lab),
                                   "shown": lab["shown"], "tags": lab.get("tags") or []})
    return picked


# ------------------------------------------------------------------ sheets

GRID_COLOURS = [(255, 60, 60), (60, 200, 255), (255, 220, 0), (120, 255, 120), (255, 120, 255), (255, 160, 60)]


def raw_outlines(rgb: np.ndarray, keep: int = 6) -> list[np.ndarray]:
    """The rule finder's outlines without the 6% inset (candidates for the card's own corners)."""
    return finder.edge_shapes(rgb, keep)


def draw_frame(rgb: np.ndarray, quads: list[np.ndarray], title: str, width: int = 300, labels=None) -> np.ndarray:
    import cv2

    h, w = rgb.shape[:2]
    s = width / w
    img = cv2.resize(rgb, (width, round(h * s)), interpolation=cv2.INTER_AREA)[:, :, ::-1].copy()
    hh = img.shape[0]
    for i in range(1, 10):
        x, y = round(width * i / 10), round(hh * i / 10)
        cv2.line(img, (x, 0), (x, hh), (200, 200, 200), 1)
        cv2.line(img, (0, y), (width, y), (200, 200, 200), 1)
        cv2.putText(img, str(i), (x + 1, 10), cv2.FONT_HERSHEY_SIMPLEX, 0.3, (255, 255, 255), 1)
        cv2.putText(img, str(i), (1, y - 2), cv2.FONT_HERSHEY_SIMPLEX, 0.3, (255, 255, 255), 1)
    for j, q in enumerate(quads):
        col = GRID_COLOURS[j % len(GRID_COLOURS)][::-1]
        pts = (np.asarray(q, np.float32) * s).round().astype(np.int32)
        cv2.polylines(img, [pts], True, col, 2)
        tag = labels[j] if labels else str(j + 1)
        c = pts.mean(0).astype(int)
        cv2.putText(img, tag, (int(c[0]) - 6, int(c[1]) + 6), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 3)
        cv2.putText(img, tag, (int(c[0]) - 6, int(c[1]) + 6), cv2.FONT_HERSHEY_SIMPLEX, 0.7, col, 2)
    bar = np.zeros((18, width, 3), np.uint8)
    cv2.putText(bar, title, (3, 13), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 255, 255), 1)
    return np.vstack([bar, img])


def make_sheets(root: Path, items: list[dict], out_dir: Path, per_sheet: int = 8, cols: int = 4,
                width: int = 300, quads_for=None) -> list[Path]:
    import cv2
    from engine.recognise import read_frame

    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for start in range(0, len(items), per_sheet):
        tiles = []
        for n, it in enumerate(items[start:start + per_sheet], start):
            rgb = read_frame(root / it["frame"])
            quads = quads_for(it, rgb) if quads_for else raw_outlines(rgb)
            if not quads_for:
                it["_proposals"] = [q.tolist() for q in quads]
            tiles.append(draw_frame(rgb, quads, f"#{n} {it['folder'][:3]} {it['kind']}", width))
        while len(tiles) % cols:
            tiles.append(np.zeros_like(tiles[0]))
        rows = [np.hstack(tiles[i:i + cols]) for i in range(0, len(tiles), cols)]
        sheet = np.vstack(rows)
        p = out_dir / f"sheet_{start // per_sheet:03d}.jpg"
        cv2.imwrite(str(p), sheet, [cv2.IMWRITE_JPEG_QUALITY, 85])
        paths.append(p)
    return paths


# ------------------------------------------------------------------ answers -> labels

def snap(rough: np.ndarray, rgb: np.ndarray, max_move: float = 0.02) -> tuple[np.ndarray, bool]:
    """Move rough corners (pixels) onto the closest strong card-shaped outline, if one is near.

    Near = every corner within max_move of the frame diagonal. Returns (corners, snapped?)."""
    diag = float(np.hypot(*rgb.shape[:2]))
    best, best_d = None, None
    rough = finder.order_corners(rough)
    for q in finder.edge_shapes(rgb, 40):
        d = float(np.linalg.norm(q - rough, axis=1).max())
        if best_d is None or d < best_d:
            best, best_d = q, d
    if best is not None and best_d <= max_move * diag:
        return best, True
    return rough, False


def parse_answer(text: str):
    """One answer: 'n' (no card), 'k' (proposal k), 'k:back' / 'k:slab', or rough corners
    'x1,y1 x2,y2 x3,y3 x4,y4' in tenths of the frame (the sheet grid), optionally '@slab'. Several
    objects are separated by ';'. Returns [(kind, value, cls)]."""
    text = text.strip()
    if text in ("n", "none", ""):
        return []
    out = []
    for part in text.split(";"):
        part = part.strip()
        cls = "card_front"
        if "@" in part:
            part, c = part.split("@", 1)
            cls = {"slab": "slab", "back": "card_back", "front": "card_front"}[c.strip()]
            part = part.strip()
        if ":" in part:
            part, c = part.split(":", 1)
            cls = {"slab": "slab", "back": "card_back", "front": "card_front"}[c.strip()]
        if " " in part or "," in part:
            pts = [tuple(float(v) / 10 for v in p.split(",")) for p in part.split()]
            if len(pts) != 4:
                raise ValueError(f"need four corners: {part!r}")
            out.append(("rough", pts, cls))
        else:
            out.append(("proposal", int(part), cls))
    return out


def read_answer_lines(text: str, items: list[dict]) -> list[dict]:
    """answers.txt lines -> [{frame, answer, moving, bg}] (later lines for a tile win; 'skip' drops it)."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        n, rest = line.split("|", 1)
        parts = rest.split("#")
        flags = {f.strip() for f in parts[1:]}
        out[int(n)] = {"frame": items[int(n)]["frame"], "answer": parts[0].strip(),
                       "moving": "mv" in flags, "bg": "bg" in flags}
    return [a for _, a in sorted(out.items()) if a["answer"] != "skip"]


def apply_answers(root: Path, sample_items: dict[str, dict], answers: list[dict], who: str) -> list[dict]:
    from engine.recognise import read_frame

    rows = []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for a in answers:
        it = sample_items[a["frame"]]
        rgb = read_frame(root / it["frame"])
        h, w = rgb.shape[:2]
        objs, hows = [], []
        for kind, val, cls in parse_answer(a["answer"]):
            if kind == "proposal":
                q = np.asarray(it["_proposals"][val - 1], np.float32)
                how = "proposal"
            else:
                rough = np.array([[min(max(x, 0.0), 1.0) * w, min(max(y, 0.0), 1.0) * h] for x, y in val], np.float32)
                q, ok = snap(rough, rgb)
                how = "snapped" if ok else "rough"
            q = finder.order_corners(q)
            objs.append({"cls": cls, "corners": [[round(float(x) / w, 4), round(float(y) / h, 4)] for x, y in q]})
            hows.append(how)
        rows.append({"frame": it["frame"], "folder": it["folder"], "span_id": it["span_id"], "set": it["set"],
                     "game": it["game"], "kind": it["kind"], "objects": objs,
                     "steady": not a.get("moving", False), "ignored_background_cards": bool(a.get("bg", False)),
                     "how": ",".join(hows) or "none", "labelled_by": who, "labelled_at": now})
    return rows


def read_labels(path: Path) -> dict[str, dict]:
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                d = json.loads(line)
                out[d["frame"]] = d
    return out


def counts(rows) -> dict:
    return {"frames": len(rows),
            "by_set": dict(Counter(r["set"] for r in rows)),
            "by_seller": dict(Counter(r["folder"] for r in rows)),
            "by_game": dict(Counter(r["game"] for r in rows)),
            "by_kind": dict(Counter(r["kind"] for r in rows)),
            "objects": sum(len(r["objects"]) for r in rows),
            "by_class": dict(Counter(o["cls"] for r in rows for o in r["objects"]))}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=("sample", "sheet", "apply", "check", "counts"))
    ap.add_argument("--bench", type=Path)
    ap.add_argument("--work", type=Path, default=DEFAULT_WORK)
    ap.add_argument("--sheets", type=Path, help="where to write contact sheets (default <work>/sheets)")
    ap.add_argument("--who", default="claude-opus-5-5")
    args = ap.parse_args(argv)
    common, _ = import_bench()
    root = (args.bench or common.bench_root()).resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    sample_path = args.work / "corner_sample.json"
    label_path = root / "labels" / LABEL_FILE
    sheets = args.sheets or args.work / "sheets"

    if args.step == "sample":
        items = sample(root)
        sample_path.write_text(json.dumps(items, indent=0), encoding="utf-8")
        print(json.dumps(counts([{**i, "objects": []} for i in items]), indent=1))
        return 0
    items = json.loads(sample_path.read_text(encoding="utf-8"))
    if args.step == "sheet":
        paths = make_sheets(root, items, sheets)
        sample_path.write_text(json.dumps(items, indent=0), encoding="utf-8")   # keeps the proposals shown
        print(f"{len(paths)} sheets in {sheets}")
        return 0
    if args.step == "apply":
        answers = read_answer_lines((args.work / "answers.txt").read_text(encoding="utf-8"), items)
        rows = apply_answers(root, {i["frame"]: i for i in items}, answers, args.who)
        with open(label_path, "a", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(json.dumps(counts(rows), indent=1))
        return 0
    labels = read_labels(label_path)
    if args.step == "counts":
        print(json.dumps(counts(list(labels.values())), indent=1))
        return 0
    order = [i for i in items if i["frame"] in labels]
    make_sheets(root, order, sheets.parent / "check", quads_for=lambda it, rgb: [
        np.array(o["corners"]) * [rgb.shape[1], rgb.shape[0]] for o in labels[it["frame"]]["objects"]])
    print(f"check sheets in {sheets.parent / 'check'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
