"""Founder-only, read-only benchmark of the free scan path (no paid AI call), 4 Dec 2026.

Question: how far can our own parts name a card with no paid model call? The
first measurement (SQL, 4 Dec) found the stored picture index answers about 1
kept photo in 119 at today's thresholds, and suggested the cause is the photo
side: the fingerprint is taken from the whole uploaded photo, not from the card.

``POST /api/v1/recognition/free-path-benchmark/run`` reads kept scan photos
(``tcg.recognition_scan_photos``, private storage, bytes read server-side) and,
for each, takes fingerprints four ways (``recognition_card_crop.variants``):

* ``whole``: the whole upload, as live matching does today (checked against
  the run's stored fingerprints: ``whole_matches_stored``);
* ``whole_inset``: the guide crop treated as the card, 4% trimmed off each side;
* ``whole_glare_filled``: the same as ``whole`` with glare filled in;
* ``crop``: the card found and straightened (the phone's corner finder, with a
  missing side allowed to be the frame border, reported per photo);
* ``crop_glare_filled``: the card with glare filled in.

Each set is searched in the production picture index (the same in-memory copy
and Hamming measure the instant guess uses) and reported side by side:

* rank of the stored AI reading's card number among the nearest cards
  (agreement only: the AI reading is not the truth);
* rank of the seller's answer, where a seller answer passes the label policy
  (never CardSight-accepted, never automatic);
* whether the top card passes today's rule (similarity >= 0.94, margin >= 0.10)
  and the loose rule (distance <= 74 bits, gap >= 12 bits to the next card
  number), and whether that pick agrees with the AI reading or the seller;
* time to fingerprint and to search.

Safety: platform admins only; reads the database in a read-only snapshot and
writes nothing anywhere; no AI call and no outside call except reading the
kept photo bytes from our own private storage; one run at a time; a time
budget per call, continued with ``offset``. Live matching is not changed.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import statistics
import time
from typing import Annotated, Any, Mapping

import numpy as np
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from . import recognition_quick_index as quick_index
from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .quick_sell import SELLER_CONFIRMATION_OUTCOMES
from .recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes
from .recognition_card_crop import aligned_fingerprints, alignment_base, alignment_grid, variants
from .recognition_cardsight import provenance_ready
from .recognition_games import SYSTEM_BY_GAME
from .recognition_label_policy import allowed_provenances, training_label_sql
from .recognition_speed import QUICK_MATCH_MIN_MARGIN, QUICK_MATCH_MIN_SIMILARITY
from .settings import get_settings

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/recognition/free-path-benchmark", tags=["recognition-free-path"])

VARIANTS = ("whole", "whole_inset", "whole_glare_filled", "crop", "crop_glare_filled")
LOOSE_MAX_DISTANCE = 74
LOOSE_MIN_GAP = 12
NEAREST = 40
TIME_BUDGET_SECONDS = 80.0
MAX_PHOTOS_PER_CALL = 120
INDEX_WAIT_SECONDS = 30.0
HASH_BITS = quick_index.HASH_BITS
GAME_BY_SYSTEM = {system: game for game, system in SYSTEM_BY_GAME.items()}

_RUN_LOCK = asyncio.Lock()
_now = time.monotonic

PHOTOS_SQL = """
select k.run_id,k.object_key,k.sha256,k.size_bytes,
       r.ai_observation->>'game' as ai_game,r.ai_observation->>'card_number' as ai_number,
       (r.ai_observation->>'card_number_confidence')::numeric as ai_number_confidence,
       r.source_fingerprints,
       case when lab.outcome=any($1::text[]) and {label_filter} then cp.card_number end as label_number,
       case when lab.outcome=any($1::text[]) and {label_filter} then pr.system_code end as label_system
from tcg.recognition_scan_photos k
join tcg.recognition_runs r on r.id=k.run_id and r.owner_id=k.owner_id and r.source_image_sha256=k.sha256
left join lateral (
    select f.outcome,f.selected_catalogue_id{label_column}
    from tcg.recognition_feedback f where f.run_id=r.id
    order by f.created_at desc,f.id desc limit 1
) lab on true
left join tcg.catalogue_products cp on cp.id=lab.selected_catalogue_id
left join tcg.catalogue_product_profiles pr on pr.catalogue_id=cp.id
where k.deleted_at is null
order by k.created_at desc,k.run_id
"""


def photos_sql(provenance: bool) -> str:
    if provenance:
        return (PHOTOS_SQL.replace("{label_column}", ",f.label_provenance")
                .replace("{label_filter}", training_label_sql("lab", run_column="r.id")))
    return PHOTOS_SQL.replace("{label_column}", "").replace("{label_filter}", "true")


def group_of(system_code: str | None, number: str | None) -> int | None:
    """The index's card group for a game + printed number (None when either is missing)."""
    if not system_code or not str(number or "").strip():
        return None
    return quick_index.card_group(system_code, number, "")


def nearest_groups(index: Any, hashes: tuple[int, ...], limit: int = NEAREST) -> list[tuple[int, int]]:
    """(card group, best distance in bits) of the nearest cards, one entry per group, nearest first.

    The same Hamming measure as ``QuickIndex.search``, but returning a ranked
    list so the rank of a known card can be reported.
    """
    if not index.rows or not hashes:
        return []
    query = quick_index._words(b"".join(int(v).to_bytes(quick_index.HASH_BYTES, "big") for v in hashes)).T
    total = index.hashes.shape[1]
    scratch, bits = np.empty(total, np.uint64), np.empty(total, np.uint8)
    distance, best = np.empty(total, np.uint16), np.full(total, HASH_BITS, np.uint16)
    for words in query:
        distance[:] = 0
        for column in range(4):
            np.bitwise_xor(index.hashes[column], words[column], out=scratch)
            np.bitwise_count(scratch, out=bits)
            np.add(distance, bits, out=distance)
        np.minimum(best, distance, out=best)
    per_card = np.minimum.reduceat(best, index.starts)
    take = min(index.rows, limit * 8)
    nearest = np.argpartition(per_card, take - 1)[:take]
    nearest = nearest[np.lexsort((index.ids[nearest], per_card[nearest]))]
    out, seen = [], set()
    for position in nearest.tolist():
        group = int(index.groups[position])
        if group in seen:
            continue
        seen.add(group)
        out.append((group, int(per_card[position])))
        if len(out) >= limit:
            break
    return out


def judge(ranked: list[tuple[int, int]], ai_group: int | None, label_group: int | None) -> dict[str, Any]:
    """Ranks of the AI's and the seller's card, and what today's and the loose rule would answer."""
    if not ranked:
        return {"d1": None, "gap": None, "ai_rank": None, "label_rank": None,
                "today": None, "loose": None}
    groups = [group for group, _ in ranked]
    d1 = ranked[0][1]
    d2 = ranked[1][1] if len(ranked) > 1 else HASH_BITS
    similarity, runner = 1 - d1 / HASH_BITS, 1 - d2 / HASH_BITS

    def rule(passes: bool) -> dict[str, Any] | None:
        if not passes:
            return None
        return {"agrees_with_ai": None if ai_group is None else groups[0] == ai_group,
                "seller_right": None if label_group is None else groups[0] == label_group}

    return {
        "d1": d1, "gap": d2 - d1,
        "ai_rank": groups.index(ai_group) + 1 if ai_group in groups else None,
        "label_rank": groups.index(label_group) + 1 if label_group in groups else None,
        "today": rule(similarity >= QUICK_MATCH_MIN_SIMILARITY and similarity - runner >= QUICK_MATCH_MIN_MARGIN),
        "loose": rule(d1 <= LOOSE_MAX_DISTANCE and d2 - d1 >= LOOSE_MIN_GAP),
    }


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Per variant and per game: how many pass each rule, how many of those disagree, ranks and timings."""
    out: dict[str, Any] = {}
    games = sorted({str(row.get("ai_game") or "Unknown") for row in rows})
    for variant in VARIANTS:
        scoped = {"all": rows, **{game: [r for r in rows if str(r.get("ai_game") or "Unknown") == game] for game in games}}
        per: dict[str, Any] = {}
        for scope, items in scoped.items():
            judged = [r["variants"][variant] for r in items if variant in r.get("variants", {})]
            if not judged:
                continue
            labelled = [j for j in judged if j.get("has_label")]

            def count(rule: str, key: str | None = None, value: Any = True) -> int:
                return sum(1 for j in judged if j[rule] is not None and (key is None or j[rule][key] is value))

            per[scope] = {
                "photos": len(judged),
                "today_rule_answers": count("today"),
                "today_rule_disagrees_with_ai": count("today", "agrees_with_ai", False),
                "loose_rule_answers": count("loose"),
                "loose_rule_disagrees_with_ai": count("loose", "agrees_with_ai", False),
                "ai_card_first": sum(1 for j in judged if j["ai_rank"] == 1),
                "ai_card_top3": sum(1 for j in judged if j["ai_rank"] and j["ai_rank"] <= 3),
                "ai_card_top40": sum(1 for j in judged if j["ai_rank"]),
                "seller_answers": len(labelled),
                "seller_card_first": sum(1 for j in labelled if j["label_rank"] == 1),
                "seller_card_top3": sum(1 for j in labelled if j["label_rank"] and j["label_rank"] <= 3),
                "loose_rule_seller_wrong": sum(1 for j in labelled if j["loose"] and j["loose"]["seller_right"] is False),
                "median_d1": statistics.median([j["d1"] for j in judged if j["d1"] is not None]) if judged else None,
                "fingerprint_ms_p50": statistics.median([j["fingerprint_ms"] for j in judged]),
                "search_ms_p50": statistics.median([j["search_ms"] for j in judged]),
            }
        out[variant] = per
    crops = [r for r in rows if r.get("crop_found")]
    out["crop_finder"] = {state: sum(1 for r in crops if r["crop_found"] == state) for state in ("STRICT", "RELAXED", "NONE")}
    out["crop_finder"]["sides_found"] = {str(n): sum(1 for r in crops if r.get("sides_found") == n) for n in range(5)}
    out["whole_matches_stored"] = sum(1 for r in rows if r.get("whole_matches_stored"))
    return out


class FreePathRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=MAX_PHOTOS_PER_CALL, ge=1, le=MAX_PHOTOS_PER_CALL)
    include_photos: bool = True
    # Alignment search on the photos whose card is known (seller answer, or the AI's number at
    # >= KNOWN_AI_CONFIDENCE); other photos are skipped in this mode.
    align: bool = False
    # Measure these owners' kept photos (tcg.benchmark_kept_photos): only the caller's own owners and
    # those in TCG_BENCHMARK_PHOTO_OWNER_IDS are accepted. Unset: what row-level security shows.
    owner_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=10)


def measure_photo(index: Any, data: bytes, row: dict[str, Any]) -> dict[str, Any]:
    """Fingerprint one photo four ways and search each (CPU only; run in a thread)."""
    ai_group = group_of(SYSTEM_BY_GAME.get(row.get("ai_game") or ""), row.get("ai_number"))
    label_group = group_of(row.get("label_system"), row.get("label_number"))
    started = time.perf_counter()
    Image.MAX_IMAGE_PIXELS = 40_000_000
    with Image.open(io.BytesIO(data)) as source:
        source.load()
        found = variants(source)
    fingerprint_ms = round((time.perf_counter() - started) * 1000, 1)
    raw = row.get("source_fingerprints")
    if isinstance(raw, str):
        raw = json.loads(raw)
    stored = {int(str(value), 16) for value in (raw or []) if str(value).strip()}
    out: dict[str, Any] = {
        "run_id": str(row["run_id"]), "ai_game": row.get("ai_game"), "has_label": label_group is not None,
        "crop_found": found["crop_found"], "sides_found": found["sides_found"], "glare_share": found["glare_share"],
        "whole_matches_stored": bool(stored) and set(found["whole"]) == stored, "variants": {},
    }
    for variant in VARIANTS:
        hashes = found.get(variant)
        if not hashes:
            continue
        began = time.perf_counter()
        ranked = nearest_groups(index, hashes)
        out["variants"][variant] = {**judge(ranked, ai_group, label_group), "has_label": label_group is not None,
                                    "fingerprint_ms": found["timings_ms"].get(variant, fingerprint_ms),
                                    "search_ms": round((time.perf_counter() - began) * 1000, 1)}
    return out


async def _index(request: Request, user: AuthenticatedUser) -> Any:
    async def fetch_page(after_updated_at, after_id, limit):
        async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                                   readonly_snapshot=True) as connection:
            return await connection.fetch(quick_index.PAGE_SQL, after_updated_at, after_id,
                                          min(int(limit), quick_index.PAGE_ROWS))

    settings = get_settings()
    index, why = await quick_index.STORE.get(
        fetch_page, max_rows=getattr(settings, "recognition_quick_index_max_rows", quick_index.DEFAULT_MAX_ROWS),
        wait_seconds=INDEX_WAIT_SECONDS)
    if index is None:
        raise HTTPException(409, f"The picture index is not ready ({why}). Try again in a minute.")
    return index


@router.post("/run", dependencies=[Depends(require_platform_admin_request)])
async def free_path_run(payload: FreePathRun, request: Request,
                        user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    """Free path on kept photos, four fingerprint ways side by side. Read-only; no AI call."""
    if _RUN_LOCK.locked():
        raise HTTPException(409, "A free-path benchmark is already running. Wait for it to finish.")
    async with _RUN_LOCK:
        if payload.owner_ids:
            rows = await named_owner_photos(request, user, payload.owner_ids)
        else:
            async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                                       readonly_snapshot=True) as connection:
                await require_platform_admin(connection)
                sql = photos_sql(await provenance_ready(connection))
                rows = [dict(r) for r in await connection.fetch(sql, sorted(SELLER_CONFIRMATION_OUTCOMES))]
        index = await _index(request, user)
        chosen = rows[payload.offset:payload.offset + payload.limit]
        results: list[dict[str, Any]] = []
        failures: dict[str, int] = {}
        started = _now()
        deadline = started + TIME_BUDGET_SECONDS
        done = 0
        for row in chosen:
            if _now() > deadline:
                break
            done += 1
            if payload.align and known_group(row)[0] is None:
                continue
            try:
                data = await read_kept_photo_bytes(row["object_key"], row["sha256"], row["size_bytes"])
                measure = measure_alignment if payload.align else measure_photo
                results.append(await asyncio.to_thread(measure, index, data, row))
            except PhotoUnavailable as exc:
                failures[str(exc)] = failures.get(str(exc), 0) + 1
            except Exception as exc:  # noqa: BLE001 - one bad photo must not lose the others
                log.warning("FREE_PATH_BENCHMARK_PHOTO_FAILED run_id=%s type=%s", row["run_id"], type(exc).__name__)
                failures[type(exc).__name__] = failures.get(type(exc).__name__, 0) + 1
        next_offset = payload.offset + done if payload.offset + done < len(rows) else None
        report = {
            "kept_photos": len(rows), "offset": payload.offset, "photos_read": len(results), "failures": failures,
            "next_offset": next_offset, "index_rows": index.rows,
            "rules": {"today": {"min_similarity": QUICK_MATCH_MIN_SIMILARITY, "min_margin": QUICK_MATCH_MIN_MARGIN},
                      "loose": {"max_distance_bits": LOOSE_MAX_DISTANCE, "min_gap_bits": LOOSE_MIN_GAP}},
            "summary": summarise_alignment(results) if payload.align else summarise(results),
            "mode": "ALIGNMENT_SEARCH" if payload.align else "VARIANTS",
            "photos": results if payload.include_photos else None,
            "wall_clock_ms": round((_now() - started) * 1000, 1),
            "note": "Read-only. No AI call. The AI reading is agreement only, not the truth; seller answers are "
                    "the label-policy ones. Live matching is unchanged.",
        }
        log.info("FREE_PATH_BENCHMARK_DONE read=%s next_offset=%s", len(results), next_offset)
        return jsonable_encoder(report)


# --- Alignment search (4 Dec 2026): does lining the photo up with its card close the gap? ---

KNOWN_AI_CONFIDENCE = 0.85
HOLD_STEADY_SHIFT = 0.02
HOLD_STEADY_DEGREES = 1.0


def known_group(row: Mapping[str, Any]) -> tuple[int | None, str | None]:
    """The photo's card for measuring: the seller's answer first, else a confident AI number."""
    label = group_of(row.get("label_system"), row.get("label_number"))
    if label is not None:
        return label, "SELLER_ANSWER"
    confidence = row.get("ai_number_confidence")
    if confidence is not None and float(confidence) >= KNOWN_AI_CONFIDENCE:
        ai = group_of(SYSTEM_BY_GAME.get(row.get("ai_game") or ""), row.get("ai_number"))
        if ai is not None:
            return ai, "AI_CONFIDENT"
    return None, None


def group_distance(index: Any, hashes: tuple[int, ...], group: int) -> int | None:
    """Best distance in bits between ``hashes`` and any stored picture of the card group (None if absent)."""
    positions = np.nonzero(index.groups == np.uint64(group))[0]
    if not positions.size or not hashes:
        return None
    columns = np.concatenate([np.arange(index.starts[p], index.starts[p] + index.counts[p]) for p in positions])
    stored = index.hashes[:, columns]
    query = quick_index._words(b"".join(int(v).to_bytes(quick_index.HASH_BYTES, "big") for v in hashes)).T
    best = HASH_BITS
    for words in query:
        distance = np.zeros(stored.shape[1], np.uint16)
        for column in range(4):
            distance += np.bitwise_count(np.bitwise_xor(stored[column], words[column])).astype(np.uint16)
        best = min(best, int(distance.min()))
    return best


def measure_alignment(index: Any, data: bytes, row: dict[str, Any]) -> dict[str, Any]:
    """True-card distance and nearest-other distance, unchanged vs best alignment; time per photo."""
    group, source = known_group(row)
    started = time.perf_counter()
    Image.MAX_IMAGE_PIXELS = 40_000_000
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        grey = alignment_base(image)
    tried = []
    for dx, dy, rotation in alignment_grid():
        hashes = aligned_fingerprints(grey, dx, dy, rotation)
        ranked = nearest_groups(index, hashes, limit=3)
        other = next((d for g, d in ranked if g != group), HASH_BITS)
        tried.append({"dx": dx, "dy": dy, "rotation": rotation, "true": group_distance(index, hashes, group),
                      "nearest_other": other, "top_group": ranked[0][0] if ranked else None,
                      "top": ranked[0][1] if ranked else HASH_BITS,
                      "gap": (ranked[1][1] - ranked[0][1]) if len(ranked) > 1 else 0})
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    plain = tried[0]
    measurable = [t for t in tried if t["true"] is not None]
    best = min(measurable, key=lambda t: t["true"]) if measurable else None
    # What a free path would answer without knowing the card: the alignment with the nearest picture.
    pick = min(tried, key=lambda t: (t["top"], -t["gap"]))
    loose = pick["top"] <= LOOSE_MAX_DISTANCE and pick["gap"] >= LOOSE_MIN_GAP
    return {
        "run_id": str(row["run_id"]), "ai_game": row.get("ai_game"), "known_from": source,
        "card_in_index": best is not None, "alignments": len(tried), "elapsed_ms": elapsed_ms,
        "true_plain": plain["true"], "nearest_other_plain": plain["nearest_other"],
        "true_best": best["true"] if best else None,
        "nearest_other_at_best": best["nearest_other"] if best else None,
        "best_alignment": {k: best[k] for k in ("dx", "dy", "rotation")} if best else None,
        "hold_steady_would_pass": bool(best) and abs(best["dx"]) <= HOLD_STEADY_SHIFT
        and abs(best["dy"]) <= HOLD_STEADY_SHIFT and abs(best["rotation"]) <= HOLD_STEADY_DEGREES,
        "free_pick": {"correct": pick["top_group"] == group, "top": pick["top"], "gap": pick["gap"],
                      "loose_rule_answers": loose, "loose_rule_right": loose and pick["top_group"] == group},
    }


def summarise_alignment(rows: list[dict[str, Any]]) -> dict[str, Any]:
    measured = [r for r in rows if r["card_in_index"]]

    def median(key: str) -> float | None:
        values = [r[key] for r in measured if r.get(key) is not None]
        return statistics.median(values) if values else None

    return {
        "photos_with_known_card": len(rows), "card_in_index": len(measured),
        "median_true_plain": median("true_plain"), "median_nearest_other_plain": median("nearest_other_plain"),
        "median_true_best": median("true_best"), "median_nearest_other_at_best": median("nearest_other_at_best"),
        "true_beats_other_plain": sum(1 for r in measured if r["true_plain"] < r["nearest_other_plain"]),
        "true_beats_other_aligned": sum(1 for r in measured if r["true_best"] < r["nearest_other_at_best"]),
        "free_pick_correct": sum(1 for r in measured if r["free_pick"]["correct"]),
        "loose_rule_answers": sum(1 for r in measured if r["free_pick"]["loose_rule_answers"]),
        "loose_rule_right": sum(1 for r in measured if r["free_pick"]["loose_rule_right"]),
        "hold_steady_would_pass": sum(1 for r in measured if r["hold_steady_would_pass"]),
        "elapsed_ms_p50": statistics.median([r["elapsed_ms"] for r in rows]) if rows else None,
        "alignments_per_photo": len(alignment_grid()),
    }


# --- Named owners' kept photos (tcg.benchmark_kept_photos, migration 20261205140000) ---

OWN_OWNERS_SQL = "select m.owner_id from tcg.owner_memberships m where m.user_id=$1 and m.active"
NAMED_PHOTOS_SQL = "select * from tcg.benchmark_kept_photos($1::uuid[])"


def allowed_owner_ids(own: set[str], settings: Any) -> set[str]:
    """The caller's own owners plus the benchmark allow-list setting; never anyone else."""
    return set(own) | {str(v) for v in (getattr(settings, "benchmark_photo_owner_ids", ()) or ())}


def policy_label(row: Mapping[str, Any]) -> dict[str, Any]:
    """The function's row with the seller answer kept only where the label policy allows it."""
    out = dict(row)
    provenance = row.get("label_provenance")
    allowed = (row.get("label_outcome") in SELLER_CONFIRMATION_OUTCOMES
               and (provenance is None or provenance in allowed_provenances()))
    if not allowed:
        out["label_number"] = out["label_system"] = None
    return out


async def named_owner_photos(request: Request, user: AuthenticatedUser, owner_ids: list[UUID]) -> list[dict]:
    """Kept photos of the named owners, after checking each is the caller's own or allow-listed."""
    wanted = [str(value) for value in dict.fromkeys(owner_ids)]
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id) as connection:
        await require_platform_admin(connection)
        own = {str(r["owner_id"]) for r in await connection.fetch(OWN_OWNERS_SQL, user.user_id)}
        refused = [owner for owner in wanted if owner not in allowed_owner_ids(own, get_settings())]
        if refused:
            raise HTTPException(403, "These owners are not yours and not in TCG_BENCHMARK_PHOTO_OWNER_IDS: "
                                + ", ".join(refused))
        async with connection.transaction():   # the function writes its audit event
            rows = [dict(r) for r in await connection.fetch(NAMED_PHOTOS_SQL, [UUID(v) for v in wanted])]
    return [policy_label(r) for r in rows]
