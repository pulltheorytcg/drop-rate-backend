"""Bounded union of new R2 starter references and existing collectible records.

Sports/figures are partial, modest-sized reference collections, unlike the
large TCG partitions. Publishing a starter must not replace the verified SQL
references or hide a collector's existing items. This explicit 5,000-row bound
fails closed rather than silently truncating either side. Larger coverage will
need a separately reviewed cursor merge, not an increased unchecked limit.
"""
from __future__ import annotations

import os

from fastapi import HTTPException

from . import catalogue_r2_live, r2_first_service

MAX_MERGED_ROWS = 5_000
SYSTEM_CATEGORIES = {"SPORTS_CARDS": "SPORTS", "FIGURES": "FIGURES"}
# The seller's verified records shown ahead of a large checklist. More than this many and the
# paged path is not used (the request keeps today's answer).
MAX_PAGED_CANONICAL_ROWS = 500


def paged_enabled() -> bool:
    """TCG_COLLECTIBLE_PAGED_BROWSE_ENABLED (default off).

    The football checklist (130,378 cards, loaded 15 Dec 2026) is far past the 5,000-row merge.
    Every Sports page without a set asked the file index for 5,001 rows, ran past the 12-second
    request limit (504 on all 5 attempts, 15 to 18 Dec) and would have answered "Choose a set"
    anyway. With the switch on, a checklist too large to merge is read one page at a time.
    """
    return os.getenv("TCG_COLLECTIBLE_PAGED_BROWSE_ENABLED", "false").lower() in {"true", "1"}


def football_value_sort(system_code, requested_sort, whole_line) -> str | None:
    """The whole football checklist by value (football_prices, 20 Dec 2026), or None.

    Only with the football display and the file value order both on: priced checklist rows come
    first by their own printing's figure, unpriced rows follow in name order (one walk of the
    price index, then the name page). Off: the whole-line list stays paged in name order.
    """
    from . import football_prices, r2_first_value_sort
    if (system_code == "SPORTS_CARDS" and whole_line and requested_sort in ("value_desc", "value_asc")
            and football_prices.display_enabled() and r2_first_value_sort.enabled()):
        return requested_sort
    return None


async def _paged(connection, browser, canonical, *, reference_options, sort, q, limit, offset,
                 slab_search, slab):
    """One page of [verified canonical records, then the checklist in its own index order].

    Returns None when the checklist is small enough for the exact merge, or the canonical side
    is too large to place first: the caller then runs the unchanged merge. Nothing is dropped
    or repeated across pages: position n is canonical[n] below len(canonical), else checklist
    row n - len(canonical). Exactly one indexed page is read; never 5,001 rows.
    """
    from .catalogue_collectibles import with_collectible_details
    if len(canonical) > MAX_PAGED_CANONICAL_ROWS:
        return None
    ordered = browser._sort_explicit_reference_rows(canonical, sort=sort, q=q)
    head = ordered[offset:offset + limit]
    wanted = limit - len(head)
    references = await r2_first_service.browse(connection, **reference_options,
        limit=max(wanted, 1), offset=max(offset - len(ordered), 0))
    total = references.get("total_count")
    if type(total) is not int or total + len(ordered) <= MAX_MERGED_ROWS:
        return None
    reference_rows = references["items"][:wanted]
    enriched = {row["key"]: row for row in await with_collectible_details(connection, head)}
    output = [enriched.get(row["key"], row) for row in head] + reference_rows
    merged_total = len(ordered) + total
    if slab_search:
        output = [row for row in output if browser.slab_candidate_supported(row, **slab)]
    return {"items": [browser.with_artwork_path(browser.with_signed_mirror(row)) for row in output],
        "has_more": offset + limit < merged_total, "total_count": merged_total, "offset": offset,
        "catalogue_scope": "R2_REFERENCE_PLUS_CANONICAL", "includes_r2_metadata": bool(reference_rows),
        "coverage": "PARTIAL_REFERENCE_CATALOGUE", "ordering": "CANONICAL_FIRST_THEN_REFERENCE",
        "slab_review_required": slab_search,
        "slab_search_bounded": slab_search and offset + limit < merged_total}


async def browse_collectibles(connection, *, owner_id, q="", system_code="", language="",
                             category="", set_id="", provider=None, product_type="",
                             owned="all", sort="name", limit=40, offset=0,
                             slab_number="", slab_name="", slab_set="", browse_group="", picture_first=False):
    from . import catalogue_browser as browser
    from .catalogue_collectibles import with_collectible_details
    from .catalogue_browse_groups import validate_browse_group

    try:
        validate_browse_group(browse_group, category=category, system_code=system_code)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    group_options = {"browse_group": browse_group} if browse_group else {}

    expected_category = SYSTEM_CATEGORIES.get(system_code)
    if expected_category is None or category not in ("", expected_category):
        return {"items": [], "has_more": False, "total_count": 0, "offset": offset}
    if offset > MAX_MERGED_ROWS:
        raise HTTPException(422, "Choose a set or narrow the collectible search")
    reference_rows = []
    # A value order is applied once, to the merged rows below (priced first,
    # unpriced after in name order), so each backend is read in name order.
    requested_sort, sort = sort, "name" if sort.startswith("value_") else sort
    slab_search = bool(slab_number or slab_name or slab_set)
    # The paged path has no value order. A whole-line list with no set and no search text is
    # too large to merge and sort in one request (it timed out, 15-18 Dec), so there a value
    # order is served paged in name order; a set or a search is merged and value-ordered below.
    whole_line = not set_id and not (q or "").strip() and not slab_search
    if owned != "owned" and paged_enabled() and (requested_sort == sort or whole_line):
        query, params = browser.product_query(owner_id=owner_id, q=q, system_code=system_code,
            language=language, category=expected_category, set_id=set_id, provider=provider,
            product_type=product_type, owned=owned, sort=sort, limit=MAX_MERGED_ROWS, offset=0,
            **group_options)
        canonical = [dict(row) for row in await catalogue_r2_live.fetch(connection, query, params, None)]
        reference_sort = football_value_sort(system_code, requested_sort, whole_line) or sort
        paged_options = dict(sort=sort, q=q, limit=limit, offset=offset, slab_search=slab_search,
                             slab=dict(card_name=slab_name, card_number=slab_number, set_name=slab_set))
        reference_options = dict(owner_id=owner_id, q=q, system_code=system_code, language=language,
                                 category=expected_category, set_id=set_id, provider=provider,
                                 product_type=product_type, owned=owned, **group_options,
                                 **({"picture_first": True} if picture_first else {}))
        try:
            page = await _paged(connection, browser, canonical,
                                reference_options={**reference_options, "sort": reference_sort}, **paged_options)
        except HTTPException as exc:
            if reference_sort == sort or exc.status_code != 422:
                raise
            # More priced football rows than one exclusion list holds: name order, as before.
            page = await _paged(connection, browser, canonical,
                                reference_options={**reference_options, "sort": sort}, **paged_options)
        if page is not None:
            return page
    if owned != "owned":
        references = await r2_first_service.browse(connection, owner_id=owner_id,
            q=q, system_code=system_code, language=language, category=expected_category,
            set_id=set_id, provider=provider, product_type=product_type, owned=owned,
            sort=sort, limit=MAX_MERGED_ROWS + 1, offset=0, **group_options)
        if references["has_more"] or len(references["items"]) > MAX_MERGED_ROWS:
            raise HTTPException(422, "Choose a set or narrow the collectible search")
        reference_rows = references["items"]
    # The existing owner-authorized SQL path retains its RLS, physical values,
    # released-only filters and canonical identity rules. No SQL writes occur.
    query, params = browser.product_query(owner_id=owner_id, q=q, system_code=system_code,
        language=language, category=expected_category, set_id=set_id, provider=provider,
        product_type=product_type, owned=owned, sort=sort, limit=MAX_MERGED_ROWS, offset=0,
        **group_options)
    # Canonical SQL directly, never the published snapshot. This 5,000-row
    # query is not an indexed page, so with a snapshot it went to the whole
    # snapshot-to-JSON fallback, which ran past the 12-second request limit:
    # Sports and Figures showed nothing (4 Dec 2026). The direct query reads
    # only this system's few verified records (about 20 ms).
    canonical = [dict(row) for row in await catalogue_r2_live.fetch(connection, query, params, None)]
    if len(canonical) + len(reference_rows) > MAX_MERGED_ROWS:
        raise HTTPException(422, "Choose a set or narrow the collectible search")
    merged = browser._sort_explicit_reference_rows([*canonical, *reference_rows], sort=requested_sort, q=q)
    if picture_first:
        # Pictured rows first in the default value order (browse_pictures.py, switch default off);
        # each group keeps the order above. Football: only a held copy counts as a picture.
        from . import browse_pictures
        await browse_pictures.mark_football_copies(connection, reference_rows)
        merged = browse_pictures.stable_rank_sort(merged)
    page = merged[offset:offset + limit]
    # Only enrich the visible canonical page. The legacy enrichment intentionally
    # removes unchecked embedded details, so don't feed the R2 partial forms to it.
    canonical_page = [row for row in page if not row["key"].startswith("x:")]
    enriched = {row["key"]: row for row in await with_collectible_details(connection, canonical_page)}
    output = [enriched.get(row["key"], row) for row in page]
    if slab_search:
        output = [row for row in output if browser.slab_candidate_supported(
            row, card_name=slab_name, card_number=slab_number, set_name=slab_set)]
    return {"items": [browser.with_artwork_path(browser.with_signed_mirror(row)) for row in output],
        "has_more": offset + limit < len(merged), "total_count": len(merged), "offset": offset,
        "catalogue_scope": "R2_REFERENCE_PLUS_CANONICAL", "includes_r2_metadata": bool(reference_rows),
        "coverage": "PARTIAL_REFERENCE_CATALOGUE", "slab_review_required": slab_search,
        "slab_search_bounded": slab_search and offset + limit < len(merged)}


async def sets_collectibles(connection, *, owner_id, system_code, language="", q="", limit=40, offset=0,
                            browse_group=""):
    """Keep existing canonical sets alongside the small published starter sets."""
    from . import catalogue_browser as browser
    from .catalogue_browse_groups import validate_browse_group
    try:
        validate_browse_group(browse_group, system_code=system_code)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    group_options = {"browse_group": browse_group} if browse_group else {}
    if system_code not in SYSTEM_CATEGORIES:
        return {"items": [], "has_more": False, "total_count": 0, "offset": offset}
    if offset > MAX_MERGED_ROWS:
        raise HTTPException(422, "Narrow the collectible set search")
    reference_page = await r2_first_service.sets(connection, owner_id=owner_id,
        system_code=system_code, language=language, q=q, limit=MAX_MERGED_ROWS + 1, offset=0,
        **group_options)
    live = None if browse_group else await catalogue_r2_live.read(connection)
    if browse_group:
        query, params = browser.sets_query(owner_id=owner_id, system_code=system_code,
            language=language, q=q, limit=MAX_MERGED_ROWS, offset=0, browse_group=browse_group)
    else:
        query, params = browser.SETS_SQL, [owner_id, [system_code], language, q, MAX_MERGED_ROWS + 1, 0]
    canonical = await catalogue_r2_live.fetch(connection, query, params, live)
    if reference_page["has_more"] or len(reference_page["items"]) + len(canonical) > MAX_MERGED_ROWS:
        raise HTTPException(422, "Narrow the collectible set search")
    # Provider/system/language/set identity is exact; names alone never merge.
    unique = {}
    for row in [*canonical, *reference_page["items"]]:
        identity = tuple(row.get(field) for field in ("provider", "system_code", "language", "set_id"))
        unique[identity] = dict(row)
    rows = sorted(unique.values(), key=lambda row: (
        str(row.get("set_name") or row.get("name") or "").casefold(),
        str(row.get("provider") or ""), str(row.get("language") or ""), str(row.get("set_id") or "")))
    return {"items": [browser.set_metadata_only(row) for row in rows[offset:offset+limit]],
        "has_more": offset + limit < len(rows), "offset": offset, "total_count": len(rows),
        "catalogue_scope": "R2_REFERENCE_PLUS_CANONICAL", "coverage": "PARTIAL_REFERENCE_CATALOGUE"}
