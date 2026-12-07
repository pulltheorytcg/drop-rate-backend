"""Japanese card names with a Japanese recogniser (7 Dec 2026, read-only; measure before building).

LIMITS_REPLAY: 23 name misses were Japanese/Asian cards read with the reader's recogniser, whose Latin
output cannot match a Japanese name. Sunny holds a lot of Japanese stock. This reads, on every answered kept
scan (same detector, the reader's own cuts), the name text two ways: today's recogniser, and RapidOCR's
Japanese PP-OCRv4 mobile recogniser. The Japanese model comes from RapidOCR's own model registry
(default_models.yaml, v3.10.0, ModelScope RapidAI/RapidOCR) and is refused unless its SHA-256 matches;
its dictionary is in this folder (japan_dict.txt, PaddleOCR, Apache-2.0), pinned by its own SHA-256.

Reported per split (held-out, tuning, phone test, current size), Japanese cards and the rest apart:
1. names matched, today against the Japanese model, on the name band alone and on name band + lower cut
   (One Piece and Dragon Ball print the name at the bottom), and what the Japanese model does to
   non-Japanese cards if applied by mistake;
2. the Japanese read's milliseconds, and the process's resident memory before and after the model loads;
3. three ways to choose the model per scan before trusting a name, with their error against the card's
   language: (a) script of today's read (few Latin letters on the band), (b) the Japanese model's mean
   line confidence beating today's, (c) read both and keep whichever matches a candidate name;
4. right first under Section C's number + name route (the production rule, names from each reader):
   accepted right and wrong. (The name + picture route's acceptance does not read names, so it does not
   change.) Writes nothing.
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

HERE = Path(__file__).resolve().parent
MODEL_URL = ("https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv4/rec/"
             "japan_PP-OCRv4_rec_mobile.onnx")
MODEL_SHA256 = "e1075a67dba758ecfc7ebc78a10ae61c95ac8fb66a9c86fab5541e33f085cb7a"
DICT_PATH = HERE / "japan_dict.txt"
DICT_SHA256 = "1dcfcb41eec90576a945b3084f22ade11ced506e24f14879245b071698f308e8"
MAX_MODEL_BYTES = 30 * 1024 * 1024
MAX_SCANS = 600
CURRENT_MIN_LONG = 2300
PHONE_TEST_FROM = "2026-12-07T00:00:00+00:00"
FEW_LATIN = 3                 # signal (a): fewer than this many Latin letters on today's name read


def verify(data: bytes, sha256: str) -> None:
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("CHECKSUM_MISMATCH")


def resident_mb() -> float | None:
    """This process's resident memory (Linux /proc), None elsewhere."""
    try:
        for line in open("/proc/self/status", encoding="ascii"):
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        return None
    return None


def latin_letters(text: str) -> int:
    return sum(1 for ch in str(text or "") if ("A" <= ch <= "Z") or ("a" <= ch <= "z"))


def is_japanese(language: object) -> bool:
    return str(language or "").strip().lower() in {"japanese", "ja", "jp"}


def mean(values: Sequence[float]) -> float | None:
    values = [float(v) for v in values if v is not None]
    return round(sum(values) / len(values), 3) if values else None


def tally(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"scans": len(rows)}
    for key in ("name_today_band", "name_jp_band", "name_today_band_lower", "name_jp_band_lower", "name_either"):
        out[key] = sum(1 for r in rows if r.get(key))
    for route in ("today", "jp", "either", "few_latin"):
        out[f"right_first_{route}"] = sum(1 for r in rows if r[f"accept_{route}"] and r[f"right_{route}"])
        out[f"wrong_{route}"] = sum(1 for r in rows if r[f"accept_{route}"] and not r[f"right_{route}"])
    return out


def signal_errors(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """How often each pre-choice signal says Japanese when the card is not, and the other way round."""
    out = {}
    for name in ("few_latin", "jp_confidence_higher"):
        said = [(bool(r[f"signal_{name}"]), r["japanese"]) for r in rows if r.get(f"signal_{name}") is not None]
        out[name] = {"scans": len(said),
                     "says_jp_card_is_not": sum(1 for s, j in said if s and not j),
                     "says_not_card_is_jp": sum(1 for s, j in said if not s and j),
                     "error_rate": round(sum(1 for s, j in said if s != j) / len(said), 3) if said else None}
    return out


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for split in ("held_out", "tuning", "phone_test_20261207", "current_size"):
        chosen = [r for r in rows if (r["photo_era"] == "current" if split == "current_size" else r["split"] == split)]
        out[split] = {"japanese_cards": tally([r for r in chosen if r["japanese"]]),
                      "other_cards": tally([r for r in chosen if not r["japanese"]]),
                      "signals": signal_errors(chosen),
                      "by_game_japanese": {g: tally(v) for g, v in sorted(_by_game([r for r in chosen if r["japanese"]]).items())}}
    ms = sorted(r["ms_jp"] for r in rows if r.get("ms_jp") is not None)
    out["ms_jp_read"] = {"p50": ms[len(ms) // 2] if ms else None, "p95": ms[min(len(ms) - 1, int(len(ms) * 0.95))] if ms else None}
    return out


def _by_game(rows):
    games: dict[str, list] = defaultdict(list)
    for r in rows:
        games[r.get("game") or "?"].append(r)
    return games


async def run(limit: int = MAX_SCANS) -> dict[str, Any]:
    import base64  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415

    import httpx  # noqa: PLC0415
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

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    verify(DICT_PATH.read_bytes(), DICT_SHA256)
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
        response = await client.get(MODEL_URL)
    data = response.content[:MAX_MODEL_BYTES + 1]
    if response.status_code != 200 or len(data) > MAX_MODEL_BYTES:
        raise SystemExit(f"Japanese model not fetched ({response.status_code}).")
    verify(data, MODEL_SHA256)
    folder = tempfile.mkdtemp(prefix="jp-names-")
    model_path = Path(folder) / "japan_PP-OCRv4_rec_mobile.onnx"
    model_path.write_bytes(data)
    service = recall_replay._reader_service()
    today = service.engine()
    if today is None:
        raise SystemExit("The reader's own RapidOCR did not load.")
    rss_before = resident_mb()
    japanese = RapidOCR(**service.detector_options(), rec_model_path=str(model_path), rec_keys_path=str(DICT_PATH),
                        intra_op_num_threads=1, inter_op_num_threads=1)
    rss_after = resident_mb()

    def read(engine, band) -> tuple[list[str], list[float], float]:
        began = time.perf_counter()
        result, _ = engine(np.asarray(band.convert("RGB")))
        lines = [str(line[1]) for line in result or []]
        scores = [float(line[2]) for line in result or [] if len(line) > 2]
        return lines, scores, round((time.perf_counter() - began) * 1000, 1)

    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    phone_from = datetime.fromisoformat(PHONE_TEST_FROM)
    failures: Counter = Counter()
    rows: list[dict[str, Any]] = []
    pool = await create_pool(settings, min_size=1, max_size=2, context="jp_names", application_name="jp-names")
    request_id = f"jp-names:{uuid4()}"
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
                strip_text, today_name, _ = recall_replay.read_in_process(service, blob, fr.read_request_body)
                name_band, lower = service.cut(image, "name", fr.STRIP_FILL), service.cut(image, "lower", fr.STRIP_FILL)
                today_lines, today_scores, _ = read(today, name_band)
                jp_lines, jp_scores, ms_jp = read(japanese, name_band)
                jp_lower, _, ms_lower = read(japanese, lower)
                reads = fr.restricted_numbers(strip_text, prefixes)
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    candidates = await fr._candidates(connection, reads) if reads else {}
                    truth_names = next((v for k, v in (await fr._candidates(connection, [want])).items()
                                        if fr.bare(k) == fr.bare(want)), set()) if want else set()
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 - measurement never stops
                failures[f"ERROR_{type(exc).__name__}"] += 1
                continue
            jp_name = " | ".join(jp_lines)
            jp_with_lower = " | ".join([*jp_lines, *jp_lower])

            def accept(name_text: str) -> tuple[bool, bool]:
                record = fr.shadow_record(strip_text=strip_text, name_text=name_text, prefixes=prefixes, candidates=candidates,
                                          paid_number=None, ms_ocr=None, ms_total=0.0)
                return bool(record.get("would_accept")), recall_replay.same_number(record.get("snapped_number"), want)

            accept_today, right_today = accept(today_name)
            accept_jp, right_jp = accept(jp_with_lower)
            # (c) both: today's name, else the Japanese one (production's haystack adds the strip text either way).
            accept_either, right_either = (accept_today, right_today) if accept_today else (accept_jp, right_jp)
            # (a) chosen before reading: the Japanese model only when today's band has few Latin letters.
            few_latin = latin_letters(" ".join(today_lines)) < FEW_LATIN
            accept_few, right_few = (accept_jp, right_jp) if few_latin else (accept_today, right_today)
            kept = photo.get("kept_at")
            when = kept if isinstance(kept, datetime) else datetime.fromisoformat(str(kept).replace("Z", "+00:00"))
            rows.append({
                "run": run_id[:8], "game": truth.get("truth_system") or truth.get("truth_game"),
                "japanese": is_japanese(truth.get("truth_language")),
                "split": "phone_test_20261207" if when >= phone_from else ("held_out" if recall_replay.held_out(run_id) else "tuning"),
                "photo_era": "current" if max(image.size) >= CURRENT_MIN_LONG else "old",
                "name_today_band": fr.name_agrees(" | ".join(today_lines), truth_names),
                "name_jp_band": fr.name_agrees(jp_name, truth_names),
                "name_today_band_lower": fr.name_agrees(f"{today_name} | {strip_text}", truth_names),
                "name_jp_band_lower": fr.name_agrees(jp_with_lower, truth_names),
                "name_either": fr.name_agrees(f"{today_name} | {strip_text}", truth_names) or fr.name_agrees(jp_with_lower, truth_names),
                "signal_few_latin": few_latin,
                "signal_jp_confidence_higher": (None if mean(jp_scores) is None or mean(today_scores) is None
                                                else mean(jp_scores) > mean(today_scores)),
                "accept_today": accept_today, "right_today": right_today, "accept_jp": accept_jp, "right_jp": right_jp,
                "accept_either": accept_either, "right_either": right_either,
                "accept_few_latin": accept_few, "right_few_latin": right_few,
                "ms_jp": round(ms_jp + ms_lower, 1)})
    finally:
        await pool.close()
        try:
            model_path.unlink()
        except OSError:
            pass
    return {"mode": "JP_NAMES", "model": {"url": MODEL_URL, "sha256": MODEL_SHA256, "bytes": len(data)},
            "resident_mb": {"before_jp_model": rss_before, "after_jp_model": rss_after,
                            "added": round(rss_after - rss_before, 1) if rss_before and rss_after else None},
            "scans": len(rows), "failures": dict(failures), "seconds": round(time.perf_counter() - began, 1),
            "result": summary(rows), "rows": rows, "ok": bool(rows)}
