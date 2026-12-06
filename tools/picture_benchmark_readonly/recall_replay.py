"""READ-ONLY recall replay of the free reader (Plan 25 recall plan, step 0, 6 Dec 2026).

One command answers "how many scans would our own free reader answer, and how many right?":
set TCG_BENCHMARK_MODE=RECALL_REPLAY on the picture benchmark job and run it.

The replay set is every kept scan photo whose seller gave an answer that passes the label policy
(Right taps and saved cards write a CONFIRMED_TOP answer; search answers count; never CardSight,
never automatic, never the excluded runs, never a wrong-language search answer). Each photo is
read in-process by the free reader service's own code (tools/ocr_reader: same cuts, same RapidOCR
build), then judged by the production rules in app.free_number_reader (valid number, snap, name
check). So a PR that changes those rules is measured by running this on its branch's image.

A fixed third of the scans (by a hash of the run id) is HELD OUT: quote that set, never the
tuning set, as the result. Precision gate: wrong accepts under 2% of accepts on the held-out set.

Printed: accepted, accepted-and-right, wrong accepts, number read right anywhere, silence by
cause, all per game and per split, plus a one-line coverage figure for the owner, and every miss
with the first 80 characters the number strip read. Writes
nothing; photos never leave the job.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import os
import re
import secrets
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

MAX_SCANS = 600
HOLD_OUT_SHARE = 3                 # one scan in three is held out
WRONG_ACCEPT_GATE = 0.02            # wrong accepts at most 2% of accepts (held-out)
TARGET_LADDER = (0.90, 0.95, 0.967)  # owner: 9 in 10, then 19 in 20, then 29 in 30 (Plan 25 "Target ladder")
STRIP_TEXT_SHOWN = 80              # card text only (number band), never a photo
MAX_MISSES_SHOWN = 150

TRUTH_SQL = """
select a.run_id, a.outcome, a.label_provenance, cp.card_number as truth_number, cp.name as truth_name,
       cp.game as truth_game, cp.language as truth_language, pr.system_code as truth_system
from (select distinct on (f.run_id) f.run_id, f.selected_catalogue_id, f.outcome, f.label_provenance
      from tcg.recognition_feedback f
      where f.run_id = any($1::uuid[])
      order by f.run_id, f.created_at desc, f.id desc) a
join tcg.catalogue_products cp on cp.id = a.selected_catalogue_id
left join tcg.catalogue_product_profiles pr on pr.catalogue_id = cp.id
where a.selected_catalogue_id is not null and {label_filter}
"""


def number_key(value: object) -> str:
    """A collector number compared loosely: case, spaces and zero padding on each part ignored
    (019/064 = 19/64, op05-007 = OP05-7)."""
    text = re.sub(r"[^0-9A-Z/-]", "", str(value or "").upper())
    return re.sub(r"(?<![A-Z0-9])0+(?=\d)|(?<=[/-])0+(?=\d)", "", text)


def held_out(run_id: object) -> bool:
    return int(hashlib.sha256(str(run_id).encode()).hexdigest(), 16) % HOLD_OUT_SHARE == 0


def judge(record: Mapping[str, Any], truth: Mapping[str, Any]) -> dict[str, Any]:
    """One scan: did the free reader accept, and was its number the seller's card's number?"""
    want = number_key(truth.get("truth_number"))
    accepted = bool(record.get("would_accept"))
    snapped_right = bool(want) and number_key(record.get("snapped_number")) == want
    read_right = bool(want) and any(number_key(r) == want for r in (record.get("reads") or []))
    return {"accepted": accepted, "right": accepted and snapped_right,
            "wrong_accept": accepted and not snapped_right,
            "number_read_right": read_right or snapped_right,
            "cause": None if accepted else (record.get("silence_cause") or "UNKNOWN")}


def _tally(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    accepted = sum(r["accepted"] for r in rows)
    wrong = sum(r["wrong_accept"] for r in rows)
    right = sum(r["right"] for r in rows)
    return {"scans": len(rows), "accepted": accepted, "accepted_right": right,
            # Owner, 6 Dec: the headline is right first out of ALL scans, with no paid call (target 90%, 95%...).
            "right_first_of_all": round(right / len(rows), 3) if rows else None,
            "wrong_accepts": wrong,
            "wrong_accept_rate": round(wrong / accepted, 3) if accepted else None,
            "number_read_right": sum(r["number_read_right"] for r in rows),
            "silence": dict(Counter(r["cause"] for r in rows if r["cause"]).most_common())}


def summarise(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for split, chosen in (("held_out", [r for r in rows if r["held_out"]]),
                          ("tuning", [r for r in rows if not r["held_out"]]),
                          ("all", list(rows))):
        games: dict[str, list] = defaultdict(list)
        for r in chosen:
            games[r.get("game") or "?"].append(r)
        out[split] = {**_tally(chosen), "by_game": {g: _tally(v) for g, v in sorted(games.items())}}
    held = out["held_out"]
    rate = held["wrong_accept_rate"]
    out["gate_ok"] = rate is None or rate <= WRONG_ACCEPT_GATE
    out["headline"] = {"right_first_of_all_held_out": held["right_first_of_all"],
                       "right": held["accepted_right"], "of": held["scans"], "wrong": held["wrong_accepts"],
                       "target_ladder": TARGET_LADDER}
    out["coverage_line"] = (
        f"Free reader right first on {held['accepted_right']} of {held['scans']} held-out scans "
        f"({round(100 * held['accepted_right'] / held['scans']) if held['scans'] else 0}%; target 90%), "
        f"{held['wrong_accepts']} wrong; answered {held['accepted']}; "
        f"number read right on {held['number_read_right']}.")
    return out


def _reader_service():
    path = Path(__file__).resolve().parents[1] / "ocr_reader" / "ocr_reader_service.py"
    spec = importlib.util.spec_from_file_location("ocr_reader_service", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_in_process(service: Any, data: bytes, body_for) -> tuple[str, str, float | None]:
    """The free reader service's own read of these bytes: (strip text, name text, strip ms)."""
    key = secrets.token_hex(24)                 # a throwaway key: the same checks, no network
    status, reply = service.handle_read(body_for(data), key, key)
    if status != 200:
        raise RuntimeError(f"READER_{status}_{reply.get('error')}")
    from app.free_number_reader import STRIP_FILL  # noqa: PLC0415
    reads = reply.get("reads") or {}
    strip, name = reads.get(f"strip@{STRIP_FILL}") or {}, reads.get(f"name@{STRIP_FILL}") or {}
    return " | ".join(strip.get("lines") or []), " | ".join(name.get("lines") or []), strip.get("ms")


async def run(limit: int = MAX_SCANS) -> dict[str, Any]:
    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.recognition_label_policy import training_label_sql  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415

    truth_sql = TRUTH_SQL.replace("{label_filter}", training_label_sql("a", run_column="a.run_id"))
    assert bench.statements_are_reads([truth_sql, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    actor, settings, started = UUID(actor_text), get_settings(), time.perf_counter()
    service = _reader_service()
    failures: Counter = Counter()
    rows: list[dict[str, Any]] = []
    misses: list[dict[str, Any]] = []
    pool = await create_pool(settings, min_size=1, max_size=2, context="recall_replay",
                             application_name="recall-replay")
    request_id = f"recall-replay:{uuid4()}"
    try:
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            own = {str(r["owner_id"]) for r in await connection.fetch(bench.READ_SQL["own_owners"], actor)}
        owners = sorted(allowed_owner_ids(own, settings))
        async with user_connection(pool, actor, request_id) as connection:   # the function audits itself
            photos = [dict(r) for r in await connection.fetch(bench.READ_SQL["photos"], [UUID(o) for o in owners])]
        latest: dict[str, dict] = {}
        for photo in photos:                       # one photo per scan: the latest kept
            run_id = str(photo.get("run_id") or "")
            if run_id and (run_id not in latest or str(photo.get("kept_at")) > str(latest[run_id].get("kept_at"))):
                latest[run_id] = photo
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            truths = {str(r["run_id"]): dict(r) for r in
                      await connection.fetch(truth_sql, [UUID(k) for k in latest])}
            prefixes = await fr._prefixes(connection)
        for run_id in sorted(k for k in latest if k in truths)[:limit]:
            photo, truth = latest[run_id], truths[run_id]
            try:
                data = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            began = time.perf_counter()
            try:
                strip_text, name_text, ms_ocr = read_in_process(service, data, fr.read_request_body)
                reads = fr.restricted_numbers(strip_text, prefixes)
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    candidates = await fr._candidates(connection, reads)
                record = fr.shadow_record(strip_text=strip_text, name_text=name_text, prefixes=prefixes,
                                          candidates=candidates, paid_number=None, ms_ocr=ms_ocr,
                                          ms_total=(time.perf_counter() - began) * 1000)
            except Exception as exc:  # noqa: BLE001 - one bad photo must not stop the run
                failures[f"ERROR_{type(exc).__name__}"] += 1
                record = {"would_accept": False, "silence_cause": "READER_ERROR", "reads": []}
            verdict = judge(record, truth)
            rows.append({**verdict, "held_out": held_out(run_id),
                         "game": truth.get("truth_system") or truth.get("truth_game")})
            if not verdict["right"]:
                # Every miss, with what the strip said: the cause of each silence is visible from one run.
                misses.append({"run": run_id[:8], "held_out": held_out(run_id), "game": rows[-1]["game"],
                               "truth": truth.get("truth_number"), "snapped": record.get("snapped_number"),
                               "reads": (record.get("reads") or [])[:3], "cause": verdict["cause"],
                               "wrong_accept": verdict["wrong_accept"],
                               "strip_text": str(record.get("strip_text") or "")[:STRIP_TEXT_SHOWN]})
    finally:
        await pool.close()
    return {"mode": "RECALL_REPLAY", "ok": True, "seconds": round(time.perf_counter() - started, 1),
            "reader_rules": fr.SHADOW_VERSION, "photos_with_answer": len(rows), "failures": dict(failures),
            **summarise(rows), "misses": misses[:MAX_MISSES_SHOWN],
            "limits": "Read-only. Kept photos never leave the job. Answers through the label policy only."}
