"""Lower-cut sizes, measured (7 Dec 2026, read-only): can a smaller lower cut keep the numbers it finds?

The live-speed check put the lower cut at p95 2.7 s, the slowest part of a free read. The lower cut is
the card's bottom 44% (0.60-1.04 of its height), full width, enlarged 2.5x. Text detection is capped at
960 px on the longest side, so the enlargement mostly feeds recognition, and the tall band brings in the
card's rules text (many lines to recognise). Each scan with an answer is read here, in-process, by the
reader service's own engine: the strip as production cuts it, then the lower cut in several sizes. For
each size: the scans where strip + that lower cut snap to the right number (production's rule: the
strip's number first, else the lower lines the strip did not have), the wrong numbers, the scans only
the lower cut saved, and the lower cut's milliseconds (p50/p95). Main set and the 7 Dec phone test
apart, and by game. Nothing is written anywhere; nothing here is live.

Corner cuts (One Piece, measured on the frozen CI fixture of 7 Dec: 7 of 41 One Piece numbers read
right; 26 scans had no number text at all, 8 had it garbled, e.g. "OP07##2", "OP13-1880"). The One Piece
number sits small at the bottom right. Text detection is capped at 960 px on the longest side, so a
full-width strip gives each digit about half the pixels a right-hand corner cut does. The corner cuts
are read like the lower cut (in place of it), for every game.
"""
from __future__ import annotations

import asyncio
import os
import time
from collections import Counter, defaultdict
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

# (name, top, bottom as shares of the card's height, enlargement[, left, right as shares of its
# width]). "now" is production's lower cut.
SIZES: tuple[tuple, ...] = (
    ("now", 0.60, 1.04, 2.5),
    ("now_x1.5", 0.60, 1.04, 1.5),
    ("now_x1", 0.60, 1.04, 1.0),
    ("from70_x2.5", 0.70, 1.04, 2.5),
    ("from70_x1.5", 0.70, 1.04, 1.5),
    ("from76_x1.5", 0.76, 1.04, 1.5),
    ("corner_right_x2.5", 0.84, 1.03, 2.5, 0.45, 1.0),
    ("corner_right_x1.5", 0.84, 1.03, 1.5, 0.45, 1.0),
    ("corner_left_x2.5", 0.84, 1.03, 2.5, 0.0, 0.55),
)
PHONE_TEST_FROM = "2026-12-07T00:00:00+00:00"
MAX_SCANS = 600


def band(service: Any, image, fill: float, top: float, bottom: float, scale: float,
         start: float = 0.0, end: float = 1.0):
    """The reader's own crop (service.card_box), with this size's band, sides and enlargement."""
    from PIL import Image  # noqa: PLC0415
    left, card_top, card_w, card_h = service.card_box(image.size, fill)
    out = image.crop((round(left + card_w * start), round(card_top + card_h * top), round(left + card_w * end),
                      round(min(image.size[1], card_top + card_h * bottom))))
    if scale != 1.0:
        out = out.resize((round(out.width * scale), round(out.height * scale)), Image.LANCZOS)
    return out


def number_text(strip_lines: Sequence[str], lower_lines: Sequence[str], prefixes, restricted) -> tuple[str, str | None]:
    """Production's rule (free_number_reader.texts_from_reply): strip lines, then the lower lines the
    strip did not have; which cut gave a number."""
    extra = [line for line in lower_lines if line not in strip_lines]
    source = ("strip" if restricted(" | ".join(strip_lines), prefixes)
              else "lower" if restricted(" | ".join(extra), prefixes) else None)
    return " | ".join([*strip_lines, *extra]), source


def percentile(values: Sequence[float], share: float) -> float | None:
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return round(values[min(len(values) - 1, int(round(share * (len(values) - 1))))], 1)


def tally(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Per size: right, wrong, saved by the lower cut alone, and the lower cut's time."""
    out: dict[str, Any] = {"scans": len(rows), "strip_only_right": sum(1 for r in rows if r["strip_right"])}
    for name, *_ in SIZES:
        got = [r["sizes"][name] for r in rows if name in r["sizes"]]
        out[name] = {"right": sum(1 for g in got if g["right"]), "wrong": sum(1 for g in got if g["wrong"]),
                     "lower_saved": sum(1 for g in got if g["right"] and g["source"] == "lower"),
                     "lines_p50": percentile([g["lines"] for g in got], 0.5),
                     "ms_p50": percentile([g["ms"] for g in got], 0.5), "ms_p95": percentile([g["ms"] for g in got], 0.95)}
    return out


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for split in ("main", "phone_test_20261207"):
        chosen = [r for r in rows if r["split"] == split]
        games: dict[str, list] = defaultdict(list)
        for r in chosen:
            games[r.get("game") or "?"].append(r)
        out[split] = {**tally(chosen), "by_game": {g: tally(v) for g, v in sorted(games.items())}}
    out["strip_ms_p95"] = percentile([r["strip_ms"] for r in rows], 0.95)
    return out


async def run(limit: int = MAX_SCANS) -> dict[str, Any]:
    import base64  # noqa: PLC0415
    import io  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415

    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay  # noqa: PLC0415 - same folder: the same scans, answers and label policy

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    service = recall_replay._reader_service()
    failures: Counter = Counter()
    rows: list[dict[str, Any]] = []
    phone_from = datetime.fromisoformat(PHONE_TEST_FROM)
    pool = await create_pool(settings, min_size=1, max_size=2, context="lower_cut_sizes",
                             application_name="lower-cut-sizes")
    request_id = f"lower-cut-sizes:{uuid4()}"
    try:
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            own = {str(r["owner_id"]) for r in await connection.fetch(bench.READ_SQL["own_owners"], actor)}
        owners = [UUID(o) for o in sorted(allowed_owner_ids(own, settings))]
        async with user_connection(pool, actor, request_id) as connection:   # the function audits itself
            photos = [dict(r) for r in await connection.fetch(bench.READ_SQL["photos"], owners)]
            answers = [dict(r) for r in await connection.fetch(recall_replay.ANSWERS_SQL, owners)]
        latest: dict[str, dict] = {}
        for photo in photos:
            run_id = str(photo.get("run_id") or "")
            if run_id and (run_id not in latest or str(photo.get("kept_at")) > str(latest[run_id].get("kept_at"))):
                latest[run_id] = photo
        truths = {str(r["run_id"]): r for r in answers if recall_replay.answer_allowed(r) and str(r["run_id"]) in latest}
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            prefixes = await fr._prefixes(connection)
        from PIL import Image  # noqa: PLC0415
        for run_id in sorted(truths)[:limit]:
            photo, truth = latest[run_id], truths[run_id]
            try:
                data = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
                image = service.decode(base64.b64encode(data).decode("ascii"))
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 - measurement never stops
                failures[f"DECODE_{type(exc).__name__}"] += 1
                continue
            kept = photo.get("kept_at")
            when = kept if isinstance(kept, datetime) else datetime.fromisoformat(str(kept).replace("Z", "+00:00"))
            want = truth.get("truth_number")
            try:
                strip_lines, _, strip_ms = service.read_image_scored(service.cut(image, "strip", fr.STRIP_FILL))
                texts, per_size = {}, {}
                for name, top, bottom, scale, *sides in SIZES:
                    lines, _, ms = service.read_image_scored(band(service, image, fr.STRIP_FILL, top, bottom, scale, *sides))
                    text, source = number_text(strip_lines, lines, prefixes, fr.restricted_numbers)
                    texts[name] = text
                    per_size[name] = {"ms": ms, "lines": len(lines), "source": source}
                reads_by = {name: fr.restricted_numbers(text, prefixes) for name, text in texts.items()}
                strip_reads = fr.restricted_numbers(" | ".join(strip_lines), prefixes)
                every = list(dict.fromkeys([*strip_reads, *(r for reads in reads_by.values() for r in reads)]))
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    candidates = await fr._candidates(connection, every) if every else {}
                strip_snap = fr.snap_number(strip_reads, candidates)[0] if strip_reads and candidates else None
                for name, reads in reads_by.items():
                    snapped = fr.snap_number(reads, candidates)[0] if reads and candidates else None
                    per_size[name].update(right=recall_replay.same_number(snapped, want),
                                          wrong=bool(snapped) and not recall_replay.same_number(snapped, want))
            except Exception as exc:  # noqa: BLE001
                failures[f"READ_{type(exc).__name__}"] += 1
                continue
            rows.append({"split": "phone_test_20261207" if when >= phone_from else "main",
                         "game": truth.get("truth_system") or truth.get("truth_game"), "strip_ms": strip_ms,
                         "strip_right": recall_replay.same_number(strip_snap, want), "sizes": per_size})
    finally:
        await pool.close()
    return {"mode": "LOWER_CUT_SIZES", "sizes": [dict(zip(("name", "top", "bottom", "scale", "left", "right"), s))
                                                 for s in SIZES],
            "scans": len(rows), "failures": dict(failures), "seconds": round(time.perf_counter() - began, 1),
            "result": summary(rows), "ok": bool(rows)}
