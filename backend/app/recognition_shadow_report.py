"""Founder-only shadow report: how often OUR OWN engine's first suggestion was right.

Every scan still runs our own engine, and its first suggestion is kept next to
the seller's final answer (``recognition_feedback.engine_top_catalogue_id`` /
``engine_top_candidate_id``, migration 20261203090000; before it, the scan's
own ``top_catalogue_id`` and first ranked candidate).

Counted ONLY on scans whose final label came from us: the seller searched our
catalogue, picked one of our engine's suggestions, or it is our own stock
photo (``recognition_label_policy.SHADOW_REPORT_LABEL_SOURCES``). Scans where
the seller accepted CardSight's suggestion, or where that can no longer be
told, are left out entirely. No CardSight figure of any kind is computed or
shown (its terms forbid measuring with its results).

``GET /api/v1/recognition/shadow-accuracy?days=30``, split by game and the
chosen card's language.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder

from .access_control import require_platform_admin
from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .recognition_cardsight import provenance_ready
from .recognition_label_policy import SHADOW_REPORT_LABEL_SOURCES, training_label_sql

router = APIRouter(prefix="/api/v1/recognition", tags=["recognition"])

SHADOW_SQL = """
with latest as (
    select distinct on (f.run_id)
        f.run_id,f.outcome,f.selected_catalogue_id,f.created_at,
        {label_provenance} as label_provenance,
        {engine_top_catalogue} as engine_top_catalogue_id,
        {engine_top_candidate} as engine_top_candidate_id
    from tcg.recognition_feedback f
    where f.created_at >= now() - make_interval(days => $1)
    order by f.run_id,f.created_at desc,f.id desc
), labelled as (
    select l.*, r.top_catalogue_id
    from latest l
    join tcg.recognition_runs r on r.id=l.run_id
    where l.outcome<>'REJECTED_ALL'
      and l.selected_catalogue_id is not null
      and {label_filter}
)
select
    p.game,
    coalesce(nullif(btrim(p.language),''),'Unknown') as language,
    count(distinct l.run_id) as labelled,
    count(distinct l.run_id) filter (where
        l.selected_catalogue_id=coalesce(l.engine_top_catalogue_id,l.top_catalogue_id)
        or (c.catalogue_id is not null and c.catalogue_id=l.selected_catalogue_id)
        or (c.provider is not null
            and pr.attributes->>'source'='HUMAN_SELECTED_REFERENCE'
            and pr.attributes->>'provider'=c.provider
            and pr.attributes->>'provider_id'=c.provider_id)
    ) as engine_top_right
from labelled l
join tcg.catalogue_products p on p.id=l.selected_catalogue_id
left join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
left join tcg.recognition_candidates c on c.id=coalesce(l.engine_top_candidate_id,(
    select c2.id from tcg.recognition_candidates c2
    where c2.run_id=l.run_id and not c2.hard_rejected
    order by c2.rank limit 1))
group by 1,2
order by 1,2
"""


def shadow_sql(provenance_ready: bool) -> str:
    """The report query. With provenance: only our own label sources (never CardSight's)."""
    if provenance_ready:
        return (SHADOW_SQL.replace("{label_provenance}", "f.label_provenance")
                .replace("{engine_top_catalogue}", "f.engine_top_catalogue_id")
                .replace("{engine_top_candidate}", "f.engine_top_candidate_id")
                .replace("{label_filter}", training_label_sql("l", SHADOW_REPORT_LABEL_SOURCES, run_column="l.run_id")))
    # Before migration 20261203090000 CardSight was never called: every label is ours.
    return (SHADOW_SQL.replace("{label_provenance}", "null::text")
            .replace("{engine_top_catalogue}", "null::uuid")
            .replace("{engine_top_candidate}", "null::uuid")
            .replace("{label_filter}", "true"))


def _rate(right: int, total: int) -> float | None:
    return round(right / total, 4) if total else None


@router.get("/shadow-accuracy")
async def shadow_accuracy(
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(require_user)],
    days: int = Query(default=30, ge=1, le=365),
) -> dict[str, Any]:
    async with user_connection(request.app.state.db_pool, user.user_id, request.state.request_id,
                               readonly_snapshot=True) as connection:
        await require_platform_admin(connection)
        ready = await provenance_ready(connection)
        rows = await connection.fetch(shadow_sql(ready), days)
    groups = []
    total = right = 0
    for row in rows:
        labelled, correct = int(row["labelled"]), int(row["engine_top_right"])
        total, right = total + labelled, right + correct
        groups.append({"game": row["game"], "language": row["language"], "labelled_scans": labelled,
                       "engine_first_suggestion_right": correct, "accuracy": _rate(correct, labelled)})
    return jsonable_encoder({
        "window_days": days,
        "measures": "our own engine's first suggestion = the card the seller finally chose",
        "label_sources_counted": sorted(SHADOW_REPORT_LABEL_SOURCES),
        "label_provenance_recorded": ready,
        "by_game_language": groups,
        "total": {"labelled_scans": total, "engine_first_suggestion_right": right,
                  "accuracy": _rate(right, total)},
        "note": ("Scans whose answer came from the CardSight suggestion are not counted, and no CardSight "
                 "figure is computed (its terms forbid measuring with its results). The scans counted "
                 "are therefore not a random sample once CardSight is switched on."),
    })
