"""The card finder, first version (plan 21b section 6.2): where might the card be in this frame?

Plan 21b asks for a small trained detector with corner outputs. Training one needs packages the
owner has not approved (torch or similar), so this first version uses plain picture rules
(OpenCV only) and lets the reference library pick the winner:

  1. Edge shapes: card-shaped outlines (Canny edges at three strengths, contours, the smallest
     turned rectangle round each). Kept when the rectangle is 1.5%-85% of the frame, has a card or
     slab shape (short side / long side 0.50-0.85) and the outline fills it well. The best
     MAX_EDGE are straightened with a perspective warp from the full-size frame, pulled in by
     EDGE_INSET so a sleeve, toploader or slab edge is mostly left out.
  2. Fixed windows: card-shaped (5:7) boxes at four sizes and two heights round the middle of the
     frame, for cards held so close that no outline is visible (21b F2, F3).
  (Slab inner card: `slab_card` cuts the card-shaped bottom out of a slab outline. On the tuning
  frames it added almost nothing over the two above, so it is off by default: USE_SLAB_CARD.)

Chosen on the tuning split (2 Dec 2026, 351 looks at cards): this set of about 7 proposals kept
most of what a 22-proposal set found (Pokemon top-1 38% against 41%) at a third of the model runs.

Every proposal goes to the picture model; recognise.py keeps the one whose best library match is
strongest. That costs one model run per proposal, so proposals are capped (MAX_EDGE, the fixed
windows). Corners are fractions of the frame, in the order top-left, top-right, bottom-right,
bottom-left, as lot_tracker.Detection expects.

No class is predicted here: a card back or "nothing" is left to the library score (a back has no
good match, so it ends as UNSURE / NOT_IN_CATALOGUE, never a confident card). A trained finder
with card_front / card_back / slab classes is still the plan; this one is the baseline it must beat.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

VERSION = "rules-2"
WORK_W = 360                 # edges are found on a copy 360 pixels wide
CARD_ASPECT = 63 / 88        # short side / long side of a trading card
MIN_FRAC, MAX_FRAC = 0.015, 0.85
MIN_ASPECT, MAX_ASPECT = 0.50, 0.85
MIN_FILL = 0.70              # outline area / rectangle area
SLAB_ASPECT = 0.66           # below this a shape is taller than a card: treat as a slab
MAX_EDGE = 3                 # edge proposals kept per frame
EDGE_INSET = 0.06            # pull each edge proposal 6% towards its centre
CANNY = ((0.5, 1.2), (0.25, 0.7), (0.8, 1.8))   # low/high thresholds as multiples of the median grey
USE_SLAB_CARD = False
FIXED_WIDTHS = ((0.40, 0.55), (0.55, 0.42), (0.70, 0.42), (0.85, 0.55))   # (width, centre height) as fractions of the frame
OUT_W, OUT_H = 320, 448      # straightened crop size (5:7)


@dataclass(frozen=True)
class Proposal:
    source: str                              # edge | slab_card | fixed
    corners: tuple[tuple[float, float], ...] # 4 points as fractions of the frame (TL, TR, BR, BL)
    crop: np.ndarray                         # straightened RGB crop, portrait


def order_corners(pts: np.ndarray) -> np.ndarray:
    """TL, TR, BR, BL for four points, with the long side vertical (portrait)."""
    pts = np.asarray(pts, dtype=np.float32).reshape(4, 2)
    c = pts.mean(0)
    ang = np.arctan2(pts[:, 1] - c[1], pts[:, 0] - c[0])
    pts = pts[np.argsort(ang)]                       # clockwise in image coordinates, starting anywhere
    start = int(np.argmin(pts.sum(1)))               # nearest the top-left
    pts = np.roll(pts, -start, axis=0)
    w = np.linalg.norm(pts[1] - pts[0])
    h = np.linalg.norm(pts[3] - pts[0])
    if w > h * 1.05:                                 # lying on its side: make it portrait
        pts = np.roll(pts, -1, axis=0)
    return pts


def warp(rgb: np.ndarray, quad_px: np.ndarray, out_w: int = OUT_W, out_h: int = OUT_H) -> np.ndarray:
    import cv2

    dst = np.array([[0, 0], [out_w - 1, 0], [out_w - 1, out_h - 1], [0, out_h - 1]], dtype=np.float32)
    m = cv2.getPerspectiveTransform(quad_px.astype(np.float32), dst)
    return cv2.warpPerspective(rgb, m, (out_w, out_h), flags=cv2.INTER_AREA, borderMode=cv2.BORDER_REPLICATE)


def _iou(a: tuple, b: tuple) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    iw, ih = max(0.0, min(ax1, bx1) - max(ax0, bx0)), max(0.0, min(ay1, by1) - max(ay0, by0))
    inter = iw * ih
    union = (ax1 - ax0) * (ay1 - ay0) + (bx1 - bx0) * (by1 - by0) - inter
    return inter / union if union > 0 else 0.0


def edge_shapes(rgb: np.ndarray, max_keep: int = MAX_EDGE) -> list[np.ndarray]:
    """Card- or slab-shaped outlines as 4x2 corner arrays in full-frame pixels, best first."""
    import cv2

    h, w = rgb.shape[:2]
    s = WORK_W / w
    small = cv2.resize(rgb, (WORK_W, max(1, round(h * s))), interpolation=cv2.INTER_AREA)
    grey = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_RGB2GRAY), (5, 5), 0)
    med = float(np.median(grey))
    area_all = small.shape[0] * small.shape[1]
    found = []
    for lo, hi in CANNY:
        edges = cv2.Canny(grey, max(8, int(lo * med)), max(20, int(hi * med)))
        edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
        contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in contours:
            if len(cnt) < 4:
                continue
            rect = cv2.minAreaRect(cnt)
            (rw, rh) = rect[1]
            if rw < 8 or rh < 8:
                continue
            rarea = rw * rh
            frac = rarea / area_all
            aspect = min(rw, rh) / max(rw, rh)
            if not (MIN_FRAC <= frac <= MAX_FRAC and MIN_ASPECT <= aspect <= MAX_ASPECT):
                continue
            fill = cv2.contourArea(cv2.convexHull(cnt)) / rarea
            if fill < MIN_FILL:
                continue
            box = cv2.boxPoints(rect) / s
            bb = (box[:, 0].min(), box[:, 1].min(), box[:, 0].max(), box[:, 1].max())
            found.append((fill * np.sqrt(frac), box, bb))
    found.sort(key=lambda f: -f[0])
    kept: list = []
    for score, box, bb in found:
        if all(_iou(bb, k[2]) < 0.7 for k in kept):
            kept.append((score, box, bb))
        if len(kept) >= max_keep:
            break
    return [order_corners(k[1]) for k in kept]


def slab_card(quad: np.ndarray) -> np.ndarray | None:
    """For a slab-shaped quad (taller than a card), the card-shaped part at its bottom."""
    tl, tr, br, bl = quad
    width = (np.linalg.norm(tr - tl) + np.linalg.norm(br - bl)) / 2
    height = (np.linalg.norm(bl - tl) + np.linalg.norm(br - tr)) / 2
    if height <= 0 or width / height >= SLAB_ASPECT:
        return None
    card_h = min(height, width / CARD_ASPECT)
    f = 1 - card_h / height                      # how far down the card's top edge sits
    return np.array([tl + (bl - tl) * f, tr + (br - tr) * f, br, bl], dtype=np.float32)


def fixed_windows(w: int, h: int, windows=FIXED_WIDTHS) -> list[np.ndarray]:
    out = []
    for frac, yc in windows:
        ch = min(h, w * frac / CARD_ASPECT)
        cw = ch * CARD_ASPECT
        x0 = (w - cw) / 2
        y0 = min(max(0.0, h * yc - ch / 2), h - ch)
        out.append(np.array([[x0, y0], [x0 + cw, y0], [x0 + cw, y0 + ch], [x0, y0 + ch]], dtype=np.float32))
    return out


def inset(quad: np.ndarray, frac: float) -> np.ndarray:
    c = quad.mean(0)
    return (c + (quad - c) * (1 - frac)).astype(np.float32)


def propose(rgb: np.ndarray, max_edge: int = MAX_EDGE, widths=FIXED_WIDTHS) -> list[Proposal]:
    """All proposals for one RGB frame (any size; never upscaled before the edge search)."""
    h, w = rgb.shape[:2]
    quads: list[tuple[str, np.ndarray]] = []
    for q in edge_shapes(rgb, max_edge):
        quads.append(("edge", inset(q, EDGE_INSET)))
        inner = slab_card(q) if USE_SLAB_CARD else None
        if inner is not None:
            quads.append(("slab_card", inner))
    quads += [("fixed", q) for q in fixed_windows(w, h, widths)]
    out = []
    for source, q in quads:
        corners = tuple((float(x / w), float(y / h)) for x, y in q)
        out.append(Proposal(source, corners, warp(rgb, q)))
    return out
