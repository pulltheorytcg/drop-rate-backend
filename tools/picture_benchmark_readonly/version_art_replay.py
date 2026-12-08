"""READ-ONLY replay: can the picture choose the right VERSION of a card number? (Plan 25 (f), 6 Dec 2026)

Test-account phone tests on 6 Dec: 7 of 12 "Wrong" taps were the right card in the wrong version
(base, parallel, reprint, foil). The order came from the reader's description, which was right on
4 Dec and wrong on 6 Dec. This replay measures, on kept scan photos whose seller answer is one of
several printings of the same number, how often each way picks the seller's version first:

  current   the version the scan put first (stored rank)
  whole     DINOv2 ViT-S/14 on the whole card vs each version's reference picture
  art       the same, on the art region only (the part that differs between versions)
  orb       ORB feature inliers on the whole card

It writes nothing. It runs inside the picture benchmark job when TCG_BENCHMARK_MODE=VERSION_ART_REPLAY.
Output: one JSON line with the counts, per game, and the share each way gets right where it is sure
(a margin over the next version), so a production tie-break can be gated on the measured margin.
Labels are the sellers' own answers through the label policy (never CardSight, never auto-accepted,
never the excluded runs); photos never leave the job.
"""
from __future__ import annotations

import io
import os
import re
import statistics
import time
from collections import Counter, defaultdict
from typing import Any, Mapping, Sequence
from uuid import UUID, uuid4

# The art region of an upright card, as shares of its width and height (below the name, above the
# rules text). The same box is cut from the photo's card and from every reference picture.
ART_BOX = (0.08, 0.10, 0.92, 0.55)
GUIDE_FILL = 0.86                   # the card's share of the scanner's guide crop width (benchmark run 3)
SURE_MARGINS = (0.01, 0.02, 0.03, 0.05)
MAX_RUNS = 300

ANSWERS_SQL = """
select a.run_id, a.selected_catalogue_id, cp.card_number as answer_number, pr.system_code,
       pr.printing_code as answer_printing,
       coalesce(array_agg(distinct m.provider_id) filter (where m.provider_id is not null), '{}') as answer_provider_ids
from (select distinct on (f.run_id) f.run_id, f.selected_catalogue_id, f.outcome, f.label_provenance
      from tcg.recognition_feedback f
      where f.run_id = any($1::uuid[])
      order by f.run_id, f.created_at desc, f.id desc) a
join tcg.catalogue_products cp on cp.id = a.selected_catalogue_id
left join tcg.catalogue_product_profiles pr on pr.catalogue_id = cp.id
left join tcg.provider_catalogue_mappings m on m.catalogue_id = cp.id
where a.selected_catalogue_id is not null and {label_filter}
group by a.run_id, a.selected_catalogue_id, cp.card_number, pr.system_code, pr.printing_code
"""

CANDIDATES_SQL = """
select c.run_id, c.rank, c.catalogue_id, c.provider, c.provider_id,
       coalesce(c.candidate_snapshot->>'card_number', c.candidate_snapshot->>'base_card_id') as number,
       coalesce(nullif(c.candidate_snapshot->>'reference_image_url', ''),
                nullif(c.candidate_snapshot->>'image_url', ''), rc.image_url) as image_url
from tcg.recognition_candidates c
left join tcg.reference_cards rc
  on rc.provider = c.provider and rc.provider_id = c.provider_id
 and rc.system_code = c.system_code and rc.language = c.provider_language
where c.run_id = any($1::uuid[]) and not c.hard_rejected
order by c.run_id, c.rank
"""


def number_key(value: object) -> str:
    text = re.sub(r"[^0-9A-Z/]", "", str(value or "").upper())
    return re.sub(r"\d+", lambda m: str(int(m.group(0))), text)


def versions_of(answer: Mapping[str, Any], candidates: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The run's candidates carrying the answer's number, one per reference picture, in stored order."""
    want = number_key(answer["answer_number"])
    seen, out = set(), []
    for row in candidates:
        url = str(row.get("image_url") or "")
        if number_key(row.get("number")) != want or not url.startswith("https://") or url in seen:
            continue
        seen.add(url)
        out.append(dict(row))
    return out


def is_truth(row: Mapping[str, Any], answer: Mapping[str, Any]) -> bool:
    """The candidate is the version the seller chose (the catalogue card, or its mapped library printing)."""
    if row.get("catalogue_id") and str(row["catalogue_id"]) == str(answer["selected_catalogue_id"]):
        return True
    provider_id = str(row.get("provider_id") or "")
    return bool(provider_id) and (provider_id == str(answer.get("answer_printing") or "")
                                  or provider_id in {str(p) for p in (answer.get("answer_provider_ids") or [])})


def art_crop(image):
    width, height = image.size
    left, top, right, bottom = ART_BOX
    return image.crop((round(width * left), round(height * top), round(width * right), round(height * bottom)))


def pick(scores: Mapping[int, float]) -> tuple[int | None, float | None]:
    """The best version and its margin over the next one."""
    if not scores:
        return None, None
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    margin = ordered[0][1] - ordered[1][1] if len(ordered) > 1 else None
    return ordered[0][0], margin


def summarise(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Right-first counts for each way, per game, and for art/whole where sure by a margin."""
    measured = [r for r in results if r.get("truth_positions")]
    def right(way: str, rows=measured) -> int:
        return sum(1 for r in rows if r.get(way) in r["truth_positions"])
    by_game: dict[str, dict[str, int]] = defaultdict(lambda: Counter())
    for r in measured:
        game = by_game[r["system_code"] or "?"]
        game["photos"] += 1
        for way in ("current", "whole", "art", "orb"):
            game[f"{way}_right"] += r.get(way) in r["truth_positions"]
    sure = {}
    for way in ("art", "whole"):
        for margin in SURE_MARGINS:
            rows = [r for r in measured if (r.get(f"{way}_margin") or 0) >= margin]
            sure[f"{way}_margin_{margin}"] = {"photos": len(rows), "right": right(way, rows),
                                              "current_right_on_same": right("current", rows)}
    return {"photos_measured": len(measured),
            "versions_per_number_p50": statistics.median([r["versions"] for r in measured]) if measured else None,
            "right_first": {way: right(way) for way in ("current", "whole", "art", "orb")},
            "art_fixes_current": sum(1 for r in measured if r.get("current") not in r["truth_positions"]
                                     and r.get("art") in r["truth_positions"]),
            "art_breaks_current": sum(1 for r in measured if r.get("current") in r["truth_positions"]
                                      and r.get("art") not in r["truth_positions"]),
            "sure": sure, "by_game": {g: dict(c) for g, c in sorted(by_game.items())}}


async def run(limit: int = MAX_RUNS) -> dict[str, Any]:
    from PIL import Image  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.recognition_label_policy import training_label_sql  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415

    answers_sql = ANSWERS_SQL.replace("{label_filter}", training_label_sql("a", run_column="a.run_id"))
    assert bench.statements_are_reads([answers_sql, CANDIDATES_SQL])
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    actor, settings, started = UUID(actor_text), get_settings(), time.perf_counter()
    failures: Counter = Counter()
    pool = await create_pool(settings, min_size=1, max_size=2, context="version_art_replay",
                             application_name="version-art-replay")
    request_id = f"version-art-replay:{uuid4()}"
    try:
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            own = {str(r["owner_id"]) for r in await connection.fetch(bench.READ_SQL["own_owners"], actor)}
        owners = sorted(allowed_owner_ids(own, settings))
        async with user_connection(pool, actor, request_id) as connection:   # the function audits itself
            photos = [dict(r) for r in await connection.fetch(bench.READ_SQL["photos"], [UUID(o) for o in owners])]
        run_ids = list({str(p["run_id"]): UUID(str(p["run_id"])) for p in photos if p.get("run_id")}.values())
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            answers = {str(r["run_id"]): dict(r) for r in await connection.fetch(answers_sql, run_ids)}
        from app import benchmark_exclusions  # noqa: PLC0415 - Fable's data rule, 8 Dec 2026
        async with user_connection(pool, actor, request_id) as connection:   # the function audits itself
            usable, excluded = await benchmark_exclusions.read_and_apply(
                connection, [UUID(o) for o in owners],
                [{**a, "truth_number": a.get("answer_number")} for a in answers.values()])
        answers = {str(a["run_id"]): a for a in usable}
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            candidates: dict[str, list[dict]] = defaultdict(list)
            for row in await connection.fetch(CANDIDATES_SQL, list(UUID(k) for k in answers)):
                candidates[str(row["run_id"])].append(dict(row))
    finally:
        await pool.close()

    jobs = []
    for photo in photos:
        run_id = str(photo.get("run_id") or "")
        if run_id not in answers:
            continue
        versions = versions_of(answers[run_id], candidates.get(run_id, []))
        if len(versions) < 2:
            continue
        truth = [i for i, v in enumerate(versions) if is_truth(v, answers[run_id])]
        if not truth:
            failures["ANSWER_NOT_AMONG_VERSIONS"] += 1
            continue
        jobs.append((photo, answers[run_id], versions, truth))
    jobs = jobs[:limit]
    pictures = await bench._fetch_pictures(sorted({v["image_url"] for _, _, vs, _ in jobs for v in vs}))
    embedder = bench.Embedder()
    Image.MAX_IMAGE_PIXELS = 40_000_000
    results = []
    for photo, answer, versions, truth in jobs:
        try:
            data = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
        except PhotoUnavailable as exc:
            failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
            continue
        try:
            with Image.open(io.BytesIO(data)) as raw:
                card = bench.guide_card(raw.convert("RGB"), GUIDE_FILL)
            whole_vec, art_vec = embedder.embed(card), embedder.embed(art_crop(card))
            photo_orb = bench.orb_prepare(card)
            whole, art, orb = {}, {}, {}
            for i, version in enumerate(versions):
                blob = pictures.get(version["image_url"])
                if blob is None:
                    failures["REFERENCE_NOT_FETCHED"] += 1
                    continue
                with Image.open(io.BytesIO(blob)) as ref:
                    ref = ref.convert("RGB")
                    whole[i] = float(embedder.embed(ref) @ whole_vec)
                    art[i] = float(embedder.embed(art_crop(ref)) @ art_vec)
                    orb[i] = float(bench.orb_match(bench.orb_prepare(ref), photo_orb)[0])
        except Exception as exc:  # noqa: BLE001 - one bad photo must not stop the run
            failures[f"ERROR_{type(exc).__name__}"] += 1
            continue
        whole_pick, whole_margin = pick(whole)
        art_pick, art_margin = pick(art)
        orb_pick, _ = pick(orb)
        results.append({"system_code": answer.get("system_code"), "versions": len(versions), "truth_positions": truth,
                        "current": 0, "whole": whole_pick, "art": art_pick, "orb": orb_pick,
                        "whole_margin": whole_margin, "art_margin": art_margin})
    return {"mode": "VERSION_ART_REPLAY", "ok": True, "seconds": round(time.perf_counter() - started, 1),
            "candidates_considered": len(jobs), "failures": dict(failures), "excluded_by_data_rule": excluded,
            **summarise(results),
            "limits": "Read-only. Kept photos never leave the job. Labels through the label policy only."}
