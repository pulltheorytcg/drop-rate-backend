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
confirmation (rank bug), never one of the five printing-unknown cards, and only what the label policy allows.
Splits are PROPOSED here (by physical card, stratified by game), not frozen.
"""
from __future__ import annotations

import hashlib
import math
import os
import time
from collections import Counter, defaultdict
from typing import Any, Callable, Iterable, Mapping, Sequence
from uuid import UUID, uuid4

BENCH_VERSION = "bench1"
PRINTING_UNKNOWN = {"BT18-043", "BT18-004", "OP10-046", "OP10-111", "046/080", "046/80"}
RANK_BUG = ("2026-12-08T13:03", "2026-12-08T13:15")
TIER_A_OUTCOMES = {"CONFIRMED_TOP", "CORRECTED_TO_CANDIDATE", "CORRECTED_BY_SEARCH"}
TIER_A_PROVENANCE = {"OUR_MODEL_SUGGESTION", "OUR_SEARCH"}
WRONG_LIMIT = 0.02
TEST_MIN = 60
FOLDS = 5
OUTCOMES = ("CORRECT", "RIGHT_CARD_WRONG_PRINTING", "RIGHT_CARD_PRINTING_OPEN", "WRONG", "SILENT")

# The stored candidates, latest feedback time and assist, and paid reading time of each kept scan, through the
# narrow, audited read (database/migrations/20261208210000): row-level security hides other owners' runs from
# ordinary queries, which made the paid baseline 1 of 125 and skipped the other founder's exclusions.
DETAILS_SQL = "select * from tcg.benchmark_kept_scan_candidates($1::uuid[])"
PRINTINGS_SQL = """
select distinct on (image_url, provider_id) provider, provider_id, name, card_number as number, language, image_url, set_id,
       rarity, evidence->>'card_type' as card_type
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
    if str(answer.get("truth_number") or "").upper() in PRINTING_UNKNOWN:
        return "PRINTING_UNKNOWN"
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


# --- Splits (proposed, not frozen) ------------------------------------------------------------------

def card_key(scan: Mapping[str, Any]) -> str:
    return str(scan.get("selected_catalogue_id") or f"{scan.get('truth_number')}|{scan.get('truth_name')}")


def _h(text: str) -> int:
    return int(hashlib.sha256(text.encode()).hexdigest(), 16)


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


# --- The run ----------------------------------------------------------------------------------------

METHODS = ("free_reader/fr1-today", "paid_stored/v1", "oracle/v1")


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

    assert bench.statements_are_reads([rr.ANSWERS_SQL, fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL,
                                       picture_signal.REFS_SQL, DETAILS_SQL, PRINTINGS_SQL,
                                       COVERAGE_SQL])
    import five_checks as fc  # noqa: PLC0415 - same folder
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
        truths: dict[str, dict] = {}
        for answer_row in answers:
            run_id = str(answer_row["run_id"])
            if run_id not in latest:
                continue
            why = tier_a_reason(answer_row, feedback.get(run_id), rr.answer_allowed(answer_row))
            if why:
                exclusions[why] += 1
            else:
                truths[run_id] = answer_row
        for run_id in sorted(truths)[:limit]:
            photo, truth = latest[run_id], truths[run_id]
            try:
                data = await read_kept_photo_bytes(photo["object_key"], photo["sha256"], photo["size_bytes"])
            except PhotoUnavailable as exc:
                failures[str(exc) or "PHOTO_UNAVAILABLE"] += 1
                continue
            outcomes, ms, firsts = {}, {}, {}
            # 1. Today's free reader: number + name, then number + picture (the live free-first branches).
            started = time.perf_counter()
            first, reachable_card, reachable_printing, sharpness = None, False, False, None
            strip_text = name_text = ""
            reads, card, snapped = [], None, None
            fetch_ms = 0.0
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
                ms["free_read_only"] = round((time.perf_counter() - started) * 1000, 1)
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
                elif snapped and refs:
                    fetch_began = time.perf_counter()
                    pictures = await bench._fetch_pictures([r["image_url"] for r in refs[:picture_signal.MAX_REFERENCES]])
                    fetch_ms += (time.perf_counter() - fetch_began) * 1000
                    embedder = embedder or bench.Embedder()
                    measured = picture_signal.measure(card, refs[:picture_signal.MAX_REFERENCES], pictures, embedder,
                                                      version_art_replay.art_crop, truth, orb=(bench.orb_prepare, bench.orb_match))
                    rule, margin, floor = rr.PRODUCTION_PICTURE
                    if picture_signal.picture_accepts(measured, margin, floor, rule):
                        first = card_ref(number=measured.get("pick_number") or snapped, name=measured.get("pick_name"),
                                         printing_right=picture_signal.picture_right(measured, rule), printing_known=True)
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
            firsts["oracle/v1"] = (card_ref(number=truth.get("truth_number"), name=truth.get("truth_name"),
                                            catalogue_id=truth.get("selected_catalogue_id") if reachable_printing else None,
                                            printing_known=reachable_printing)
                                   if reachable_card else None)
            ms["oracle/v1"] = None
            for method, chosen in firsts.items():
                outcomes[method] = classify(chosen, truth, rr.same_number)
            # The five checks on each method's first card and on the seller's printing (D2 addendum).
            checks: dict[str, Any] = {}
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
            kept = str(photo.get("kept_at") or "")
            rows.append({"run": run_id[:8], "game": truth.get("truth_system") or truth.get("truth_game"),
                         "language": truth.get("truth_language"), "photo_era": rr.photo_era(data), "sharpness": sharpness,
                         "kept": kept[:10], "selected_catalogue_id": truth.get("selected_catalogue_id"),
                         "truth_number": truth.get("truth_number"), "truth_name": truth.get("truth_name"),
                         "outcomes": outcomes, "ms": ms, "checks": checks,
                         "firsts": {m: {k: v for k, v in (f or {}).items() if k in ("number", "name", "provider_id")}
                                    for m, f in firsts.items()}})
    finally:
        await pool.close()
    splits = propose_splits(rows)
    public_rows = [{k: v for k, v in r.items() if k != "selected_catalogue_id"} for r in rows]
    for r, pr in zip(rows, public_rows):
        pr["split"] = splits["assignment"].get(card_key(r))
    return {"mode": "SCAN_BENCH", "version": BENCH_VERSION, "methods": list(METHODS),
            "truth": {"tier_a_scans": len(rows), "excluded": dict(exclusions), "photo_failures": dict(failures)},
            "scorecard": scorecard(rows, METHODS),
            "five_checks": check_tables(rows, METHODS), "stock_picture_coverage": coverage,
            "splits_proposed": {k: v for k, v in splits.items() if k != "assignment"},
            "rows": public_rows, "seconds": round(time.perf_counter() - began, 1), "ok": bool(rows)}
