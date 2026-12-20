"""Highest (or lowest) value first for the file-stored catalogues.

Magic, Yu-Gi-Oh!, Lorcana, sports cards and figures are listed from files, and
their prices are the stored guides in ``tcg.r2_first_cardmarket_guides``. A
value order therefore joins the two:

* A listing of up to ``KEY_LIMIT`` matches (a set, a search, a collection): the
  matching keys go to ONE query that ranks them by their guide and returns only
  the page. Equal values keep name order.
* A larger listing (a whole game, a big group): the guides are read in value
  order, a chunk at a time, through the value index, and each chunk is checked
  against the same listing filters. Equal values are ordered by key.

Either way a row counts as priced only when the page would show its price
(``r2_first_cardmarket.SHOWN_GUIDE_RULE`` and the same file generation), every
priced row comes before every unpriced one, and unpriced rows keep name order.
Nothing is written. No guide is ever given to another printing: the order only
reads the guide stored against the row's own key.
"""
from __future__ import annotations

import asyncio
import os

from fastapi import HTTPException

from . import r2_first_catalogue as codec
from .r2_first_cardmarket import SHOWN_GUIDE_RULE, _ready

KEY_LIMIT = codec.MAX_OWNED_KEYS
CHUNK_MIN, CHUNK_MAX = 250, 5_000
# The guides of every game in scope, twice over. A walk never reads more.
WALK_LIMIT = 400_000
NARROW = "Choose a set or narrow the search before browsing further"

KEYED_SQL = """-- R2_FIRST_VALUE_ORDER_KEYED: one page of the given keys, by shown guide value
select k.key,{value} as market_value_minor
from unnest($1::text[]) with ordinality as k(key,ord)
left join tcg.r2_first_cardmarket_guides g
  on g.reference_key=k.key and g.source_manifest_sha256=any($2::text[])
 and g.""" + SHOWN_GUIDE_RULE.replace(" and ", " and g.") + """{football}
order by ({value} is null),{value} {direction},k.ord
limit $3 offset $4"""

WALK_SQL = """-- R2_FIRST_VALUE_ORDER_WALK: the next guides in value order, per game through the value index
select g.reference_key,g.system_code,g.market_value_minor
from unnest($1::text[]) as s(code) cross join lateral (
  select reference_key,system_code,market_value_minor from tcg.r2_first_cardmarket_guides
  where system_code=s.code and source_manifest_sha256=any($2::text[])
    and """ + SHOWN_GUIDE_RULE + """{after}
  order by market_value_minor {direction},reference_key {direction} limit $3) g{football}
order by market_value_minor {direction},reference_key {direction} limit $3"""


def enabled() -> bool:
    return os.getenv("TCG_R2_VALUE_SORT_ENABLED", "false").lower() in {"true", "1"}


def _football() -> bool:
    # Football checklist rows rank by their own printing's figure (football_prices.py) exactly
    # when the page would show it: the display switch decides both, and only once its table exists.
    from . import football_prices
    return football_prices.display_enabled() and football_prices._READY.get("prices") is True


def keyed_sql(descending: bool) -> str:
    from . import football_prices
    football = _football()
    return KEYED_SQL.format(direction="desc" if descending else "asc",
                            value="coalesce(g.market_value_minor,f.price_gbp_minor)" if football else "g.market_value_minor",
                            football=football_prices.keyed_join() if football else "")


def walk_sql(descending: bool, *, resume: bool) -> str:
    from . import football_prices
    direction = "desc" if descending else "asc"
    after = ("\n    and (market_value_minor,reference_key)" + ("<" if descending else ">")
             + "($4::bigint,$5::text)") if resume else ""
    football = football_prices.walk_union(direction, after) if _football() else ""
    return WALK_SQL.format(direction=direction, after=after, football=football)


async def page(connection, snapshots, *, filters, descending, limit, offset, view, name_page):
    """One value-ordered page. ``filters`` are the listing's ``Snapshot`` filters.

    ``view(row, digest)`` shapes a stored record; ``name_page(exclude_keys,
    limit, offset)`` is the existing name-ordered page, used for the unpriced tail.
    """
    counts = await asyncio.to_thread(lambda: [s.match_count(**filters) for s in snapshots])
    total = sum(counts)
    result = {"items": [], "total_count": total, "offset": offset, "has_more": offset + limit < total,
              "metadata_only": True, "price_sort_available": True}
    if not total or offset >= total:
        return result
    ready = await _ready(connection)
    from . import football_prices
    if football_prices.display_enabled():
        await football_prices._ready(connection)
    manifests = sorted({s.manifest_digest for s in snapshots})
    if total <= KEY_LIMIT:
        def collect():
            pairs = []
            for index, snapshot in enumerate(snapshots):
                if counts[index]:
                    pairs.extend((name, key, index) for name, key in snapshot.match_keys(**filters))
            pairs.sort()
            return pairs
        pairs = await asyncio.to_thread(collect)
        owner = {key: index for _, key, index in pairs}
        ordered = [key for _, key, _ in pairs]
        if ready:
            chosen = [row["key"] for row in await connection.fetch(
                keyed_sql(descending), ordered, manifests, limit, offset)]
        else:
            chosen = ordered[offset:offset + limit]

        def read():
            items = []
            for key in chosen:
                snapshot = snapshots[owner[key]]
                row = snapshot.get(key)
                if row is not None:
                    items.append(view(row, snapshot.manifest_digest))
            return items
        result["items"] = await asyncio.to_thread(read)
        return result

    # A large listing: walk the guides in value order until the page is filled.
    need, found, by_system = offset + limit, [], {}
    for index, snapshot in enumerate(snapshots):
        if counts[index]:
            by_system.setdefault(snapshot.system_code, []).append(snapshot)
    systems, owner = sorted(by_system), {}
    exhausted, walked, cursor = not ready, 0, None
    chunk = min(CHUNK_MAX, max(CHUNK_MIN, need + need // 4))
    while not exhausted and len(found) < need:
        rows = await connection.fetch(walk_sql(descending, resume=cursor is not None), systems, manifests,
                                      chunk, *(cursor or ()))
        walked += len(rows)
        if walked > WALK_LIMIT:
            raise HTTPException(422, NARROW)

        def check():
            kept = {}
            for system, group in by_system.items():
                keys = [row["reference_key"] for row in rows if row["system_code"] == system]
                for snapshot in group:
                    for key in snapshot.matching(keys, **filters):
                        kept[key] = snapshot
            return kept
        kept = await asyncio.to_thread(check) if rows else {}
        for row in rows:
            if row["reference_key"] in kept and row["reference_key"] not in owner:
                owner[row["reference_key"]] = kept[row["reference_key"]]
                found.append(row["reference_key"])
        if len(rows) < chunk:
            exhausted = True
        else:
            cursor = (rows[-1]["market_value_minor"], rows[-1]["reference_key"])
            chunk = min(CHUNK_MAX, chunk * 2)
    chosen = found[offset:offset + limit]

    def read():
        return [view(row, owner[key].manifest_digest) for key in chosen
                if (row := owner[key].get(key)) is not None]
    result["items"] = await asyncio.to_thread(read)
    if len(found) < need:
        # Every priced match is in ``found``; the rest follow in name order.
        excluded = sorted({*found, *(filters.get("exclude_keys") or ())})
        if len(excluded) > codec.MAX_OWNED_KEYS:
            raise HTTPException(422, NARROW)
        tail = await asyncio.to_thread(name_page, excluded or None, limit - len(chosen),
                                       max(0, offset - len(found)))
        result["items"].extend(tail["items"])
    return result


async def browse_page(connection, snapshots, *, q, set_id, product_type, keys, exclude_keys,
                      browse_group, descending, limit, offset):
    """The value-ordered page for ``r2_first_service.browse`` (same filters as its name page)."""
    from . import r2_first_service as service
    group = {"browse_group": browse_group} if browse_group else {}
    shared = dict(q=q.strip(), set_id=set_id, product_type=product_type, keys=keys, **group)

    def name_page(excluded, tail_limit, tail_offset):
        return service._merge_page(snapshots, **shared, exclude_keys=excluded, sort="name",
                                   limit=tail_limit, offset=tail_offset)
    return await page(connection, snapshots, filters={**shared, "exclude_keys": exclude_keys},
                      descending=descending, limit=limit, offset=offset, view=service._view,
                      name_page=name_page)
