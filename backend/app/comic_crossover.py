"""Marvel/DC crossovers listed under both publishers (owner decision, 24 Dec 2026).

Owner: a comic is filed under whoever published it; a Marvel/DC crossover can sit "under both".
Switch ``TCG_COMICS_CROSSOVER_BOTH_ENABLED`` (default off). Display grouping only: no row, system
code, owner, stock, price or Shopify record is read differently or changed.

On: a comic filed as ``MARVEL_COMICS`` whose own publisher fact
(``comic_printing_details.attributes->>'publisher'``) also names DC is listed when browsing DC,
and the mirror case for a ``DC_COMICS`` comic that also names Marvel. It is still listed under its
own publisher, keeps its own system code and label, and an unfiltered comics list shows it once.

The test is exact: the publisher text is split into separate names (";", "/", "&", ",", " and "),
each name is lower-cased with its spaces tidied, and a name must equal a reviewed alias below.
"DC Thomson", "Marvelous" or "Marvel and" do not match; non-ASCII or non-text facts never match.
``OTHER_COMICS`` (and manga) are never crossovers, so a hidden comic stays hidden.

Where it applies: ``catalogue_browse_groups.group_predicate`` (the MARVEL/DC browse groups, used by
the product and set queries before sorting and paging) and ``browse_scope`` below, which sends a
Marvel-only or DC-only listing through that grouped query. Grouped queries are always current SQL,
so the published file index and set directory never answer them. See
docs/COMICS_CROSSOVER_BOTH_20261224.md.
"""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping

FLAG = "TCG_COMICS_CROSSOVER_BOTH_ENABLED"

# Reviewed whole publisher names only. New aliases need review (an imprint is not its parent).
ALIASES = {
    "MARVEL": ("marvel", "marvel comics"),
    "DC": ("dc", "dc comics"),
}
OWN_GROUP = {"MARVEL_COMICS": "MARVEL", "DC_COMICS": "DC"}
# The system whose comics may also be listed under each group.
OTHER_SYSTEM = {"DC": "MARVEL_COMICS", "MARVEL": "DC_COMICS"}

# ASCII whitespace only, so Python and PostgreSQL ([[:space:]]) agree character for character.
_SPACE = r"[ \t\n\r\f\v]+"
_SEPARATOR = r" ?(?:;|/|&|,| and ) ?"


def enabled() -> bool:
    return os.getenv(FLAG, "false").strip().lower() in {"1", "true", "yes", "on"}


def publisher_names(value) -> frozenset[str]:
    """The separate, normalised publisher names in a publisher fact; empty when not ASCII text."""
    if not isinstance(value, str) or not value.isascii():
        return frozenset()
    text = re.sub(_SPACE, " ", value.lower())
    return frozenset(name for name in (part.strip(" ") for part in re.split(_SEPARATOR, text)) if name)


def also_listed_under(system_code, facts: Mapping | None) -> str:
    """The other publisher group this comic is also listed under (switch aside), or ''."""
    own = OWN_GROUP.get(system_code)
    if not own:
        return ""
    other = "DC" if own == "MARVEL" else "MARVEL"
    publisher = facts.get("publisher") if isinstance(facts, Mapping) else None
    return other if publisher_names(publisher) & set(ALIASES[other]) else ""


def allowed_groups(system_code: str) -> tuple[str, ...]:
    """Extra browse group a Marvel or DC system may be asked for while the switch is on."""
    own = OWN_GROUP.get(system_code)
    if not own or not enabled():
        return ()
    return ("DC",) if own == "MARVEL" else ("MARVEL",)


def browse_scope(system_code: str, browse_group: str, set_id: str = "") -> tuple[str, str]:
    """A Marvel-only or DC-only listing as the grouped comics listing, while the switch is on.

    ``system_code=DC_COMICS`` lists exactly what ``system_code=COMICS&browse_group=DC`` lists: DC
    comics plus Marvel-filed crossovers. A set tile (``set_id``) keeps its own system: tiles are
    per system and set, so each tile's count stays equal to its list. Off: unchanged.
    """
    own = OWN_GROUP.get(system_code)
    if not enabled() or not own or set_id or browse_group not in ("", own):
        return system_code, browse_group
    return "COMICS", own


def group_clause(group: str, publisher_sql: str, bind: Callable, profile_alias: str) -> str:
    """SQL ``or`` branch for the group predicate: the other system's comics naming ``group``.

    ``publisher_sql`` is the lower-cased ASCII publisher text (or ''), as group_predicate builds it.
    Empty while the switch is off or for any group other than MARVEL and DC.
    """
    if not enabled() or group not in OTHER_SYSTEM:
        return ""
    if not re.fullmatch(r"[a-z][a-z0-9_]*", profile_alias):
        raise ValueError("Invalid SQL profile alias")
    system, aliases = bind(OTHER_SYSTEM[group]), bind(list(ALIASES[group]))
    names = (f"regexp_split_to_table(regexp_replace({publisher_sql},'{_SPACE}',' ','g'),"
             f"'{_SEPARATOR}')")
    return (f"\n          or ({profile_alias}.system_code={system}::text and exists("
            f"select 1 from {names} as crossover_name(value)"
            f" where btrim(crossover_name.value,' ')=any({aliases}::text[])))")
