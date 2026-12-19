"""Which order a catalogue list takes when the person has not chosen one.

Owner decision, 19 Dec 2026: browsing a category, game or set shows the
highest value first and the lowest last; items without a price yet come after
every priced item and move up as soon as they have one. Nothing is hidden or
removed, and every other order stays available to choose.

Switch ``TCG_BROWSE_DEFAULT_VALUE_ORDER`` (default ``off``):

* ``off``   - as before: newest first.
* ``files`` - highest value first for the file-stored catalogues (Magic,
  Yu-Gi-Oh!, Lorcana, sports cards, figures), which rank through an index.
  Needs ``TCG_R2_VALUE_SORT_ENABLED``; without it these lists stay newest first.
* ``all``   - also the card library held in the database (Pokemon, One Piece,
  Dragon Ball, Naruto, sealed, comics).

A typed search keeps its order (exact number and exact name first, then
newest): the best match belongs at the top, not the dearest card. A slab
suggestion pool is not a browse list and keeps its order too.
"""
from __future__ import annotations

import os

VALUE_FIRST = "value_desc"
BEFORE = "newest"


def mode() -> str:
    value = os.getenv("TCG_BROWSE_DEFAULT_VALUE_ORDER", "off").strip().lower()
    return value if value in ("files", "all") else "off"


def default_sort(requested, *, q="", file_stored=False, suggestions=False) -> str:
    """The order to apply: the person's own choice, else the default for this list."""
    if requested:
        return requested
    if str(q or "").strip() or suggestions:
        return BEFORE
    chosen = mode()
    if file_stored:
        from . import r2_first_value_sort
        return VALUE_FIRST if chosen != "off" and r2_first_value_sort.enabled() else BEFORE
    return VALUE_FIRST if chosen == "all" else BEFORE
