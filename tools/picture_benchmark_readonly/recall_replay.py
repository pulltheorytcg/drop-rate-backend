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
with the first 200 characters the number strip read. Writes
nothing; photos never leave the job.
"""
from __future__ import annotations

import base64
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
# Separate held-out groups, by when the photo was kept (UTC). Their scans are never in the main
# figures, the tuning set or the CI fixture: each is reported apart under "groups", whole (every
# scan held out). 7 Dec 2026: the owner's phone test on the test seller account, late morning.
TEST_GROUPS: tuple[tuple[str, str], ...] = (("phone_test_20261207", "2026-12-07T00:00:00+00:00"),)
# The free reader's production picture rule (free_number_reader.picture_verdict): the main path's
# headline counts its accepts, so the replay scores what the shadow does.
PRODUCTION_PICTURE = ("distinct_orb", 0.08, 0.50)
WRONG_ACCEPT_GATE = 0.02            # wrong accepts at most 2% of accepts (held-out)
TARGET_LADDER = (0.90, 0.95, 0.967)  # owner: 9 in 10, then 19 in 20, then 29 in 30 (Plan 25 "Target ladder")
STRIP_TEXT_SHOWN = 200             # card text only (number band), never a photo
MAX_MISSES_SHOWN = 150
FIXTURE_TEXT = 4000                 # reader text kept per scan in the CI fixture: all of it (the lower part comes last)

# 7 Dec 2026: answers are read through the audited platform-admin function, like the photos. Read as
# the founder's own connection, row-level security showed only the founder's runs: 4 of 106 answers.
ANSWERS_SQL = "select * from tcg.benchmark_kept_answers($1::uuid[])"


def answer_allowed(row: Mapping[str, Any]) -> bool:
    """The label policy (app.recognition_label_policy, the one place that decides it): our own answers
    only, never the excluded runs, never a search answer in another language than the card was read."""
    from app.recognition_label_policy import EXCLUDED_LABEL_RUN_IDS, training_allowed  # noqa: PLC0415
    if not row.get("truth_number") or str(row.get("run_id")) in EXCLUDED_LABEL_RUN_IDS:
        return False
    if not training_allowed(row.get("label_provenance"), row.get("outcome")):
        return False
    read = str(row.get("read_language") or "").strip().lower()
    card = str(row.get("truth_language") or "English").strip().lower()
    return not (row.get("outcome") == "CORRECTED_BY_SEARCH" and read and read != "unknown" and read != card)


def number_key(value: object) -> str:
    """A collector number compared loosely: case, spaces and zero padding on each part ignored
    (019/064 = 19/64, op05-007 = OP05-7)."""
    text = re.sub(r"[^0-9A-Z/-]", "", str(value or "").upper())
    return re.sub(r"(?<![A-Z0-9])0+(?=\d)|(?<=[/-])0+(?=\d)", "", text)


def held_out(run_id: object) -> bool:
    return int(hashlib.sha256(str(run_id).encode()).hexdigest(), 16) % HOLD_OUT_SHARE == 0


def group_of(kept_at: object, groups: Sequence[tuple[str, str]] = TEST_GROUPS) -> str | None:
    """The newest test group whose start is at or before the photo's kept time, else None (main set)."""
    from datetime import datetime  # noqa: PLC0415
    if kept_at is None:
        return None
    when = kept_at if isinstance(kept_at, datetime) else datetime.fromisoformat(str(kept_at).replace("Z", "+00:00"))
    chosen = None
    for name, start in sorted(groups, key=lambda g: g[1]):
        if when >= datetime.fromisoformat(start):
            chosen = name
    return chosen


def group_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Each test group whole: every scan in it is held out (none were ever used to choose a threshold)."""
    out: dict[str, Any] = {}
    for name in sorted({r["group"] for r in rows if r.get("group")}):
        chosen = [r for r in rows if r.get("group") == name]
        games: dict[str, list] = defaultdict(list)
        for r in chosen:
            games[r.get("game") or "?"].append(r)
        tally = _tally(chosen)
        out[name] = {**tally, "by_game": {g: _tally(v) for g, v in sorted(games.items())},
                     "coverage_line": f"{name}: free reader right first on {tally['accepted_right']} of "
                                      f"{tally['scans']} scans, {tally['wrong_accepts']} wrong; "
                                      f"answered {tally['accepted']}; number read right on {tally['number_read_right']}."}
    return out


def same_number(read: object, truth: object) -> bool:
    """The read is the seller's card's number. Replay 7 Dec 2026: the catalogue keeps some numbers
    without the set size ("58" for Base Set Pikachu 58/102), so "58/102" read is that card's number."""
    got, want = number_key(read), number_key(truth)
    if not got or not want:
        return False
    return got == want or ("/" not in want and "/" in got and got.split("/")[0] == want)


def judge(record: Mapping[str, Any], truth: Mapping[str, Any]) -> dict[str, Any]:
    """One scan: did the free reader accept, and was its number the seller's card's number?"""
    want = truth.get("truth_number")
    accepted = bool(record.get("would_accept"))
    snapped_right = same_number(record.get("snapped_number"), want)
    read_right = any(same_number(r, want) for r in (record.get("reads") or []))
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
    from app.free_number_reader import texts_from_reply  # noqa: PLC0415 - the production rule for every cut
    texts = texts_from_reply(reply)
    return texts["strip_text"], texts["name_text"], texts["ms_ocr"]


async def run(limit: int = MAX_SCANS) -> dict[str, Any]:
    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415

    import ceiling  # noqa: PLC0415 - same folder (overnight part 2, section A)
    import partial_number  # noqa: PLC0415 - same folder (branches 4 and 5)
    import strip_variants  # noqa: PLC0415 - same folder (section D)
    import picture_signal  # noqa: PLC0415 - same folder
    import version_art_replay  # noqa: PLC0415 - same folder (the art region)
    assert bench.statements_are_reads([ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL,
                                       picture_signal.REFS_SQL, picture_signal.NAME_REFS_SQL, ceiling.GALLERY_SQL,
                                       partial_number.PARTIAL_REFS_SQL])
    photo_vecs: dict[str, Any] = {}
    partial_diagnosis: list[dict[str, Any]] = []
    fixture_scans: list[dict[str, Any]] = []
    gallery_rows: list[dict] = []
    embedder = None
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    actor, settings, started = UUID(actor_text), get_settings(), time.perf_counter()
    service = _reader_service()
    failures: Counter = Counter()
    answer_counts: dict[str, int] = {}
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
        async with user_connection(pool, actor, request_id) as connection:   # the function audits itself
            answers = [dict(r) for r in await connection.fetch(ANSWERS_SQL, [UUID(o) for o in owners])]
        truths = {str(r["run_id"]): r for r in answers if answer_allowed(r) and str(r["run_id"]) in latest}
        answer_counts = {"answers_read": len(answers), "kept_photo_runs": len(latest),
                         "dropped_by_label_policy": sum(1 for r in answers if not answer_allowed(r))}
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            prefixes = await fr._prefixes(connection)
            games = sorted({str(t.get("truth_system")) for t in truths.values() if t.get("truth_system")})
            gallery_rows = [dict(r) for r in await connection.fetch(ceiling.GALLERY_SQL, games, ceiling.GALLERY_PER_GAME)]
        for run_id in sorted(k for k in latest if k in truths)[:limit]:
            photo, truth = latest[run_id], truths[run_id]
            try:
                data = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            began = time.perf_counter()
            name_text = strip_text = ""             # never a previous scan's text
            candidates: dict = {}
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
            group = group_of(photo.get("kept_at"))
            row = {**verdict, "held_out": held_out(run_id) and group is None, "group": group,
                   "game": truth.get("truth_system") or truth.get("truth_game"),
                   "name_ok": bool(record.get("would_accept")),
                   "number_right": same_number(record.get("snapped_number"), truth.get("truth_number")),
                   "run": run_id[:8], "truth_number": truth.get("truth_number")}
            if record.get("snapped_number"):
                # Step 2: the picture among the cards that carry the number read.
                try:
                    from PIL import Image  # noqa: PLC0415
                    forms = picture_signal.number_forms(record["snapped_number"], fr.fraction_variants)
                    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                        refs = [dict(r) for r in await connection.fetch(picture_signal.REFS_SQL, forms)]
                    pictures = await bench._fetch_pictures([r["image_url"] for r in refs[:picture_signal.MAX_REFERENCES]])
                    embedder = embedder or bench.Embedder()
                    with Image.open(io.BytesIO(data)) as raw:
                        card = bench.guide_card(raw.convert("RGB"), version_art_replay.GUIDE_FILL)
                    row.update(picture_signal.measure(card, refs, pictures, embedder, version_art_replay.art_crop, truth,
                                                      orb=(bench.orb_prepare, bench.orb_match)))
                except Exception as exc:  # noqa: BLE001 - the picture part never stops the replay
                    failures[f"PICTURE_ERROR_{type(exc).__name__}"] += 1
            elif picture_signal.candidate_names(name_text):
                # Step 5: no valid number, but a name: the picture among the cards with that name.
                try:
                    from PIL import Image  # noqa: PLC0415
                    names = picture_signal.candidate_names(name_text)
                    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                        refs = [dict(r) for r in await connection.fetch(picture_signal.NAME_REFS_SQL, names)]
                    if refs:
                        pictures = await bench._fetch_pictures([r["image_url"] for r in refs[:picture_signal.MAX_REFERENCES]])
                        embedder = embedder or bench.Embedder()
                        with Image.open(io.BytesIO(data)) as raw:
                            card = bench.guide_card(raw.convert("RGB"), version_art_replay.GUIDE_FILL)
                        measured = picture_signal.measure(card, refs, pictures, embedder, version_art_replay.art_crop, truth)
                        row.update({f"name_{k}": v for k, v in measured.items()})
                except Exception as exc:  # noqa: BLE001
                    failures[f"NAME_ROUTE_ERROR_{type(exc).__name__}"] += 1
            # Section A: what the reader read, and the photo's card embedding, for the ceiling table.
            row.update(strip_text=strip_text, name_text=name_text, truth_name=truth.get("truth_name"),
                       truth_picture=next(iter(u for u in (truth.get("truth_image_urls") or []) if u), None))
            try:
                from PIL import Image  # noqa: PLC0415
                embedder = embedder or bench.Embedder()
                with Image.open(io.BytesIO(data)) as raw:
                    photo_vecs[run_id] = embedder.embed(bench.guide_card(raw.convert("RGB"), version_art_replay.GUIDE_FILL))
            except Exception as exc:  # noqa: BLE001
                failures[f"CEILING_EMBED_ERROR_{type(exc).__name__}"] += 1
            row["run_full"] = run_id
            rule, margin, floor = PRODUCTION_PICTURE
            if not row["accepted"] and row.get("references") and picture_signal.picture_accepts(row, margin, floor, rule):
                right = bool(row.get("number_right")) and picture_signal.picture_right(row)
                row.update(accepted=True, right=right, wrong_accept=not right, cause=None, accepted_by="PICTURE")
                verdict = {**verdict, "accepted": True, "right": right, "wrong_accept": not right}
            if not row["accepted"]:
                # Branches 4 and 5 (part 2, section B): a partial number plus the name, or the picture.
                try:
                    partial = partial_number.extract(strip_text, prefixes, fr._prefix_fits)
                    if partial["codes"] or partial["digits"]:
                        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                            part_refs = [dict(r) for r in await connection.fetch(
                                partial_number.PARTIAL_REFS_SQL, sorted(partial["codes"]), sorted(partial["digits"]),
                                partial_number.CANDIDATE_LIMIT)]
                        b4, b4_reason = partial_number.branch4(part_refs, partial, f"{name_text} | {strip_text}",
                                                               fr.name_agrees)
                        if b4:
                            row.update(b4_number=b4, b4_right=same_number(b4, truth.get("truth_number")))
                        b5_reason = partial_number.gallery_reason(part_refs, partial)
                        partial_diagnosis.append({
                            "run": run_id[:8], "held_out": row["held_out"], "game": row.get("game"),
                            "truth": truth.get("truth_number"), "codes": sorted(partial["codes"]),
                            "digits": sorted(partial["digits"]), "candidates": len(part_refs),
                            "truth_in_candidates": any(same_number(r.get("card_number"), truth.get("truth_number"))
                                                       for r in part_refs),
                            "branch4": b4_reason, "branch5": b5_reason})
                    else:
                        partial_diagnosis.append({"run": run_id[:8], "held_out": row["held_out"], "game": row.get("game"),
                                                  "truth": truth.get("truth_number"), "branch4": "NO_PARTIAL",
                                                  "branch5": "NO_PARTIAL"})
                    if partial["codes"] or partial["digits"]:
                        refs5 = partial_number.gallery(part_refs, partial)
                        if refs5:
                            from PIL import Image  # noqa: PLC0415
                            pictures = await bench._fetch_pictures([r["image_url"] for r in refs5])
                            embedder = embedder or bench.Embedder()
                            with Image.open(io.BytesIO(data)) as raw:
                                card = bench.guide_card(raw.convert("RGB"), version_art_replay.GUIDE_FILL)
                            measured = picture_signal.measure(card, refs5, pictures, embedder, version_art_replay.art_crop,
                                                              truth, orb=(bench.orb_prepare, bench.orb_match))
                            row.update({f"p5_{k}": v for k, v in measured.items()})
                except Exception as exc:  # noqa: BLE001 - measurement never stops the replay
                    failures[f"PARTIAL_ERROR_{type(exc).__name__}"] += 1
            # Section D: the strip read four ways; a number is taken when two ways agree.
            try:
                texts = strip_variants.read_variants(service, data, fr.STRIP_FILL,
                                                     lambda raw: base64.b64encode(raw).decode("ascii"))
                way_reads = {name: fr.restricted_numbers(text, prefixes) for name, text in texts.items()}
                all_reads = list(dict.fromkeys(r for reads in way_reads.values() for r in reads))
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    way_candidates = await fr._candidates(connection, all_reads) if all_reads else {}
                snapped = {name: (fr.snap_number(reads, way_candidates)[0] if reads and way_candidates else None)
                           for name, reads in way_reads.items()}
                two = strip_variants.agreed(snapped, fr.bare)
                # Lead's proposal (7 Dec): on a scan the main path left silent, every number any way read is
                # a candidate, and the picture decides among ALL their cards under distinct + ORB.
                numbers = strip_variants.variant_numbers(snapped, fr.bare)
                if numbers and not row["accepted"]:
                    from PIL import Image  # noqa: PLC0415
                    refs, seen_urls = [], set()
                    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                        for number in numbers:
                            for ref in await connection.fetch(picture_signal.REFS_SQL,
                                                              picture_signal.number_forms(number, fr.fraction_variants)):
                                if ref["image_url"] not in seen_urls:
                                    seen_urls.add(ref["image_url"])
                                    refs.append(dict(ref))
                    refs = refs[:strip_variants.MAX_VARIANT_REFERENCES]
                    if refs:
                        pictures = await bench._fetch_pictures([r["image_url"] for r in refs])
                        embedder = embedder or bench.Embedder()
                        with Image.open(io.BytesIO(data)) as raw:
                            card = bench.guide_card(raw.convert("RGB"), version_art_replay.GUIDE_FILL)
                        measured = picture_signal.measure(card, refs, pictures, embedder, version_art_replay.art_crop,
                                                          truth, orb=(bench.orb_prepare, bench.orb_match))
                        row.update({f"vn_{k}": v for k, v in measured.items()}, vn_numbers=len(numbers))
                        # The live branch "variant + picture" (TCG_FREE_FIRST_VARIANT_PICTURE): the main
                        # path's headline counts its accepts at the production pair.
                        route = {k[3:]: v for k, v in row.items() if k.startswith("vn_")}
                        rule, margin, floor = PRODUCTION_PICTURE
                        if picture_signal.picture_accepts(route, margin, floor, rule):
                            right = picture_signal.picture_right(route)
                            row.update(accepted=True, right=right, wrong_accept=not right, cause=None,
                                       accepted_by="VARIANT_PICTURE")
                want = truth.get("truth_number")
                row.update(v_measured=True,
                           v_plain_right=same_number(snapped.get("strip"), want),
                           v_any_right=any(same_number(n, want) for n in snapped.values() if n),
                           v_agreed=two, v_agreed_right=bool(two) and same_number(two, want),
                           v_right_by_way={name: same_number(n, want) for name, n in snapped.items() if n})
            except Exception as exc:  # noqa: BLE001 - measurement never stops the replay
                failures[f"VARIANTS_ERROR_{type(exc).__name__}"] += 1
            rows.append(row)
            if group is not None:
                if not verdict["right"]:
                    misses.append({"run": run_id[:8], "group": group, "game": row["game"],
                                   "truth": truth.get("truth_number"), "snapped": record.get("snapped_number"),
                                   "reads": (record.get("reads") or [])[:3], "cause": verdict["cause"],
                                   "wrong_accept": verdict["wrong_accept"],
                                   "strip_text": str(record.get("strip_text") or "")[:STRIP_TEXT_SHOWN]})
                continue                           # a test group is never in the CI fixture
            # Section E1: the CI gate's frozen fixture. Card text and public card data only: what the
            # reader read, the library numbers and names near the read, the true number and the
            # decision. No photo, no run id, no owner.
            fixture_scans.append({
                "strip_text": strip_text[:FIXTURE_TEXT], "name_text": name_text[:FIXTURE_TEXT],
                "library": {str(k): sorted(str(n) for n in v) for k, v in (candidates or {}).items()},
                "truth_number": truth.get("truth_number"), "game": row.get("game"), "held_out": row["held_out"],
                "expected": {"accepted": bool(record.get("would_accept")), "snapped": record.get("snapped_number"),
                             "right": bool(record.get("would_accept")) and same_number(record.get("snapped_number"),
                                                                                         truth.get("truth_number"))}})
            if not verdict["right"]:
                # Every miss, with what the strip said: the cause of each silence is visible from one run.
                misses.append({"run": run_id[:8], "held_out": held_out(run_id), "game": rows[-1]["game"],
                               "truth": truth.get("truth_number"), "snapped": record.get("snapped_number"),
                               "reads": (record.get("reads") or [])[:3], "cause": verdict["cause"],
                               "wrong_accept": verdict["wrong_accept"],
                               "strip_text": str(record.get("strip_text") or "")[:STRIP_TEXT_SHOWN]})
    finally:
        await pool.close()
    # Test groups are reported apart; everything below (main figures, tuning, ceiling) is the main set.
    group_rows = [r for r in rows if r.get("group")]
    rows = [r for r in rows if not r.get("group")]
    groups = group_summary(group_rows)
    # Section A: the ceiling table.
    ceiling_table: dict[str, Any] = {}
    try:
        from PIL import Image  # noqa: PLC0415
        embedder = embedder or bench.Embedder()
        urls = sorted({g["image_url"] for g in gallery_rows} | {r["truth_picture"] for r in rows if r.get("truth_picture")})
        blobs = await bench._fetch_pictures(urls)
        vecs: dict[str, Any] = {}
        for url, blob in blobs.items():
            try:
                with Image.open(io.BytesIO(blob)) as raw:
                    vecs[url] = embedder.embed(raw.convert("RGB"))
            except Exception:  # noqa: BLE001
                continue
        gallery = [(g["system_code"], vecs[g["image_url"]]) for g in gallery_rows if g["image_url"] in vecs]
        for row in rows:
            row["signals"] = ceiling.signals(row, fr.name_agrees)
            photo, truth_vec = photo_vecs.get(row["run_full"]), vecs.get(row.get("truth_picture") or "")
            if photo is not None and truth_vec is not None:
                same_game = [v for game, v in gallery if game == row.get("game")]
                place = ceiling.rank(photo, truth_vec, same_game)
                nearest = max(gallery, key=lambda gv: float(photo @ gv[1]), default=None)
                row["signals"].update(P1=place == 1, P5=place <= 5, P20=place <= 20,
                                      G=nearest is not None and nearest[0] == row.get("game"))
        ceiling_table = {**ceiling.table(rows), "gallery_pictures": len(gallery),
                         "gallery_per_game": ceiling.GALLERY_PER_GAME}
    except Exception as exc:  # noqa: BLE001 - the table never stops the replay
        failures[f"CEILING_ERROR_{type(exc).__name__}"] += 1
    for row in rows:
        for key in ("strip_text", "name_text", "truth_picture", "run_full", "signals"):
            row.pop(key, None)
    # Branches 4 and 5: measured on scans the main path left silent; thresholds chosen on tuning only.
    held_rows, tuning_rows = [r for r in rows if r["held_out"]], [r for r in rows if not r["held_out"]]
    grid5 = lambda chosen: partial_number.route_grid(chosen, "p5_", picture_signal.picture_accepts,  # noqa: E731
                                                    picture_signal.picture_right, picture_signal.MARGINS,
                                                    picture_signal.FLOORS)
    tuning5, held5 = grid5(tuning_rows), grid5(held_rows)
    chosen5 = picture_signal.choose(tuning5, WRONG_ACCEPT_GATE)
    partial_branches = {
        "branch4_partial_number_name": {"held_out": partial_number.tally(held_rows, "b4"),
                                        "tuning": partial_number.tally(tuning_rows, "b4"),
                                        "all": partial_number.tally(rows, "b4")},
        "branch5_partial_number_picture": {"chosen_on_tuning": chosen5,
                                           "held_out_at_chosen": held5.get(chosen5) if chosen5 else None,
                                           "tuning_at_chosen": tuning5.get(chosen5) if chosen5 else None,
                                           "galleries_tried": sum(1 for r in rows if r.get("p5_references")),
                                           "tuning": tuning5, "held_out": held5},
        # Why each silent scan did or did not reach branches 4 and 5 (partial found, candidates, reason).
        "diagnosis": partial_diagnosis[:120]}
    tuning_grid = picture_signal.grid([r for r in rows if not r["held_out"]])
    held_grid = picture_signal.grid([r for r in rows if r["held_out"]])
    chosen = picture_signal.choose(tuning_grid, WRONG_ACCEPT_GATE)
    picture = {"chosen_on_tuning": chosen, "held_out_at_chosen": held_grid.get(chosen) if chosen else None,
               "held_out_name_only": held_grid["name_only"],
               "scans_with_valid_number": sum(1 for r in rows if r.get("references") is not None),
               "truth_among_references": sum(1 for r in rows if r.get("truth_among_references")),
               "truth_by_name_only": sum(1 for r in rows if r.get("truth_by_name")),
               "tuning": tuning_grid, "held_out": held_grid,
               # Step 2 redo: the rules side by side, with each one's held-out wrong picks.
               "rules": picture_signal.rule_report([r for r in rows if not r["held_out"]],
                                                   [r for r in rows if r["held_out"]], WRONG_ACCEPT_GATE)}
    at = picture["held_out_at_chosen"]
    held_scans = sum(1 for r in rows if r["held_out"])
    picture["coverage_line"] = (
        f"With the picture as second signal ({chosen}): answered {at['accepted']} of {held_scans} held-out scans, "
        f"{at['right']} right, {at['wrong']} wrong." if at else "Picture second signal: no threshold kept wrong answers under 2%.")
    tuning_all = picture_signal.combined_grid([r for r in rows if not r["held_out"]])
    held_all = picture_signal.combined_grid([r for r in rows if r["held_out"]])
    chosen_all = picture_signal.choose(tuning_all, WRONG_ACCEPT_GATE)
    at_all = held_all.get(chosen_all) if chosen_all else None
    with_name_route = {
        "chosen_on_tuning": chosen_all, "held_out_at_chosen": at_all,
        "scans_tried": sum(1 for r in rows if r.get("name_references") is not None),
        "coverage_line": (f"Name, picture and name+picture together ({chosen_all}): right first on {at_all['right']} "
                          f"of {sum(1 for r in rows if r['held_out'])} held-out scans "
                          f"({round(100 * (at_all['right_first_of_all'] or 0))}%), {at_all['wrong']} wrong."
                          if at_all else "Name+picture route: no threshold kept wrong answers under 2%."),
        "tuning": tuning_all, "held_out": held_all}
    ci_fixture = {"version": 1, "reader_rules": fr.SHADOW_VERSION, "prefixes": prefixes,
                  "baseline_right": sum(1 for s in fixture_scans if s["expected"]["right"]),
                  "scans": fixture_scans}
    strip_reads = strip_variants.summary(rows)
    # The proposal's result: added answers on silent scans, chosen on tuning, quoted held-out, plus the
    # production pair (distinct + ORB at margin 0.08 / floor 0.50).
    gridvn = lambda chosen: partial_number.route_grid(chosen, "vn_", picture_signal.picture_accepts,  # noqa: E731
                                                     picture_signal.picture_right, picture_signal.MARGINS,
                                                     picture_signal.FLOORS)
    tuning_vn, held_vn = gridvn([r for r in rows if not r["held_out"]]), gridvn([r for r in rows if r["held_out"]])
    chosen_vn = picture_signal.choose(tuning_vn, WRONG_ACCEPT_GATE)
    strip_reads["variant_numbers_by_picture"] = {
        "scans_tried": sum(1 for r in rows if r.get("vn_references")),
        "chosen_on_tuning": chosen_vn, "held_out_at_chosen": held_vn.get(chosen_vn) if chosen_vn else None,
        "tuning_at_chosen": tuning_vn.get(chosen_vn) if chosen_vn else None,
        "held_out_at_production_pair": held_vn.get("margin_0.08_floor_0.5"),
        "all_at_production_pair": gridvn(rows).get("margin_0.08_floor_0.5"),
        "tuning": tuning_vn, "held_out": held_vn}
    for row in rows:
        for key in ("v_measured", "v_plain_right", "v_any_right", "v_agreed", "v_agreed_right", "v_right_by_way"):
            row.pop(key, None)
    return {"mode": "RECALL_REPLAY", "strip_reads": strip_reads, "ci_fixture": ci_fixture, "partial_branches": partial_branches, "ceiling_table": ceiling_table, "picture_second_signal": picture, "with_name_route": with_name_route, "ok": True, "seconds": round(time.perf_counter() - started, 1),
            "reader_rules": fr.SHADOW_VERSION, "photos_with_answer": len(rows), "answers": answer_counts, "failures": dict(failures),
            **summarise(rows), "groups": groups, "misses": misses[:MAX_MISSES_SHOWN],
            "limits": "Read-only. Kept photos never leave the job. Answers through the label policy only."}
