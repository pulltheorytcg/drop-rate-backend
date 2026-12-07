"""What limits the free reader beyond blur (7 Dec 2026, read-only; Fable S2 and S3).

S2, digit confusion on sharp photos (Mega Zygarde 046/080, Terapagos 136/187): a Pokemon fraction read is
looked up only in its exact forms (free_number_reader._candidates), so a misread numerator that is not a
real number stays NOT_VALID_NUMBER, and one that is another card's number is held by the name check. The
measured rule: for a fraction read that does not validate, try every one-digit neighbour of its numerator
with the same set total; accept only when EXACTLY ONE neighbour exists AND the printed name agrees with it
(the existing second signal). Reported against the truth on every answered kept scan, per split.

S3, names (38 of 95 read): per scan, whether the name band's text agrees with the true card's names, the
name band's sharpness (variance of the Laplacian at 1000 px, as CAPTURE_MEASURES), the script read
(Latin, Japanese, Korean...) and the truth's language; then whether name misses are blur-limited (the best
sharpness threshold, as in CAPTURE_MEASURES) or limited by something else (language or script mismatch,
no text read). Nothing is written anywhere.
"""
from __future__ import annotations

import os
import re
import time
from collections import Counter, defaultdict
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

MAX_SCANS = 600
CURRENT_MIN_LONG = 2300
PHONE_TEST_FROM = "2026-12-07T00:00:00+00:00"


def numerator_neighbours(read: str) -> list[str]:
    """Every fraction whose numerator differs from the read's in exactly one digit, same set total."""
    found = re.fullmatch(r"(\d+)/(\d+)", str(read or ""))
    if not found:
        return []
    left, total = found.groups()
    out = []
    for at, digit in enumerate(left):
        for other in "0123456789":
            if other != digit:
                out.append(f"{left[:at]}{other}{left[at + 1:]}/{total}")
    return out


def neighbour_decision(reads: Sequence[str], valid: Mapping[str, set[str]], name_text: str, name_agrees, bare) -> dict[str, Any]:
    """The S2 rule on one scan's fraction reads that did not validate: the single existing neighbour whose
    name is printed, or why not."""
    existing, tried = {}, False
    for read in reads:
        if "/" not in read or any(bare(read) == bare(number) for number in valid):
            continue
        tried = True
        for neighbour in numerator_neighbours(read):
            for number, names in valid.items():
                if bare(number) == bare(neighbour):
                    existing[bare(number)] = (number, names)
    if not existing:
        return {"tried": tried, "neighbours": 0, "number": None, "why": "NO_NEIGHBOUR"}
    if len(existing) > 1:
        return {"tried": True, "neighbours": len(existing), "number": None, "why": "SEVERAL"}
    number, names = next(iter(existing.values()))
    if not name_agrees(name_text, names):
        return {"tried": True, "neighbours": 1, "number": None, "why": "NAME_DISAGREES"}
    return {"tried": True, "neighbours": 1, "number": number, "why": "ACCEPTED"}


def best_cut(rows: Sequence[Mapping[str, Any]], measure: str) -> dict[str, Any] | None:
    """The sharpness at or below which name misses are best separated from name reads (Youden)."""
    values = [(r[measure], not r["name_ok"]) for r in rows if r.get(measure) is not None]
    misses, reads = sum(1 for _, m in values if m), sum(1 for _, m in values if not m)
    if not misses or not reads:
        return None
    best = None
    for cut in sorted({v for v, _ in values}):
        caught = sum(1 for v, m in values if m and v <= cut)
        also = sum(1 for v, m in values if not m and v <= cut)
        score = caught / misses - also / reads
        if best is None or score > best["j"]:
            best = {"cut": cut, "misses_explained": caught, "of_misses": misses, "reads_also_flagged": also,
                    "of_reads": reads, "j": round(score, 3)}
    return best


def summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for split in ("held_out", "tuning", "phone_test_20261207", "current_size"):
        chosen = [r for r in rows if (r["photo_era"] == "current" if split == "current_size" else r["split"] == split)]
        digit = [r for r in chosen if r["neighbour"]["tried"]]
        games: dict[str, list] = defaultdict(list)
        for r in chosen:
            games[r.get("game") or "?"].append(r)
        name_misses = [r for r in chosen if not r["name_ok"]]
        out[split] = {
            "scans": len(chosen),
            "s2_digit": {"fraction_reads_not_valid": len(digit),
                         "outcome": dict(Counter(r["neighbour"]["why"] for r in digit)),
                         "accepted_right": sum(1 for r in digit if r["neighbour"]["number"] and r["neighbour_right"]),
                         "accepted_wrong": sum(1 for r in digit if r["neighbour"]["number"] and not r["neighbour_right"]),
                         "new_rights_over_today": sum(1 for r in digit if r["neighbour"]["number"] and r["neighbour_right"]
                                                      and not r["today_right"])},
            "s3_names": {"name_read_ok": sum(1 for r in chosen if r["name_ok"]),
                         "miss_reasons": dict(Counter(r["name_reason"] for r in name_misses)),
                         "blur_cut_name_band": best_cut(chosen, "sharp_name"),
                         "by_game": {g: {"scans": len(v), "name_ok": sum(1 for r in v if r["name_ok"])}
                                     for g, v in sorted(games.items())}}}
    return out


def name_reason(name_text: str, truth_language: str | None, script: str | None) -> str:
    """Why a name was not matched, from what was read (not blur; blur is measured apart)."""
    if not str(name_text or "").strip(" |"):
        return "NO_TEXT_READ"
    language = str(truth_language or "English").lower()
    if language in ("japanese", "korean", "chinese") and script in (None, "LATIN"):
        return "ASIAN_CARD_LATIN_READ"
    if language == "english" and script not in (None, "LATIN"):
        return "SCRIPT_MISMATCH"
    return "TEXT_READ_NOT_MATCHING"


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
    import op_look  # noqa: PLC0415 - same folder: sharpness
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import recall_replay  # noqa: PLC0415

    assert bench.statements_are_reads([recall_replay.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    service = recall_replay._reader_service()
    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    phone_from = datetime.fromisoformat(PHONE_TEST_FROM)
    failures: Counter = Counter()
    rows: list[dict[str, Any]] = []
    pool = await create_pool(settings, min_size=1, max_size=2, context="limits_replay", application_name="limits-replay")
    request_id = f"limits-replay:{uuid4()}"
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
                strip_text, name_text, _ = recall_replay.read_in_process(service, blob, fr.read_request_body)
                reads = fr.restricted_numbers(strip_text, prefixes)
                # Today's lookups, plus every one-digit numerator neighbour of each fraction read (and the
                # truth, for the name check), looked up in all their stored forms.
                extra = [n for r in reads for n in numerator_neighbours(r)] + ([want] if "/" in want else [])
                forms = list(dict.fromkeys(v for n in extra for v in fr.fraction_variants(n)))
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    today = await fr._candidates(connection, reads) if reads else {}
                    wide = {k: set(v) for k, v in today.items()}
                    for row in (await connection.fetch(fr.FRACTION_SQL, forms) if forms else []):
                        wide.setdefault(row["card_number"], set()).add(str(row["name"] or ""))
                    if "/" not in want:
                        for k, v in (await fr._candidates(connection, [want])).items():
                            wide.setdefault(k, set()).update(v)
                record = fr.shadow_record(strip_text=strip_text, name_text=name_text, prefixes=prefixes, candidates=today,
                                          paid_number=None, ms_ocr=None, ms_total=0.0)
                decision = neighbour_decision(reads, {k: v for k, v in wide.items()}, f"{name_text} | {strip_text}",
                                              fr.name_agrees, fr.bare)
                truth_names = next((v for k, v in wide.items() if fr.bare(k) == fr.bare(want)), set())
                left, top, card_w, card_h = service.card_box(image.size, fr.STRIP_FILL)
                name_box = (left, top + card_h * service.NAME_BAND[0], left + card_w, top + card_h * service.NAME_BAND[1])
                rgb = np.asarray(image.convert("RGB"))
                name_ok = fr.name_agrees(name_text, truth_names) if truth_names else False
                script = fr.name_script(name_text)
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            except Exception as exc:  # noqa: BLE001 - measurement never stops
                failures[f"ERROR_{type(exc).__name__}"] += 1
                continue
            kept = photo.get("kept_at")
            when = kept if isinstance(kept, datetime) else datetime.fromisoformat(str(kept).replace("Z", "+00:00"))
            rows.append({"run": run_id[:8], "game": truth.get("truth_system") or truth.get("truth_game"),
                         "split": "phone_test_20261207" if when >= phone_from else
                         ("held_out" if recall_replay.held_out(run_id) else "tuning"),
                         "photo_era": "current" if max(image.size) >= CURRENT_MIN_LONG else "old",
                         "today_right": bool(record.get("would_accept")) and recall_replay.same_number(record.get("snapped_number"), want),
                         "neighbour": decision,
                         "neighbour_right": bool(decision["number"]) and recall_replay.same_number(decision["number"], want),
                         "name_ok": name_ok, "name_script": script,
                         "name_reason": None if name_ok else name_reason(name_text, truth.get("truth_language"), script),
                         "sharp_name": op_look.sharpness(rgb, name_box)})
    finally:
        await pool.close()
    return {"mode": "LIMITS_REPLAY", "scans": len(rows), "failures": dict(failures), "result": summary(rows),
            "rows": rows, "seconds": round(time.perf_counter() - began, 1), "ok": bool(rows)}
