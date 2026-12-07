"""The trained number reader on real seller photos (7 Dec 2026, read-only): does it beat RapidOCR?

The strip-training pilot passed step 6 (+39.6 points over RapidOCR's recogniser), but step 6 reads
strips cut from library pictures. This replays every kept scan with an answer, in-process:

* the reader service's own cuts (strip and lower part) and RapidOCR's own text detector, as live;
* each detected line read twice: by RapidOCR's recogniser (today) and by the trained ONNX model
  (PaddleOCR's 48x320 resize and greedy CTC, as compare_strips.py does in step 6);
* each reader's text then goes through the production rules (strip lines first, then the lower part's
  new lines; valid numbers; snapping; the name check) exactly as the free reader does.

Reported per split (held-out, tuning, the 7 Dec phone test) and per game, for both readers: the number
right, a valid number that is wrong, accepted and right, wrong accepts, and the trained model's
milliseconds per line. The detector is unchanged, so scans where it finds no number text cannot gain:
they are counted apart ("no_line_with_digits").

The model is read from the private object store: the report the training job saved (job state
TCG_TRAINED_STRIP_JOB_STATE, default "strip-reader-pilot-export") names it, and its bytes must match
the size and SHA-256 recorded there. en_dict.txt is PaddleOCR's English dictionary (Apache-2.0) at the
commit the training image pins (2172c14b). Nothing is written anywhere; nothing here is live.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from uuid import UUID, uuid4

HERE = Path(__file__).resolve().parent
DICT_PATH = HERE / "en_dict.txt"
SHAPE = (3, 48, 320)
MAX_SCANS = 600
PHONE_TEST_FROM = "2026-12-07T00:00:00+00:00"
MAX_MODEL_BYTES = 200 * 1024 * 1024


def characters(dict_path: Path = DICT_PATH, use_space: bool = True) -> list[str]:
    chars = [line.rstrip("\r\n") for line in dict_path.read_text(encoding="utf-8").splitlines()]
    return ["blank", *chars, *([" "] if use_space else [])]


def resize_norm(image, shape: tuple[int, int, int] = SHAPE):
    """PaddleOCR's RecResizeImg (as compare_strips.py): height 48, width at most 320, -1..1, zero padded."""
    import cv2  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    channels, height, width = shape
    h, w = image.shape[:2]
    resized_w = min(width, int(math.ceil(height * w / float(max(h, 1)))))
    resized = cv2.resize(image, (max(resized_w, 1), height)).astype("float32")
    resized = (resized.transpose((2, 0, 1)) / 255.0 - 0.5) / 0.5
    padded = np.zeros((channels, height, width), dtype=np.float32)
    padded[:, :, :resized.shape[2]] = resized
    return padded


def ctc_decode(probs, chars: Sequence[str]) -> str:
    best = probs.argmax(axis=-1)
    out, previous = [], -1
    for index in best.tolist():
        if index != previous and index != 0 and index < len(chars):
            out.append(chars[index])
        previous = index
    return "".join(out)


def box_crop(image, box):
    """The axis-aligned rectangle around a detected line (RapidOCR's four corner points)."""
    xs, ys = [float(p[0]) for p in box], [float(p[1]) for p in box]
    h, w = image.shape[:2]
    left, right = max(0, int(math.floor(min(xs)))), min(w, int(math.ceil(max(xs))))
    top, bottom = max(0, int(math.floor(min(ys)))), min(h, int(math.ceil(max(ys))))
    if right - left < 2 or bottom - top < 2:
        return None
    return image[top:bottom, left:right]


def lines_both(engine: Callable, band, trained: Callable[[Any], str]) -> tuple[list[str], list[str], list[float]]:
    """(RapidOCR's lines, the trained model's lines for the same detected boxes, ms per trained line)."""
    import numpy as np  # noqa: PLC0415
    image = np.asarray(band.convert("RGB"))
    result, _ = engine(image)
    base, mine, ms = [], [], []
    for line in result or []:
        base.append(str(line[1]))
        crop = box_crop(image, line[0])
        began = time.perf_counter()
        mine.append(trained(crop) if crop is not None else "")
        ms.append((time.perf_counter() - began) * 1000)
    return base, mine, ms


def number_text(strip_lines: Sequence[str], lower_lines: Sequence[str]) -> str:
    """free_number_reader.texts_from_reply's rule: strip lines, then the lower lines the strip did not have."""
    return " | ".join([*strip_lines, *[line for line in lower_lines if line not in strip_lines]])


def verify_model(data: bytes, record: Mapping[str, Any]) -> None:
    if not isinstance(record, Mapping) or not record.get("sha256") or not record.get("size_bytes"):
        raise ValueError("MODEL_RECORD_MISSING")
    if len(data) != int(record["size_bytes"]) or hashlib.sha256(data).hexdigest() != record["sha256"]:
        raise ValueError("MODEL_BYTES_DO_NOT_MATCH")


def tally(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"scans": len(rows),
                           "no_line_with_digits": sum(1 for r in rows if not r["digit_lines"])}
    for reader in ("rapidocr", "trained"):
        out[reader] = {"number_right": sum(1 for r in rows if r[reader]["number_right"]),
                       "number_wrong": sum(1 for r in rows if r[reader]["snapped"] and not r[reader]["number_right"]),
                       "accepted_right": sum(1 for r in rows if r[reader]["accepted"] and r[reader]["number_right"]),
                       "wrong_accepts": sum(1 for r in rows if r[reader]["accepted"] and not r[reader]["number_right"])}
    out["gained"] = sum(1 for r in rows if r["trained"]["number_right"] and not r["rapidocr"]["number_right"])
    out["lost"] = sum(1 for r in rows if r["rapidocr"]["number_right"] and not r["trained"]["number_right"])
    return out


def summary(rows: Sequence[Mapping[str, Any]], line_ms: Sequence[float]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for split in ("held_out", "tuning", "phone_test_20261207"):
        chosen = [r for r in rows if r["split"] == split]
        games: dict[str, list] = defaultdict(list)
        for r in chosen:
            games[r.get("game") or "?"].append(r)
        out[split] = {**tally(chosen), "by_game": {g: tally(v) for g, v in sorted(games.items())}}
    ms = sorted(line_ms)
    out["trained_ms_per_line"] = {"lines": len(ms), "p50": round(ms[len(ms) // 2], 1) if ms else None,
                                  "p95": round(ms[min(len(ms) - 1, int(len(ms) * 0.95))], 1) if ms else None}
    return out


async def run(limit: int = MAX_SCANS) -> dict[str, Any]:
    import base64  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415

    import numpy as np  # noqa: PLC0415
    import onnxruntime as ort  # noqa: PLC0415
    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.object_storage import configured_object_storage  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay  # noqa: PLC0415 - same folder: the same scans, answers, label policy and splits

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    storage = configured_object_storage()
    if storage is None:
        raise SystemExit("The private object store is not configured.")
    state = os.environ.get("TCG_TRAINED_STRIP_JOB_STATE", "strip-reader-pilot-export").strip()
    report = json.loads(storage.read_job_state(state) or b"{}")
    model_record = report.get("model") or {}
    if not str(model_record.get("key") or "").startswith(f"{storage.config.prefix}/exports/"):
        raise SystemExit(f"No exported model named in job state {state!r}.")
    body = storage.client.get_object(Bucket=storage.config.bucket, Key=model_record["key"])["Body"]
    try:
        data = body.read(MAX_MODEL_BYTES + 1)
    finally:
        body.close()
    verify_model(data, model_record)
    with tempfile.NamedTemporaryFile(suffix=".onnx", delete=False) as handle:
        handle.write(data)
        model_path = handle.name
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(model_path, options, providers=["CPUExecutionProvider"])
    input_name, chars = session.get_inputs()[0].name, characters()

    def trained(image) -> str:
        return ctc_decode(session.run(None, {input_name: resize_norm(image)[np.newaxis]})[0][0], chars)

    service = recall_replay._reader_service()
    engine = service.engine()
    if engine is None:
        raise SystemExit("RapidOCR is not available here.")
    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    phone_from = datetime.fromisoformat(PHONE_TEST_FROM)
    failures: Counter = Counter()
    rows: list[dict[str, Any]] = []
    line_ms: list[float] = []
    pool = await create_pool(settings, min_size=1, max_size=2, context="trained_strip_replay",
                             application_name="trained-strip-replay")
    request_id = f"trained-strip-replay:{uuid4()}"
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
            try:
                blob = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
                image = service.decode(base64.b64encode(blob).decode("ascii"))
                strip_base, strip_mine, ms1 = lines_both(engine, service.cut(image, "strip", fr.STRIP_FILL), trained)
                lower_base, lower_mine, ms2 = lines_both(engine, service.cut(image, "lower", fr.STRIP_FILL), trained)
                name_lines, _, _ = service.read_image_scored(service.cut(image, "name", fr.STRIP_FILL))
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 - measurement never stops
                failures[f"READ_{type(exc).__name__}"] += 1
                continue
            line_ms.extend(ms1 + ms2)
            kept = photo.get("kept_at")
            when = kept if isinstance(kept, datetime) else datetime.fromisoformat(str(kept).replace("Z", "+00:00"))
            texts = {"rapidocr": number_text(strip_base, lower_base), "trained": number_text(strip_mine, lower_mine)}
            reads = {k: fr.restricted_numbers(t, prefixes) for k, t in texts.items()}
            every = list(dict.fromkeys(r for rs in reads.values() for r in rs))
            try:
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    candidates = await fr._candidates(connection, every) if every else {}
            except Exception as exc:  # noqa: BLE001
                failures[f"CANDIDATES_{type(exc).__name__}"] += 1
                continue
            row: dict[str, Any] = {
                "split": "phone_test_20261207" if when >= phone_from else
                         ("held_out" if recall_replay.held_out(run_id) else "tuning"),
                "game": truth.get("truth_system") or truth.get("truth_game"),
                "digit_lines": sum(1 for line in strip_base + lower_base if re.search(r"\d", line))}
            for reader, text in texts.items():
                record = fr.shadow_record(strip_text=text, name_text=" | ".join(name_lines), prefixes=prefixes,
                                          candidates=candidates, paid_number=None, ms_ocr=None, ms_total=0.0)
                right = recall_replay.same_number(record.get("snapped_number"), truth.get("truth_number"))
                row[reader] = {"snapped": bool(record.get("snapped_number")), "number_right": right,
                               "accepted": bool(record.get("would_accept"))}
            rows.append(row)
    finally:
        await pool.close()
        try:
            os.unlink(model_path)
        except OSError:
            pass
    return {"mode": "TRAINED_STRIP_READER", "job_state": state, "model_sha256": model_record.get("sha256"), "model_verified": True,
            "scans": len(rows), "failures": dict(failures), "seconds": round(time.perf_counter() - began, 1),
            "result": summary(rows, line_ms), "ok": bool(rows)}
