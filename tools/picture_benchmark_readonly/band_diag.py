"""Why the small name-band cut finds fewer Dragon Ball names than the whole-card read (8 Dec 2026, read-only).

NAME_BAND_REPLAY (#1506): the built late read gained held-out +1, where NAME_PLACE's band route (whole-card lines
inside the band) gained +5; Masters held-out gained 0 though NAME_PLACE classed 4 Masters held-out misses
IN_BAND. On every Dragon Ball Super Masters / Fusion World scan this records, per scan:
- the production read and the built late read (did it run? its game from the number; its verdict);
- where the whole-card read (detector 2000, the whole photo) found the name: the line's box as shares of the
  card box (left, top, right, bottom), and whether the box fits inside the built crop;
- the name read on five crops, each at detector 960 and 2000, scored with the production number + name rule:
  built (the band, card width), padded (band +-0.04), wide (card width +-6%), padded + wide, and the
  whole-card name line's own box with a margin (the oracle: the right place, read small).
Writes nothing.
"""
from __future__ import annotations

import os
import secrets
import time
from collections import Counter
from difflib import SequenceMatcher
from types import SimpleNamespace
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

MAX_SCANS = 600
PHONE_TEST_FROM = "2026-12-07T00:00:00+00:00"
CURRENT_MIN_LONG = 2300
DBS_GAMES = ("DRAGON_BALL_SUPER_MASTERS", "DRAGON_BALL_SUPER_FUSION_WORLD")
PAD_Y, PAD_X = 0.04, 0.06
DETS = (960, 2000)


def crops(band: tuple[float, float], name_box: Sequence[float] | None) -> dict[str, tuple[float, float, float, float]]:
    """Each crop as (left, top, right, bottom) shares of the card box."""
    low, high = band
    out = {"built": (0.0, low, 1.0, high), "padded": (0.0, low - PAD_Y, 1.0, high + PAD_Y),
           "wide": (-PAD_X, low, 1.0 + PAD_X, high), "padded_wide": (-PAD_X, low - PAD_Y, 1.0 + PAD_X, high + PAD_Y)}
    if name_box is not None:
        left, top, right, bottom = name_box
        h = bottom - top
        out["name_box"] = (left - 0.03, top - h * 0.6, right + 0.03, bottom + h * 0.6)
    return out


def box_shares(points: Sequence[Sequence[float]], card: Sequence[float]) -> tuple[float, float, float, float]:
    left, top, width, height = card
    xs, ys = [float(p[0]) for p in points], [float(p[1]) for p in points]
    return (round((min(xs) - left) / width, 3), round((min(ys) - top) / height, 3),
            round((max(xs) - left) / width, 3), round((max(ys) - top) / height, 3))


def fits(box: Sequence[float] | None, crop: Sequence[float]) -> bool | None:
    if box is None:
        return None
    return crop[0] <= box[0] and crop[1] <= box[1] and box[2] <= crop[2] and box[3] <= crop[3]


def to_pixels(crop: Sequence[float], card: Sequence[float], size: tuple[int, int]) -> tuple[int, int, int, int]:
    left, top, width, height = card
    return (max(0, round(left + width * crop[0])), max(0, round(top + height * crop[1])),
            min(size[0], round(left + width * crop[2])), min(size[1], round(top + height * crop[3])))


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for split in ("held_out", "tuning", "phone_test_20261207", "all"):
        chosen = [r for r in rows if split == "all" or r["split"] == split]
        silent = [r for r in chosen if r["today"] != "RIGHT"]
        arms = sorted({k for r in chosen for k in r["crops"]})
        out[split] = {
            "scans": len(chosen), "today_right": sum(1 for r in chosen if r["today"] == "RIGHT"),
            "not_right_today": len(silent),
            "why_no_late_read": dict(Counter(r["late_skip"] for r in silent if r["late_skip"])),
            "built_right": sum(1 for r in chosen if r["built"] == "RIGHT"),
            "whole_card_name_found": sum(1 for r in silent if r["name_box"] is not None),
            "name_box_fits_built_crop": sum(1 for r in silent if r["fits_built"]),
            "right_by_crop": {arm: sum(1 for r in chosen if r["crops"].get(arm) == "RIGHT") for arm in arms},
            "wrong_by_crop": {arm: sum(1 for r in chosen if r["crops"].get(arm) == "WRONG") for arm in arms}}
    return out


async def run(limit: int = MAX_SCANS) -> dict[str, Any]:
    import base64  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415

    import numpy as np  # noqa: PLC0415
    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay  # noqa: PLC0415
    from name_band_replay import verdict  # noqa: PLC0415

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    service = recall_replay._reader_service()
    whole_engine = RapidOCR(det_limit_side_len=2000, det_limit_type="max", intra_op_num_threads=service.THREADS,
                            inter_op_num_threads=1)
    key = secrets.token_hex(24)

    async def post(body: Mapping[str, Any], _settings: Any) -> dict[str, Any]:
        status, reply = service.handle_read(dict(body), key, key)
        if status != 200:
            raise RuntimeError(f"READER_HTTP_{status}")
        return reply

    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    phone_from = datetime.fromisoformat(PHONE_TEST_FROM)
    failures: Counter = Counter()
    rows: list[dict[str, Any]] = []
    pool = await create_pool(settings, min_size=1, max_size=2, context="band_diag", application_name="band-diag")
    request_id = f"band-diag:{uuid4()}"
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
        truths = {str(r["run_id"]): r for r in answers if recall_replay.answer_allowed(r) and str(r["run_id"]) in latest
                  and (r.get("truth_system") or r.get("truth_game")) in DBS_GAMES}
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            prefixes = await fr._prefixes(connection)
        for run_id in sorted(truths)[:limit]:
            photo, truth = latest[run_id], truths[run_id]
            want = str(truth.get("truth_number") or "")
            game = truth.get("truth_system") or truth.get("truth_game")
            try:
                blob = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
                image = service.decode(base64.b64encode(blob).decode("ascii"))
                texts = fr.texts_from_reply(await post(fr.read_request_body(blob), None), prefixes)
                strip_text, name_text = texts["strip_text"], texts["name_text"]
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    candidates = await fr._candidates(connection, fr.restricted_numbers(strip_text, prefixes))
                    truth_names = next((v for k, v in (await fr._candidates(connection, [want])).items()
                                        if fr.bare(k) == fr.bare(want)), set()) if want else set()
                record = fr.shadow_record(strip_text=strip_text, name_text=name_text, prefixes=prefixes,
                                          candidates=candidates, paid_number=None, ms_ocr=None, ms_total=0.0)
                common = {"prefixes": prefixes, "candidates": candidates, "strip_text": strip_text, "name_text": name_text}
                on = SimpleNamespace(free_reader_name_band_enabled=True, free_reader_name_band_det="960")
                built = await fr.add_name_band(dict(record), blob, on, post=post, **common)
                card = service.card_box(image.size, fr.STRIP_FILL)
                rgb = np.asarray(image.convert("RGB"))
                result, _ = whole_engine(rgb)
                name_box, name_kind = None, None
                for line in result or []:
                    if truth_names and fr.name_agrees(str(line[1]), truth_names):
                        name_box, name_kind = box_shares(line[0], card), "EXACT"
                        break
                if name_box is None and truth_names:      # NAME_PLACE's COMPARISON: the closest line
                    scored = [(max(SequenceMatcher(None, fr.name_key(line[1]), fr.name_key(n)).ratio() for n in truth_names), line)
                              for line in result or [] if fr.name_key(line[1])]
                    if scored and max(scored, key=lambda t: t[0])[0] >= 0.7:
                        name_box, name_kind = box_shares(max(scored, key=lambda t: t[0])[1][0], card), "CLOSE"
                band = fr.NAME_BANDS[game]
                crop_verdicts: dict[str, str] = {}
                crop_text: dict[str, str] = {}
                for arm, crop in crops(band, name_box).items():
                    piece = image.crop(to_pixels(crop, card, image.size))
                    for det in DETS:
                        lines, _, _ = service.read_image_scored(piece, det)
                        text = " | ".join(lines)
                        decided = fr.with_name_band(record, text, **common)
                        crop_verdicts[f"{arm}@{det}"] = verdict(decided, want, recall_replay.same_number)
                        crop_text[f"{arm}@{det}"] = text[:80]
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 - measurement never stops
                failures[f"ERROR_{type(exc).__name__}"] += 1
                continue
            kept = photo.get("kept_at")
            when = kept if isinstance(kept, datetime) else datetime.fromisoformat(str(kept).replace("Z", "+00:00"))
            snapped = record.get("snapped_number")
            late_skip = (None if built.get("name_band_game") else "ACCEPTED_ALREADY" if record.get("would_accept")
                         else "NO_NUMBER_SNAPPED" if not snapped else "PREFIX_NOT_MAPPED")
            rows.append({"run": run_id[:8], "game": game, "truth_number": want, "truth_names": sorted(truth_names)[:2],
                         "split": "phone_test_20261207" if when >= phone_from else
                         ("held_out" if recall_replay.held_out(run_id) else "tuning"),
                         "photo_era": "current" if max(image.size) >= CURRENT_MIN_LONG else "old",
                         "snapped": snapped, "snapped_right": recall_replay.same_number(snapped, want),
                         "today": verdict(record, want, recall_replay.same_number),
                         "late_skip": late_skip, "late_game": built.get("name_band_game"),
                         "built": verdict(built, want, recall_replay.same_number),
                         "built_text": str(built.get("name_band_text") or "")[:80],
                         "today_name_text": name_text[:80], "name_box": name_box, "name_kind": name_kind,
                         "fits_built": fits(name_box, crops(band, None)["built"]),
                         "crops": crop_verdicts, "crop_text": crop_text})
    finally:
        await pool.close()
    return {"mode": "BAND_DIAG", "scans": len(rows), "failures": dict(failures), "result": summary(rows),
            "rows": rows, "seconds": round(time.perf_counter() - began, 1), "ok": bool(rows)}
