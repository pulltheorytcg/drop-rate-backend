"""The built late name read, replayed (8 Dec 2026, read-only; the switch-on check for
TCG_FREE_READER_NAME_BAND_ENABLED).

On every answered kept scan, the production read runs in process (the reader service's own code), then the
production rule app.free_number_reader.add_name_band with its setting on, its late read also in process, at
each detector size the setting allows ("960" as every other cut, "2000"). Section C's number + name rule is
scored per split (held-out, tuning, phone test, current size): right, wrong, and the wrong share of the
whole set; per game; the late read's time (p50/p95 where it ran). Two information arms that are NOT built
are scored the same way, apart: One Piece read at the wide band NAME_PLACE learned (0.066-0.945, nearly the
whole card) and Pokemon at its learned band (0.063-0.123), so their contribution is seen on its own.

It also writes the CI gate's scans with the late read's text ("gate_scans"), card text and public card
data only, for refreshing tests/fixtures/free_reader_gate.json. Writes nothing to the database.
"""
from __future__ import annotations

import os
import secrets
import time
from collections import Counter, defaultdict
from types import SimpleNamespace
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

MAX_SCANS = 600
CURRENT_MIN_LONG = 2300
PHONE_TEST_FROM = "2026-12-07T00:00:00+00:00"
DETS = ("960", "2000")
INFO_BANDS = {"ONE_PIECE_CARD_GAME": (0.066, 0.945), "POKEMON_TCG": (0.063, 0.123)}


def verdict(record: Mapping[str, Any], want: str, same_number) -> str:
    if not record.get("would_accept"):
        return "SILENT"
    return "RIGHT" if same_number(record.get("snapped_number"), want) else "WRONG"


def pct(values: Sequence[float], share: float) -> float | None:
    values = sorted(v for v in values if v is not None)
    return values[min(len(values) - 1, int(len(values) * share))] if values else None


def score(rows: Sequence[Mapping[str, Any]], arm: str) -> dict[str, Any]:
    right = sum(1 for r in rows if r[arm] == "RIGHT")
    wrong = sum(1 for r in rows if r[arm] == "WRONG")
    return {"right": right, "wrong": wrong, "wrong_share_of_scans": round(wrong / len(rows), 4) if rows else None}


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    arms = ["today", *(f"band_{d}" for d in DETS), *(f"info_{g}" for g in INFO_BANDS)]
    out: dict[str, Any] = {}
    for split in ("held_out", "tuning", "phone_test_20261207", "current_size", "all"):
        chosen = [r for r in rows if split == "all" or (r["photo_era"] == "current" if split == "current_size"
                                                         else r["split"] == split)]
        games: dict[str, list] = defaultdict(list)
        for r in chosen:
            games[r.get("game") or "?"].append(r)
        out[split] = {"scans": len(chosen), **{arm: score(chosen, arm) for arm in arms},
                      "gained_over_today": {arm: sum(1 for r in chosen if r[arm] == "RIGHT" and r["today"] != "RIGHT")
                                            for arm in arms[1:]},
                      "by_game": {g: {arm: score(v, arm)["right"] for arm in arms} for g, v in sorted(games.items())}}
    for det in DETS:
        ran = [r[f"ms_band_{det}"] for r in rows if r.get(f"ms_band_{det}") is not None]
        out[f"ms_band_{det}"] = {"ran_on": len(ran), "p50": pct(ran, 0.5), "p95": pct(ran, 0.95),
                                 "main_plus_band_p95": pct([r["ms_main"] + r[f"ms_band_{det}"] for r in rows
                                                            if r.get(f"ms_band_{det}") is not None], 0.95)}
    out["ms_main"] = {"p50": pct([r["ms_main"] for r in rows], 0.5), "p95": pct([r["ms_main"] for r in rows], 0.95)}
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
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay  # noqa: PLC0415

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    service = recall_replay._reader_service()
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
    gate_scans: list[dict[str, Any]] = []
    pool = await create_pool(settings, min_size=1, max_size=2, context="name_band_replay", application_name="name-band-replay")
    request_id = f"name-band-replay:{uuid4()}"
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
            game = truth.get("truth_system") or truth.get("truth_game")
            try:
                blob = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
                image = service.decode(base64.b64encode(blob).decode("ascii"))
                main = await post(fr.read_request_body(blob), None)
                texts = fr.texts_from_reply(main, prefixes)
                strip_text, name_text = texts["strip_text"], texts["name_text"]
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    candidates = await fr._candidates(connection, fr.restricted_numbers(strip_text, prefixes))
                record = fr.shadow_record(strip_text=strip_text, name_text=name_text, prefixes=prefixes,
                                          candidates=candidates, paid_number=None, ms_ocr=None, ms_total=0.0)
                common = {"prefixes": prefixes, "candidates": candidates, "strip_text": strip_text, "name_text": name_text}
                arms: dict[str, Any] = {"today": verdict(record, want, recall_replay.same_number)}
                built: dict[str, Any] = {}
                for det in DETS:
                    on = SimpleNamespace(free_reader_name_band_enabled=True, free_reader_name_band_det=det)
                    out = await fr.add_name_band(dict(record), blob, on, post=post, **common)
                    built[det] = out
                    arms[f"band_{det}"] = verdict(out, want, recall_replay.same_number)
                    arms[f"ms_band_{det}"] = out.get("ms_name_band")
                    if out.get("name_band_error"):
                        failures[f"BAND_{det}_{out['name_band_error']}"] += 1
                for info_game, (low, high) in INFO_BANDS.items():
                    arm = f"info_{info_game}"
                    arms[arm] = arms["today"]
                    if game == info_game and record.get("snapped_number") and not record.get("would_accept"):
                        body = {"image_b64": base64.b64encode(blob).decode("ascii"), "lane": "scan",
                                "cuts": [{"name": "name", "fill": fr.STRIP_FILL, "band": [low, high]}]}
                        reply = await post(body, None)
                        band_text = " | ".join(str(x) for read in (reply.get("reads") or {}).values()
                                               for x in (read or {}).get("lines") or [])
                        arms[arm] = verdict(fr.with_name_band(record, band_text, **common), want, recall_replay.same_number)
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 - measurement never stops
                failures[f"ERROR_{type(exc).__name__}"] += 1
                continue
            kept = photo.get("kept_at")
            when = kept if isinstance(kept, datetime) else datetime.fromisoformat(str(kept).replace("Z", "+00:00"))
            is_held = recall_replay.held_out(run_id)
            rows.append({"run": run_id[:8], "game": game, "ms_main": float(main.get("ms") or 0),
                         "split": "phone_test_20261207" if when >= phone_from else ("held_out" if is_held else "tuning"),
                         "photo_era": "current" if max(image.size) >= CURRENT_MIN_LONG else "old",
                         "band_game": built[DETS[0]].get("name_band_game"), **arms})
            band_ran = {d: built[d].get("name_band_text") for d in DETS if built[d].get("name_band_game")}
            if band_ran:
                gate_scans.append({"strip_text": strip_text, "name_text": name_text,
                                   "library": {k: sorted(v) for k, v in candidates.items()}, "truth_number": want,
                                   "game": game, "held_out": is_held, "name_band_text_by_det": band_ran,
                                   "expected": {d: arms[f"band_{d}"] for d in band_ran}})
    finally:
        await pool.close()
    return {"mode": "NAME_BAND_REPLAY", "scans": len(rows), "failures": dict(failures), "result": summary(rows),
            "band_ran_on": dict(Counter(r["band_game"] for r in rows if r["band_game"])),
            "gate_scans": gate_scans, "rows": rows, "seconds": round(time.perf_counter() - began, 1), "ok": bool(rows)}
