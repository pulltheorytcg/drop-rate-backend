"""The scan bench (Plan 25 section D2, steps 4 and 5; 8 Dec 2026). Read-only, benchmark service only.

One harness, many methods. A method is a named, versioned recipe with one interface:
    stored scan -> Answer(first card or None, ranked list, silent, milliseconds).
Every method is scored by the same scorecard against tier-A truth (the seller's own confirmed printing):
CORRECT (right card, right printing), RIGHT_CARD_WRONG_PRINTING, RIGHT_CARD_PRINTING_OPEN (the method named
the card but not a printing), WRONG, SILENT; at card level and printing level; precision, coverage, p50/p95,
95% Wilson intervals; per game, language, photo size and sharpness band; and the headline "right card first
with no paid call".

First methods:
- free_reader/fr1-today: today's live free reader (number + name, number + picture), in process;
- paid_stored/v1: the stored paid answer's first usable candidate (a baseline, never truth);
- oracle/v1: the true card is reachable from what the free reader read (the ceiling for its signals).

Truth (tier A, Fable's rules): the seller's own confirmation with a kept photo (CONFIRMED_TOP or
CORRECTED_* by our suggestion or our search), never CardSight-assisted, never an 8 Dec 13:03-13:15 UTC
confirmation (rank bug), the five printing-unknown cards at card level only, and only what the label policy allows.
Splits are PROPOSED here (by physical card, stratified by game), not frozen.
"""
from __future__ import annotations

import base64
import hashlib
import math
import os
import re
import time
from collections import Counter, defaultdict
from typing import Any, Callable, Iterable, Mapping, Sequence
from uuid import UUID, uuid4

BENCH_VERSION = "bench3"
PRINTING_UNKNOWN = {"BT18-043", "BT18-004", "OP10-046", "OP10-111", "046/080", "046/80"}
RANK_BUG = ("2026-12-08T13:03", "2026-12-08T13:15")


def _pane_test_uploads() -> frozenset[str]:
    """Pane checks, not phone photos (9 Dec 2026): the reviewed list the app also reads (app/data/pane_test_uploads.json)."""
    import json  # noqa: PLC0415
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "backend", "app", "data", "pane_test_uploads.json")
    with open(path, encoding="utf-8") as handle:
        return frozenset(str(r).lower() for r in json.load(handle)["run_ids"])


PANE_TEST_UPLOADS = _pane_test_uploads()
# 9 Dec 2026, first-stage experiment: every library picture URL of one game, for the reader's nearest index.
GALLERY_URLS_SQL = ("select distinct image_url from tcg.reference_cards "
                    "where image_url like 'https://%' and system_code = $1")
INDEX_WAIT_S = 1800
STALL_S = 300            # a build whose rows have not moved for 5 min is stalled, not slow
# 11 Dec (Fable): the voted game needs every library game's index, not only the games the kept answers name.
VOTE_GAMES_SQL = ("select distinct system_code from tcg.reference_cards "
                  "where image_url like 'https://%' and system_code is not null order by 1")


async def reader_post(settings, path: str, body: dict, timeout: float = 60.0) -> tuple[int, dict]:
    """The internal reader (same address and key as the API uses). (status, body); 0 when unreachable."""
    import httpx  # noqa: PLC0415
    url, key = getattr(settings, "ocr_reader_url", None), getattr(settings, "ocr_reader_secret", None)
    if not url or not key:
        return 0, {"error": "READER_NOT_CONFIGURED"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request("GET" if body is None else "POST", url.rstrip("/") + path,
                                            headers={"X-OCR-Reader-Key": key}, json=body)
        return response.status_code, response.json()
    except Exception as exc:  # noqa: BLE001 - the variant is then reported unavailable
        return 0, {"error": type(exc).__name__}


async def gallery_urls(connection, games: Sequence[str]) -> dict[str, list[str]]:
    """Each game's stock picture addresses, for the reader's index. Quick reads only: the caller closes its
    transaction before talking to the reader."""
    return {game: [r["image_url"] for r in await connection.fetch(GALLERY_URLS_SQL, game)] for game in games}


async def build_reader_indexes(settings, urls_by_game: Mapping[str, Sequence[str]], wait_s: float = INDEX_WAIT_S,
                               poll_s: float = 5.0) -> dict:
    """One nearest index per game on the reader (one build at a time), waiting for each to be READY.

    Takes no database connection on purpose (11 Dec crash): the database ends a transaction idle for 10 s
    (idle_in_transaction_session_timeout), and an index build takes minutes, so holding one across it killed the run.

    12 Dec 2026 (81a47af sat 3 h at ~1% CPU): the reader replaces an index on every POST and answers 409 BUSY while
    another build runs, and a build stands still while a live read holds a lane. So: an index already READY for the
    same pictures is kept; a 409 waits for the running build; a build whose rows stop moving for STALL_S is reported
    STALLED and the wait ends; every game's state is printed."""
    import asyncio  # noqa: PLC0415
    out: dict[str, Any] = {}

    async def states() -> dict:
        _, state = await reader_post(settings, "/v1/features/index", None)
        return (state or {}).get("indexes") or {}

    async def wait_for(game: str, began: float) -> dict:
        index, last_rows, moved = {}, None, time.perf_counter()
        polls = 0
        while time.perf_counter() - began < wait_s:
            await asyncio.sleep(poll_s)
            index = (await states()).get(game) or {}
            polls += 1
            if index.get("rows") != last_rows:
                last_rows, moved = index.get("rows"), time.perf_counter()
            if polls % 12 == 0:
                progress(f"index {game}: {index.get('state')} after {time.perf_counter() - began:.0f} s "
                         f"(rows {index.get('rows')}, missing {index.get('missing')} of {index.get('urls')})")
            if index.get("state") != "BUILDING":
                return index
            if time.perf_counter() - moved >= STALL_S:
                return {**index, "state": "STALLED"}
        return {**index, "state": index.get("state") or "TIMED_OUT"}

    for game, urls in urls_by_game.items():
        urls = sorted({u for u in urls if isinstance(u, str) and u.startswith("https://")})
        began = time.perf_counter()
        current = (await states()).get(game) or {}
        if current.get("state") == "READY" and current.get("urls") == len(urls):
            progress(f"index {game}: already READY ({current.get('rows')} rows), kept")
            out[game] = {**current, "urls_sent": 0, "reused": True, "wait_s": 0}
            continue
        status, body = await reader_post(settings, "/v1/features/index", {"name": game, "urls": urls}, timeout=120.0)
        if status == 409 and (body or {}).get("error") == "BUSY":
            busy_with = next((n for n, i in (await states()).items() if i.get("state") == "BUILDING"), None)
            progress(f"index {game}: reader busy building {busy_with}; waiting for it")
            if busy_with:
                done = await wait_for(busy_with, began)
                if done.get("state") == "STALLED":
                    out[game] = {"state": "NOT_STARTED", "status": 409, "detail": f"{busy_with} STALLED"}
                    progress(f"index {game}: not started, {busy_with} is stalled (a live read holds a lane?)")
                    continue
            status, body = await reader_post(settings, "/v1/features/index", {"name": game, "urls": urls}, timeout=120.0)
        if status != 202:
            out[game] = {"state": "NOT_STARTED", "status": status, "detail": body}
            progress(f"index {game}: NOT STARTED ({status} {body})")
            continue
        progress(f"index {game}: build started, {len(urls)} pictures")
        index = await wait_for(game, began)
        progress(f"index {game}: {index.get('state')} in {time.perf_counter() - began:.0f} s")
        out[game] = {**index, "urls_sent": len(urls), "wait_s": round(time.perf_counter() - began)}
    return out


def indexes_ready(reader_indexes: Mapping[str, Any], games: Sequence[str]) -> bool:
    return all((reader_indexes.get(g) or {}).get("state") == "READY" for g in games)


def progress(message: str) -> None:
    """12 Dec 2026 (81a47af ran 3 h with no sign of where): one stderr line per stage, never in the output JSON."""
    import sys  # noqa: PLC0415
    print(f"[scan-bench {time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


def _quantiles(values: Sequence[float]) -> dict[str, Any]:
    ordered = sorted(v for v in values if v is not None)
    if not ordered:
        return {"n": 0}
    pick = lambda q: ordered[min(len(ordered) - 1, int(q * len(ordered)))]
    return {"n": len(ordered), "p50": round(pick(0.5), 1), "p95": round(pick(0.95), 1), "max": round(ordered[-1], 1)}
# A photo this close to its own card's stock picture is probably that picture uploaded, not a phone photo.
PANE_SUSPECT_SIM = 0.95
TIER_A_OUTCOMES = {"CONFIRMED_TOP", "CORRECTED_TO_CANDIDATE", "CORRECTED_BY_SEARCH"}
TIER_A_PROVENANCE = {"OUR_MODEL_SUGGESTION", "OUR_SEARCH"}
WRONG_LIMIT = 0.02
# 7 Dec 2026 capture measures (Plan 25): below these, a miss is put down to blur (only capture can fix it).
BLUR_THRESHOLDS = {"sharpness_bottom": 102.0, "sharpness_photo": 211.0}
PICTURE_MARGINS = (0.0, 0.02, 0.04, 0.06, 0.08, 0.10, 0.12, 0.15, 0.20)
GALLERY_PER_GAME = 300
# Rule 4 (Fable, 11 Dec): the union shortlist's extra candidates, capped (a common name has many printings).
UNION_PER_NAME = 40
UNION_MAX = 80
SPLITS_FILE = "bench_splits.json"
LABEL_TRUTH_ENV = "BENCH_LABEL_TRUTH"   # 11 Dec: "0" = the seller's kept answers only (as before)
# R2 (Fable, 8 Dec): the shortlist the picture proposes. Hash fingerprints narrow the whole card library to
# HASH_SHORTLIST pictures; the text read adds the printings of any number read and of the name read; the picture
# embedding re-ranks the union and the top 20 are scored against the text.
HASH_SHORTLIST = 60
FINGERPRINTS_SQL = """
select distinct on (f.id) f.id, f.system_code, f.provider, f.provider_id, f.language, f.image_url, f.source_hashes,
       f.version, r.card_number, r.name, r.set_id, r.rarity
from tcg.recognition_provider_reference_fingerprints f
left join tcg.reference_cards r on r.provider = f.provider and r.provider_id = f.provider_id
where f.image_url like 'https://%'
order by f.id
"""
NAME_SEARCH_SQL = """
select distinct on (image_url) provider, provider_id, name, card_number as number, language, image_url, set_id, rarity,
       system_code
from tcg.reference_cards
where image_url like 'https://%' and name ilike any($1::text[])
order by image_url
limit 60
"""        # the frozen card -> side assignment, once Fable has approved it
TEST_MIN = 50                 # Fable, 8 Dec: about 50 test / 39 dev, by physical card, stratified by game
# The live free reader reads a cached reference picture's vectors in 0.1 ms (p50) / 7 ms (p95) per picture
# (free_reader_shadow ms_pick_fetch / pick_cache_hits, 14 all-hit scans, 6-8 Dec 2026). The p95 is used.
CACHED_REFERENCE_MS = 7.0
# Test is locked (Fable, 8 Dec): scored once (R1-R6, bench b9909b3, 8 Dec 2026). A further scoring needs
# BENCH_SCORE_TEST set to the next scoring's number (the file's test_scorings count + 1), and is then recorded.
SCORE_TEST_ENV = "BENCH_SCORE_TEST"
# 12 Dec 2026 (R7c live part 2): a path here writes each DEV scan's R7c inputs (read text, nearest list, candidates,
# picture similarities, today's answer) to a local JSON file, so tests/test_r7c_bench_replay.py can replay them through
# the live path. Dev scans only, never a test scan; the file holds the founders' read text: never commit it.
R7C_DUMP_ENV = "BENCH_R7C_DUMP"


def r7c_dump_row(run_id: str, text: str, nearest: Sequence[Mapping[str, Any]], url_rows: Mapping[str, Mapping[str, Any]],
                 text_cands: Sequence[Mapping[str, Any]], union_rows: Sequence[Mapping[str, Any]], sim_of: Callable,
                 today: Mapping[str, Any] | None, game: str | None) -> dict[str, Any]:
    """One dev scan's R7c inputs, as vector_recipe.candidates receives them (JSON-ready)."""
    fields = ("number", "card_number", "name", "provider_id", "image_url", "set_id", "system_code", "source")

    def slim(row):
        return {k: (str(row.get(k)) if row.get(k) is not None else None) for k in fields}
    urls = {str(n.get("url")) for n in nearest}
    wanted = [str(r.get("image_url") or "") for r in list(text_cands) + list(union_rows)]
    return {"run": run_id, "game": game, "text": text,
            "nearest": [{"url": str(n.get("url")), "sim": float(n.get("sim") or 0.0)} for n in nearest],
            "url_rows": {u: slim(r) for u, r in url_rows.items() if u in urls},
            "text_cands": [slim(r) for r in text_cands], "union_rows": [slim(r) for r in union_rows],
            "text_sims": {u: sim_of(u) for u in dict.fromkeys(wanted) if u},
            "today": None if not today else {k: today.get(k) for k in ("number", "name")}}
FOLDS = 5
OUTCOMES = ("CORRECT", "RIGHT_CARD_WRONG_PRINTING", "RIGHT_CARD_PRINTING_OPEN", "WRONG", "SILENT")

# The stored candidates, latest feedback time and assist, and paid reading time of each kept scan, through the
# narrow, audited read (database/migrations/20261208210000): row-level security hides other owners' runs from
# ordinary queries, which made the paid baseline 1 of 125 and skipped the other founder's exclusions.
DETAILS_SQL = "select * from tcg.benchmark_kept_scan_candidates($1::uuid[])"
PRINTINGS_SQL = """
select distinct on (image_url, provider_id) provider, provider_id, name, card_number as number, language, image_url, set_id,
       rarity, evidence->>'card_type' as card_type, system_code
from tcg.reference_cards
where upper(card_number) = any($1::text[])
order by image_url, provider_id
limit 40
"""
# Stock-picture coverage per game (D2 addendum 5): printings with no picture, sharing a picture, artwork shared
# across finishes, and the type/rarity fields the five checks need.
COVERAGE_SQL = """
select r.system_code as game, count(*) as printings,
       count(*) filter (where r.image_url is null or r.image_url not like 'https://%') as no_picture,
       count(*) filter (where s.printings > 1) as sharing_a_picture,
       count(*) filter (where (r.evidence->>'shared_finish_artwork')::boolean) as artwork_shared_across_finishes,
       count(*) filter (where r.evidence ? 'card_type') as with_card_type,
       count(*) filter (where coalesce(r.rarity, '') = '') as without_rarity
from tcg.reference_cards r
left join (select image_url, count(distinct provider_id) as printings from tcg.reference_cards group by image_url) s
  on s.image_url = r.image_url
group by r.system_code
"""
# --- Truth ------------------------------------------------------------------------------------------

def tier_a_reason(answer: Mapping[str, Any], feedback: Mapping[str, Any] | None, allowed: bool) -> str | None:
    """None when the scan is tier-A truth; otherwise why not (counted in the report)."""
    if str(answer.get("run_id") or "").lower() in PANE_TEST_UPLOADS or answer.get("test_upload") is True:
        return "PANE_TEST_UPLOAD"
    if not allowed:
        return "LABEL_POLICY"
    if answer.get("outcome") not in TIER_A_OUTCOMES or answer.get("label_provenance") not in TIER_A_PROVENANCE:
        return "NOT_SELLER_CONFIRMATION"
    if not answer.get("selected_catalogue_id"):
        return "NO_PRINTING"
    if feedback and feedback.get("assist_provider"):
        return "CARDSIGHT_ASSISTED"
    at = str((feedback or {}).get("created_at") or "").replace(" ", "T")
    if RANK_BUG[0] <= at[:16] < RANK_BUG[1]:
        return "RANK_BUG_WINDOW"
    # Fable, 11 Dec: a printing-unknown card whose card is not in doubt COUNTS, at card level only (label_truth.merge
    # marks it); it is no longer left out.
    return None


def split_details(details: Sequence[Mapping[str, Any]]) -> tuple[dict, dict, dict]:
    """benchmark_kept_scan_candidates rows -> (feedback per run, paid ms per run, stored candidates per run)."""
    feedback: dict[str, dict] = {}
    paid_ms: dict[str, float | None] = {}
    paid: dict[str, list] = defaultdict(list)
    for row in details:
        run_id = str(row["run_id"])
        feedback.setdefault(run_id, {"created_at": row.get("feedback_at"), "assist_provider": row.get("assist_provider")})
        paid_ms.setdefault(run_id, float(row["paid_ms"]) if row.get("paid_ms") is not None else None)
        if row.get("rank") is not None:
            paid[run_id].append({k: (str(row[k]) if k == "catalogue_id" and row.get(k) else row.get(k))
                                 for k in ("rank", "source_kind", "catalogue_id", "provider", "provider_id", "hard_rejected",
                                           "number", "name", "language", "image_url")})
    for rows in paid.values():
        rows.sort(key=lambda r: r["rank"])
    return feedback, paid_ms, paid


# --- Answers and scoring (pure) ---------------------------------------------------------------------

def card_ref(**fields: Any) -> dict[str, Any]:
    keys = ("number", "name", "language", "catalogue_id", "provider_id", "image_url", "printing_right", "printing_known")
    return {k: fields.get(k) for k in keys}


def answer(first: Mapping[str, Any] | None, ranked: Sequence[Mapping[str, Any]] = (), ms: float | None = None) -> dict:
    return {"first": dict(first) if first else None, "ranked": [dict(r) for r in ranked], "silent": first is None, "ms": ms}


def _key(text: object) -> str:
    return "".join(ch for ch in str(text or "").replace("&amp;", "&").casefold() if ch.isalnum())


def names_match(mine: object, truth: object) -> bool | None:
    """True / False when both names are in one script, None when they cannot be compared."""
    a, b = _key(mine), _key(truth)
    if not a or not b:
        return None
    if a.isascii() != b.isascii():
        return None                                     # English row vs Japanese truth: compare on number
    return a in b or b in a


def classify(first: Mapping[str, Any] | None, truth: Mapping[str, Any], same_number: Callable) -> str:
    if not first:
        return "SILENT"
    if not same_number(first.get("number"), truth.get("truth_number")) or names_match(first.get("name"), truth.get("truth_name")) is False:
        return "WRONG"
    if truth.get("truth_level") == "CARD":
        return "RIGHT_CARD_PRINTING_OPEN"            # a card-level bench label: the card only, never the printing
    if first.get("catalogue_id"):
        return "CORRECT" if str(first["catalogue_id"]) == str(truth.get("selected_catalogue_id")) else "RIGHT_CARD_WRONG_PRINTING"
    provider_ids = {str(p) for p in truth.get("truth_provider_ids") or [] if p}
    image_urls = {str(u) for u in truth.get("truth_image_urls") or [] if u}
    if first.get("provider_id") and str(first["provider_id"]) in provider_ids:
        return "CORRECT"
    if first.get("image_url") and str(first["image_url"]) in image_urls:
        return "CORRECT"
    if first.get("printing_right") is not None:
        return "CORRECT" if first["printing_right"] else "RIGHT_CARD_WRONG_PRINTING"
    if not first.get("printing_known") or not (provider_ids or image_urls):
        return "RIGHT_CARD_PRINTING_OPEN"
    return "RIGHT_CARD_WRONG_PRINTING"


def wilson(k: int, n: int, z: float = 1.96) -> list[float] | None:
    if n <= 0:
        return None
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [round(max(0.0, centre - half), 3), round(min(1.0, centre + half), 3)]


def pct(values: Iterable[float | None], share: float) -> float | None:
    values = sorted(v for v in values if v is not None)
    return round(values[min(len(values) - 1, int(len(values) * share))], 1) if values else None


def card_of(outcome: str) -> bool:
    return outcome in ("CORRECT", "RIGHT_CARD_WRONG_PRINTING", "RIGHT_CARD_PRINTING_OPEN")


def score(rows: Sequence[Mapping[str, Any]], method: str) -> dict[str, Any]:
    n = len(rows)
    outcomes = Counter(r["outcomes"][method] for r in rows)
    answered = n - outcomes["SILENT"]
    card_right = sum(outcomes[o] for o in OUTCOMES if card_of(o))
    printing_right = outcomes["CORRECT"]
    wrong = outcomes["WRONG"]
    ms = [r["ms"].get(method) for r in rows]
    return {"scans": n, "outcomes": {o: outcomes[o] for o in OUTCOMES},
            "card_right": card_right, "card_right_rate": round(card_right / n, 3) if n else None,
            "card_right_ci95": wilson(card_right, n),
            "printing_right": printing_right, "printing_right_rate": round(printing_right / n, 3) if n else None,
            "printing_right_ci95": wilson(printing_right, n),
            "wrong": wrong, "wrong_rate_of_answered": round(wrong / answered, 3) if answered else None,
            "wrong_ci95": wilson(wrong, answered),
            "coverage": round(answered / n, 3) if n else None,
            "card_precision": round(card_right / answered, 3) if answered else None,
            "printing_precision": round(printing_right / answered, 3) if answered else None,
            "ms_p50": pct(ms, 0.5), "ms_p95": pct(ms, 0.95)}


def bands(rows: Sequence[Mapping[str, Any]], field: str) -> dict[str, tuple[float, float]]:
    values = sorted(r[field] for r in rows if r.get(field) is not None)
    if len(values) < 3:
        return {}
    low, high = values[len(values) // 3], values[2 * len(values) // 3]
    return {"soft": (float("-inf"), low), "middle": (low, high), "sharp": (high, float("inf"))}


def scorecard(rows: Sequence[Mapping[str, Any]], methods: Sequence[str]) -> dict[str, Any]:
    sharp = bands(rows, "sharpness")

    def band(r):
        value = r.get("sharpness")
        return next((name for name, (lo, hi) in sharp.items() if value is not None and lo <= value < hi), "unknown")
    out: dict[str, Any] = {"all": {m: score(rows, m) for m in methods}}
    for label, of in (("game", lambda r: r.get("game") or "?"), ("language", lambda r: r.get("language") or "?"),
                      ("photo_size", lambda r: r.get("photo_era") or "?"), ("sharpness", band)):
        groups: dict[str, list] = defaultdict(list)
        for r in rows:
            groups[of(r)].append(r)
        out[f"by_{label}"] = {g: {m: score(v, m) for m in methods} for g, v in sorted(groups.items())}
    free = out["all"].get("free_reader/fr1-today")
    if free:
        out["headline"] = {"right_card_first_no_paid_call": f"{free['card_right']} of {free['scans']}",
                           "right_printing_first_no_paid_call": f"{free['printing_right']} of {free['scans']}",
                           "wrong": free["wrong"], "wrong_rate_of_answered": free["wrong_rate_of_answered"],
                           "wrong_under_limit": (free["wrong_rate_of_answered"] or 0) <= WRONG_LIMIT}
    out["sharpness_bands"] = {k: [None if math.isinf(a) else round(a, 1), None if math.isinf(b) else round(b, 1)]
                              for k, (a, b) in sharp.items()}
    return out


def check_tables(rows: Sequence[Mapping[str, Any]], methods: Sequence[str]) -> dict[str, Any]:
    """Right/wrong by five-check combination; printing accuracy by whether set and picture were readable; the
    five-check verified tier (kept apart from tier A, never merged)."""
    out: dict[str, Any] = {"by_combination": {}, "printing_by_availability": {}}
    for method in methods:
        combos: dict[str, Counter] = defaultdict(Counter)
        availability: dict[str, Counter] = defaultdict(Counter)
        for r in rows:
            found = (r.get("checks") or {}).get(method)
            if not found:
                continue
            outcome = r["outcomes"][method]
            combos[found["combination"]][outcome] += 1
            if card_of(outcome):
                key = (f"set {'read' if found['verdicts']['set'] != 'UNREAD' else 'unread'}, "
                       f"picture {'read' if found['verdicts']['picture'] != 'UNREAD' else 'unread'}")
                availability[key]["card_right"] += 1
                availability[key]["printing_correct"] += outcome == "CORRECT"
        out["by_combination"][method] = {k: dict(v) for k, v in sorted(combos.items(), key=lambda kv: -sum(kv[1].values()))}
        out["printing_by_availability"][method] = {k: dict(v) for k, v in sorted(availability.items())}
    verified = [r for r in rows if ((r.get("checks") or {}).get("truth") or {}).get("verified")]
    out["five_check_verified_tier"] = {
        "scans": len(verified), "of_tier_a": len(rows),
        "note": "All five checks agree on the seller's printing and its picture leads every other printing. Kept apart "
                "from tier A; easy cases by construction: flag any method scored on it that uses the same checks."}
    out["truth_printing_combinations"] = dict(Counter(((r.get("checks") or {}).get("truth") or {}).get("combination", "none")
                                                      for r in rows).most_common())
    return out


def sharpness(rgb, box: Sequence[float] | None = None) -> float | None:
    """Variance of the Laplacian at a 1000 px long edge (op_look.sharpness, the 7 Dec capture measure)."""
    import cv2  # noqa: PLC0415
    if box is not None:
        x0, y0, x1, y1 = (max(0, int(v)) for v in box)
        rgb = rgb[y0:y1, x0:x1]
    if rgb.size == 0:
        return None
    h, w = rgb.shape[:2]
    scale = 1000.0 / max(h, w)
    grey = cv2.cvtColor(cv2.resize(rgb, (max(1, round(w * scale)), max(1, round(h * scale)))), cv2.COLOR_RGB2GRAY)
    return round(float(cv2.Laplacian(grey, cv2.CV_64F).var()), 1)


sharpness_of = sharpness            # the run keeps a local called "sharpness"


def blurred(row: Mapping[str, Any]) -> bool | None:
    """Below either 7 Dec blur threshold (None when neither was measured)."""
    values = [(row.get(k), limit) for k, limit in BLUR_THRESHOLDS.items() if row.get(k) is not None]
    return any(v <= limit for v, limit in values) if values else None


def oracle_by_signal(rows: Sequence[Mapping[str, Any]], method: str = "free_reader/fr1-today") -> dict[str, Any]:
    """Per game: on how many scans is the true card reachable by each signal, and on the method's misses."""
    out: dict[str, Any] = {}
    games: dict[str, list] = defaultdict(list)
    for r in rows:
        games[r.get("game") or "?"].append(r)
    for game, chosen in sorted(games.items()):
        misses = [r for r in chosen if not card_of(r["outcomes"].get(method, "SILENT"))]

        def count(group):
            sig = [r.get("oracle") or {} for r in group]
            return {k: sum(1 for x in sig if x.get(k)) for k in ("number", "name", "set", "picture_top1", "picture_top5",
                                                                  "picture_top20", "any_text", "any")}
        out[game] = {"scans": len(chosen), "reachable": count(chosen), "misses": len(misses), "misses_reachable": count(misses)}
    return out


def misses_by_blur(rows: Sequence[Mapping[str, Any]], methods: Sequence[str]) -> dict[str, Any]:
    """Per method and game: misses below the 7 Dec blur thresholds (capture's) and the sharp ones (a method's)."""
    out: dict[str, Any] = {}
    for method in methods:
        games: dict[str, Counter] = defaultdict(Counter)
        for r in rows:
            if card_of(r["outcomes"][method]):
                continue
            state = blurred(r)
            games[r.get("game") or "?"]["blurred" if state else "sharp" if state is False else "not_measured"] += 1
        out[method] = {g: dict(c) for g, c in sorted(games.items())}
    out["thresholds"] = dict(BLUR_THRESHOLDS)
    return out


def picture_margins(rows: Sequence[Mapping[str, Any]], field: str, splits: Sequence[str] | None = None) -> dict[str, Any]:
    """Picture-only identification at increasing margins: answered / right / wrong, per game and card kind.
    field "same_number" = among the printings of the number read; "gallery" = top of the game's gallery."""
    chosen = [r for r in rows if (r.get("pictures") or {}).get(field) and (splits is None or str(r.get("split") or "").startswith(tuple(splits)))]
    out: dict[str, Any] = {}
    for label, of in (("all", lambda r: "all"), ("game", lambda r: r.get("game") or "?"), ("kind", lambda r: r.get("card_kind") or "?")):
        groups: dict[str, list] = defaultdict(list)
        for r in chosen:
            groups[of(r)].append(r)
        out[label] = {g: {f"{m:.2f}": {"answered": sum(1 for r in v if r["pictures"][field]["margin"] >= m),
                                         "right": sum(1 for r in v if r["pictures"][field]["margin"] >= m and r["pictures"][field]["right"]),
                                         "wrong": sum(1 for r in v if r["pictures"][field]["margin"] >= m and not r["pictures"][field]["right"])}
                           for m in PICTURE_MARGINS} for g, v in sorted(groups.items())}
    zero = [m for m, c in out.get("all", {}).get("all", {}).items() if c["wrong"] == 0 and c["answered"]]
    out["lowest_margin_with_0_wrong"] = min(zero, key=float) if zero else None
    return out


def name_language_gaps(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Printings the bench met whose stored name is not in the card's own language (Japanese card, Latin name;
    English card, Japanese name): the name check cannot compare those in the card's language."""
    seen: dict[tuple, dict] = {}
    for r in rows:
        for gap in r.get("name_gaps") or []:
            seen[(gap.get("game"), gap.get("number"), gap.get("language"), gap.get("name"))] = gap
    return sorted(seen.values(), key=lambda g: (str(g.get("game")), str(g.get("number"))))


# --- Splits (proposed, then frozen) ------------------------------------------------------------------

def card_key(scan: Mapping[str, Any]) -> str:
    """The physical card: the printing's catalogue id, else (a bench label) the card's catalogue id, else number|name."""
    return str(scan.get("selected_catalogue_id") or scan.get("card_id")
               or f"{scan.get('truth_number')}|{scan.get('truth_name')}")


def _h(text: str) -> int:
    return int(hashlib.sha256(text.encode()).hexdigest(), 16)


def hash_order(index, source_hashes: Sequence[int]) -> list[str]:
    """The whole library in the quick index's order for this photo (nearest first): the recall experiments' base."""
    return hash_topn(index, source_hashes, getattr(index, "rows", 0) or 0)


def hash_topn(index, source_hashes: Sequence[int], n: int) -> list[str]:
    """The n library pictures nearest the photo's fingerprints (the quick index's own measure), as row ids."""
    import numpy as np  # noqa: PLC0415
    if not source_hashes or not getattr(index, "rows", 0):
        return []
    query = np.ascontiguousarray(np.frombuffer(b"".join(int(v).to_bytes(32, "big") for v in source_hashes),
                                               dtype=np.uint64).reshape(-1, 4))
    total = index.hashes.shape[1]
    best = np.full(total, 256, np.uint16)
    scratch, bits, distance = np.empty(total, np.uint64), np.empty(total, np.uint8), np.empty(total, np.uint16)
    for words in query:
        distance[:] = 0
        for column in range(4):
            np.bitwise_xor(index.hashes[column], words[column], out=scratch)
            np.bitwise_count(scratch, out=bits)
            np.add(distance, bits, out=distance)
        np.minimum(best, distance, out=best)
    per_card = np.minimum.reduceat(best, index.starts)
    count = min(n, index.rows)
    if count <= 0:
        return []
    nearest = np.argpartition(per_card, count - 1)[:count] if count < index.rows else np.arange(index.rows)
    nearest = nearest[np.lexsort((index.ids[nearest], per_card[nearest]))]
    return [index.ids[i].decode() for i in nearest.tolist()]


def recipes_report(rows: Sequence[Mapping[str, Any]], recipes, same_number, score_test: bool = False) -> dict[str, Any]:
    """R2-R6 fitted on dev, with dev results as cross-validated ranges. The test side is scored only when the run was
    explicitly unlocked for one more scoring (score_test; see test_lock); otherwise every test figure is "locked"."""
    dev = [r for r in rows if str(r.get("split") or "").startswith("dev") and r.get("r2")]
    test = [r for r in rows if r.get("split") == "test" and r.get("r2")] if score_test else []

    def right_card(row, chosen):
        return same_number(chosen.get("number"), row.get("truth_number")) and names_match(chosen.get("name"), row.get("truth_name")) is not False

    def r2(row, k, floor, margin):
        return recipes.r2_decide(row["r2"]["cands"], k, floor, margin)

    def r3(row, k, floor, margin, inliers):
        chosen = r2(row, k, floor, margin)
        return chosen if chosen is not None and int(chosen.get("inliers") or 0) >= inliers else None

    grid2 = [(k, f, m) for k in recipes.KS for f in recipes.FLOORS for m in recipes.MARGINS]
    fit2 = recipes.fit(dev, r2, grid2, right_card)
    grid3 = [(k, f, m, i) for k in recipes.KS for f in recipes.FLOORS for m in recipes.MARGINS for i in (0, 6, 12, 20, 30)]
    fit3 = recipes.fit(dev, r3, grid3, right_card)

    def r5(row, *point):
        if card_of(row["outcomes"].get("free_reader/fr1-today", "SILENT")):
            return {"r1": True}
        return r3(row, *point) if point and len(point) == 4 else None

    def right5(row, chosen):
        return row["outcomes"]["free_reader/fr1-today"] != "WRONG" if chosen.get("r1") else right_card(row, chosen)

    def r1_score(group):
        answered = [r for r in group if r["outcomes"]["free_reader/fr1-today"] != "SILENT"]
        return {"scans": len(group), "answered": len(answered),
                "right": sum(1 for r in answered if card_of(r["outcomes"]["free_reader/fr1-today"])),
                "wrong": sum(1 for r in answered if r["outcomes"]["free_reader/fr1-today"] == "WRONG")}

    def with_ci(score):
        if not score_test:
            return "locked"
        return {**score, "right_ci95": wilson(score["right"], score["scans"]), "wrong_ci95": wilson(score["wrong"], score["answered"] or 0)}

    def fold_of(row):
        return str(row.get("split"))

    def printing(row, chosen, margin):
        """R4: the chosen card's printing by art margin among its printings in the shortlist."""
        same = [c for c in row["r2"]["cands"] if recipes.card_key(c) == recipes.card_key(chosen)]
        same.sort(key=lambda c: -c["art"])
        if not same:
            return None
        lead = same[0]["art"] - (same[1]["art"] if len(same) > 1 else 0.0)
        return same[0] if (len(same) == 1 or lead >= margin) else None

    def r4_counts(group, point, margin):
        out = Counter()
        for row in group:
            chosen = r3(row, *point) if point else None
            if chosen is None or not right_card(row, chosen):
                continue
            pick = printing(row, chosen, margin)
            if pick is None:
                out["tiles"] += 1
            elif str(pick.get("provider_id")) in set(row.get("truth_ids") or []):
                out["printing_right"] += 1
            else:
                out["printing_wrong"] += 1
        return dict(out)

    r4_margins = [0.05, 0.10, 0.15, 0.20, 0.25, 0.30]
    r4_dev = {f"{m:.2f}": r4_counts(dev, fit3["point"], m) for m in r4_margins}
    r4_choice = next((m for m in r4_margins if r4_dev[f"{m:.2f}"].get("printing_wrong", 0) == 0), None)

    def r6_counts(group):
        out = Counter()
        for row in group:
            paid = row["outcomes"].get("paid_stored/v1")
            flags = row.get("r6") or {}
            flagged = bool(flags.get("read_disagrees") or flags.get("picture_prefers_other_printing")
                           or flags.get("paid_card_rank") is None and row["r2"].get("cands"))
            out[f"{paid}:{'flagged' if flagged else 'not_flagged'}"] += 1
        return dict(out)

    op_dev = Counter(recipes.checker_for_one_piece(c) for row in dev if row.get("game") == "ONE_PIECE_CARD_GAME"
                     for c in [r2(row, *fit2["point"])] if fit2["point"] and c is not None)
    parallels = [r for r in rows if r.get("card_kind") != "standard" and r.get("r2")]
    timed = [r for r in dev if (r.get("r2") or {}).get("ms_parts")]
    parts = {}
    for name in ("whole_read", "shortlist", "photo_vector", "reference_vectors", "rank_agree", "orb", "added_with_reuse"):
        values = sorted(float(r["r2"]["ms_parts"][name]) for r in timed if r["r2"]["ms_parts"].get(name) is not None)
        parts[name] = {"p50": pct(values, 0.5), "p95": pct(values, 0.95), "scans": len(values)}
    return {
        "test_scored": bool(score_test),
        "R2_dev_cross_validated": recipes.cross_validate(dev, r2, grid2, right_card, fold_of),
        "R3_dev_cross_validated": recipes.cross_validate(dev, r3, grid3, right_card, fold_of),
        "speed_dev": {"parts_ms": parts, "cached_reference_ms": CACHED_REFERENCE_MS,
                      "note": "added_with_reuse = shortlist + rank/agree + ORB + pool x cached reference read; the "
                              "whole-card read is the late name read's (#1506) and the photo vector the picture "
                              "step's, both already computed by the free reader when they run"},
        "dev_scans": len(dev), "test_scans": len(test),
        "shortlist_recall": {"truth_card_in_top20": sum(1 for r in rows if r.get("r2") and r["r2"]["truth_card_rank"] is not None),
                             "truth_printing_in_top20": sum(1 for r in rows if r.get("r2") and r["r2"]["truth_printing_rank"] is not None),
                             "truth_in_hash_60": sum(1 for r in rows if r.get("r2", {}).get("truth_in_hash")),
                             "truth_in_text_candidates": sum(1 for r in rows if r.get("r2", {}).get("truth_in_text")),
                             "with_features": sum(1 for r in rows if r.get("r2"))},
        "R1_today": {"dev": r1_score(dev), "test": with_ci(r1_score(test)) if score_test else "locked"},
        "R2": {"dev_fit": fit2, "test_once": with_ci(recipes.score_once(test, r2, fit2["point"], right_card))},
        "R3": {"dev_fit": fit3, "test_once": with_ci(recipes.score_once(test, r3, fit3["point"], right_card))},
        "R4_printing": {"dev_by_margin": r4_dev, "chosen_margin": r4_choice,
                        "test_once": (r4_counts(test, fit3["point"], r4_choice) if r4_choice is not None else None)
                        if score_test else "locked", "closed": "Fable 8 Dec: printing stays as tiles, no preselection"},
        "R5_union": {"dev": recipes.score_once(dev, r5, fit3["point"] or (), right5),
                     "dev_note": "dev figures use the dev-fitted point on dev itself (optimistic); see the cross-validated R2/R3",
                     "test_once": with_ci(recipes.score_once(test, r5, fit3["point"] or (), right5))},
        "R6_paid_check": {"dev": r6_counts(dev), "test": r6_counts(test) if score_test else "locked"},
        "one_piece_confirming_check_dev": dict(op_dev),
        "parallels": {"scans": len(parallels), "truth_printing_in_top20": sum(1 for r in parallels if r["r2"]["truth_printing_rank"] is not None),
                      "truth_card_in_top20": sum(1 for r in parallels if r["r2"]["truth_card_rank"] is not None)},
        }


def hard(row: Mapping[str, Any]) -> bool:
    """Difficulty for placing new cards: a blurred photo or a parallel / alt-art printing."""
    return bool(blurred(row)) or row.get("card_kind") != "standard"


def mix(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Each side's make-up (features only, never results): games, blur, parallels, photo size, photo era."""
    out = {}
    for side in ("dev", "test"):
        group = [r for r in rows if (str(r.get("split") or "").startswith("dev") if side == "dev" else r.get("split") == "test")]
        n = len(group) or 1
        games = Counter(r.get("game") or "?" for r in group)
        sizes = sorted(float(r["photo_px"]) for r in group if r.get("photo_px"))
        out[side] = {"scans": len(group), "cards": len({card_key(r) for r in group}),
                     "games": {g: {"scans": c, "share": round(c / n, 3)} for g, c in sorted(games.items())},
                     "blurred": sum(1 for r in group if blurred(r)), "blurred_share": round(sum(1 for r in group if blurred(r)) / n, 3),
                     "blur_not_measured": sum(1 for r in group if blurred(r) is None),
                     "parallels": sum(1 for r in group if r.get("card_kind") != "standard"),
                     "hard": sum(1 for r in group if hard(r)), "hard_share": round(sum(1 for r in group if hard(r)) / n, 3),
                     "photo_long_edge_px": {"p50": pct(sizes, 0.5), "p10": pct(sizes, 0.1), "under_1500": sum(1 for v in sizes if v < 1500)},
                     "photo_era": dict(Counter(str(r.get("photo_era")) for r in group))}
    return out


def hashed_key(key: str) -> str:
    """A card's key in the frozen file: never the catalogue id itself."""
    return hashlib.sha256(f"bench-card|{key}".encode()).hexdigest()[:20]


def apply_frozen(scans: Sequence[Mapping[str, Any]], frozen: Mapping[str, str], test_share: float = 0.5,
                 folds: int = FOLDS) -> dict[str, Any]:
    """The frozen sides: a card already in the file keeps its side (newly labelled scans of it join it), so the existing
    cards are never reshuffled. A NEW card goes to the side with fewer scans in its stratum (game x hard: blurred or
    parallel), so new labels correct the balance (Fable, 8 Dec, second round); a tie goes to dev, which needs the
    data for cross-validation. Cards are placed in hash order, one at a time, counting the ones just placed."""
    assign: dict[str, str] = {}
    added = 0
    new_by_game: dict[str, list] = defaultdict(list)
    for s in scans:
        key = card_key(s)
        if key in assign:
            continue
        side = frozen.get(hashed_key(key))
        if side is None:
            assign[key] = None
            new_by_game[s.get("game") or "?"].append(key)
            continue
        assign[key] = side
    stratum_of = {card_key(s): (s.get("game") or "?", hard(s)) for s in scans}
    scans_of = Counter(card_key(s) for s in scans)
    counts: Counter = Counter()
    for s in scans:
        side = assign.get(card_key(s))
        if side is not None:
            counts[(stratum_of[card_key(s)], "test" if side == "test" else "dev")] += 1
    for key in sorted((k for keys in new_by_game.values() for k in keys), key=lambda k: _h(f"new|{k}")):
        stratum = stratum_of[key]
        side = "test" if counts[(stratum, "test")] < counts[(stratum, "dev")] else "dev"
        assign[key] = "test" if side == "test" else f"dev_fold_{_h(f'fold|{key}') % folds}"
        counts[(stratum, side)] += scans_of[key]
        added += 1
    sizes = Counter(assign[card_key(s)] for s in scans)
    return {"frozen": True, "new_cards": added, "test_scans": sizes.get("test", 0),
            "dev_scans": sum(v for k, v in sizes.items() if k.startswith("dev")), "assignment": assign}


def propose_splits(scans: Sequence[Mapping[str, Any]], test_min: int = TEST_MIN, folds: int = FOLDS) -> dict[str, Any]:
    """By physical card (all scans of one card on one side), stratified by game: each game gives the locked
    test set its share of test_min scans (at least one card per game with two or more cards); the rest is
    development with card-level cross-validation folds."""
    by_game: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for s in scans:
        by_game[s.get("game") or "?"][card_key(s)].append(s)
    total = len(scans)
    assign: dict[str, str] = {}
    for game, cards in sorted(by_game.items()):
        want = math.ceil(test_min * sum(len(v) for v in cards.values()) / total) if total else 0
        taken = 0
        for key in sorted(cards, key=lambda k: _h(f"test|{k}")):
            if taken >= want or len(cards) < 2:
                break
            assign[key] = "test"
            taken += len(cards[key])
    dev_cards = sorted({card_key(s) for s in scans if assign.get(card_key(s)) != "test"}, key=lambda k: _h(f"fold|{k}"))
    for i, key in enumerate(dev_cards):
        assign[key] = f"dev_fold_{i % folds}"
    sizes = Counter(assign[card_key(s)] for s in scans)
    by_game_sizes = {g: dict(Counter(assign[k] if assign[k] == "test" else "dev" for k, v in cards.items() for _ in v))
                     for g, cards in sorted(by_game.items())}
    return {"frozen": False, "test_scans": sizes.get("test", 0),
            "dev_scans": sum(v for k, v in sizes.items() if k.startswith("dev")),
            "cards": len({card_key(s) for s in scans}), "folds": {k: v for k, v in sorted(sizes.items()) if k.startswith("dev")},
            "by_game": by_game_sizes, "assignment": assign}


def review_dev_wrongs(rows: Sequence[Mapping[str, Any]], vector_report: Mapping[str, Any], wilson_fn) -> dict[str, Any]:
    """Dev only (12 Dec, Fable): every wrong answer of today's live reader and of R7c, with what decides whether it is a
    real wrong card or label noise, and today's precision by branch with 95% intervals. Never a test row."""
    dev = [r for r in rows if str(r.get("split") or "").startswith("dev")]

    def detail(r, answer):
        return {"run": r.get("run"), "game": r.get("game"), "language": r.get("language"),
                "truth": {"number": r.get("truth_number"), "name": r.get("truth_name"), "level": r.get("truth_level"),
                          "source": r.get("truth_source"), "flags": r.get("truth_flags") or []},
                "answer": answer, "card_kind": r.get("card_kind")}
    today = "free_reader/fr1-today"
    today_wrongs = [dict(detail(r, (r.get("firsts") or {}).get(today)), branch=r.get("today_branch"),
                         outcome=(r.get("outcomes") or {}).get(today))
                    for r in dev if (r.get("outcomes") or {}).get(today) in ("WRONG", "RIGHT_CARD_WRONG_PRINTING")]
    branches: dict[str, dict[str, int]] = {}
    for r in dev:
        outcome = (r.get("outcomes") or {}).get(today, "SILENT")
        if outcome == "SILENT":
            continue
        b = branches.setdefault(r.get("today_branch") or "UNKNOWN", {"answered": 0, "card_wrong": 0, "printing_wrong": 0})
        b["answered"] += 1
        b["card_wrong"] += int(outcome == "WRONG")
        b["printing_wrong"] += int(outcome == "RIGHT_CARD_WRONG_PRINTING")
    for b in branches.values():
        right = b["answered"] - b["card_wrong"]
        b["card_precision"] = round(right / b["answered"], 4) if b["answered"] else None
        b["card_precision_ci95"] = wilson_fn(right, b["answered"])
    variant = (vector_report.get("variants") or {}).get("R7_k60_rules") or {}
    per = variant.get("R7c_per_run") or {}
    by_run = {str(r.get("run")): r for r in dev}
    r7c_wrongs = [detail(by_run[run], {"verdict": v[0], "number": v[1]}) for run, v in sorted(per.items())
                  if v and v[0] == "WRONG" and run in by_run]
    named = {w.get("run"): w for w in (variant.get("wrongs") or {}).get("R7") or []}
    for w in r7c_wrongs:
        if w["run"] in named:
            w["r7_detail"] = named[w["run"]]
    return {"dev_scans": len(dev), "today_wrongs": today_wrongs, "today_precision_by_branch": branches,
            "today_branches_not_replayed": ["late name read (NAME_BAND)"], "r7c_wrongs": r7c_wrongs,
            "note": "dev only. A wrong may be label noise: truth level CARD (look-alike, Korean, printing unknown) or a "
                    "truth from a bench label; judge each before counting it."}


# --- The run ----------------------------------------------------------------------------------------

METHODS = ("free_reader/fr1-today", "paid_stored/v1", "oracle/v1", "paid_catalogue_first_name/v1",
           "paid_catalogue_first_any/v1", "free_reader/fr1-exact-number", "free_reader/fr1-neighbours")
# 12 Dec 2026 (#1594, TCG_FREE_FIRST_PICTURE_NEIGHBOURS): today's reader with a number + picture answer kept only when
# the picture also beats the cards of the read number's look-alike-digit neighbours (9455f753 read "BT13-125" exactly).
DIGIT_CONFUSIONS = {"0": "869", "1": "74", "2": "7", "3": "859", "4": "19", "5": "638", "6": "580", "7": "12",
                    "8": "03695", "9": "8043"}


def confusable_neighbours(number: object) -> list[str]:
    """As free_number_reader.confusable_neighbours (#1594): one look-alike digit away, in the card part only."""
    text = str(number or "").upper().strip()
    head, sep, tail = text.rpartition("-") if "-" in text else ("", "", text)
    part, slash, rest = tail.partition("/")
    out = [f"{head}{sep}{part[:i]}{alt}{part[i + 1:]}{slash}{rest}"
           for i, ch in enumerate(part) for alt in DIGIT_CONFUSIONS.get(ch, "")]
    return [n for n in dict.fromkeys(out) if n != text]
# 12 Dec 2026 (#1593, TCG_FREE_FIRST_PICTURE_EXACT_NUMBER): today's reader with the number + picture branch answering
# only on an exactly read number (snap distance 0). The bench replays today's branches itself, so the live flag would
# not change its "today" column; this method prices the rule. Dev only (a test scan keeps today's answer).
# 12 Dec 2026 (Garp OP12-056, run 78d9d0ae; Fable's ranking question): the stored paid answer re-ranked so a catalogue
# card outranks library rows. Dev only (a test scan keeps the stored paid answer, never re-ranked or scored).
#   name: a catalogue card of the same base name as a top library row goes first.
#   any:  a top library row with no number read gives way to the first catalogue card in the top RERANK_DEPTH.
RERANK_DEPTH = 15


def _base_name(name: object) -> str:
    text = re.sub(r"\(.*?\)|（.*?）", " ", str(name or "")).casefold()
    return re.sub(r"[^0-9a-z\u3040-\u30ff\u4e00-\u9fff]+", "", text)


def catalogue_first(cands: Sequence[Mapping[str, Any]], mode: str) -> Mapping[str, Any] | None:
    if not cands:
        return None
    top = cands[0]
    if top.get("catalogue_id"):
        return top
    if mode == "name":
        base = _base_name(top.get("name"))
        return next((c for c in cands[1:RERANK_DEPTH] if c.get("catalogue_id") and base and _base_name(c.get("name")) == base), top)
    if mode == "any" and not str(top.get("number") or "").strip():
        return next((c for c in cands[1:RERANK_DEPTH] if c.get("catalogue_id")), top)
    return top


def rerank_report(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Dev only: how many scans each re-ranking changes, and whether each change helps or harms."""
    right = lambda o: card_of(o)  # noqa: E731
    out: dict[str, Any] = {}
    for method in ("paid_catalogue_first_name/v1", "paid_catalogue_first_any/v1"):
        c = Counter()
        for r in rows:
            before, after = r["outcomes"].get("paid_stored/v1"), r["outcomes"].get(method)
            if r.get("rerank_changed", {}).get(method):
                c["changed"] += 1
                c["card_wrong_to_right" if right(after) and not right(before) else
                  "card_right_to_wrong" if right(before) and not right(after) else "card_same"] += 1
                c["printing_" + ("fixed" if after == "CORRECT" and before != "CORRECT" else
                                 "broken" if before == "CORRECT" and after != "CORRECT" else "same")] += 1
                if after == "WRONG" and before != "WRONG":
                    c["new_wrong"] += 1
        keys = ("changed", "card_wrong_to_right", "card_right_to_wrong", "card_same", "printing_fixed", "printing_broken",
                "printing_same", "new_wrong")
        out[method] = {"scans": len(rows), **{k: c.get(k, 0) for k in keys}}
    return out


async def run(limit: int = 1000) -> dict[str, Any]:
    import io  # noqa: PLC0415

    import numpy as np  # noqa: PLC0415
    from app import free_number_reader as fr  # noqa: PLC0415
    from app.access_control import require_platform_admin  # noqa: PLC0415
    from app.db import create_pool, user_connection  # noqa: PLC0415
    from app.recognition_benchmark_api import PhotoUnavailable, read_kept_photo_bytes  # noqa: PLC0415
    from app.recognition_free_path_benchmark import allowed_owner_ids  # noqa: PLC0415
    from app.settings import get_settings  # noqa: PLC0415
    import picture_benchmark_readonly as bench  # noqa: PLC0415
    import picture_signal  # noqa: PLC0415
    import recall_replay as rr  # noqa: PLC0415
    import version_art_replay  # noqa: PLC0415
    import five_checks as fc  # noqa: PLC0415 - same folder (imported before the read check below uses ceiling)
    import ceiling  # noqa: PLC0415 - same folder: the gallery and the rank
    import recipes  # noqa: PLC0415 - same folder: R2-R6
    import recall  # noqa: PLC0415 - same folder: (a) shortlist recall, dev only
    import scan_refs  # noqa: PLC0415 - same folder: (a) the owner's scans as reference pictures, dev only
    import card_relative  # noqa: PLC0415 - same folder: card-relative name and number cuts, dev only
    import vector_recipe  # noqa: PLC0415 - same folder: the reader's nearest shortlist into R2's decision, dev only
    import label_truth  # noqa: PLC0415 - same folder: the founders' bench labels as a second truth source
    from app import card_boxes  # noqa: PLC0415 - the shared per-game boxes (static/card-boxes.json)
    from app import recognition_quick_index as qi  # noqa: PLC0415

    assert bench.statements_are_reads([GALLERY_URLS_SQL, rr.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL,
                                       picture_signal.REFS_SQL, DETAILS_SQL, PRINTINGS_SQL, ceiling.GALLERY_SQL,
                                       COVERAGE_SQL, FINGERPRINTS_SQL, NAME_SEARCH_SQL, VOTE_GAMES_SQL, *label_truth.SQL])
    picture_cache: dict = {}
    actor_text = os.environ.get("TCG_BENCHMARK_ACTOR_USER_ID", "").strip()
    if not actor_text:
        raise SystemExit("Set TCG_BENCHMARK_ACTOR_USER_ID to the founder's user id (a platform admin).")
    actor, settings, began = UUID(actor_text), get_settings(), time.perf_counter()
    service = rr._reader_service()
    embedder = None
    failures: Counter = Counter()
    exclusions: Counter = Counter()
    rows: list[dict[str, Any]] = []
    scanref_data: dict[str, dict] = {}
    vector_data: dict[str, dict] = {}         # the vector-shortlist recipe's candidates (never in the output)
    r7c_dump: list[dict] = []                 # BENCH_R7C_DUMP: dev scans' R7c inputs (a local file, never the output)
    card_relative_rows: dict[str, dict] = {}   # dev scans: the card-relative cuts recipe (never in the test rows)      # dev scans: photo vector, text, base-pool similarities (never in the output)
    pool = await create_pool(settings, min_size=1, max_size=2, context="scan_bench", application_name="scan-bench")
    request_id = f"scan-bench:{uuid4()}"
    try:
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            await require_platform_admin(connection)
            own = {str(r["owner_id"]) for r in await connection.fetch(bench.READ_SQL["own_owners"], actor)}
        owners = [UUID(o) for o in sorted(allowed_owner_ids(own, settings))]
        async with user_connection(pool, actor, request_id) as connection:   # the functions audit themselves
            photos = [dict(r) for r in await connection.fetch(bench.READ_SQL["photos"], owners)]
            answers = [dict(r) for r in await connection.fetch(rr.ANSWERS_SQL, owners)]
            details = [dict(r) for r in await connection.fetch(DETAILS_SQL, owners)]
        latest: dict[str, dict] = {}
        for photo in photos:
            run_id = str(photo.get("run_id") or "")
            if run_id and (run_id not in latest or str(photo.get("kept_at")) > str(latest[run_id].get("kept_at"))):
                latest[run_id] = photo
        feedback, paid_ms, paid = split_details(details)
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            prefixes = await fr._prefixes(connection)
            coverage = [dict(r) for r in await connection.fetch(COVERAGE_SQL)]
            games_seen = sorted({str(a.get("truth_system")) for a in answers if a.get("truth_system")})
            gallery_rows = [dict(r) for r in await connection.fetch(ceiling.GALLERY_SQL, games_seen, GALLERY_PER_GAME)]
            vote_games = [str(r["system_code"]) for r in await connection.fetch(VOTE_GAMES_SQL)]
            urls_by_game = await gallery_urls(connection, sorted(set(games_seen) | set(vote_games)))
        # First-stage experiment (9 Dec): the reader's nearest index for each game (its own lane). Outside any
        # transaction: the database closes one left idle for 10 s, and a build takes minutes (11 Dec crash).
        reader_indexes = await build_reader_indexes(settings, urls_by_game)
        if not indexes_ready(reader_indexes, sorted(urls_by_game)):
            progress("WARNING: not every reader index is READY: the vector first stage and voted-game results are void "
                     + str({g: (i or {}).get("state") for g, i in reader_indexes.items()}))
        vector_timing: dict[str, list] = {"round_trip_ms": [], "embed_ms": [], "search_ms": [], "refused": []}
        gallery_vecs: dict[str, list] = defaultdict(list)
        gallery_loaded = False
        async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
            fingerprint_rows = [dict(r) for r in await connection.fetch(FINGERPRINTS_SQL)]
        library = {UUID(str(r["id"])).hex: r for r in fingerprint_rows}
        # Rule 3 (11 Dec): how many card numbers each name has in its game's catalogue.
        name_index: dict[tuple, set] = defaultdict(set)
        name_rows: dict[tuple, list] = defaultdict(list)    # rule 4: every printing of a name, per game
        for r in fingerprint_rows:
            key = (r.get("system_code"), vector_recipe.base_name(r.get("name")))
            name_index[key].add(str(r.get("card_number") or ""))
            if r.get("image_url") and len(name_rows[key]) < UNION_PER_NAME:
                name_rows[key].append({k: r.get(k) for k in ("provider", "provider_id", "name", "language", "image_url",
                                                              "set_id", "rarity", "system_code")}
                                      | {"number": r.get("card_number")})
        vector_games_called: set = set()
        hash_index = qi.QuickIndex.empty().merged(qi.compact(fingerprint_rows), max_rows=500_000, stamp=None)
        del fingerprint_rows
        from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415
        whole_reader = RapidOCR(det_limit_side_len=2000, det_limit_type="max", intra_op_num_threads=service.THREADS,
                                inter_op_num_threads=1)
        # (a) recall experiments run on DEV scans only (Fable, 8 Dec): the frozen side of each scan's card.
        frozen_sides: dict[str, str] = {}
        frozen_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), SPLITS_FILE)
        if os.path.exists(frozen_path):
            import json  # noqa: PLC0415
            with open(frozen_path, encoding="utf-8") as handle:
                frozen_sides = json.load(handle).get("sides") or {}
        # Fable, 11 Dec: the session prior: the game of the seller's latest scan they had confirmed before this photo
        # (what the server knows at scan time). A tiebreak for an uncertain picture vote only.
        def _epoch(value):
            if value is None:
                return None
            if hasattr(value, "timestamp"):
                return value.timestamp()
            from datetime import datetime  # noqa: PLC0415
            try:
                return datetime.fromisoformat(str(value).replace(" ", "T").replace("Z", "+00:00")).timestamp()
            except ValueError:
                return None
        prior_of = vector_recipe.session_prior([
            {"run": run, "owner": str(ph.get("owner_id") or ""), "kept_at": _epoch(ph.get("kept_at")),
             "confirmed_at": _epoch((feedback.get(run) or {}).get("created_at"))
             if ph.get("label_outcome") in TIER_A_OUTCOMES else None,
             "confirmed_game": ph.get("label_system")} for run, ph in latest.items()])
        kept_answers: dict[str, dict] = {}
        kept_reason: dict[str, str | None] = {}
        for answer_row in answers:
            run_id = str(answer_row["run_id"])
            if run_id not in latest:
                continue
            kept_answers[run_id] = answer_row
            kept_reason[run_id] = tier_a_reason(answer_row, feedback.get(run_id), rr.answer_allowed(answer_row))
        # 11 Dec (lead): the founders' trusted bench labels beside the kept answers. BENCH_LABEL_TRUTH=0 = kept only.
        use_labels = os.getenv(LABEL_TRUTH_ENV, "1").strip() != "0"
        label_rows: list[dict] = []
        resolved: dict[str, dict] = {}
        if use_labels:
            async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                label_rows = [dict(r) for r in await connection.fetch(label_truth.LABELS_SQL, [UUID(k) for k in latest])]
                named = [l for l in label_rows if l.get("trusted") and l.get("level") in label_truth.TRUTH_LEVELS]
                cands = {str(l["id"]): label_truth.candidate_for(l, paid.get(str(l["run_id"]), []), rr.number_key)
                         for l in named}
                pids = sorted({str(x) for l in named for x in (l.get("provider_id"), (cands[str(l["id"])] or {}).get("provider_id")) if x})
                mapping = {(str(r["provider"]), str(r["provider_id"])): str(r["catalogue_id"])
                           for r in await connection.fetch(label_truth.MAPPING_SQL, pids)}
                reference = {}
                for r in await connection.fetch(label_truth.REFERENCE_SQL, pids):
                    reference.setdefault((str(r["provider"]), str(r["provider_id"])), dict(r))
                cat_ids = {str(x) for l in named for x in (l.get("catalogue_id"), (cands[str(l["id"])] or {}).get("catalogue_id")) if x}
                cat_ids |= set(mapping.values())
                catalogue = {str(r["catalogue_id"]): dict(r)
                             for r in await connection.fetch(label_truth.CATALOGUE_SQL, [UUID(c) for c in sorted(cat_ids)])}
            for l in named:
                resolved[str(l["id"])] = label_truth.resolve(l, paid.get(str(l["run_id"]), []), catalogue, mapping,
                                                             reference, rr.number_key)
        merged = label_truth.merge(kept_answers, kept_reason, label_rows, resolved, feedback,
                                   pane_uploads=PANE_TEST_UPLOADS, rank_bug=RANK_BUG, printing_unknown=PRINTING_UNKNOWN,
                                   tier_a_outcomes=TIER_A_OUTCOMES, same_number=rr.same_number, names_match=names_match,
                                   number_key=rr.number_key)
        truths: dict[str, dict] = merged["truths"]
        exclusions.update(merged["exclusions"])
        # The disputed scans' frozen side (counts only): a frozen test card's scan that is now disputed leaves test.
        disputed_frozen = Counter(
            str(frozen_sides.get(hashed_key(card_key(kept_answers[r])), "new")).split("_")[0]
            for r in merged["disputed_runs"] if r in kept_answers)
        progress(f"scanning {min(len(truths), limit) if limit else len(truths)} scans")
        for done_count, run_id in enumerate(sorted(truths)[:limit]):
            if done_count and done_count % 20 == 0:
                progress(f"{done_count} scans in {time.perf_counter() - began:.0f} s; failures {dict(failures.most_common(4))}")
            photo, truth = latest[run_id], truths[run_id]
            try:
                data = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            outcomes, ms, firsts = {}, {}, {}
            photo_vec = None              # the photo's whole-card vector, computed once per scan and reused by R2
            # 1. Today's free reader: number + name, then number + picture (the live free-first branches).
            started = time.perf_counter()
            first, reachable_card, reachable_printing, sharpness = None, False, False, None
            today_branch = None           # 12 Dec: which live branch gave today's answer (number+name / number+picture)
            record: dict[str, Any] = {}   # this scan's free-reader record (never the previous scan's, if the read fails)
            neighbour_kept = None         # #1594 on dev: None = not asked; True/False = the picture beat the neighbours
            strip_text = name_text = ""
            reads, card, snapped = [], None, None
            fetch_ms = 0.0
            blur: dict[str, Any] = {}
            pictures_row: dict[str, Any] = {}
            try:
                strip_text, name_text, _ = rr.read_in_process(service, data, fr.read_request_body)
                reads = fr.restricted_numbers(strip_text, prefixes)
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    candidates = await fr._candidates(connection, reads) if reads else {}
                record = fr.shadow_record(strip_text=strip_text, name_text=name_text, prefixes=prefixes,
                                          candidates=candidates, paid_number=None, ms_ocr=None, ms_total=0.0)
                snapped = record.get("snapped_number")
                from PIL import Image  # noqa: PLC0415
                with Image.open(io.BytesIO(data)) as raw:
                    card = bench.guide_card(raw.convert("RGB"), version_art_replay.GUIDE_FILL)
                import cv2  # noqa: PLC0415
                grey = cv2.cvtColor(np.asarray(card.convert("RGB").resize((630, 880))), cv2.COLOR_RGB2GRAY)
                sharpness = round(float(cv2.Laplacian(grey, cv2.CV_64F).var()), 1)
                with Image.open(io.BytesIO(data)) as raw:
                    rgb = np.asarray(raw.convert("RGB"))
                left, top_, card_w, card_h = service.card_box((rgb.shape[1], rgb.shape[0]), fr.STRIP_FILL)
                blur["sharpness_photo"] = sharpness_of(rgb)
                blur["photo_px"] = int(max(rgb.shape[:2]))
                blur["sharpness_bottom"] = sharpness_of(rgb, (left, top_ + card_h * service.LOWER_BAND[0], left + card_w,
                                                              min(rgb.shape[0], top_ + card_h * service.LOWER_BAND[1])))
                ms["free_read_only"] = round((time.perf_counter() - started) * 1000, 1)
                # Card-relative cuts (11 Dec), dev scans only: the card straightened, the name and number cut where
                # the game prints them, read by the same recogniser, through today's reader logic unchanged.
                if str(frozen_sides.get(hashed_key(card_key(truth)), "")).startswith("dev"):
                    try:
                        today_names = sorted(n for n in candidates.get(snapped, ())
                                             if fr.name_agrees(f"{name_text} | {strip_text}", [n])) if snapped else []
                        cr: dict[str, Any] = {"today": card_relative.text_outcome(
                            strip_text, name_text, snapped, bool(record.get("would_accept")),
                            today_names[0] if today_names else None, reads, truth, rr.same_number, fr.name_agrees)}
                        with Image.open(io.BytesIO(data)) as raw:
                            photo_rgb = raw.convert("RGB")
                        timer = card_relative.Timer()
                        straight = card_boxes.straighten(photo_rgb)
                        outline_ms = timer.ms()
                        relaxed = straight or card_boxes.straighten(photo_rgb, relaxed=True, box_fallback=False)
                        cr["outline"] = {"found": straight is not None, "found_relaxed": relaxed is not None,
                                         "share": (straight or relaxed).share_of_frame if (straight or relaxed) else None,
                                         "sides": (straight or relaxed).sides_found if (straight or relaxed) else 0,
                                         "method": straight.method if straight else None,
                                         "ms": outline_ms}
                        for variant, game in (("known_game", truth.get("truth_system")), ("any_game", None)):
                            if straight is None:          # no outline: today's cuts are kept, so nothing gets worse
                                cr[variant], cr[f"{variant}_ms"] = dict(cr["today"]), outline_ms
                                continue
                            timer = card_relative.Timer()
                            cuts = card_boxes.cuts_for(straight.card, game)
                            cr_strip = card_relative.read_cuts(service.read_image_scored, cuts["number"])
                            cr_name = card_relative.read_cuts(service.read_image_scored, cuts["name"])
                            cr_reads = fr.restricted_numbers(cr_strip, prefixes)
                            async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                                cr_candidates = await fr._candidates(connection, cr_reads) if cr_reads else {}
                            cr_record = fr.shadow_record(strip_text=cr_strip, name_text=cr_name, prefixes=prefixes,
                                                         candidates=cr_candidates, paid_number=None, ms_ocr=None, ms_total=0.0)
                            cr_snapped = cr_record.get("snapped_number")
                            cr_names = sorted(n for n in cr_candidates.get(cr_snapped, ())
                                              if fr.name_agrees(f"{cr_name} | {cr_strip}", [n])) if cr_snapped else []
                            cr[variant] = card_relative.text_outcome(
                                cr_strip, cr_name, cr_snapped, bool(cr_record.get("would_accept")),
                                cr_names[0] if cr_names else None, cr_reads, truth, rr.same_number, fr.name_agrees)
                            cr[f"{variant}_ms"] = round(outline_ms + timer.ms(), 1)
                        # fixed_name (the lead and 24-J, 11 Dec): no outline at all. Today's fixed box (card_box at the
                        # strip fill) taken as the card, only the NAME cut moved to where the game prints it (One Piece
                        # bottom, not today's top band; Fusion World's whole name line). Number read unchanged, so no
                        # wrong-outline risk.
                        timer = card_relative.Timer()
                        f_left, f_top, f_w, f_h = service.card_box((photo_rgb.width, photo_rgb.height), fr.STRIP_FILL)
                        fixed_card = photo_rgb.crop((round(f_left), round(f_top), round(f_left + f_w), round(f_top + f_h))
                                                    ).resize(card_boxes.CARD_OUT, Image.Resampling.BICUBIC)
                        fx_name = card_relative.read_cuts(service.read_image_scored,
                                                          card_boxes.cuts_for(fixed_card, truth.get("truth_system"))["name"])
                        fx_record = fr.shadow_record(strip_text=strip_text, name_text=fx_name, prefixes=prefixes,
                                                     candidates=candidates, paid_number=None, ms_ocr=None, ms_total=0.0)
                        fx_snapped = fx_record.get("snapped_number")
                        fx_names = sorted(n for n in candidates.get(fx_snapped, ())
                                          if fr.name_agrees(f"{fx_name} | {strip_text}", [n])) if fx_snapped else []
                        cr["fixed_name"] = card_relative.text_outcome(
                            strip_text, fx_name, fx_snapped, bool(fx_record.get("would_accept")),
                            fx_names[0] if fx_names else None, reads, truth, rr.same_number, fr.name_agrees)
                        cr["fixed_name_ms"] = timer.ms()
                        card_relative_rows[run_id] = cr
                    except Exception as exc:  # noqa: BLE001 - the experiment never costs today's figures
                        failures[f"CARD_RELATIVE_{type(exc).__name__}"] += 1
                refs, measured = [], {}
                if snapped:
                    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                        refs = [dict(r) for r in await connection.fetch(
                            picture_signal.REFS_SQL, picture_signal.number_forms(snapped, fr.fraction_variants))]
                if record.get("would_accept"):
                    names = sorted(n for n in candidates.get(snapped, ()) if fr.name_agrees(f"{name_text} | {strip_text}", [n]))
                    printings = [r for r in refs if names and fr.name_agrees(str(r.get("name") or ""), names[:1])]
                    one = printings[0] if len(printings) == 1 else None
                    first = card_ref(number=snapped, name=names[0] if names else None,
                                     provider_id=(one or {}).get("provider_id"), image_url=(one or {}).get("image_url"),
                                     language=(one or {}).get("language"), printing_known=one is not None)
                    today_branch = "NUMBER_NAME"
                if snapped and refs:
                    fetch_began = time.perf_counter()
                    pictures = await bench._fetch_pictures([r["image_url"] for r in refs[:picture_signal.MAX_REFERENCES]])
                    fetch_ms += (time.perf_counter() - fetch_began) * 1000
                    embedder = embedder or bench.Embedder()
                    measured = picture_signal.measure(card, refs[:picture_signal.MAX_REFERENCES], pictures, embedder,
                                                      version_art_replay.art_crop, truth, orb=(bench.orb_prepare, bench.orb_match))
                    margin_key = "art_margin" if (measured.get("references") or 0) > 1 else "whole_top"
                    pictures_row["same_number"] = {
                        "margin": float(measured.get(margin_key) or 0.0) if margin_key == "art_margin"
                        else float(measured.get("whole_top") or 0.0) - rr.PRODUCTION_PICTURE[2],
                        "right": bool(rr.same_number(measured.get("pick_number") or snapped, truth.get("truth_number"))
                                      and picture_signal.picture_right(measured, rr.PRODUCTION_PICTURE[0])),
                        "references": measured.get("references")}
                    rule, margin, floor = rr.PRODUCTION_PICTURE
                    if not record.get("would_accept") and picture_signal.picture_accepts(measured, margin, floor, rule):
                        first = card_ref(number=measured.get("pick_number") or snapped, name=measured.get("pick_name"),
                                         printing_right=picture_signal.picture_right(measured, rule), printing_known=True)
                        today_branch = "NUMBER_PICTURE"
                        if str(frozen_sides.get(hashed_key(card_key(truth)), "")).startswith("dev"):
                            forms = [f for n in confusable_neighbours(snapped) for f in picture_signal.number_forms(n, fr.fraction_variants)]
                            async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                                near = [dict(r) for r in await connection.fetch(picture_signal.REFS_SQL, forms)] if forms else []
                            near = [r for r in near if not rr.same_number(r.get("card_number") or r.get("number"), snapped)]
                            if not near:
                                neighbour_kept = True
                            else:
                                both = refs[:picture_signal.MAX_REFERENCES] + near[:max(1, picture_signal.MAX_REFERENCES - len(refs))]
                                both_pictures = await bench._fetch_pictures([r["image_url"] for r in both])
                                again = picture_signal.measure(card, both, both_pictures, embedder, version_art_replay.art_crop,
                                                               truth, orb=(bench.orb_prepare, bench.orb_match))
                                neighbour_kept = bool(picture_signal.picture_accepts(again, margin, floor, rule)
                                                      and rr.same_number(again.get("pick_number") or "", snapped))
                # 3. Oracle: is the true card reachable from what was read (a number read, or the name)?
                want = truth.get("truth_number")
                reachable_card = (any(rr.same_number(k, want) for k in candidates)
                                  or any(rr.same_number(r, want) for r in reads))
                if reachable_card:
                    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                        truth_refs = [dict(r) for r in await connection.fetch(
                            picture_signal.REFS_SQL, picture_signal.number_forms(want, fr.fraction_variants))]
                    ids = {str(p) for p in truth.get("truth_provider_ids") or [] if p}
                    urls = {str(u) for u in truth.get("truth_image_urls") or [] if u}
                    reachable_printing = any(str(r.get("provider_id")) in ids or str(r.get("image_url")) in urls for r in truth_refs)
            except Exception as exc:  # noqa: BLE001 - one bad photo never stops the bench
                failures[f"FREE_ERROR_{type(exc).__name__}"] += 1
            # The free reader's time: the read and lookups, plus the picture step without fetching reference pictures
            # (the live reader keeps them cached); fetch time is reported apart.
            ms["free_reader/fr1-today"] = round((time.perf_counter() - started) * 1000 - fetch_ms, 1)
            ms["picture_fetch"] = round(fetch_ms, 1)
            firsts["free_reader/fr1-today"] = first
            # 2. The stored paid answer (baseline, never truth).
            usable = [c for c in paid.get(run_id, []) if not c.get("hard_rejected")]
            top = usable[0] if usable else None
            firsts["paid_stored/v1"] = card_ref(number=top.get("number"), name=top.get("name"), language=top.get("language"),
                                                catalogue_id=top.get("catalogue_id"), provider_id=top.get("provider_id"),
                                                image_url=top.get("image_url"), printing_known=True) if top else None
            ms["paid_stored/v1"] = paid_ms.get(run_id)
            # Ranking question (12 Dec): dev scans only; a test scan keeps the stored paid answer as it was.
            dev_side = str(frozen_sides.get(hashed_key(card_key(truth)), "")).startswith("dev")
            snap_distance = record.get("snap_distance") if isinstance(record, dict) else None
            inexact_picture = today_branch == "NUMBER_PICTURE" and (snap_distance or 0) != 0
            firsts["free_reader/fr1-exact-number"] = None if (dev_side and inexact_picture) else firsts["free_reader/fr1-today"]
            firsts["free_reader/fr1-neighbours"] = None if neighbour_kept is False else firsts["free_reader/fr1-today"]
            ms["free_reader/fr1-neighbours"] = ms.get("free_reader/fr1-today")
            ms["free_reader/fr1-exact-number"] = ms.get("free_reader/fr1-today")
            rerank_changed = {}
            for mode in ("name", "any"):
                method = f"paid_catalogue_first_{mode}/v1"
                pick = catalogue_first(usable, mode) if dev_side else top
                rerank_changed[method] = bool(dev_side and pick is not top)
                firsts[method] = (card_ref(number=pick.get("number"), name=pick.get("name"), language=pick.get("language"),
                                           catalogue_id=pick.get("catalogue_id"), provider_id=pick.get("provider_id"),
                                           image_url=pick.get("image_url"), printing_known=True) if pick else None)
                ms[method] = paid_ms.get(run_id)
            firsts["oracle/v1"] = (card_ref(number=truth.get("truth_number"), name=truth.get("truth_name"),
                                            catalogue_id=truth.get("selected_catalogue_id") if reachable_printing else None,
                                            printing_known=reachable_printing)
                                   if reachable_card else None)
            ms["oracle/v1"] = None
            for method, chosen in firsts.items():
                outcomes[method] = classify(chosen, truth, rr.same_number)
            # The five checks on each method's first card and on the seller's printing (D2 addendum).
            checks: dict[str, Any] = {}
            truth_printing = None
            touched: list[dict] = []
            try:
                game = truth.get("truth_system") or truth.get("truth_game")
                numbers = [n for n in dict.fromkeys([truth.get("truth_number"), snapped,
                                                     (firsts["paid_stored/v1"] or {}).get("number")]) if n]
                printings: dict[str, list] = {}
                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                    for number in numbers:
                        printings[number] = [dict(r) for r in await connection.fetch(
                            PRINTINGS_SQL, picture_signal.number_forms(number, fr.fraction_variants))]
                urls = [r["image_url"] for rows_ in printings.values() for r in rows_
                        if r.get("image_url") and r["image_url"] not in picture_cache]
                pictures = await bench._fetch_pictures(urls) if urls and card is not None else {}
                embedder = embedder or bench.Embedder()
                scores = {n: (fc.picture_scores(card, rows_, pictures, embedder, version_art_replay.art_crop, picture_cache)
                              if card is not None else {}) for n, rows_ in printings.items()}

                def printing_of(ref, number):
                    rows_ = printings.get(number) or []
                    if not ref:
                        return None, {}
                    hit = next((r for r in rows_ if ref.get("provider_id") and str(r.get("provider_id")) == str(ref["provider_id"])), None)
                    hit = hit or next((r for r in rows_ if ref.get("image_url") and r.get("image_url") == ref["image_url"]), None)
                    return hit or {k: ref.get(k) for k in ("number", "name", "image_url")}, scores.get(number, {})

                ids = {str(p) for p in truth.get("truth_provider_ids") or [] if p}
                truth_rows = printings.get(truth.get("truth_number")) or []
                truth_printing = next((r for r in truth_rows if str(r.get("provider_id")) in ids), None) or next(
                    (r for r in truth_rows if r.get("image_url") in set(truth.get("truth_image_urls") or [])), None)
                targets = {"truth": (truth_printing or {"number": truth.get("truth_number"), "name": truth.get("truth_name")},
                                     scores.get(truth.get("truth_number"), {}))}
                free_first = firsts["free_reader/fr1-today"]
                if free_first and snapped and free_first.get("printing_right") is not None and scores.get(snapped):
                    best = max(scores[snapped], key=lambda u: scores[snapped][u]["art"])
                    free_first = {**free_first, "image_url": best}
                targets["free_reader/fr1-today"] = printing_of(free_first, snapped or (free_first or {}).get("number"))
                paid_first = firsts["paid_stored/v1"]
                targets["paid_stored/v1"] = printing_of(paid_first, (paid_first or {}).get("number"))
                for who, (printing, group_scores) in targets.items():
                    if not printing:
                        continue
                    touched.append({**printing, "game": game})
                    number_rows = printings.get(printing.get("number")) or printings.get(truth.get("truth_number")) or []
                    other_names = sorted({str(r.get("name")) for r in number_rows if r.get("name")} - {str(printing.get("name"))})
                    found = fc.five_checks(printing, game=game, reads=reads, strip_text=strip_text, name_text=name_text,
                                           scores=group_scores, same_number=rr.same_number, name_agrees=fr.name_agrees,
                                           other_names=other_names)
                    checks[who] = {"combination": fc.combination(found), "verified": fc.five_check_verified(found),
                                   "verdicts": {k: v["verdict"] for k, v in found.items()},
                                   "evidence": {k: v["evidence"] for k, v in found.items()}}
            except Exception as exc:  # noqa: BLE001 - the checks never stop the bench
                failures[f"CHECKS_ERROR_{type(exc).__name__}"] += 1
            # Fable's additions: the oracle by signal, the picture's place in its game's gallery, the card kind.
            oracle: dict[str, Any] = {"number": bool(reachable_card),
                                      "name": ((checks.get("truth") or {}).get("verdicts") or {}).get("name") == "AGREE",
                                      "set": ((checks.get("truth") or {}).get("verdicts") or {}).get("set") == "AGREE"}
            try:
                if card is not None:
                    embedder = embedder or bench.Embedder()
                    if not gallery_loaded:
                        gallery_loaded = True
                        blobs = await bench._fetch_pictures([g["image_url"] for g in gallery_rows])
                        from PIL import Image  # noqa: PLC0415
                        for g in gallery_rows:
                            blob = blobs.get(g["image_url"])
                            if blob is None:
                                continue
                            with Image.open(io.BytesIO(blob)) as raw:
                                gallery_vecs[str(g["system_code"])].append(embedder.embed(raw.convert("RGB")))
                    truth_url = (truth_printing or {}).get("image_url") or next(iter(truth.get("truth_image_urls") or []), None)
                    if truth_url and truth_url not in picture_cache:
                        blobs = await bench._fetch_pictures([truth_url])
                        if blobs.get(truth_url):
                            from PIL import Image  # noqa: PLC0415
                            with Image.open(io.BytesIO(blobs[truth_url])) as raw:
                                picture = raw.convert("RGB")
                                picture_cache[truth_url] = (embedder.embed(picture), embedder.embed(version_art_replay.art_crop(picture)))
                    same_game = gallery_vecs.get(str(truth.get("truth_system")), [])
                    if truth_url in picture_cache and same_game:
                        photo_vec = photo_vec if photo_vec is not None else embedder.embed(card)
                        truth_vec = picture_cache[truth_url][0]
                        place = ceiling.rank(photo_vec, truth_vec, same_game)
                        oracle.update(picture_rank=place, picture_top1=place <= 1, picture_top5=place <= 5, picture_top20=place <= 20)
                        sims = sorted([float(photo_vec @ g) for g in same_game] + [float(photo_vec @ truth_vec)], reverse=True)
                        pictures_row["gallery"] = {"margin": round(sims[0] - sims[1], 4) if len(sims) > 1 else 0.0,
                                                   "right": place <= 1, "gallery": len(same_game)}
            except Exception as exc:  # noqa: BLE001
                failures[f"GALLERY_ERROR_{type(exc).__name__}"] += 1
            oracle["any_text"] = oracle["number"] or oracle["name"] or oracle["set"]
            oracle["any"] = oracle["any_text"] or bool(oracle.get("picture_top20"))
            card_kind = "parallel / alt art" if bench.is_parallel(truth_printing or {}) else "standard"
            name_gaps = [{"game": p.get("game"), "number": p.get("number"), "language": p.get("language"), "name": p.get("name")}
                         for p in touched if fc.name_language_gap(p.get("name"), p.get("language"))]
            # R2-R6 features (Fable, 8 Dec): the picture's shortlist, each candidate's agreement with ALL text read.
            r2: dict[str, Any] = {}
            r6: dict[str, Any] = {}
            try:
                if card is not None:
                    r2_began = mark = time.perf_counter()
                    part: dict[str, float] = {}

                    def lap(name):
                        nonlocal mark
                        now = time.perf_counter()
                        part[name] = part.get(name, 0.0) + (now - mark) * 1000
                        mark = now
                    result_lines, _ = whole_reader(np.asarray(card.convert("RGB")))
                    whole_text = " | ".join(str(line[1]) for line in result_lines or [])
                    all_text = " | ".join(t for t in (name_text, strip_text, whole_text) if t)
                    lap("whole_read")
                    photo_hashes = [int(str(h), 16) for h in (photo.get("source_fingerprints") or []) if h]
                    hash_rows = hash_topn(hash_index, photo_hashes, HASH_SHORTLIST)
                    pool_rows = [{**{k: library[i].get(k) for k in ("provider", "provider_id", "name", "language",
                                                                    "image_url", "set_id", "rarity")},
                                  "number": library[i].get("card_number"), "source": "hash"} for i in hash_rows if i in library]
                    async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                        for number in dict.fromkeys(reads[:3]):
                            for r in await connection.fetch(PRINTINGS_SQL, picture_signal.number_forms(number, fr.fraction_variants)):
                                pool_rows.append({**dict(r), "source": "text_number"})
                        words = sorted({w for w in re.findall(r"[A-Za-z]{5,}", name_text or "")}, key=len, reverse=True)[:3]
                        if words:
                            for r in await connection.fetch(NAME_SEARCH_SQL, [f"%{w}%" for w in words]):
                                pool_rows.append({**dict(r), "source": "text_name"})
                    seen_urls, shortlist = set(), []
                    for r in pool_rows:
                        if r.get("image_url") and r["image_url"] not in seen_urls:
                            seen_urls.add(r["image_url"])
                            shortlist.append(r)
                    embedder = embedder or bench.Embedder()
                    lap("shortlist")
                    fetch_began = time.perf_counter()
                    pics = await bench._fetch_pictures([r["image_url"] for r in shortlist if r["image_url"] not in picture_cache])
                    r2_fetch_ms = (time.perf_counter() - fetch_began) * 1000
                    mark = time.perf_counter()
                    from PIL import Image  # noqa: PLC0415
                    new_refs = 0
                    for r in shortlist:
                        url = r["image_url"]
                        if url not in picture_cache and pics.get(url):
                            with Image.open(io.BytesIO(pics[url])) as raw:
                                picture = raw.convert("RGB")
                                picture_cache[url] = (embedder.embed(picture), embedder.embed(version_art_replay.art_crop(picture)))
                            new_refs += 1
                    lap("reference_vectors")        # live: read from the reader's feature store (CACHED_REFERENCE_MS each)
                    reused = photo_vec is not None
                    photo_whole = photo_vec if reused else embedder.embed(card)
                    photo_vec = photo_whole
                    photo_art = embedder.embed(version_art_replay.art_crop(card))
                    lap("photo_vector")
                    ranked = sorted((r for r in shortlist if r["image_url"] in picture_cache),
                                    key=lambda r: -float(picture_cache[r["image_url"]][0] @ photo_whole))[:20]
                    ids = {str(p) for p in truth.get("truth_provider_ids") or [] if p}
                    truth_card = {"number": truth.get("truth_number"), "name": truth.get("truth_name")}
                    cands = []
                    for r in ranked:
                        cands.append({k: r.get(k) for k in ("provider_id", "name", "number", "set_id", "rarity", "language",
                                                            "image_url", "source")}
                                     | {"sim": round(float(picture_cache[r["image_url"]][0] @ photo_whole), 4),
                                        "art": round(float(picture_cache[r["image_url"]][1] @ photo_art), 4),
                                        "agreement": recipes.agreement(all_text, r)})
                    lap("rank_agree")
                    photo_orb = bench.orb_prepare(card)
                    for k in recipes.KS:                # the geometric check for the best-agreeing candidate of each K
                        top = max(cands[:k], key=lambda c: c["agreement"]["score"], default=None)
                        if top is not None and "inliers" not in top and pics.get(top["image_url"]) is not None:
                            with Image.open(io.BytesIO(pics[top["image_url"]])) as raw:
                                top["inliers"] = int(bench.orb_match(bench.orb_prepare(raw.convert("RGB")), photo_orb)[0])
                    lap("orb")
                    part["added_with_reuse"] = (part["shortlist"] + part["rank_agree"] + part["orb"]
                                                + len(shortlist) * CACHED_REFERENCE_MS)
                    truth_at = next((i for i, c in enumerate(cands) if rr.same_number(c["number"], truth_card["number"])
                                     and names_match(c["name"], truth_card["name"]) is not False), None)
                    r2 = {"cands": cands, "truth_card_rank": truth_at,
                          "truth_printing_rank": next((i for i, c in enumerate(cands) if str(c.get("provider_id")) in ids), None),
                          "truth_in_hash": any(rr.same_number(library[i].get("card_number"), truth_card["number"]) for i in hash_rows if i in library),
                          "truth_in_text": any(rr.same_number(r.get("number"), truth_card["number"]) for r in pool_rows if r["source"] != "hash"),
                          "pool": len(shortlist), "ms": round((time.perf_counter() - r2_began) * 1000 - r2_fetch_ms, 1),
                          "ms_fetch": round(r2_fetch_ms, 1),
                          "ms_parts": {k: round(v, 1) for k, v in part.items()},
                          "photo_vector_reused": reused, "new_reference_vectors": new_refs}
                    # Pane-check suspects (9 Dec): how close the photo is to its own card's stock picture.
                    stock_urls = [str(u) for u in truth.get("truth_image_urls") or [] if u]
                    stock_missing = [u for u in stock_urls if u not in picture_cache]
                    stock_pics = await bench._fetch_pictures(stock_missing) if stock_missing else {}
                    for url in stock_missing:
                        if stock_pics.get(url):
                            with Image.open(io.BytesIO(stock_pics[url])) as raw:
                                picture = raw.convert("RGB")
                                picture_cache[url] = (embedder.embed(picture), embedder.embed(version_art_replay.art_crop(picture)))
                    stock_sims = [float(picture_cache[u][0] @ photo_whole) for u in stock_urls if u in picture_cache]
                    r2["stock_match"] = round(max(stock_sims), 4) if stock_sims else None
                    # (a) Shortlist recall variants and scan references: dev scans only (a card not yet in the frozen file counts
                    # as unknown). The vector first stage below runs on EVERY scan (11 Dec fix: R7c's test scoring needs it).
                    on_dev = str(frozen_sides.get(hashed_key(card_key(truth)), "")).startswith("dev")
                    if on_dev:
                        order = hash_order(hash_index, photo_hashes)
                        truth_refs = {"number": truth_card["number"], "name": truth_card["name"], "ids": ids,
                                      "urls": {str(u) for u in truth.get("truth_image_urls") or [] if u}}
                        text_cands = [r for r in pool_rows if r["source"] != "hash"]
                        frags = recall.fragments(all_text, name_text)
                        built = recall.pools(order, library, text_cands, frags, truth.get("truth_system"),
                                             lambda ref: recipes.agreement(all_text, {**ref, "number": ref.get("number") or ref.get("card_number")})["score"] > 0)
                        wanted = {r["image_url"] for p in built["pools"].values() if p for r in p if r.get("image_url")}
                        wanted |= set(truth_refs["urls"])     # the true stock picture, for "worst stock pictures"
                        missing = [u for u in wanted if u not in picture_cache]
                        more = await bench._fetch_pictures(missing) if missing else {}
                        for url in missing:
                            if more.get(url):
                                with Image.open(io.BytesIO(more[url])) as raw:
                                    picture = raw.convert("RGB")
                                    picture_cache[url] = (embedder.embed(picture), embedder.embed(version_art_replay.art_crop(picture)))

                        def vector_sim(ref):
                            vec = picture_cache.get(ref.get("image_url"))
                            return None if vec is None else float(vec[0] @ photo_whole)
                        # Scan references (Plan 25 D2 addendum): kept for the post-run comparison, dev only.
                        stock = [s for u in truth_refs["urls"] if (s := vector_sim({"image_url": u})) is not None]
                        # The same, cut to the card outline (11 Dec, Fable): desks, hands, sleeves and light shared by
                        # whole phone photos may be what links one card's scans to another's. Stock pictures are
                        # already just the card; the query and the scan references are what change.
                        outline_vec, base_outline, stock_outline = None, None, None
                        try:
                            with Image.open(io.BytesIO(data)) as raw:
                                straight_card = card_boxes.straighten(raw.convert("RGB"))
                            if straight_card is not None:
                                outline_vec = embedder.embed(straight_card.card)
                                def outline_sim(ref):
                                    vec = picture_cache.get(ref.get("image_url"))
                                    return None if vec is None else float(vec[0] @ outline_vec)
                                base_outline = [(sim, {k: r.get(k) for k in ("number", "card_number", "name", "provider_id", "image_url")}
                                                 | {"number": r.get("number") or r.get("card_number")})
                                                for r in built["pools"]["base"] if (sim := outline_sim(r)) is not None]
                                so = [s for u in truth_refs["urls"] if (s := outline_sim({"image_url": u})) is not None]
                                stock_outline = max(so) if so else None
                        except Exception as exc:  # noqa: BLE001 - never costs the photo-space figures
                            failures[f"SCANREF_OUTLINE_{type(exc).__name__}"] += 1
                        scanref_data[run_id] = {
                            "vec": photo_whole, "text": all_text, "urls": sorted(truth_refs["urls"]),
                            "sha": photo.get("sha256"), "owner": str(photo.get("owner_id") or ""),
                            "kept_at": photo.get("kept_at"),
                            "stock_sim": max(stock) if stock else None,
                            "vec_outline": outline_vec, "base_outline": base_outline, "stock_sim_outline": stock_outline,
                            "base": [(sim, {k: r.get(k) for k in ("number", "card_number", "name", "provider_id", "image_url")}
                                      | {"number": r.get("number") or r.get("card_number")})
                                     for r in built["pools"]["base"] if (sim := vector_sim(r)) is not None]}
                        variants = {}
                        base_top = recall.ranked(built["pools"]["base"], vector_sim)
                        for name in recall.VARIANTS:
                            if name == "union":
                                # Not `pool`: that name is the database pool closed at the end (8 Dec: the run crashed there).
                                candidates = base_top + [t for t in text_cands if t.get("image_url") not in {b.get("image_url") for b in base_top}]
                                card, printing = recall.found(candidates, truth_refs, rr.same_number, names_match)
                                variants[name] = {"card": card, "printing": printing, "pool": len(candidates)}
                                continue
                            candidates = built["pools"].get(name)
                            if candidates is None:
                                continue
                            top = recall.ranked(candidates, vector_sim)
                            card, printing = recall.found(top, truth_refs, rr.same_number, names_match)
                            variants[name] = {"card": card, "printing": printing, "pool": len(candidates)}
                    # First stage replaced (9 Dec): the reader's top K over the true game's whole gallery.
                    text_cands = [r for r in pool_rows if r["source"] != "hash"]
                    url_rows = {str(r.get("image_url")): r for r in library.values() if r.get("image_url")}
                    sent = time.perf_counter()
                    status, near = await reader_post(settings, "/v1/features/nearest", {
                        "index": truth.get("truth_system"), "k": max(recall.VECTOR_KS),
                        "fill": version_art_replay.GUIDE_FILL, "image_b64": base64.b64encode(data).decode()})
                    if status == 200:
                        vector_timing["round_trip_ms"].append((time.perf_counter() - sent) * 1000)
                        vector_timing["embed_ms"].append(near.get("embed_ms"))
                        vector_timing["search_ms"].append(near.get("search_ms"))
                        ranked_rows = [{**url_rows[n["url"]], "number": url_rows[n["url"]].get("card_number")}
                                       for n in near.get("nearest") or [] if n.get("url") in url_rows]
                        if on_dev:              # recall against the truth: dev only
                            for k in recall.VECTOR_KS:
                                card, printing = recall.found(ranked_rows[:k], truth_refs, rr.same_number, names_match)
                                variants[f"vector_k{k}"] = {"card": card, "printing": printing, "pool": len(ranked_rows[:k])}
                        # Recipe "vector shortlist" (11 Dec): these candidates into R2's decision, after the run.
                        vector_called_now = truth.get("truth_system")
                        # Rule 4 (Fable, 11 Dec): every card carrying a cleanly read number, and every card of a
                        # cleanly read name in this game, joins the candidates. Lookups in a short transaction;
                        # the pictures are fetched after it closes.
                        game_now = truth.get("truth_system")
                        union_rows: list[dict] = []
                        clean_now = sorted(vector_recipe.clean_numbers(all_text))
                        if clean_now:
                            async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                                for clean in clean_now[:4]:
                                    forms = picture_signal.number_forms(vector_recipe.lookup_forms(clean), fr.fraction_variants)
                                    union_rows += [dict(r) for r in await connection.fetch(PRINTINGS_SQL, forms)
                                                   if r["system_code"] == game_now]
                        for key in vector_recipe.clean_name_lines(all_text, lambda k: (game_now, k) in name_rows):
                            union_rows += name_rows[(game_now, key)]
                        union_rows = union_rows[:UNION_MAX]
                        want = [u for u in dict.fromkeys(str(r.get("image_url") or "") for r in list(union_rows) + list(text_cands))
                                if u and u not in picture_cache]
                        fetched_union = await bench._fetch_pictures(want) if want else {}
                        for url in want:
                            if fetched_union.get(url):
                                with Image.open(io.BytesIO(fetched_union[url])) as raw:
                                    picture = raw.convert("RGB")
                                    picture_cache[url] = (embedder.embed(picture), embedder.embed(version_art_replay.art_crop(picture)))
                        agree_began = time.perf_counter()
                        memo: dict = {}             # one per read text: printings sharing a name are scored once
                        v_cands = vector_recipe.candidates(
                            near.get("nearest") or [], url_rows, text_cands,
                            lambda url: (float(picture_cache[url][0] @ photo_whole) if url in picture_cache else None),
                            lambda c: recipes.agreement(all_text, c, memo),
                            lambda c: len(name_index.get((c.get("system") or truth.get("truth_system"),
                                                          vector_recipe.base_name(c.get("name"))), ())),
                            union_rows)
                        agree_ms_all = round((time.perf_counter() - agree_began) * 1000, 1)
                        # The live path (the lead, 11 Dec): agreement only for the reader's top 60 plus the text and
                        # union candidates, with a fresh per-text cache. Timed apart; the answers use the same scores.
                        top_began, memo_top = time.perf_counter(), {}
                        for c in v_cands:
                            if c["source"] != "vector" or (c["vrank"] is not None and c["vrank"] < vector_recipe.TOP_SCORED):
                                recipes.agreement(all_text, c, memo_top)
                        vector_data[run_id] = {"ms": round(vector_timing["round_trip_ms"][-1], 1), "cands": v_cands,
                                               "agree_ms": agree_ms_all,
                                               "agree_top_ms": round((time.perf_counter() - top_began) * 1000, 1),
                                               "first_of_game": truth.get("truth_system") not in vector_games_called,
                                               "union": len(union_rows),
                                               "union_computed": True,      # the rule-4 lookups ran for this scan
                                               # rules 1 and 3 need the read on both sides; never in the output
                                               "text": all_text}
                        vector_games_called.add(vector_called_now)
                        if on_dev and os.getenv(R7C_DUMP_ENV):
                            r7c_dump.append(r7c_dump_row(
                                run_id, all_text, near.get("nearest") or [], url_rows, text_cands, union_rows,
                                lambda url: (float(picture_cache[url][0] @ photo_whole) if url in picture_cache else None),
                                firsts.get("free_reader/fr1-today"), truth.get("truth_system")))
                    else:
                        vector_timing["refused"].append(str(near.get("error") or status))
                    # R7c, VOTED GAME (Fable, 11 Dec): nothing the scanner would not have. The game is voted from the
                    # photo's nearest pictures in EVERY game's index and the read text; the union and the name counts
                    # follow the voted game (or the top two games when the vote is uncertain). Every scan; reported dev only.
                    if run_id in vector_data:
                        try:
                            per_game, search_ms, embed_one = {}, [], None
                            calls_began = time.perf_counter()
                            image_b64 = base64.b64encode(data).decode()
                            for game in vote_games:
                                g_status, g_near = await reader_post(settings, "/v1/features/nearest", {
                                    "index": game, "k": max(recall.VECTOR_KS), "fill": version_art_replay.GUIDE_FILL,
                                    "image_b64": image_b64})
                                if g_status == 200:
                                    per_game[game] = g_near.get("nearest") or []
                                    search_ms.append(float(g_near.get("search_ms") or 0.0))
                                    embed_one = embed_one if embed_one is not None else g_near.get("embed_ms")
                            calls_ms = (time.perf_counter() - calls_began) * 1000
                            cand_began = time.perf_counter()
                            all_union: list[dict] = []
                            clean_all = sorted(vector_recipe.clean_numbers(all_text))
                            if clean_all:
                                async with user_connection(pool, actor, request_id, readonly_snapshot=True) as connection:
                                    for clean in clean_all[:4]:
                                        forms = picture_signal.number_forms(vector_recipe.lookup_forms(clean), fr.fraction_variants)
                                        all_union += [dict(r) for r in await connection.fetch(PRINTINGS_SQL, forms)]
                            name_keys = {g: vector_recipe.clean_name_lines(all_text, lambda k, g=g: (g, k) in name_rows)
                                         for g in vote_games}
                            vote = vector_recipe.vote_game(per_game, {str(r["system_code"]) for r in all_union if r.get("system_code")},
                                                           [g for g, keys in name_keys.items() if keys], text=all_text)
                            vote["prior"] = prior_of.get(run_id)

                            async def cands_for(games_):
                                near_ = vector_recipe.merged_nearest(per_game, games_, max(recall.VECTOR_KS))
                                rows_ = [r for r in all_union if r.get("system_code") in games_]
                                for g in games_:
                                    for key in name_keys.get(g) or ():
                                        rows_ += name_rows[(g, key)]
                                rows_ = rows_[:UNION_MAX]
                                want_ = [u for u in dict.fromkeys(str(r.get("image_url") or "") for r in rows_ + list(text_cands))
                                         if u and u not in picture_cache]
                                got_ = await bench._fetch_pictures(want_) if want_ else {}
                                for url in want_:
                                    if got_.get(url):
                                        with Image.open(io.BytesIO(got_[url])) as raw:
                                            picture = raw.convert("RGB")
                                            picture_cache[url] = (embedder.embed(picture), embedder.embed(version_art_replay.art_crop(picture)))
                                memo_: dict = {}
                                fallback = games_[0] if games_ else None
                                # Agreement only where R7c's list looks (the reader's top 60, text and union): the same
                                # answers, a fraction of the time (lead, 11 Dec: p95 was 1.7 s).
                                skipped = {"score": 0.0, "number": 0.0, "name": 0.0, "set": 0.0}
                                return vector_recipe.candidates(
                                    near_, url_rows, text_cands,
                                    lambda url: (float(picture_cache[url][0] @ photo_whole) if url in picture_cache else None),
                                    lambda c: (recipes.agreement(all_text, c, memo_)
                                               if c["source"] != "vector" or (c["vrank"] is not None
                                                                              and c["vrank"] < vector_recipe.TOP_SCORED)
                                               else skipped),
                                    lambda c: len(name_index.get((c.get("system") or fallback, vector_recipe.base_name(c.get("name"))), ())),
                                    rows_), len(rows_)
                            voted_cands, voted_union = await cands_for([vote["voted"]] if vote["voted"] else [])
                            # The two-game set only serves an uncertain picture vote at the largest threshold.
                            top2_cands, _ = ((await cands_for(vote["top2"]))
                                             if len(vote["top2"]) > 1 and vector_recipe.uncertain(vote, max(vector_recipe.VOTE_MARGINS))
                                             else (voted_cands, 0))
                            prior_cands = None
                            if (vote.get("prior") and vote["prior"] != vote["voted"] and vote["prior"] in vote["top2"]
                                    and vector_recipe.uncertain(vote, max(vector_recipe.VOTE_MARGINS))):
                                prior_cands, _ = await cands_for([vote["prior"]])
                            vector_data[run_id]["voted"] = {
                                "vote": vote, "cands": voted_cands, "cands_top2": top2_cands, "cands_prior": prior_cands,
                                "union": voted_union,
                                "union_computed": True, "games_answered": len(per_game),
                                "ms": {"all_games_calls_sequential": round(calls_ms, 1),
                                       "live_estimate_one_embed_plus_searches": round(float(embed_one or 0.0) + sum(search_ms), 1),
                                       "candidates_and_agreement": round((time.perf_counter() - cand_began) * 1000, 1)}}
                        except Exception as exc:  # noqa: BLE001 - the voted experiment never costs the run
                            failures[f"VOTED_{type(exc).__name__}"] += 1
                    if on_dev:
                        r2["recall"] = {"variants": variants, "voted_game": built["voted_game"], "game_wrong": built["game_wrong"],
                                        "fragments": {k: len(v) for k, v in frags.items()},
                                        "audit": recall.audit(order, library, truth_refs,
                                                              {k: (v["card"], v["printing"]) for k, v in variants.items()}),
                                        "new_reference_vectors": len(missing)}
                    # R6: the paid answer against our number read and our picture.
                    paid_top = firsts["paid_stored/v1"]
                    if paid_top:
                        rank = next((i for i, c in enumerate(cands) if rr.same_number(c["number"], paid_top.get("number"))), None)
                        r6 = {"read_disagrees": bool(snapped) and not rr.same_number(snapped, paid_top.get("number")),
                              "paid_card_rank": rank,
                              # the five checks' picture verdict on the paid card's own printing: another printing of
                              # that number leads it by the production margin
                              "picture_prefers_other_printing": ((checks.get("paid_stored/v1") or {}).get("verdicts") or {})
                              .get("picture") == "DISAGREE"}
            except Exception as exc:  # noqa: BLE001 - the recipes never stop the bench
                failures[f"R2_ERROR_{type(exc).__name__}"] += 1
            kept = str(photo.get("kept_at") or "")
            rows.append({"run": run_id[:8], "game": truth.get("truth_system") or truth.get("truth_game"),
                         "language": truth.get("truth_language"), "photo_era": rr.photo_era(data), "sharpness": sharpness,
                         "kept": kept[:10], "selected_catalogue_id": truth.get("selected_catalogue_id"),
                         "truth_number": truth.get("truth_number"), "truth_name": truth.get("truth_name"),
                         "outcomes": outcomes, "ms": ms, "checks": checks, "oracle": oracle, "card_kind": card_kind,
                         "rerank_changed": rerank_changed, "pictures": pictures_row,
                         "today_snap_distance": snap_distance, "name_gaps": name_gaps, **blur, "r2": r2, "r6": r6,
                         "recall": r2.pop("recall", None) if isinstance(r2, dict) else None,
                         "_scanref": scanref_data.pop(run_id, None), "run_full": run_id,
                         "card_relative": card_relative_rows.pop(run_id, None),
                         "_vector": vector_data.pop(run_id, None),
                         "founder_owner": str(photo.get("owner_id") or "") in own,
                         "truth_ids": [str(p) for p in truth.get("truth_provider_ids") or [] if p],
                         "card_id": truth.get("card_id"), "truth_level": truth.get("truth_level") or "PRINTING",
                         "truth_source": truth.get("truth_source") or "KEPT",
                         "today_branch": today_branch,
                         "truth_flags": [k for k in ("look_alike", "korean", "printing_unknown") if truth.get(k)],
                         "firsts": {m: {k: v for k, v in (f or {}).items() if k in ("number", "name", "provider_id")}
                                    for m, f in firsts.items()}})
    finally:
        await pool.close()
    if r7c_dump and os.getenv(R7C_DUMP_ENV):
        import json  # noqa: PLC0415
        with open(os.getenv(R7C_DUMP_ENV), "w", encoding="utf-8") as handle:
            json.dump({"bench_version": BENCH_VERSION, "scans": r7c_dump}, handle)
        progress(f"R7c inputs of {len(r7c_dump)} dev scans written to {R7C_DUMP_ENV}")
    # A label card known only by number and name joins the catalogue card of the same game and number (one physical
    # card never sits on both sides).
    aliases = label_truth.aliased_card_keys(rows, card_key, rr.number_key)
    for r in rows:
        if card_key(r) in aliases:
            r["card_id"] = aliases[card_key(r)]
    splits_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), SPLITS_FILE)
    scorings_so_far = 0
    if os.path.exists(splits_path):
        import json  # noqa: PLC0415
        with open(splits_path, encoding="utf-8") as handle:
            frozen_file = json.load(handle)
        splits = apply_frozen(rows, frozen_file["sides"])
        scorings_so_far = len(frozen_file.get("test_scorings") or [])
    else:
        splits = propose_splits(rows)
    for r in rows:
        r["split"] = splits["assignment"].get(card_key(r))
    score_test = os.getenv(SCORE_TEST_ENV, "").strip() == str(scorings_so_far + 1)
    # Scoring 2 is the ONE pre-registered scoring of R7c (Plan 25 D2, 11 Dec): the unlock scores R7c at its fixed point
    # and today's reader on the same test scans, aggregate only. Every other report stays dev only.
    scored = [r for r in rows if r.get("split") != "test"]
    recipe_report = recipes_report(rows, recipes, rr.same_number, False)
    # Test is scored only when a recipe is proposed, never read scan by scan: its rows carry no recipe detail.
    test_hidden = ("r2", "r6", "recall", "outcomes", "checks", "oracle", "firsts", "pictures", "truth_number", "truth_name",
                   "selected_catalogue_id", "name_gaps", "card_relative")
    dev_rows = [r for r in rows if str(r.get("split") or "").startswith("dev")]

    def right_card(row, chosen):
        return rr.same_number(chosen.get("number"), row.get("truth_number")) and names_match(chosen.get("name"), row.get("truth_name")) is not False
    r2_point = ((recipe_report.get("R2") or {}).get("dev_fit") or {}).get("point")
    scan_refs_report = scan_refs.report(
        dev_rows, card_key, rr.same_number, names_match,
        r2=lambda mode: scan_refs.r2_effect(dev_rows, card_key, r2_point, recipes.r2_decide, recipes.agreement,
                                            right_card, mode))
    # Fable 11 Dec: the same three-plus-one splits with query and references cut to the card outline. R2's shortlist
    # sims are photo-space, so R2 is not re-run here.
    scan_refs_outline = scan_refs.report(dev_rows, card_key, rr.same_number, names_match, space="outline")
    vector_report = vector_recipe.report(
        dev_rows, recipes, right_card, lambda r: (r.get("outcomes") or {}).get("free_reader/fr1-today", "SILENT"),
        card_of, blurred, scan_refs, card_key)
    r7c_report = vector_recipe.r7c_test_scoring(
        rows, recipes, right_card, lambda r: (r.get("outcomes") or {}).get("free_reader/fr1-today", "SILENT"),
        card_of, wilson, score_test, vector_report, scorings_so_far)
    dev_review = review_dev_wrongs(rows, vector_report, wilson)
    # 12 Dec: the 7249026 log line was cut at about 1 MB inside the rows. Rows are compact unless BENCH_FULL_ROWS=1.
    if os.getenv("BENCH_FULL_ROWS", "").strip() != "1":
        rows_out_keys = {"run", "split", "game", "language", "truth_level", "truth_source", "truth_flags", "outcomes",
                         "today_branch", "card_kind", "photo_px", "sharpness", "kept", "photo_era", "ms"}
    else:
        rows_out_keys = None
    public_rows = [{k: v for k, v in r.items() if k not in ("selected_catalogue_id", "card_id", "truth_ids", "_scanref", "run_full", "_vector")
                    and (rows_out_keys is None or k in rows_out_keys)
                    and not (str(r.get("split")) == "test" and k in test_hidden)} for r in rows]
    for r, pr in zip(rows, public_rows):
        pr["split"] = r["split"] = splits["assignment"].get(card_key(r))
    return {"mode": "SCAN_BENCH", "version": BENCH_VERSION, "methods": list(METHODS), "dev_review": dev_review,
            "truth": {"tier_a_scans": len(rows), "excluded": dict(exclusions), "photo_failures": dict(failures),
                      "bench_labels_used": use_labels, "sources": merged["counts"], "label_levels": merged["label_levels"],
                      "disputed_by_frozen_side": dict(disputed_frozen), "label_cards_joined_by_number": len(aliases),
                      "frozen_cards_present": sum(1 for k in {card_key(r) for r in rows} if hashed_key(k) in frozen_sides),
                      "new_cards_placed": splits.get("new_cards"),
                      "sides": label_truth.sides_report(rows, card_key),
                      "note": "tier A after = kept answers and trusted bench labels, less disputes and the shared "
                              "exclusions; counts by scan. Sides by physical card; frozen cards keep their side."},
            "test_lock": {"scored_this_run": score_test, "test_scorings_before": scorings_so_far,
                          "unlock": f"{SCORE_TEST_ENV}={scorings_so_far + 1} scores test once more (record it in "
                                    "bench_splits.json test_scorings and Plan 25 D2)",
                          "reports_cover": "dev only; the test side only in R7c_preregistered.test (aggregate)"
                                           if score_test else "dev only"},
            "mix": mix(rows),
            "scorecard": scorecard(scored, METHODS),
            "rerank_catalogue_first": rerank_report(scored),
            "five_checks": check_tables(scored, METHODS), "stock_picture_coverage": coverage,
            "oracle_by_signal": oracle_by_signal(scored), "misses_by_blur": misses_by_blur(scored, METHODS),
            "picture_margins": {"same_number_all": picture_margins(scored, "same_number"),
                                "same_number_dev": picture_margins(rows, "same_number", ["dev"]),
                                "gallery_all": picture_margins(scored, "gallery"),
                                "gallery_dev": picture_margins(rows, "gallery", ["dev"]),
                                "gallery_note": f"the true picture among {GALLERY_PER_GAME} random library pictures of its game: "
                                                "optimistic (the real library is larger)"},
            "name_language_gaps": name_language_gaps(scored), "recipes": recipe_report,
            "recall_dev": recall.report([r for r in rows if str(r.get("split") or "").startswith("dev")]),
            "scan_references_dev": scan_refs_report,
            "scan_references_outline_dev": scan_refs_outline,
            "card_relative_dev": card_relative.report(dev_rows, blurred),
            "R7_vector_shortlist_dev": vector_report,
            "R7c_voted_game_dev": vector_recipe.voted_report(
                rows, recipes, right_card, lambda r: (r.get("outcomes") or {}).get("free_reader/fr1-today", "SILENT"), card_of),
            "R7c_preregistered": r7c_report,
            "vector_firststage": {"indexes": reader_indexes,
                                  "all_indexes_ready": indexes_ready(reader_indexes, sorted(reader_indexes)), "refused": dict(Counter(vector_timing["refused"])),
                                  **{k: _quantiles(v) for k, v in vector_timing.items() if k != "refused"}},
            # Pane-check suspects (9 Dec): founder-owner tier-A scans whose photo nearly matches its own stock picture.
            # For review only: a reviewed run joins app/data/pane_test_uploads.json. Run ids in full (this report is
            # private to the founders), dev and test alike (it shows no result, only the match).
            "pane_check_suspects": {"threshold": PANE_SUSPECT_SIM, "runs": sorted(
                ({"run_id": r["run_full"], "stock_match": r["r2"]["stock_match"], "photo_px": r.get("photo_px"),
                  "game": r.get("game")} for r in rows if r.get("founder_owner") and isinstance(r.get("r2"), dict)
                 and (r["r2"].get("stock_match") or 0) >= PANE_SUSPECT_SIM), key=lambda x: -x["stock_match"])},
            "split_sides_hashed": {"sides": {hashed_key(k): v for k, v in sorted(splits["assignment"].items())}},
            "splits_proposed": {k: v for k, v in splits.items() if k != "assignment"},
            "rows": public_rows, "seconds": round(time.perf_counter() - began, 1), "ok": bool(rows)}
