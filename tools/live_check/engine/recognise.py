"""One look, end to end: frame -> finder proposals -> signatures -> library search -> decide.

    rec = Recogniser(Library.load(lib_dir), OnnxEmbedder(model_path))
    seen = rec.analyse(rgb)                 # proposals, top-k per proposal, timings (no decision)
    look = rec.to_look(seen, t_twin)        # decide.Look for the strongest proposal
    Decider(thresholds).decide(look)

`analyse` is kept apart from deciding so the benchmark can cache what the model saw once and try
many thresholds without running the model again (run_bench.py).

Also usable as a score.py engine (bench/score.py --engine path/to/recognise.py): make_engine()
reads LIVE_CHECK_LIBRARY, LIVE_CHECK_MODEL and the chosen thresholds in thresholds.json.
"""
from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))           # tools/live_check: "engine" and "index" import
from engine import finder  # noqa: E402
from engine.decide import Decider, Look, Thresholds  # noqa: E402
from engine.library import Library  # noqa: E402
from index.build_index import OnnxEmbedder, letterbox, to_input  # noqa: E402  (same preparation as the library)

TOP_K = 20
THRESHOLDS_FILE = HERE / "thresholds.json"


@dataclass
class Seen:
    """What the model saw in one frame."""
    sources: list[str]
    corners: list[tuple]
    idx: np.ndarray            # (proposals, TOP_K) library rows, best first
    scores: np.ndarray         # (proposals, TOP_K)
    ms: dict = field(default_factory=dict)   # finder, embed, search, total
    cls: str = "card_front"    # trained finder: the class of the kept crop, or card_back / none when no crop

    @property
    def best(self) -> int:
        """The proposal whose best match is strongest (-1 when there are none)."""
        return int(np.argmax(self.scores[:, 0])) if len(self.sources) else -1

    def to_json(self) -> dict:
        return {"sources": self.sources, "corners": [[list(map(lambda v: round(v, 4), p)) for p in c] for c in self.corners],
                "idx": self.idx.tolist(), "scores": np.round(self.scores, 5).tolist(), "ms": self.ms, "cls": self.cls}

    @classmethod
    def from_json(cls, d: dict) -> "Seen":
        return cls(d["sources"], [tuple(map(tuple, c)) for c in d["corners"]],
                   np.array(d["idx"], dtype=np.int64).reshape(-1, TOP_K),
                   np.array(d["scores"], dtype=np.float32).reshape(-1, TOP_K), d.get("ms", {}),
                   d.get("cls", "card_front"))


class Recogniser:
    def __init__(self, library: Library, embed, max_edge: int = finder.MAX_EDGE, widths=finder.FIXED_WIDTHS,
                 trained=None):
        """trained: an engine.finder_net_onnx.TrainedFinder; when given it replaces the rule finder and
        only its best card_front / slab crop goes to the picture model (one model run per look)."""
        self.library = library
        self.embed = embed
        self.trained = trained
        self.max_edge = max_edge
        self.widths = widths

    def analyse(self, rgb: np.ndarray) -> Seen:
        t0 = time.perf_counter()
        cls = "card_front"
        if self.trained is not None:
            dets = self.trained.detect(rgb)
            props = self.trained.crops(rgb, dets)
            cls = props[0].source.split(":")[1] if props else ("card_back" if dets and dets[0].cls == "card_back" else "none")
        else:
            props = finder.propose(rgb, self.max_edge, self.widths)
        t1 = time.perf_counter()
        if props:
            batch = np.stack([to_input(letterbox(p.crop)) for p in props])
            sig = self.embed(batch)
        else:
            sig = np.zeros((0, self.library.signatures.shape[1]), np.float32)
        t2 = time.perf_counter()
        if props:
            idx, scores = self.library.search(sig, TOP_K)
        else:
            idx, scores = np.zeros((0, TOP_K), np.int64), np.zeros((0, TOP_K), np.float32)
        t3 = time.perf_counter()
        ms = {"finder": (t1 - t0) * 1000, "embed": (t2 - t1) * 1000, "search": (t3 - t2) * 1000,
              "total": (t3 - t0) * 1000, "proposals": len(props)}
        return Seen([p.source for p in props], [p.corners for p in props], idx, scores, ms, cls)

    def to_look(self, seen: Seen, t_twin: float) -> Look:
        return look_from(seen, self.library, t_twin)


def look_from(seen: Seen, library: Library, t_twin: float, cands=None) -> Look:
    """decide.Look for a Seen: the class the finder gave (card_back / none when there is no crop)."""
    b = seen.best
    if b < 0:
        return Look(finder="card_back" if seen.cls == "card_back" else "none")
    if cands is None:
        cands = library.candidates(seen.idx[b], seen.scores[b], t_twin)
    return Look(finder=seen.cls if seen.cls in ("card_front", "slab") else "card_front", candidates=cands)


def read_frame(path: Path) -> np.ndarray:
    import cv2

    bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if bgr is None:
        raise ValueError(f"cannot read {path}")
    return bgr[:, :, ::-1].copy()


def load_thresholds(path: Path = THRESHOLDS_FILE) -> tuple[Thresholds, float]:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    t = d["thresholds"]
    return Thresholds(t["accept"], t["gap"], t["reject"], t["sure"], t.get("reject_looks", 3)), float(t["twin"])


class ScoreEngine:
    """The interface bench/score.py replays: reset() and look(frame_path, t_ms) -> answer or None."""
    name = "dinov2s-finder"
    version = finder.VERSION

    def __init__(self, rec: Recogniser, thresholds: Thresholds, t_twin: float):
        self.rec, self.t, self.t_twin = rec, thresholds, t_twin
        self.decider = Decider(thresholds)

    def reset(self) -> None:
        self.decider.reset()

    def look(self, frame_path, t_ms):
        seen = self.rec.analyse(read_frame(frame_path))
        d = self.decider.decide(self.rec.to_look(seen, self.t_twin))
        if d.decision == "WAIT":
            return None
        return {"decision": d.decision, "ref_keys": list(d.ref_keys), "group": list(d.ref_keys),
                "server_ms": seen.ms["total"]}


def make_engine():
    lib = Library.load(Path(os.environ["LIVE_CHECK_LIBRARY"]))
    embed = OnnxEmbedder(Path(os.environ["LIVE_CHECK_MODEL"]), int(os.environ.get("LIVE_CHECK_THREADS", "0")))
    t, twin = load_thresholds()
    trained = None
    if os.environ.get("LIVE_CHECK_FINDER_MODEL"):
        from engine.finder_net_onnx import TrainedFinder
        trained = TrainedFinder(Path(os.environ["LIVE_CHECK_FINDER_MODEL"]), int(os.environ.get("LIVE_CHECK_THREADS", "0")))
    return ScoreEngine(Recogniser(lib, embed, trained=trained), t, twin)
