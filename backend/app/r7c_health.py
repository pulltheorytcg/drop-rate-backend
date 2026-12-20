"""R7c shadow health for founders (R7c live part 4, 12 Dec 2026): how often the shadow's card is the confirmed card.

Plan 25's 98% bar cannot be shown on the bench's test side, so it has to be met by live evidence: R7c's shadow answers
(provider_evidence.r7c_shadow, founder and test scans, part 3) against the card the seller confirmed.

Counted scans: a shadowed scan whose LATEST feedback is a seller confirmation of our own suggestion or search
(outcome CONFIRMED_TOP / CORRECTED_TO_CANDIDATE / CORRECTED_BY_SEARCH, provenance OUR_MODEL_SUGGESTION / OUR_SEARCH),
with a catalogue card, and NOT assisted by CardSight: the bench's tier-A rule (scan_bench.tier_a_reason). A CardSight
answer is never measured against. A shadow that failed (error) is counted apart.

Agreement is at card level, as the bench judged R7c: the same collector number (padding ignored) and names that do
not disagree (names in different scripts are compared on the number alone). Shown: agreed / answered, the Wilson 95%
interval, the split by branch (today's free reader first / R7c's fill-in) and by how the game was chosen, silences by
reason, and every wrong. The gate line: the interval's lower bound at 98% or more (about 190 answered with 0 wrong,
280 with 1, 370 with 2).

Founder only, read only: GET /api/v1/founder/recognition/r7c-shadow-health?since=YYYY-MM-DD
Every account through tcg.r7c_shadow_health_rows (migration 20261219235500); until it is applied, the founder's own
accounts only, and the answer says so.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, Iterable, Mapping
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from . import r7c
from .access_control import require_platform_admin, require_platform_admin_request
from .auth import AuthenticatedUser, require_user
from .db import user_connection

GATE = 0.98
Z = 1.96
SHADOW_START = date(2026, 12, 12)            # R7c live part 3: no shadow exists before this day
CONFIRMED_OUTCOMES = {"CONFIRMED_TOP", "CORRECTED_TO_CANDIDATE", "CORRECTED_BY_SEARCH"}
CONFIRMED_PROVENANCE = {"OUR_MODEL_SUGGESTION", "OUR_SEARCH"}
ROWS_SQL = "select * from tcg.r7c_shadow_health_rows($1)"
# Until the migration is applied: the same rows as the founder's own connection sees them (their own owners only).
OWN_ROWS_SQL = """
select r.id as run_id, r.created_at, r.provider_evidence->'r7c_shadow' as shadow,
       f.outcome as feedback_outcome, f.label_provenance, f.assist_provider, f.created_at as feedback_at,
       p.game as confirmed_game, p.card_number as confirmed_number, p.name as confirmed_name
from tcg.recognition_runs r
left join lateral (
    select fb.outcome, fb.label_provenance, fb.assist_provider, fb.created_at, fb.selected_catalogue_id
    from tcg.recognition_feedback fb where fb.run_id = r.id order by fb.created_at desc, fb.id desc limit 1
) f on true
left join tcg.catalogue_products p on p.id = f.selected_catalogue_id
where r.created_at >= $1 and r.provider_evidence ? 'r7c_shadow'
order by r.created_at
"""


def wilson(k: int, n: int, z: float = Z) -> list[float] | None:
    """The Wilson score interval for k of n (scan_bench.wilson)."""
    if not n:
        return None
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def answered_needed(wrong: int, gate: float = GATE) -> int:
    """The fewest answered scans whose interval's lower bound reaches the gate with this many wrong."""
    n = max(1, wrong)
    while (wilson(n - wrong, n) or [0.0])[0] < gate:
        n += 1
    return n


def _name_key(text: object) -> str:
    return "".join(ch for ch in str(text or "").replace("&amp;", "&").casefold() if ch.isalnum())


def names_agree(mine: object, truth: object) -> bool | None:
    """scan_bench.names_match: True / False in one script; None when they cannot be compared."""
    a, b = _name_key(mine), _name_key(truth)
    if not a or not b or a.isascii() != b.isascii():
        return None
    return a in b or b in a


def same_number(a: object, b: object) -> bool:
    """One collector number, padding ignored ("OP06-007" = "OP06-7", "020/187" = "20/187")."""
    na, nb = r7c.norm_number(a), r7c.norm_number(b)
    if na is not None and nb is not None:
        return na == nb
    return bool(str(a or "").strip()) and r7c.number_key({"number": a}) == r7c.number_key({"number": b}) \
        and str(a).count("/") == str(b).count("/")


def same_card(answer: Mapping[str, Any], number: object, name: object) -> bool:
    return same_number(answer.get("number"), number) and names_agree(answer.get("name"), name) is not False


def confirmed(row: Mapping[str, Any]) -> bool:
    """A measuring label under the CardSight label policy (recognition_label_policy: our engine's accuracy only on our
    own labels, never a known-wrong or pane-test scan), and the bench's stricter tier-A rule on top: a seller
    confirmation of our own suggestion or search, a card, and no CardSight assist at all."""
    from .recognition_label_policy import (  # noqa: PLC0415
        EXCLUDED_LABEL_RUN_IDS, PANE_TEST_UPLOAD_RUN_IDS, SHADOW_REPORT_LABEL_SOURCES, training_allowed)
    provenance, outcome = row.get("label_provenance"), row.get("feedback_outcome")
    run = str(row.get("run_id") or "").lower()
    return (outcome in CONFIRMED_OUTCOMES and provenance in CONFIRMED_PROVENANCE
            and training_allowed(provenance, outcome, SHADOW_REPORT_LABEL_SOURCES)
            and not row.get("assist_provider") and bool(row.get("confirmed_number"))
            and run not in EXCLUDED_LABEL_RUN_IDS and run not in PANE_TEST_UPLOAD_RUN_IDS)


def _shadow(row: Mapping[str, Any]) -> dict[str, Any]:
    value = row.get("shadow")
    if isinstance(value, str):
        import json  # noqa: PLC0415
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    return value if isinstance(value, dict) else {}


def tally(scored: Iterable[tuple[dict, bool]]) -> dict[str, Any]:
    items = list(scored)
    agreed = sum(1 for _, ok in items if ok)
    answered = len(items)
    interval = wilson(agreed, answered)
    return {"answered": answered, "agreed": agreed, "wrong": answered - agreed,
            "rate": round(agreed / answered, 4) if answered else None, "wilson95": interval,
            "meets_gate": bool(interval) and interval[0] >= GATE}


def number_reads(trained: Mapping[str, Any], confirmed_number: object) -> dict[str, Any]:
    """19 Dec 2026 (TCG_R7C_TRAINED_STRIP): on one confirmed scan, did the stock read and the trained read hold the
    confirmed card's clean number? Only clean numbers are stored by the shadow, never the read text."""
    truth = r7c.norm_number(confirmed_number)
    stock = {str(n) for n in trained.get("stock_numbers") or []}
    mine = {str(n) for n in trained.get("numbers") or []}
    return {"loaded": not trained.get("error"), "stock_right": bool(truth) and truth in stock,
            "trained_right": bool(truth) and truth in mine, "disagree": bool(trained.get("disagree")),
            "trained_wrong": bool(mine) and (not truth or truth not in mine)}


def trained_summary(reads: list[Mapping[str, Any]]) -> dict[str, Any]:
    """The live replay the 7 Dec pilot never recorded: the trained reader against the stock reader, confirmed scans."""
    loaded = [r for r in reads if r["loaded"]]
    return {"confirmed_scans": len(reads), "model_loaded_on": len(loaded),
            "stock_number_right": sum(r["stock_right"] for r in loaded),
            "trained_number_right": sum(r["trained_right"] for r in loaded),
            "gained": sum(1 for r in loaded if r["trained_right"] and not r["stock_right"]),
            "lost": sum(1 for r in loaded if r["stock_right"] and not r["trained_right"]),
            "trained_wrong_number": sum(r["trained_wrong"] for r in loaded),
            "reads_disagreed": sum(r["disagree"] for r in loaded)}


def report(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    shadowed = errors = 0
    silences: dict[str, int] = {}
    scored: list[tuple[dict, bool]] = []
    wrongs: list[dict[str, Any]] = []
    reads: list[dict[str, Any]] = []
    for row in rows:
        shadowed += 1
        shadow = _shadow(row)
        if shadow.get("error"):
            errors += 1
            continue
        if not confirmed(row):
            continue
        version = str(shadow.get("version") or "r7c-v2")
        trained = shadow.get("trained") if isinstance(shadow.get("trained"), dict) else None
        if trained is not None:
            reads.append(number_reads(trained, row.get("confirmed_number")))
        answer = shadow.get("answer") if isinstance(shadow.get("answer"), dict) else None
        if shadow.get("by") not in ("today", "r7c") or not answer:
            reason = str(shadow.get("reason") or "SILENT")
            silences[reason] = silences.get(reason, 0) + 1
            continue
        ok = same_card(answer, row.get("confirmed_number"), row.get("confirmed_name"))
        scored.append(({"by": shadow["by"], "version": version,
                        "account": "seller" if shadow.get("account") == "seller" else "listed", "game_by": shadow.get("game_by") or ("today" if shadow["by"] == "today" else None)}, ok))
        if not ok:
            wrongs.append({"run": str(row.get("run_id") or "")[:8],
                           "at": row["created_at"].isoformat() if hasattr(row.get("created_at"), "isoformat") else row.get("created_at"),
                           "branch": shadow["by"], "shadow": {k: answer.get(k) for k in ("number", "name")},
                           "confirmed": {"number": row.get("confirmed_number"), "name": row.get("confirmed_name"),
                                         "game": row.get("confirmed_game")},
                           "game": shadow.get("game"), "game_by": shadow.get("game_by"),
                           "confirmed_by": shadow.get("confirmed_by")})
    overall = tally(scored)
    by_game = sorted({meta["game_by"] for meta, _ in scored if meta["by"] == "r7c"} - {None})
    return {
        "shadowed": shadowed, "shadow_errors": errors,
        "confirmed": overall["answered"] + sum(silences.values()),
        "overall": overall,
        "by_branch": {"today": tally((m, ok) for m, ok in scored if m["by"] == "today"),
                      "r7c": tally((m, ok) for m, ok in scored if m["by"] == "r7c")},
        "r7c_by_game_vote": {g: tally((m, ok) for m, ok in scored if m["by"] == "r7c" and m["game_by"] == g)
                             for g in by_game},
        # 20 Dec 2026: founder and listed test accounts beside every other seller (TCG_R7C_SHADOW_ALL_ACCOUNTS). A
        # shadow recorded before the split is a founder or test account's.
        "by_account": {a: tally((m, ok) for m, ok in scored if m["account"] == a) for a in ("listed", "seller")},
        "by_version": {v: tally((m, ok) for m, ok in scored if m["version"] == v)
                       for v in sorted({m["version"] for m, _ in scored})},
        "trained_number_reads": trained_summary(reads),
        "silent": dict(sorted(silences.items(), key=lambda kv: -kv[1])),
        "wrongs": wrongs,
        "gate": {"lower_bound_at_least": GATE, "meets": overall["meets_gate"],
                 "answered_needed_with_wrongs_so_far": answered_needed(overall["wrong"]),
                 "answered_needed": {w: answered_needed(w) for w in (0, 1, 2)}},
    }


async def rows_for(connection: Any, since: datetime) -> tuple[list[Mapping[str, Any]], str]:
    """Every account's rows, or (until the migration is applied) the founder's own, and which it was."""
    import asyncpg  # noqa: PLC0415
    try:
        async with connection.transaction():         # a savepoint: a missing function leaves the read usable
            return list(await connection.fetch(ROWS_SQL, since)), "ALL_ACCOUNTS"
    except asyncpg.UndefinedFunctionError:
        return list(await connection.fetch(OWN_ROWS_SQL, since)), "FOUNDER_ACCOUNTS_ONLY"


router = APIRouter(prefix="/api/v1/founder/recognition", tags=["recognition"],
                   dependencies=[Depends(require_platform_admin_request)])


@router.get("/r7c-shadow-health")
async def r7c_shadow_health(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)],
                            since: date | None = Query(default=None)) -> dict:
    """Read only: the R7c shadow against the sellers' confirmed cards, from ``since`` (default: the shadow's start)."""
    start = since or SHADOW_START
    now = datetime.now(timezone.utc)
    begin = datetime(start.year, start.month, start.day, tzinfo=timezone.utc)
    if begin < now - timedelta(days=365) or begin > now:
        raise HTTPException(status_code=422, detail="since must be within the last 365 days")
    request_id = getattr(request.state, "request_id", None) or f"r7c-shadow-health:{uuid4()}"
    async with user_connection(request.app.state.db_pool, user.user_id, request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        rows, scope = await rows_for(connection, begin)
    return {"mode": "READ_ONLY", "since": start.isoformat(), "scope": scope, **report(rows),
            "note": "Counted: scans whose latest feedback confirms our own suggestion or search, with no CardSight "
                    "assist. Card level: same number, names that do not disagree."}
