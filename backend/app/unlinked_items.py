"""Items added by hand because the catalogue has no entry for them yet.

Plan 18 WP-C. A slab can be recorded from its label and a sealed product by
its name. Their catalogue record carries one of these variants, which:

* says plainly on the item that it is not linked to a checked catalogue entry;
* keeps the record out of everyone else's catalogue search, slab suggestions
  and the shared R2 catalogue (it holds one person's typed facts, unreviewed);
* sends a seller's listing to Drop Rate's check instead of straight to sale.

Recognition never sees these records: its queries require a catalogue
profile, and hand-entered records of this kind have none.
"""
from __future__ import annotations

LABEL_VARIANT = "Not linked · added from slab label"
SEALED_VARIANT = "Not catalogued · added by name"
UNLINKED_VARIANTS = (LABEL_VARIANT, SEALED_VARIANT)

# Literal SQL list for static queries (no user input; fixed constants above).
UNLINKED_VARIANTS_SQL = "(" + ",".join("'" + value.replace("'", "''") + "'" for value in UNLINKED_VARIANTS) + ")"

CHECK_REASON = "Drop Rate links this item to its exact catalogue entry before it goes on sale."


def is_unlinked(item: dict | None) -> bool:
    return bool(item) and str(item.get("variant") or "").strip() in UNLINKED_VARIANTS
