"""Which card is "the lot", and when to send it (plan 21b section 7.3).

Plain logic with no camera or model inside it, so the same cases run in the Python replay used by
score.py and (ported) in Swift and Kotlin. One LotTracker per live session; call look() 4 times a
second with what the device has:

    grey      a 36x64 grey picture of the whole frame (36 wide, 64 high), 0-255, 2,304 values
    found     what the card finder found: Detection(cls, corners, conf, crop16)

Rules, in order:
 1. Background memory: a 36x64 grey picture that drifts slowly towards the current frame
    (memory = 0.97 x memory + 0.03 x frame each look). A found card whose box looks much the same
    in memory has been there a while: background, or a card resting on a stand.
 2. New card: a found card_front or slab whose box clearly differs from memory. Several: the
    largest; a tie goes to the one nearest the centre. Card backs are never sent (21b F9).
 3. Steady: its corners moved less than 2% of the frame's diagonal since the previous look.
 4. Changed: its 16x16 straightened thumbnail differs from the last one sent, or 3 s have passed
    while the answer is still UNSURE.
 5. Only then send.
 6. Resting: when the shown card stops being new (put on a stand), keep the panel. Clear it only
    when a different card is identified (the caller's job) or after 90 s with no new card.
 7. Start of a session: the memory is empty, so a wall of cards looks new. Wait 3 s, or until the
    memory has seen 12 looks, before the first send.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

GRID_W, GRID_H = 36, 64
CARD_CLASSES = {"card_front", "slab"}


@dataclass(frozen=True)
class Detection:
    cls: str                                       # card_front | card_back | slab
    corners: tuple[tuple[float, float], ...]      # 4 points, x and y as fractions of the frame
    conf: float = 1.0
    crop16: bytes | None = None                    # 16x16 grey thumbnail of the straightened card


@dataclass(frozen=True)
class Settings:
    memory_rate: float = 0.03       # rule 1
    new_diff: float = 18.0          # rule 2: mean difference (0-255) inside the box that counts as new
    steady_frac: float = 0.02       # rule 3
    changed_diff: float = 12.0      # rule 4: mean difference between 16x16 thumbnails
    unsure_retry_ms: int = 3000     # rule 4
    rest_clear_ms: int = 90_000     # rule 6
    warmup_ms: int = 3000           # rule 7
    warmup_looks: int = 12          # rule 7
    aspect: float = 9 / 16          # frame width / height, for the diagonal


@dataclass(frozen=True)
class Action:
    send: bool
    reason: str
    detection: Detection | None = None
    clear_panel: bool = False


def _area(corners) -> float:
    s = 0.0
    for (x1, y1), (x2, y2) in zip(corners, corners[1:] + corners[:1]):
        s += x1 * y2 - x2 * y1
    return abs(s) / 2


def _centre_distance(corners) -> float:
    cx = sum(x for x, _ in corners) / len(corners)
    cy = sum(y for _, y in corners) / len(corners)
    return math.hypot(cx - 0.5, cy - 0.5)


def _cells(corners) -> list[int]:
    xs = [min(max(x, 0.0), 1.0) for x, _ in corners]
    ys = [min(max(y, 0.0), 1.0) for _, y in corners]
    x0, x1 = int(min(xs) * GRID_W), max(int(math.ceil(max(xs) * GRID_W)), int(min(xs) * GRID_W) + 1)
    y0, y1 = int(min(ys) * GRID_H), max(int(math.ceil(max(ys) * GRID_H)), int(min(ys) * GRID_H) + 1)
    return [y * GRID_W + x for y in range(y0, min(y1, GRID_H)) for x in range(x0, min(x1, GRID_W))]


def _mean_diff(a, b) -> float:
    if len(a) != len(b) or not a:
        raise ValueError("thumbnails differ in size")
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


class LotTracker:
    def __init__(self, settings: Settings = Settings()):
        self.s = settings
        self.reset()

    def reset(self) -> None:
        self.memory: list[float] | None = None
        self.looks = 0
        self.started_ms: int | None = None
        self.prev_corners = None
        self.last_sent_crop: bytes | None = None
        self.last_sent_ms: int | None = None
        self.last_answer: str | None = None
        self.last_new_ms: int | None = None
        self.panel_shown = False

    def answered(self, decision: str) -> None:
        """Tell the tracker what the service answered for the last crop sent."""
        self.last_answer = decision
        if decision in ("EXACT", "ARTWORK", "NOT_IN_CATALOGUE"):
            self.panel_shown = True

    def look(self, t_ms: int, grey, found: list[Detection]) -> Action:
        if len(grey) != GRID_W * GRID_H:
            raise ValueError("grey must be 36x64")
        if self.started_ms is None:
            self.started_ms = t_ms
        frame = [float(v) for v in grey]
        try:
            return self._decide(t_ms, frame, found)
        finally:
            r = self.s.memory_rate
            self.memory = frame if self.memory is None else [(1 - r) * m + r * f for m, f in zip(self.memory, frame)]
            self.looks += 1

    def _decide(self, t_ms: int, frame, found) -> Action:
        s = self.s
        warm = t_ms - self.started_ms >= s.warmup_ms or self.looks >= s.warmup_looks
        new = []
        for d in found:
            if d.cls not in CARD_CLASSES or len(d.corners) != 4:
                continue
            cells = _cells(d.corners)
            if self.memory is None or _mean_diff([frame[c] for c in cells], [self.memory[c] for c in cells]) >= s.new_diff:
                new.append(d)
        if new:
            self.last_new_ms = t_ms
        clear = (self.panel_shown and self.last_new_ms is not None and t_ms - self.last_new_ms >= s.rest_clear_ms)
        if clear:
            self.panel_shown = False
        if not warm:
            self.prev_corners = None
            return Action(False, "warming up: the background memory is still filling", clear_panel=clear)
        if not new:
            self.prev_corners = None
            backs = any(d.cls == "card_back" for d in found)
            return Action(False, "card back" if backs else ("only resting cards" if found else "no card"),
                          clear_panel=clear)
        chosen = sorted(new, key=lambda d: (-round(_area(list(d.corners)), 4), _centre_distance(d.corners)))[0]
        prev, self.prev_corners = self.prev_corners, chosen.corners
        if prev is None:
            return Action(False, "not steady yet: first look at this card", chosen, clear)
        diag = math.hypot(s.aspect, 1.0)
        moved = max(math.hypot((x1 - x0) * s.aspect, y1 - y0) for (x0, y0), (x1, y1) in zip(prev, chosen.corners))
        if moved / diag >= s.steady_frac:
            return Action(False, "not steady: the card is moving", chosen, clear)
        changed = (self.last_sent_crop is None or chosen.crop16 is None
                   or _mean_diff(chosen.crop16, self.last_sent_crop) >= s.changed_diff)
        retry = (self.last_answer == "UNSURE" and self.last_sent_ms is not None
                 and t_ms - self.last_sent_ms >= s.unsure_retry_ms)
        if not (changed or retry):
            return Action(False, "unchanged since the last card sent", chosen, clear)
        self.last_sent_crop, self.last_sent_ms = chosen.crop16, t_ms
        return Action(True, "retry: still unsure after 3 s" if retry and not changed else "new steady card",
                      chosen, clear)
