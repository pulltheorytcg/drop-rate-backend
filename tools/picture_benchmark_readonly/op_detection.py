"""Why One Piece numbers are never found (7 Dec 2026, read-only): RapidOCR's own settings, measured.

On the frozen CI fixture 26 of 41 One Piece scans had no number text at all, and LOWER_CUT_SIZES showed
that cutting closer (corner cuts, about twice the pixels per digit) found only 8 against 7. RapidOCR
1.4.4's defaults hold two more suspects, besides the detector's size limit the reader sets (960 px):

* ``text_score`` 0.5: every line recognised with a confidence under 0.5 is dropped before we see it
  (a stylised, foil or glared number may be read with the right characters at 0.3);
* ``max_side_len`` 2000: inputs larger than this are shrunk before detection;
* the detector's ``det_thresh`` 0.3 / ``det_box_thresh`` 0.5 (faint or small text).

Each answered kept scan is read in-process with the reader service's own cuts (strip and lower part,
production's rule: strip lines first, then the lower part's new lines) under each setup below, and the
text goes through the production number rules. Reported per setup, per split and per game: scans
whose true number's text appears at all (found, valid or not), right and wrong snapped numbers, name
accepts right/wrong, OCR ms p50/p95; and for One Piece scans no setup read, the strip's height in photo
pixels and the photo's own resolution (too few pixels, or something else). Nothing is written anywhere; nothing here is live.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from collections import Counter, defaultdict
from typing import Any, Callable, Mapping, Sequence
from uuid import UUID, uuid4

# name -> (RapidOCR settings, read the right-hand corner too)
SETUPS: dict[str, tuple[dict[str, Any], bool]] = {
    "now": ({}, False),
    "keep_low_score": ({"text_score": 0.0}, False),
    "det_1600": ({"det_limit_side_len": 1600, "max_side_len": 4000}, False),
    "low_thresh": ({"det_thresh": 0.2, "det_box_thresh": 0.3}, False),
    "all": ({"text_score": 0.0, "det_limit_side_len": 1600, "max_side_len": 4000,
             "det_thresh": 0.2, "det_box_thresh": 0.3}, False),
    "all_corner": ({"text_score": 0.0, "det_limit_side_len": 1600, "max_side_len": 4000,
                    "det_thresh": 0.2, "det_box_thresh": 0.3}, True),
}
CORNER = (0.84, 1.03, 0.45, 1.0, 2.5)          # top, bottom, left, right (card shares), enlargement
MAX_SCANS = 600
PHONE_TEST_FROM = "2026-12-07T00:00:00+00:00"


def engine_options(base: Mapping[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    """The reader's own engine options (detector limit, threads) with this setup's changes."""
    return {**base, **extra}


def text_key(text: str) -> str:
    """Upper case, no spaces, hyphens or slashes, every O as 0 (both sides alike: OP12-118 -> 0P12118)."""
    return re.sub(r"[\s\-/|]+", "", str(text or "")).upper().replace("O", "0")


def number_seen(lines: Sequence[str], truth: str) -> bool:
    """The true number's text is somewhere in what was read (valid or not)."""
    want = text_key(truth)
    return bool(want) and want in text_key("".join(lines))


def corner(service: Any, image, fill: float):
    from PIL import Image  # noqa: PLC0415
    top, bottom, start, end, scale = CORNER
    left, card_top, card_w, card_h = service.card_box(image.size, fill)
    out = image.crop((round(left + card_w * start), round(card_top + card_h * top), round(left + card_w * end),
                      round(min(image.size[1], card_top + card_h * bottom))))
    return out.resize((round(out.width * scale), round(out.height * scale)), Image.LANCZOS)


def read_lines(engine: Callable, band) -> list[str]:
    import numpy as np  # noqa: PLC0415
    result, _ = engine(np.asarray(band.convert("RGB")))
    return [str(line[1]) for line in result or []]


def percentile(values: Sequence[float], share: float) -> float | None:
    values = sorted(v for v in values if v is not None)
    return round(values[min(len(values) - 1, int(round(share * (len(values) - 1))))], 1) if values else None


def tally(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"scans": len(rows)}
    for name in SETUPS:
        got = [r["setups"][name] for r in rows if name in r["setups"]]
        out[name] = {"number_seen": sum(1 for g in got if g["seen"]), "right": sum(1 for g in got if g["right"]),
                     "wrong": sum(1 for g in got if g["snapped"] and not g["right"]),
                     "accepted_right": sum(1 for g in got if g["accepted"] and g["right"]),
                     "wrong_accepts": sum(1 for g in got if g["accepted"] and not g["right"]),
                     "ms_p50": percentile([g["ms"] for g in got], 0.5), "ms_p95": percentile([g["ms"] for g in got], 0.95)}
    return out


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for split in ("held_out", "tuning", "phone_test_20261207"):
        chosen = [r for r in rows if r["split"] == split]
        games: dict[str, list] = defaultdict(list)
        for r in chosen:
            games[r.get("game") or "?"].append(r)
        out[split] = {**tally(chosen), "by_game": {g: tally(v) for g, v in sorted(games.items())}}
    missed = [r for r in rows if "ONE_PIECE" in str(r.get("game")) and not any(s["seen"] for s in r["setups"].values())]
    seen = [r for r in rows if "ONE_PIECE" in str(r.get("game")) and r["setups"]["now"]["seen"]]
    def pixels(chosen):
        return {"scans": len(chosen), "strip_h_p50": percentile([r["strip_h"] for r in chosen], 0.5),
                "strip_h_min": min((r["strip_h"] for r in chosen), default=None),
                "photo_long_p50": percentile([max(r["photo_px"]) for r in chosen], 0.5),
                "photo_short_p50": percentile([min(r["photo_px"]) for r in chosen], 0.5)}
    out["one_piece_pixels"] = {"never_seen": pixels(missed), "seen_today": pixels(seen),
                               "misses": [{"photo_px": r["photo_px"], "strip_h": r["strip_h"], "split": r["split"]}
                                          for r in missed][:60]}
    return out


async def run(limit: int = MAX_SCANS) -> dict[str, Any]:
    import base64  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415

    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay  # noqa: PLC0415 - same folder: the same scans, answers, label policy and splits

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    service = recall_replay._reader_service()
    base = {**service.detector_options(), "intra_op_num_threads": 1, "inter_op_num_threads": 1}
    engines = {name: RapidOCR(**engine_options(base, extra)) for name, (extra, _) in SETUPS.items()}
    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    phone_from = datetime.fromisoformat(PHONE_TEST_FROM)
    failures: Counter = Counter()
    rows: list[dict[str, Any]] = []
    pool = await create_pool(settings, min_size=1, max_size=2, context="op_detection", application_name="op-detection")
    request_id = f"op-detection:{uuid4()}"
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
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            prefixes = await fr._prefixes(connection)
        for run_id in sorted(truths)[:limit]:
            photo, truth = latest[run_id], truths[run_id]
            want = str(truth.get("truth_number") or "")
            try:
                blob = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
                image = service.decode(base64.b64encode(blob).decode("ascii"))
                strip, lower = service.cut(image, "strip", fr.STRIP_FILL), service.cut(image, "lower", fr.STRIP_FILL)
                name_lines = read_lines(engines["now"], service.cut(image, "name", fr.STRIP_FILL))
                per: dict[str, dict[str, Any]] = {}
                texts: dict[str, tuple[str, list[str]]] = {}
                for name, (_, with_corner) in SETUPS.items():
                    mark = time.perf_counter()
                    strip_lines, lower_lines = read_lines(engines[name], strip), read_lines(engines[name], lower)
                    corner_lines = read_lines(engines[name], corner(service, image, fr.STRIP_FILL)) if with_corner else []
                    ms = (time.perf_counter() - mark) * 1000
                    every = [*strip_lines, *[l for l in lower_lines + corner_lines if l not in strip_lines]]
                    texts[name] = (" | ".join(every), every)
                    per[name] = {"ms": round(ms, 1), "seen": number_seen(every, want)}
                reads = {n: fr.restricted_numbers(t, prefixes) for n, (t, _) in texts.items()}
                all_reads = list(dict.fromkeys(r for rs in reads.values() for r in rs))
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    candidates = await fr._candidates(connection, all_reads) if all_reads else {}
                for name, (text, _) in texts.items():
                    record = fr.shadow_record(strip_text=text, name_text=" | ".join(name_lines), prefixes=prefixes,
                                              candidates=candidates, paid_number=None, ms_ocr=None, ms_total=0.0)
                    per[name].update(snapped=bool(record.get("snapped_number")),
                                     right=recall_replay.same_number(record.get("snapped_number"), want),
                                     accepted=bool(record.get("would_accept")))
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 - measurement never stops
                failures[f"READ_{type(exc).__name__}"] += 1
                continue
            kept = photo.get("kept_at")
            when = kept if isinstance(kept, datetime) else datetime.fromisoformat(str(kept).replace("Z", "+00:00"))
            rows.append({"split": "phone_test_20261207" if when >= phone_from else
                         ("held_out" if recall_replay.held_out(run_id) else "tuning"),
                         "game": truth.get("truth_system") or truth.get("truth_game"),
                         "strip_h": round(strip.height / service.STRIP_UPSCALE), "photo_px": list(image.size),
                         "setups": per})
    finally:
        await pool.close()
    return {"mode": "OP_DETECTION", "setups": {n: {"rapidocr": extra, "corner": c} for n, (extra, c) in SETUPS.items()},
            "scans": len(rows), "failures": dict(failures), "seconds": round(time.perf_counter() - began, 1),
            "result": summary(rows), "ok": bool(rows)}
