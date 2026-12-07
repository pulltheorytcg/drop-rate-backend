"""Library variant backfill (migration 20261207090000): exact counts, live cards kept, read-only pick list."""
from __future__ import annotations

import re
from pathlib import Path

from app import printing_pick as pick

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "database/migrations/20261207090000_library_variant_backfill.sql").read_text(encoding="utf-8")
BODY = "\n".join(line for line in SQL.splitlines() if not line.lstrip().startswith("--"))


def test_backfill_runs_once_with_the_approved_counts_and_leaves_no_function_behind():
    assert "select tcg.backfill_library_variants(47, 57, 33, 1);" in BODY
    assert "drop function tcg.backfill_library_variants(integer,integer,integer,integer);" in BODY
    assert "grant execute" not in BODY
    assert not re.search(r"\b(delete\s+from|truncate|drop\s+table)\b", BODY, re.I)


def test_backfill_guards():
    for guard in ("v_finish <> p_expect_finish or v_unknown <> p_expect_unknown or v_links <> p_expect_links",
                  "or v_excluded <> p_expect_excluded",
                  "A card matches more than one library printing",
                  "A backfilled card lacks its printing link",
                  "i.sale_intent = 'FOR_SALE' or i.status in ('SOLD','RESERVED')",
                  "tcg.shopify_inventory_links", "tcg.ebay_inventory_links", "tcg.whatnot_inventory_links",
                  "tcg.listing_inventory_members", "'LIBRARY_VARIANT_BACKFILL'",
                  "update tcg.catalogue_products p set variant = 'Unknown'"):
        assert guard in BODY, guard
    # identity_key is never touched: each card keeps its id and key; its printing link is what later scans find.
    assert "identity_key" not in BODY


def test_live_cards_are_on_the_founders_pick_list_read_only():
    sql = pick.LIVE_LEGACY_SQL.lower()
    assert sql.strip().startswith("select") and "'listed_keeps_printing_code'" in sql
    for word in ("insert", "update", "delete", "truncate", "alter", "drop", "create", "grant"):
        assert not re.search(rf"\b{word}\b", sql), word
    source = (ROOT / "backend/app/printing_pick.py").read_text(encoding="utf-8")
    assert "rows += [dict(row) for row in await connection.fetch(LIVE_LEGACY_SQL)]" in source
