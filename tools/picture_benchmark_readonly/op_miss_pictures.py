"""One Piece numbers never found: the cuts themselves, for a person to look at (7 Dec 2026).

OP_DETECTION (123 kept scans): 38 One Piece scans never showed their number under any RapidOCR setting,
and their strips were as large as the scans that did (p50 465 photo px). So either the number is not
inside what the reader cuts, or the card prints it where or how the detector cannot see it. This picks
up to MAX_MISSES One Piece scans from the held-out and 7 Dec phone-test groups whose number today's
reader does not see, and for each saves: a small picture of the whole photo with the reader's strip and
lower cuts drawn on it, and the two cuts as the reader sees them (shrunk to at most CUT_MAX_WIDTH). A
manifest lists the true number, name, provider ids and a guess of the printing kind (base, parallel,
SP, promo, leader, DON, reprint).

Everything goes into ONE zip in the app's private object store (category "exports", content-addressed,
never public), and the run prints its key. Read-only toward the database. This is the only benchmark
mode that writes anything, and it writes only that file.
"""
from __future__ import annotations

import io
import json
import os
import re
import tempfile
import time
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

MAX_MISSES = 12
THUMB_LONG_EDGE = 900
CUT_MAX_WIDTH = 1600
PHONE_TEST_FROM = "2026-12-07T00:00:00+00:00"


def text_key(text: str) -> str:
    """As OP_DETECTION: upper case, no spaces, hyphens or slashes, every O as 0."""
    return re.sub(r"[\s\-/|]+", "", str(text or "")).upper().replace("O", "0")


def number_seen(lines: Sequence[str], truth: str) -> bool:
    want = text_key(truth)
    return bool(want) and want in text_key("".join(lines))


def kind_of(truth: Mapping[str, Any]) -> str:
    """A guess of the printing kind from the answer (provider ids and name); "BASE?" when nothing says."""
    ids = [str(p) for p in (truth.get("truth_provider_ids") or [])]
    name = str(truth.get("truth_name") or "")
    number = str(truth.get("truth_number") or "").upper()
    if re.search(r"\bDON\b", name, re.I):
        return "DON"
    if number.startswith("P-") or re.search(r"promo|event pack|tournament|championship", name, re.I):
        return "PROMO"
    if any(re.search(r"_p\d+$", p, re.I) for p in ids) or re.search(r"parallel|alternate art|alt art", name, re.I):
        return "PARALLEL"
    if re.search(r"\bSP\b|special", name, re.I):
        return "SP"
    if any(re.search(r"_r\d+$", p, re.I) for p in ids) or re.search(r"reprint", name, re.I):
        return "REPRINT"
    if re.search(r"-001$", number):
        return "LEADER?"
    return "BASE?"


def boxes(service: Any, size: tuple[int, int], fill: float) -> dict[str, tuple[int, int, int, int]]:
    """The reader's strip and lower cuts as boxes on the photo (service.card_box, STRIP and LOWER_BAND)."""
    left, top, card_w, card_h = service.card_box(size, fill)
    out = {}
    for name, (low, high) in (("strip", service.STRIP), ("lower", service.LOWER_BAND)):
        out[name] = (round(left), round(top + card_h * low), round(left + card_w), round(min(size[1], top + card_h * high)))
    out["card"] = (round(left), round(top), round(left + card_w), round(top + card_h))
    return out


def thumbnail(image, drawn: Mapping[str, tuple[int, int, int, int]]) -> bytes:
    from PIL import ImageDraw  # noqa: PLC0415
    picture = image.convert("RGB").copy()
    draw = ImageDraw.Draw(picture)
    width = max(2, round(max(picture.size) / 300))
    colours = {"card": (255, 255, 0), "lower": (0, 160, 255), "strip": (255, 0, 0)}
    for name in ("card", "lower", "strip"):
        if name in drawn:
            draw.rectangle(drawn[name], outline=colours[name], width=width)
    picture.thumbnail((THUMB_LONG_EDGE, THUMB_LONG_EDGE))
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=85)
    return buffer.getvalue()


def jpeg(image, max_width: int = CUT_MAX_WIDTH) -> bytes:
    picture = image.convert("RGB").copy()
    if picture.width > max_width:
        picture = picture.resize((max_width, round(picture.height * max_width / picture.width)))
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=88)
    return buffer.getvalue()


def bundle(entries: Sequence[Mapping[str, Any]], files: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(list(entries), indent=2, ensure_ascii=False))
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


async def run(limit: int = MAX_MISSES) -> dict[str, Any]:
    import base64  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415

    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.object_storage import configured_object_storage  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay  # noqa: PLC0415 - same folder: the same scans, answers, label policy and splits

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    storage = configured_object_storage()
    if storage is None:
        raise SystemExit("The private object store is not configured.")
    service = recall_replay._reader_service()
    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    phone_from = datetime.fromisoformat(PHONE_TEST_FROM)
    failures: Counter = Counter()
    entries: list[dict[str, Any]] = []
    files: dict[str, bytes] = {}
    pool = await create_pool(settings, min_size=1, max_size=2, context="op_miss_pictures",
                             application_name="op-miss-pictures")
    request_id = f"op-miss-pictures:{uuid4()}"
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
        for run_id in sorted(truths):
            if len(entries) >= limit:
                break
            photo, truth = latest[run_id], truths[run_id]
            if "ONE_PIECE" not in str(truth.get("truth_system") or truth.get("truth_game") or ""):
                continue
            kept = photo.get("kept_at")
            when = kept if isinstance(kept, datetime) else datetime.fromisoformat(str(kept).replace("Z", "+00:00"))
            split = "phone_test_20261207" if when >= phone_from else ("held_out" if recall_replay.held_out(run_id) else None)
            if split is None:
                continue
            try:
                blob = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
                image = service.decode(base64.b64encode(blob).decode("ascii"))
                strip, lower = service.cut(image, "strip", fr.STRIP_FILL), service.cut(image, "lower", fr.STRIP_FILL)
                strip_lines, _, _ = service.read_image_scored(strip)
                lower_lines, _, _ = service.read_image_scored(lower)
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            except Exception as exc:  # noqa: BLE001
                failures[f"READ_{type(exc).__name__}"] += 1
                continue
            if number_seen([*strip_lines, *lower_lines], str(truth.get("truth_number") or "")):
                continue                                   # read today: not a miss
            tag = f"{len(entries) + 1:02d}"
            files[f"{tag}_photo_with_cuts.jpg"] = thumbnail(image, boxes(service, image.size, fr.STRIP_FILL))
            files[f"{tag}_strip.jpg"] = jpeg(strip)
            files[f"{tag}_lower.jpg"] = jpeg(lower)
            entries.append({"tag": tag, "split": split, "run": run_id[:8], "truth_number": truth.get("truth_number"),
                            "truth_name": truth.get("truth_name"), "truth_language": truth.get("truth_language"),
                            "provider_ids": list(truth.get("truth_provider_ids") or [])[:6], "kind": kind_of(truth),
                            "photo_px": list(image.size), "strip_lines": strip_lines[:12], "lower_lines": lower_lines[:20]})
    finally:
        await pool.close()
    if not entries:
        return {"mode": "OP_MISS_PICTURES", "misses": 0, "failures": dict(failures), "ok": False}
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "op-misses.zip"
        path.write_bytes(bundle(entries, files))
        stored = storage.put_verified_file(path, category="exports", content_type="application/zip")
    return {"mode": "OP_MISS_PICTURES", "misses": len(entries), "kinds": dict(Counter(e["kind"] for e in entries)),
            "zip": stored, "manifest": entries, "failures": dict(failures),
            "seconds": round(time.perf_counter() - began, 1), "ok": True}
