"""Comics shown in the catalogue: Marvel and DC only (owner decision, 24 Dec 2026).

Owner: "with comics, lets only keep Marvel and DC comics, remove all the other excessive comics".
Hidden, never deleted: no row is changed. ``TCG_COMICS_MARVEL_DC_ONLY_ENABLED`` (default off).

This extends the 4 Dec 2026 hide (migration 20261204210000, profile status HIDDEN_OUT_OF_SCOPE),
which hid the non-Marvel/DC comics no seller held but kept Image and Dark Horse single issues,
anything a seller held, and every such comic added since. The rule here is added to that hide's
own line in ``catalogue_browser.SOURCE_CTE``, so browse, search, set tiles and counts all follow it
before sorting and paging. The published file index keeps every row (its identity check is against
the same unscoped SQL); the rows are left out per request, before a page is cut.

Still visible: a comic the signed-in owner has in stock, to that owner only; saved items and direct
links (requests by exact key); owner inventory, orders and listings, which never read this module;
exact barcode look-up when scanning (book_research), so a hidden comic is still identified as itself.
Manga is a separate system and is never affected. See docs/COMICS_MARVEL_DC_ONLY_20261224.md.
"""
from __future__ import annotations

import os
from dataclasses import replace
from typing import Any, Mapping

FLAG = "TCG_COMICS_MARVEL_DC_ONLY_ENABLED"
# Every comic that is neither Marvel nor DC. COMICS is a legacy plain code (no rows on 24 Dec 2026).
HIDDEN_SYSTEMS = ("OTHER_COMICS", "COMICS")
HIDDEN_BROWSE_GROUPS = ("INDIE", "OTHER")
_SYSTEMS_SQL = "(" + ",".join(f"'{system}'" for system in HIDDEN_SYSTEMS) + ")"
# The stock states the catalogue counts as "in your collection" (SOURCE_CTE, owned).
_HELD_SQL = "('DRAFT','INSPECTION','APPROVED','RESERVED')"

# The 4 Dec 2026 hide's line in SOURCE_CTE; $1 is always the signed-in owner there.
SCOPE_LINE = "and pr.identity_status is distinct from 'HIDDEN_OUT_OF_SCOPE'"
MARVEL_DC_ONLY = f"""
   and (coalesce(pr.system_code,'') not in {_SYSTEMS_SQL}
        or exists(select 1 from tcg.inventory_items held where held.owner_id=$1
                  and held.catalogue_id=p.id and held.status in {_HELD_SQL}))"""

HELD_COMICS_SQL = f"""select distinct i.catalogue_id::text as catalogue_id
  from tcg.inventory_items i join tcg.catalogue_product_profiles pr on pr.catalogue_id=i.catalogue_id
  where i.owner_id=$1 and i.status in {_HELD_SQL} and pr.system_code in {_SYSTEMS_SQL}"""


def enabled() -> bool:
    return os.getenv(FLAG, "false").strip().lower() in {"1", "true", "yes", "on"}


def hidden(system_code: Any) -> bool:
    """True when the switch is on and this product is a comic outside Marvel and DC."""
    return enabled() and system_code in HIDDEN_SYSTEMS


def scoped_query(query: str) -> str:
    """A catalogue_browser query with the comics rule beside the 4 Dec hide."""
    if query.count(SCOPE_LINE) != 1:
        # Never answer with the hidden comics because a query changed shape.
        raise ValueError("Catalogue query has no single scope line for the comics rule")
    return query.replace(SCOPE_LINE, SCOPE_LINE + MARVEL_DC_ONLY, 1)


def search_clause(owner_parameter: int, product: str = "p") -> str:
    """The same rule for the plain catalogue searches, which do not use SOURCE_CTE."""
    return f"""(not exists(select 1 from tcg.catalogue_product_profiles comic_scope
        where comic_scope.catalogue_id={product}.id and comic_scope.system_code in {_SYSTEMS_SQL})
      or exists(select 1 from tcg.inventory_items held where held.owner_id=${owner_parameter}
        and held.catalogue_id={product}.id and held.status in {_HELD_SQL}))"""


async def held_comics(connection: Any, owner_id: Any) -> frozenset[str]:
    """Hidden comics this owner has in stock: they stay visible to this owner."""
    return frozenset(row["catalogue_id"] for row in await connection.fetch(HELD_COMICS_SQL, owner_id))


def scoped_browse_index(index: Any, held: frozenset[str]) -> Any:
    """The published browse index without hidden comics, before any page is cut."""
    return replace(index, entries=tuple(
        row for row in index.entries
        if row["system_code"] not in HIDDEN_SYSTEMS or row["catalogue_id"] in held))


def scoped_navigation(navigation: Any, held: frozenset[str]) -> Any:
    """The published set directory without hidden comics; a set keeps only the owner's own."""
    templates: list[Mapping[str, Any]] = []
    for row in navigation.set_templates:
        if row["system_code"] in HIDDEN_SYSTEMS:
            own = tuple(key for key in row["_owner_links"] if key in held)
            if not own:
                continue
            row = {**row, "indexed_count": len(own), "card_count": len(own), "_owner_links": own}
        templates.append(row)
    return replace(navigation, set_templates=tuple(templates))
