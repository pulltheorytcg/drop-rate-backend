"""The trained card finder at run time (plan 21b section 6.2): onnxruntime + numpy, no torch.

    det = TrainedFinder(Path("finder.onnx"))
    found = det.detect(rgb)          # [Detection(cls, score, corners as fractions TL TR BR BL)], best first
    props = det.propose(rgb)         # finder.Proposal list (straightened crops), for recognise.py

The network is in tools/live_check/train/finder_net.py; the constants below must match it (the
export writes them into a JSON file beside the model, and TrainedFinder checks them).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from engine import finder

CLASSES = ("card_front", "card_back", "slab")
IN_W, IN_H, STRIDE, QUAD_UNIT = 256, 448, 16, 64.0
MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
SCORE_MIN = 0.30        # below this a peak is not a card
MAX_OBJECTS = 4
CROP_INSET = 0.0        # the finder is trained on the card's own corners, so no inset is needed


@dataclass(frozen=True)
class Detection:
    cls: str
    score: float
    corners: tuple[tuple[float, float], ...]    # fractions of the frame, TL TR BR BL


def prepare(rgb: np.ndarray) -> np.ndarray:
    import cv2

    x = cv2.resize(rgb, (IN_W, IN_H), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
    return ((x - MEAN) / STD).transpose(2, 0, 1)[None]


def peaks(heat: np.ndarray, score_min: float, max_objects: int):
    """(class, y, x, score) for 3x3 local maxima of a (C, H, W) heat map, best first."""
    c, h, w = heat.shape
    pad = np.pad(heat, ((0, 0), (1, 1), (1, 1)), constant_values=-1)
    neigh = np.max(np.stack([pad[:, dy:dy + h, dx:dx + w] for dy in range(3) for dx in range(3)]), 0)
    keep = (heat >= neigh) & (heat >= score_min)
    cs, ys, xs = np.nonzero(keep)
    order = np.argsort(-heat[cs, ys, xs])
    out = [(int(cs[i]), int(ys[i]), int(xs[i]), float(heat[cs[i], ys[i], xs[i]])) for i in order]
    # one object per cell: the best class wins
    seen, uniq = set(), []
    for cl, y, x, s in out:
        if (y, x) not in seen:
            seen.add((y, x))
            uniq.append((cl, y, x, s))
    return uniq[:max_objects]


def decode(heat: np.ndarray, quad: np.ndarray, score_min: float = SCORE_MIN, max_objects: int = MAX_OBJECTS):
    """Network outputs for one frame -> [Detection] (corners as fractions of the frame)."""
    out = []
    for cl, y, x, s in peaks(heat, score_min, max_objects):
        cx, cy = (x + 0.5) * STRIDE, (y + 0.5) * STRIDE
        q = quad[:, y, x].reshape(4, 2) * QUAD_UNIT + [cx, cy]
        q = q / [IN_W, IN_H]
        out.append(Detection(CLASSES[cl], s, tuple((float(a), float(b)) for a, b in q)))
    return out


class TrainedFinder:
    def __init__(self, model_path: Path, threads: int = 0, score_min: float = SCORE_MIN):
        import onnxruntime as ort

        meta_path = Path(model_path).with_suffix(".json")
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if (meta["in_w"], meta["in_h"], meta["stride"], meta["quad_unit"], tuple(meta["classes"])) != (
                    IN_W, IN_H, STRIDE, QUAD_UNIT, CLASSES):
                raise ValueError("finder model does not match finder_net_onnx constants")
            self.version = meta.get("version", "trained")
        else:
            self.version = "trained"
        opts = ort.SessionOptions()
        if threads:
            opts.intra_op_num_threads = threads
        self.session = ort.InferenceSession(str(model_path), opts, providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        self.score_min = score_min

    def detect(self, rgb: np.ndarray) -> list[Detection]:
        heat, quad = self.session.run(None, {self.input_name: prepare(rgb)})
        return decode(heat[0], quad[0], self.score_min)

    def propose(self, rgb: np.ndarray, max_props: int = 1, classes=("card_front", "slab")) -> list[finder.Proposal]:
        return self.crops(rgb, self.detect(rgb), max_props, classes)

    def crops(self, rgb: np.ndarray, dets: list[Detection], max_props: int = 1,
              classes=("card_front", "slab")) -> list[finder.Proposal]:
        """Straightened crops of the best detections (card backs are not sent to the picture model).
        Proposal.source is "trained:<class>:<score>"."""
        h, w = rgb.shape[:2]
        out = []
        for d in dets:
            if d.cls not in classes:
                continue
            q = finder.order_corners(np.array(d.corners, np.float32) * [w, h])
            if CROP_INSET:
                q = finder.inset(q, CROP_INSET)
            corners = tuple((float(x / w), float(y / h)) for x, y in q)
            out.append(finder.Proposal(f"trained:{d.cls}:{d.score:.2f}", corners, finder.warp(rgb, q)))
            if len(out) >= max_props:
                break
        return out


def quad_iou(a, b) -> float:
    """Area overlap of two convex quads (any units), 0..1."""
    import cv2

    a = np.asarray(a, np.float32).reshape(4, 2)
    b = np.asarray(b, np.float32).reshape(4, 2)
    a = cv2.convexHull(a)
    b = cv2.convexHull(b)
    inter, _ = cv2.intersectConvexConvex(a, b)
    union = cv2.contourArea(a) + cv2.contourArea(b) - inter
    return float(inter / union) if union > 0 else 0.0
