"""Capture measures on every current-size scan, hits against misses (7 Dec 2026, Fable step A; read-only).

OP_LOOK: on One Piece misses the number could not be found even by a generous read, the card's outline was
found on 4 of 12 (8 of 10 hits) and misses were tilted more (6 degrees against 0.8). Fable's step A: on ALL
current-size kept scans (long edge >= CURRENT_MIN_LONG), every game, measure from the photo:

* sharpness: variance of the Laplacian (at 1000 px) over the photo, the found card and the bottom band;
* tilt: the found card's bottom-edge angle; perspective;
* card size within the guide: the found card's width share of the photo; whether its outline was found;
* the share of today's strip that is not card.

A HIT is a scan whose true number today's reader (strip + lower, production's cuts) reads at all; a MISS
is one where it does not. For each measure, the one threshold (and side) that best separates misses from
hits (most misses explained less hits caught, Youden), how many misses it explains and how many hits it
would also flag, per game and for all; then the best rules together (any one). Rows carry the run id's
first 8 characters so the phone's own capture record (blur, glare, focus, timing) can be joined apart.
Nothing is written anywhere.
"""
from __future__ import annotations

import os
import time
from collections import Counter, defaultdict
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

CURRENT_MIN_LONG = 2300
MAX_SCANS = 600
# measure -> which side means "worse" ("low": small values are worse, "high": large values are worse)
MEASURES = {"sharpness_photo": "low", "sharpness_card": "low", "sharpness_bottom": "low",
            "tilt_deg": "high", "perspective": "high", "card_width_share": "both", "strip_not_card": "high"}


def best_threshold(rows: Sequence[Mapping[str, Any]], measure: str, side: str) -> dict[str, Any] | None:
    """The cut that flags the most misses and the fewest hits (Youden's J), on rows where the measure exists."""
    values = [(r[measure], r["miss"]) for r in rows if r.get(measure) is not None]
    misses, hits = sum(1 for _, m in values if m), sum(1 for _, m in values if not m)
    if not misses or not hits:
        return None
    best = None
    for cut in sorted({v for v, _ in values}):
        for direction in (("low", "high") if side == "both" else (side,)):
            flagged = [(v, m) for v, m in values if (v <= cut if direction == "low" else v >= cut)]
            caught, also = sum(1 for _, m in flagged if m), sum(1 for _, m in flagged if not m)
            score = caught / misses - also / hits
            if best is None or score > best["j"]:
                best = {"measure": measure, "worse_when": "<=" if direction == "low" else ">=", "cut": cut,
                        "misses_explained": caught, "of_misses": misses, "hits_also_flagged": also,
                        "of_hits": hits, "j": round(score, 3)}
    return best


def flagged(row: Mapping[str, Any], rule: Mapping[str, Any]) -> bool:
    value = row.get(rule["measure"])
    if value is None:
        return False
    return value <= rule["cut"] if rule["worse_when"] == "<=" else value >= rule["cut"]


def separation(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    rules = [r for r in (best_threshold(rows, m, side) for m, side in MEASURES.items()) if r]
    rules.sort(key=lambda r: -r["j"])
    useful = [r for r in rules if r["j"] >= 0.2][:3]
    misses = [r for r in rows if r["miss"]]
    hits = [r for r in rows if not r["miss"]]
    together = {"rules": [r["measure"] for r in useful],
                "misses_explained": sum(1 for r in misses if any(flagged(r, u) for u in useful)),
                "of_misses": len(misses),
                "hits_also_flagged": sum(1 for r in hits if any(flagged(r, u) for u in useful)),
                "of_hits": len(hits)}
    card_found = {"misses": sum(1 for r in misses if r.get("card_found")), "hits": sum(1 for r in hits if r.get("card_found"))}
    return {"scans": len(rows), "misses": len(misses), "hits": len(hits), "card_outline_found": card_found,
            "by_measure": rules, "best_together": together}


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    games: dict[str, list] = defaultdict(list)
    for r in rows:
        games[r.get("game") or "?"].append(r)
    return {"all": separation(rows), "by_game": {g: separation(v) for g, v in sorted(games.items())}}


async def run(limit: int = MAX_SCANS) -> dict[str, Any]:
    import base64  # noqa: PLC0415

    import numpy as np  # noqa: PLC0415
    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    import op_look  # noqa: PLC0415 - same folder: card corners, geometry, fill, sharpness, "number seen"
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay  # noqa: PLC0415

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    service = recall_replay._reader_service()
    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    failures: Counter = Counter()
    rows: list[dict[str, Any]] = []
    pool = await create_pool(settings, min_size=1, max_size=2, context="capture_measures",
                             application_name="capture-measures")
    request_id = f"capture-measures:{uuid4()}"
    try:
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            own = {str(r["owner_id"]) for r in await connection.fetch(bench.READ_SQL["own_owners"], actor)}
        owners = [UUID(o) for o in sorted(allowed_owner_ids(own, settings))]
        async with user_connection(pool, actor, request_id) as connection:   # the functions audit themselves
            photos = [dict(r) for r in await connection.fetch(bench.READ_SQL["photos"], owners)]
            answers = [dict(r) for r in await connection.fetch(recall_replay.ANSWERS_SQL, owners)]
        latest: dict[str, dict] = {}
        for photo in photos:
            run_id = str(photo.get("run_id") or "")
            if run_id and (run_id not in latest or str(photo.get("kept_at")) > str(latest[run_id].get("kept_at"))):
                latest[run_id] = photo
        truths = {str(r["run_id"]): r for r in answers if recall_replay.answer_allowed(r) and str(r["run_id"]) in latest}
        for run_id in sorted(truths)[:limit]:
            photo, truth = latest[run_id], truths[run_id]
            try:
                blob = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
                image = service.decode(base64.b64encode(blob).decode("ascii"))
                if max(image.size) < CURRENT_MIN_LONG:
                    continue
                strip_lines, _, _ = service.read_image_scored(service.cut(image, "strip", fr.STRIP_FILL))
                lower_lines, _, _ = service.read_image_scored(service.cut(image, "lower", fr.STRIP_FILL))
                rgb = np.asarray(image.convert("RGB"))
                left, top, card_w, card_h = service.card_box(image.size, fr.STRIP_FILL)
                strip_box = (left, top + card_h * service.STRIP[0], left + card_w,
                             min(image.size[1], top + card_h * service.STRIP[1]))
                lower_box = (left, top + card_h * service.LOWER_BAND[0], left + card_w,
                             min(image.size[1], top + card_h * service.LOWER_BAND[1]))
                row: dict[str, Any] = {
                    "run": run_id[:8], "game": truth.get("truth_system") or truth.get("truth_game"),
                    "miss": not op_look.number_seen([*strip_lines, *lower_lines], str(truth.get("truth_number") or "")),
                    "held_out": recall_replay.held_out(run_id), "photo_px": list(image.size),
                    "sharpness_photo": op_look.sharpness(rgb), "sharpness_bottom": op_look.sharpness(rgb, lower_box)}
                quad = op_look.find_card(rgb)
                row["card_found"] = quad is not None
                if quad is not None:
                    geometry = op_look.geometry(quad)
                    xs, ys = quad[:, 0], quad[:, 1]
                    row.update(tilt_deg=abs(geometry["bottom_angle_deg"]), perspective=geometry["perspective"],
                               **op_look.fill(quad, image.size),
                               strip_not_card=op_look.outside_share(strip_box, quad, image.size),
                               sharpness_card=op_look.sharpness(rgb, (xs.min(), ys.min(), xs.max(), ys.max())))
                rows.append(row)
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
            except Exception as exc:  # noqa: BLE001 - measurement never stops
                failures[f"ERROR_{type(exc).__name__}"] += 1
    finally:
        await pool.close()
    return {"mode": "CAPTURE_MEASURES", "scans": len(rows), "failures": dict(failures), "result": summary(rows),
            "rows": rows, "seconds": round(time.perf_counter() - began, 1), "ok": bool(rows)}
