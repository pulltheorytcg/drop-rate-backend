"""Section C on replay, with the early path (Fable, 8 Dec 2026: the early sheet's switch-on gate). Read-only.

On every tier-A kept scan (the bench's rule: seller confirmations of our own suggestions, never CardSight-assisted,
never the 8 Dec 13:03-13:15 confirmations, never the five printing-unknown cards), the production free read runs in
process, then today's live branches exactly as the bench rebuilds them (number + name, else number + picture at the
production rule), then the REAL app.free_first.early_card against the card library. Scored per section C split
(held-out / tuning) and in total:

    shown            the early sheet would appear (an accepted card that early_card could name)
    right / wrong    its card (number and name) against the seller's card
    printing_in_tiles  the seller's printing is among the version tiles (nothing is preselected)
    tiles            how many version tiles it shows (p50 / max), and how often more than one
    by_branch        the same, split by the branch that accepted (NAME / PICTURE)

The gate (section C): held-out 0 wrong. Totals only; the bench's locked test scans are never listed, and only
bench-dev scans are listed when wrong. Writes nothing.
"""
from __future__ import annotations

import os
import time
from collections import Counter
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4


def miss_reason(all_rows: Sequence[Mapping[str, Any]], tile_ids: set, ids: set, urls: set, name_ok, cap: int) -> str:
    """Why the seller's printing is not among the early tiles (Fable, 8 Dec): from every library row of the number."""
    if not ids and not urls:
        return "truth_printing_unknown"
    theirs = [r for r in all_rows if str(r.get("provider_id")) in ids or str(r.get("image_url")) in urls]
    if not theirs:
        return "not_in_library_for_number"
    if not any(name_ok(r) for r in theirs):
        return "filtered_by_name"
    first_of_art = {}
    for r in sorted(all_rows, key=lambda r: (str(r.get("image_url")), str(r.get("provider_id")))):
        first_of_art.setdefault(str(r.get("image_url")), r)
    if all(first_of_art.get(str(r.get("image_url"))) is not r for r in theirs):
        return "shared_art_collapsed"
    return "over_tile_limit" if len(tile_ids) >= cap else "other"


def score(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    shown = [r for r in rows if r["shown"]]
    tiles = sorted(r["tiles"] for r in shown)
    return {"scans": len(rows), "shown": len(shown), "right": sum(1 for r in shown if r["right"]),
            "wrong": sum(1 for r in shown if not r["right"]),
            "printing_in_tiles": sum(1 for r in shown if r["printing_in_tiles"]),
            "tiles_p50": tiles[len(tiles) // 2] if tiles else None, "tiles_max": max(tiles) if tiles else None,
            "more_than_one_tile": sum(1 for t in tiles if t > 1),
            # one tap on the right tile (his printing is a tile) vs needs "Mine isn't here"
            "one_tap_right_printing": sum(1 for r in shown if r["right"] and r["printing_in_tiles"]),
            "only_one_tile_and_right": sum(1 for r in shown if r["right"] and r["printing_in_tiles"] and r["tiles"] == 1),
            "needs_not_here": sum(1 for r in shown if r["right"] and not r["printing_in_tiles"]),
            "why_not_in_tiles": dict(Counter(r["miss_reason"] for r in shown if r.get("miss_reason")))}


def summarise(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out = {"all": score(rows), "held_out": score([r for r in rows if r["held_out"]]),
           "tuning": score([r for r in rows if not r["held_out"]])}
    out["by_branch"] = {b: score([r for r in rows if r.get("by") == b]) for b in sorted({r.get("by") or "-" for r in rows if r["shown"]})}
    out["gate"] = {"rule": "section C: held-out 0 wrong", "passes": out["held_out"]["wrong"] == 0}
    return out


async def run(limit: int = 1000) -> dict[str, Any]:
    from app import free_first, free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay as rr  # noqa: PLC0415 - same folder
    import picture_signal  # noqa: PLC0415 - same folder
    import scan_bench as sb  # noqa: PLC0415 - same folder: the tier-A rule and the frozen sides
    import version_art_replay  # noqa: PLC0415 - same folder
    assert bench.statements_are_reads([rr.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, picture_signal.REFS_SQL,
                                       sb.DETAILS_SQL, free_first.EARLY_PRINTINGS_SQL, free_first.ALL_LIBRARY_PRINTINGS_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    service = rr._reader_service()
    frozen = {}
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), sb.SPLITS_FILE)
    if os.path.exists(path):
        import json  # noqa: PLC0415
        with open(path, encoding="utf-8") as handle:
            frozen = json.load(handle).get("sides") or {}
    rows: list[dict[str, Any]] = []
    wrong_dev: list[dict[str, Any]] = []
    failures, exclusions = Counter(), Counter()
    embedder = None
    pool = await create_pool(settings, min_size=1, max_size=2, context="early_sheet_replay",
                             application_name="early-sheet-replay")
    request_id = f"early-sheet-replay:{uuid4()}"
    try:
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            own = {str(r["owner_id"]) for r in await connection.fetch(bench.READ_SQL["own_owners"], actor)}
        owners = [UUID(o) for o in sorted(allowed_owner_ids(own, settings))]
        async with user_connection(pool, actor, request_id) as connection:   # the functions audit themselves
            photos = [dict(r) for r in await connection.fetch(bench.READ_SQL["photos"], owners)]
            answers = [dict(r) for r in await connection.fetch(rr.ANSWERS_SQL, owners)]
            details = [dict(r) for r in await connection.fetch(sb.DETAILS_SQL, owners)]
        feedback, _paid_ms, _paid = sb.split_details(details)
        latest: dict[str, dict] = {}
        for photo in photos:
            run_id = str(photo.get("run_id") or "")
            if run_id and (run_id not in latest or str(photo.get("kept_at")) > str(latest[run_id].get("kept_at"))):
                latest[run_id] = photo
        truths = {}
        for answer in answers:
            run_id = str(answer["run_id"])
            if run_id not in latest:
                continue
            why = sb.tier_a_reason(answer, feedback.get(run_id), rr.answer_allowed(answer))
            if why:
                exclusions[why] += 1
            else:
                truths[run_id] = answer
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            prefixes = await fr._prefixes(connection)
        for run_id in sorted(truths)[:limit]:
            photo, truth = latest[run_id], truths[run_id]
            try:
                data = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            early = None
            try:
                strip_text, name_text, _ = rr.read_in_process(service, data, fr.read_request_body)
                reads = fr.restricted_numbers(strip_text, prefixes)
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    candidates = await fr._candidates(connection, reads) if reads else {}
                record = fr.shadow_record(strip_text=strip_text, name_text=name_text, prefixes=prefixes,
                                          candidates=candidates, paid_number=None, ms_ocr=None, ms_total=0.0)
                if record.get("would_accept"):
                    record["accepted_by"] = "NAME"
                elif record.get("snapped_number"):
                    # Today's number + picture branch, at the production rule (as the bench rebuilds it).
                    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                        refs = [dict(r) for r in await connection.fetch(
                            picture_signal.REFS_SQL, picture_signal.number_forms(record["snapped_number"], fr.fraction_variants))]
                    if refs:
                        from PIL import Image  # noqa: PLC0415
                        import io  # noqa: PLC0415
                        pictures = await bench._fetch_pictures([r["image_url"] for r in refs[:picture_signal.MAX_REFERENCES]])
                        with Image.open(io.BytesIO(data)) as raw:
                            card = bench.guide_card(raw.convert("RGB"), version_art_replay.GUIDE_FILL)
                        embedder = embedder or bench.Embedder()
                        measured = picture_signal.measure(card, refs[:picture_signal.MAX_REFERENCES], pictures, embedder,
                                                          version_art_replay.art_crop, truth, orb=(bench.orb_prepare, bench.orb_match))
                        rule, margin, floor = rr.PRODUCTION_PICTURE
                        if picture_signal.picture_accepts(measured, margin, floor, rule) and measured.get("pick_name"):
                            record.update(would_accept=True, accepted_by="PICTURE",
                                          snapped_number=measured.get("pick_number") or record["snapped_number"],
                                          picture_pick={"name": measured.get("pick_name"),
                                                        "card_number": measured.get("pick_number")})
                if record.get("would_accept"):
                    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                        early = await free_first.early_card(connection, record)     # the production function
            except Exception as exc:  # noqa: BLE001 - one bad photo never stops the replay
                failures[f"ERROR_{type(exc).__name__}"] += 1
            ids = {str(p) for p in truth.get("truth_provider_ids") or [] if p}
            urls = {str(u) for u in truth.get("truth_image_urls") or [] if u}
            tiles = (early or {}).get("printings") or []
            right = bool(early) and rr.same_number(early["card"]["number"], truth.get("truth_number")) \
                and sb.names_match(early["card"]["name"], truth.get("truth_name")) is not False
            reason = None
            if early is not None and right and not any(str(t.get("provider_id")) in ids or str(t.get("image_url")) in urls
                                                       for t in tiles):
                try:
                    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                        every = [dict(r) for r in await connection.fetch(free_first.ALL_LIBRARY_PRINTINGS_SQL,
                                                                         fr.number_forms(early["card"]["number"]))]
                    mine = fr.name_key(early["card"]["name"])
                    reason = miss_reason(every, {str(t.get("provider_id")) for t in tiles}, ids, urls,
                                         lambda r: bool(fr.name_key(r.get("name"))) and (fr.name_key(r.get("name")) == mine
                                                   or mine in fr.name_key(r.get("name")) or fr.name_key(r.get("name")) in mine),
                                         free_first.EARLY_MAX_PRINTINGS)
                except Exception as exc:  # noqa: BLE001
                    reason = f"not_classified_{type(exc).__name__}"
            row = {"held_out": rr.held_out(run_id), "shown": early is not None, "right": right, "miss_reason": reason,
                   "by": (early or {}).get("by"), "tiles": len(tiles),
                   "printing_in_tiles": any(str(t.get("provider_id")) in ids or str(t.get("image_url")) in urls for t in tiles),
                   "game": truth.get("truth_system")}
            rows.append(row)
            side = frozen.get(sb.hashed_key(sb.card_key(truth)), "")
            if early is not None and not right and str(side).startswith("dev"):
                wrong_dev.append({"run": run_id[:8], "game": row["game"], "by": row["by"],
                                  "shown": early["card"], "truth": {"number": truth.get("truth_number"),
                                                                    "name": truth.get("truth_name")}})
    finally:
        await pool.close()
    return {"mode": "EARLY_SHEET_REPLAY", "truth": {"tier_a_scans": len(rows), "excluded": dict(exclusions),
                                                     "photo_failures": dict(failures)},
            "summary": summarise(rows),
            "by_game": {g: score([r for r in rows if r["game"] == g]) for g in sorted({str(r["game"]) for r in rows})},
            "wrong_on_bench_dev": wrong_dev, "seconds": round(time.perf_counter() - began, 1), "ok": bool(rows)}
