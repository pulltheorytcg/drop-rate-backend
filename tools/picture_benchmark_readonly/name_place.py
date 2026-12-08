"""Where names and numbers really sit on the card, and what reading the right place gains (8 Dec 2026, read-only).

Two questions about the free reader, measured on every answered kept scan:

1. Name misses on sharp Dragon Ball Super Masters and Fusion World scans. Is the cause the band position
   (the reader reads the top 20% and the lower 60-104%; these games may print the name elsewhere) or the
   comparison (the name is read, but differently from the catalogue's name)? The whole card is read once with a
   larger detector, each line is placed on the card (as shares of the card box the reader cuts at fill 0.86),
   and each name miss is put in one class:
   POSITION (read exactly, outside the bands read today), IN_BAND (read exactly inside today's bands, but not
   by today's cut), SPLIT_LINES (only the joined lines match), COMPARISON (a line is close, ratio >= 0.7, but not
   equal), NOT_READ. The gain: a band per game, learned from the TUNING split's name positions only, applied
   to every split under Section C's number + name rule, with 0 wrong required; and the whole-card text as an
   upper bound.
2. Numbers outside the cut (Base Set Pikachu 58/102: the number in the far bottom corner). How many
   current-size scans have the true number read on the whole card but outside today's cuts, and what does a
   wider cut (fill 0.92, 1.0 beside today's 0.86) do to right/wrong and read time on every split.

Writes nothing.
"""
from __future__ import annotations

import os
import time
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from typing import Any, Iterable, Mapping, Sequence
from uuid import UUID, uuid4

MAX_SCANS = 600
CURRENT_MIN_LONG = 2300
PHONE_TEST_FROM = "2026-12-07T00:00:00+00:00"
TODAY_FILL = 0.86
NAME_BAND = (0.0, 0.20)          # the reader's bands (ocr_reader_service), as shares of the card box
LOWER_BAND = (0.60, 1.04)
CLOSE_RATIO = 0.7
BAND_PAD = 0.03
WHOLE_DET_SIDE = 2000            # the whole-card read: a larger detector so small print is found
DBS_GAMES = ("DRAGON_BALL_SUPER_MASTERS", "DRAGON_BALL_SUPER_FUSION_WORLD")


def fills() -> list[float]:
    raw = os.environ.get("NAME_PLACE_FILLS", "0.86,0.92,1.0")
    out = []
    for part in raw.split(","):
        try:
            value = float(part)
        except ValueError:
            continue
        if 0.5 <= value <= 1.0 and value not in out:
            out.append(value)
    return out if TODAY_FILL in out else [TODAY_FILL, *out]


def place(points: Sequence[Sequence[float]], card: Sequence[float]) -> tuple[float, float]:
    """A detected line's centre as (x, y) shares of the card box (0-1 inside the box)."""
    left, top, width, height = card
    xs, ys = [float(p[0]) for p in points], [float(p[1]) for p in points]
    return (round((sum(xs) / len(xs) - left) / width, 3), round((sum(ys) / len(ys) - top) / height, 3))


def inside_today(x: float, y: float) -> bool:
    return 0.0 <= x <= 1.0 and (NAME_BAND[0] <= y <= NAME_BAND[1] or LOWER_BAND[0] <= y <= LOWER_BAND[1])


def closest(lines: Sequence[str], names: Iterable[str], name_key) -> tuple[float, str | None, str | None]:
    """The read line closest to one of the names (ratio of their keys), and which."""
    best = (0.0, None, None)
    keys = [(n, name_key(n)) for n in names if name_key(n)]
    for line in lines:
        got = name_key(line)
        if not got:
            continue
        for name, want in keys:
            ratio = SequenceMatcher(None, got, want).ratio()
            if want in got:
                ratio = 1.0
            if ratio > best[0]:
                best = (round(ratio, 3), line, name)
    return best


def name_class(lines: Sequence[tuple[str, float, float]], names: set[str], name_agrees, name_key) -> dict[str, Any]:
    """Where the card's name was found on the whole-card read, and the miss class if today missed it."""
    exact = [(x, y) for text, x, y in lines if name_agrees(text, names)]
    if exact:
        x, y = min(exact, key=lambda p: p[1])
        return {"name_class": "IN_BAND" if inside_today(x, y) else "POSITION", "name_x": x, "name_y": y}
    if names and name_agrees(" | ".join(text for text, _, _ in lines), names):
        return {"name_class": "SPLIT_LINES", "name_x": None, "name_y": None}
    ratio, line, name = closest([text for text, _, _ in lines], names, name_key)
    if ratio >= CLOSE_RATIO:
        where = next(((x, y) for text, x, y in lines if text == line), (None, None))
        return {"name_class": "COMPARISON", "name_x": where[0], "name_y": where[1], "close_ratio": ratio,
                "close_line": line, "close_name": name}
    return {"name_class": "NOT_READ", "name_x": None, "name_y": None, "close_ratio": ratio}


def number_place(lines: Sequence[tuple[str, float, float]], want: str, reads_of, same_number, bare) -> dict[str, Any]:
    """Where the true number was found on the whole-card read (first line holding it)."""
    key = bare(want)
    for text, x, y in lines:
        if any(same_number(n, want) for n in reads_of(text)) or (len(key) >= 4 and key in bare(text)):
            return {"number_found": True, "number_x": x, "number_y": y, "number_inside_today": inside_today(x, y)}
    return {"number_found": False, "number_x": None, "number_y": None, "number_inside_today": None}


def game_bands(rows: Sequence[Mapping[str, Any]]) -> dict[str, tuple[float, float]]:
    """Per game, the band holding the names found exactly on the TUNING split (padded)."""
    ys: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        if r["split"] == "tuning" and r.get("name_class") in ("IN_BAND", "POSITION", "TODAY_OK") and r.get("name_y") is not None:
            ys[r.get("game") or "?"].append(float(r["name_y"]))
    return {g: (round(max(-0.05, min(v) - BAND_PAD), 3), round(min(1.08, max(v) + BAND_PAD), 3)) for g, v in ys.items() if v}


def fill_texts(reply: Mapping[str, Any], fill: float) -> dict[str, Any]:
    """texts_from_reply's rule for one fill: strip lines, then the lower cut's new lines; the name band."""
    reads = reply.get("reads") or {}
    strip, name, lower = (reads.get(f"{cut}@{fill}") or {} for cut in ("strip", "name", "lower"))
    strip_lines = [str(x) for x in strip.get("lines") or []]
    extra = [str(x) for x in lower.get("lines") or [] if str(x) not in strip_lines]
    return {"strip_text": " | ".join(strip_lines + extra), "name_text": " | ".join(name.get("lines") or []),
            "ms": round(sum(float((c or {}).get("ms") or 0) for c in (strip, name, lower)), 1)}


def split_rows(rows: Sequence[Mapping[str, Any]], split: str) -> list[Mapping[str, Any]]:
    return [r for r in rows if (r["photo_era"] == "current" if split == "current_size" else r["split"] == split)]


def right_wrong(rows: Sequence[Mapping[str, Any]], key: str) -> dict[str, int]:
    return {"right": sum(1 for r in rows if r[key] == "RIGHT"), "wrong": sum(1 for r in rows if r[key] == "WRONG")}


def summary(rows: Sequence[Mapping[str, Any]], fill_list: Sequence[float], sharp_cut: float | None) -> dict[str, Any]:
    out: dict[str, Any] = {"sharp_cut_whole_card": sharp_cut}
    for split in ("held_out", "tuning", "phone_test_20261207", "current_size"):
        chosen = split_rows(rows, split)
        misses = [r for r in chosen if r["name_class"] != "TODAY_OK"]
        dbs_sharp = [r for r in misses if r.get("game") in DBS_GAMES and r.get("sharp")]
        ms = {f: sorted(r["fill"][str(f)]["ms"] for r in chosen if r["fill"].get(str(f))) for f in fill_list}
        out[split] = {
            "scans": len(chosen),
            "name_misses_by_class": dict(Counter(r["name_class"] for r in misses)),
            "dbs_fw_sharp_misses_by_class": dict(Counter(f"{r['game']}:{r['name_class']}" for r in dbs_sharp)),
            "section_c_number_name": {"today": right_wrong(chosen, "c_today"),
                                      "plus_game_band": right_wrong(chosen, "c_band"),
                                      "plus_whole_card_upper_bound": right_wrong(chosen, "c_whole")},
            "numbers": {"found_on_whole_card": sum(1 for r in chosen if r["number_found"]),
                        "outside_today_cuts": sum(1 for r in chosen if r["number_found"] and not r["number_inside_today"])},
            "fills": {str(f): {**right_wrong([r for r in chosen if r["fill"].get(str(f))], f"c_fill_{f}"),
                               "ms_p50": ms[f][len(ms[f]) // 2] if ms[f] else None,
                               "rights_gained_over_today": sum(1 for r in chosen if r.get(f"c_fill_{f}") == "RIGHT"
                                                               and r.get(f"c_fill_{TODAY_FILL}") != "RIGHT"),
                               "rights_lost_from_today": sum(1 for r in chosen if r.get(f"c_fill_{TODAY_FILL}") == "RIGHT"
                                                             and r.get(f"c_fill_{f}") != "RIGHT")} for f in fill_list}}
    return out


def verdict(record: Mapping[str, Any], want: str, same_number) -> str:
    if not record.get("would_accept"):
        return "SILENT"
    return "RIGHT" if same_number(record.get("snapped_number"), want) else "WRONG"


async def run(limit: int = MAX_SCANS) -> dict[str, Any]:
    import base64  # noqa: PLC0415
    import secrets  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415

    import numpy as np  # noqa: PLC0415
    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
    import limits_replay  # noqa: PLC0415 - same folder: the blur cut
    import op_look  # noqa: PLC0415 - same folder: sharpness
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay  # noqa: PLC0415

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    service = recall_replay._reader_service()
    if service.engine() is None:
        raise SystemExit("The reader's own RapidOCR did not load.")
    whole_engine = RapidOCR(det_limit_side_len=WHOLE_DET_SIDE, det_limit_type="max",
                            intra_op_num_threads=service.THREADS, inter_op_num_threads=1)
    fill_list = fills()
    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    phone_from = datetime.fromisoformat(PHONE_TEST_FROM)
    failures: Counter = Counter()
    rows: list[dict[str, Any]] = []
    kept: dict[str, dict[str, Any]] = {}       # per scan, for the band route after the loop
    pool = await create_pool(settings, min_size=1, max_size=2, context="name_place", application_name="name-place")
    request_id = f"name-place:{uuid4()}"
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

        def reads_of(text: str) -> list[str]:
            return fr.restricted_numbers(text, prefixes)

        for run_id in sorted(truths)[:limit]:
            photo, truth = latest[run_id], truths[run_id]
            want = str(truth.get("truth_number") or "")
            try:
                blob = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
                b64 = base64.b64encode(blob).decode("ascii")
                image = service.decode(b64)
                card = service.card_box(image.size, TODAY_FILL)
                rgb = np.asarray(image.convert("RGB"))
                t0 = time.perf_counter()
                result, _ = whole_engine(rgb)
                ms_whole = round((time.perf_counter() - t0) * 1000, 1)
                lines = [(str(line[1]), *place(line[0], card)) for line in result or []]
                per_fill: dict[str, dict[str, Any]] = {}
                key = secrets.token_hex(24)
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    truth_names = next((v for k, v in (await fr._candidates(connection, [want])).items()
                                        if fr.bare(k) == fr.bare(want)), set()) if want else set()
                    for fill in fill_list:
                        body = {"image_b64": b64, "lane": "scan",
                                "cuts": [{"name": c, "fill": fill} for c in ("strip", "name", "lower")]}
                        status, reply = service.handle_read(body, key, key)
                        if status != 200:
                            raise RuntimeError(f"READER_{status}")
                        texts = fill_texts(reply, fill)
                        reads = reads_of(texts["strip_text"])
                        candidates = await fr._candidates(connection, reads) if reads else {}
                        per_fill[str(fill)] = {**texts, "candidates": candidates}
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 - measurement never stops
                failures[f"ERROR_{type(exc).__name__}"] += 1
                continue
            today = per_fill[str(TODAY_FILL)]

            def record(name_text: str, texts: Mapping[str, Any]) -> dict[str, Any]:
                return fr.shadow_record(strip_text=texts["strip_text"], name_text=name_text, prefixes=prefixes,
                                        candidates=texts["candidates"], paid_number=None, ms_ocr=None, ms_total=0.0)

            today_ok = bool(truth_names) and fr.name_agrees(f"{today['name_text']} | {today['strip_text']}", truth_names)
            found = name_class(lines, truth_names, fr.name_agrees, fr.name_key)
            if today_ok:
                found = {**found, "name_class": "TODAY_OK"}
            when = photo.get("kept_at")
            when = when if isinstance(when, datetime) else datetime.fromisoformat(str(when).replace("Z", "+00:00"))
            left, top, width, height = card
            row = {"run": run_id[:8], "game": truth.get("truth_system") or truth.get("truth_game"),
                   "split": "phone_test_20261207" if when >= phone_from else ("held_out" if recall_replay.held_out(run_id) else "tuning"),
                   "photo_era": "current" if max(image.size) >= CURRENT_MIN_LONG else "old",
                   "truth_number": want, "truth_names": sorted(truth_names)[:3],
                   "sharp_card": op_look.sharpness(rgb, (left, top, left + width, top + height)),
                   "ms_whole": ms_whole, **found,
                   **number_place(lines, want, reads_of, recall_replay.same_number, fr.bare),
                   "c_today": verdict(record(today["name_text"], today), want, recall_replay.same_number),
                   "c_whole": verdict(record(today["name_text"] + " | " + " | ".join(t for t, _, _ in lines), today),
                                      want, recall_replay.same_number),
                   "fill": {f: {"ms": v["ms"]} for f, v in per_fill.items()}}
            for f, texts in per_fill.items():
                row[f"c_fill_{float(f)}"] = verdict(record(texts["name_text"], texts), want, recall_replay.same_number)
            rows.append(row)
            kept[run_id[:8]] = {"lines": lines, "today": today, "want": want, "record": record}
        bands = game_bands(rows)
        for row in rows:
            k = kept[row["run"]]
            band = bands.get(row.get("game") or "?")
            extra = [t for t, x, y in k["lines"] if band and band[0] <= y <= band[1] and -0.05 <= x <= 1.05]
            row["c_band"] = verdict(k["record"](k["today"]["name_text"] + " | " + " | ".join(extra), k["today"]),
                                    k["want"], recall_replay.same_number)
        cut = limits_replay.best_cut([{**r, "name_ok": r["name_class"] == "TODAY_OK"} for r in rows if r["split"] == "tuning"],
                                     "sharp_card")
        sharp_cut = cut["cut"] if cut else None
        for row in rows:
            row["sharp"] = sharp_cut is None or (row["sharp_card"] is not None and row["sharp_card"] > sharp_cut)
    finally:
        await pool.close()
    dbs_list = [{k: r.get(k) for k in ("run", "game", "split", "photo_era", "sharp", "sharp_card", "name_class", "name_x",
                                       "name_y", "truth_names", "close_line", "close_ratio", "c_today", "c_band")}
                for r in rows if r.get("game") in DBS_GAMES and r["name_class"] != "TODAY_OK"]
    pikachu_list = [{k: r.get(k) for k in ("run", "game", "split", "truth_number", "number_x", "number_y")}
                    for r in rows if r["photo_era"] == "current" and r["number_found"] and not r["number_inside_today"]]
    ms_whole = sorted(r["ms_whole"] for r in rows)
    return {"mode": "NAME_PLACE", "scans": len(rows), "failures": dict(failures), "fills": fill_list,
            "game_bands_from_tuning": bands, "result": summary(rows, fill_list, sharp_cut),
            "dbs_fw_name_misses": dbs_list, "numbers_outside_cut_current": pikachu_list,
            "ms_whole_card_p50": ms_whole[len(ms_whole) // 2] if ms_whole else None,
            "seconds": round(time.perf_counter() - began, 1), "rows": [{k: v for k, v in r.items() if k != "fill"} for r in rows],
            "ok": bool(rows)}
