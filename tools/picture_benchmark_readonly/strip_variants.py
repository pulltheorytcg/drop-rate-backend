"""Section D, measured (overnight part 2, 7 Dec 2026): reading the number strip several ways.

The ceiling table showed reading is the limit (a true number read on 46 of 95 scans). Each replay scan
is read by the reader service's own code four ways: the strip as is, contrast-equalised,
glare-reduced, and enlarged more. Each way's read is snapped to a valid number as the free reader
does. Rule measured: a number is taken when two ways agree on it (one card number, padding ignored).
Reported per split: the plain read's right numbers, any way's, two-agree's, and two-agree's wrong
numbers (the precision of the rule). Read-only; nothing here is live.
"""
from __future__ import annotations

import secrets
from collections import Counter
from typing import Any, Mapping, Sequence

VARIANTS = ("strip", "strip_eq", "strip_deglare", "strip_big")


def read_variants(service: Any, data: bytes, fill: float, b64) -> dict[str, str]:
    """Each way's strip text, from the reader service's own handler (no network)."""
    key = secrets.token_hex(24)
    body = {"image_b64": b64(data), "cuts": [{"name": name, "fill": fill} for name in VARIANTS]}
    status, reply = service.handle_read(body, key, key)
    if status != 200:
        raise RuntimeError(f"READER_{status}_{reply.get('error')}")
    reads = reply.get("reads") or {}
    return {name: " | ".join((reads.get(f"{name}@{fill}") or {}).get("lines") or []) for name in VARIANTS}


def agreed(snapped: Mapping[str, str | None], bare) -> str | None:
    """The number at least two ways snapped to (padding ignored); None when there is none or a tie."""
    counts = Counter(bare(n) for n in snapped.values() if n)
    best = [b for b, c in counts.items() if c >= 2]
    if len(best) != 1:
        return None
    return next(n for n in snapped.values() if n and bare(n) == best[0])


MAX_VARIANT_REFERENCES = 24


def variant_numbers(snapped: Mapping[str, str | None], bare) -> list[str]:
    """Every distinct number any way snapped to (padding ignored), in the order the ways were read."""
    seen, out = set(), []
    for number in snapped.values():
        if number and bare(number) not in seen:
            seen.add(bare(number))
            out.append(number)
    return out


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out = {}
    for split, chosen in (("held_out", [r for r in rows if r["held_out"]]), ("all", list(rows))):
        measured = [r for r in chosen if r.get("v_measured")]
        out[split] = {
            "scans": len(measured),
            "plain_right": sum(1 for r in measured if r.get("v_plain_right")),
            "any_way_right": sum(1 for r in measured if r.get("v_any_right")),
            "two_agree": sum(1 for r in measured if r.get("v_agreed")),
            "two_agree_right": sum(1 for r in measured if r.get("v_agreed") and r.get("v_agreed_right")),
            "two_agree_wrong": sum(1 for r in measured if r.get("v_agreed") and not r.get("v_agreed_right")),
            "two_agree_new_right": sum(1 for r in measured if r.get("v_agreed_right") and not r.get("number_read_right")),
            "by_way_right": {name: sum(1 for r in measured if (r.get("v_right_by_way") or {}).get(name)) for name in VARIANTS}}
    return out
