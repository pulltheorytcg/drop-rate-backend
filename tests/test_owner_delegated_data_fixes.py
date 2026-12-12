"""The owner's delegated data fixes of 12 Dec 2026: the 28 stale Trawl values and the EB01-003 _p2 link."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRAWL = (ROOT / "database/migrations/20261209200000_remove_stale_trawl_values.sql").read_text(encoding="utf-8")
EB01 = (ROOT / "database/migrations/20261209210000_eb01_003_participation_pack_link.sql").read_text(encoding="utf-8")


def body(sql: str) -> str:
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def test_only_the_28_named_copies_still_holding_a_trawl_value():
    ids = re.findall(r"'([0-9a-f-]{36})'", body(TRAWL))
    assert len(ids) == len(set(ids)) == 28
    sql = " ".join(body(TRAWL).split())
    assert "where i.id = any(v_ids) and i.market_value_minor is not null and s.evidence->>'method' = 'LIVE_EBAY_MARKET_V1'" in sql
    assert "if cardinality(v_targets) = 0 then return;" in sql


def test_before_values_are_audited_and_selling_prices_untouched():
    sql = " ".join(body(TRAWL).split())
    assert sql.index("insert into tcg.audit_events") < sql.index("update tcg.inventory_items")
    assert "'TRAWL_VALUE_REMOVED'" in sql and "'remove-stale-trawl-values'" in sql
    update = sql[sql.index("update tcg.inventory_items"):]
    assert "store_price_minor" not in update and "status" not in update and "sale_intent" not in update
    assert "-- Reverse:" in TRAWL


def test_eb01_003_is_one_human_verified_mapping_to_p2_and_nothing_else():
    sql = " ".join(body(EB01).split())
    assert sql.count("insert into") == 1 and "update " not in sql and "delete " not in sql
    assert "'963b7d91-efe2-47c3-bd72-bf8a5bb14e1a', 'ONE_PIECE_CARD_GAME', 'Punk Records', 'CARD_PRINTING', 'EB01-003_p2'" in sql
    assert "'VERIFIED', 'HUMAN', 1.0" in sql and "on conflict" in sql
    assert "if not exists (select 1 from tcg.catalogue_products where id = '963b7d91-efe2-47c3-bd72-bf8a5bb14e1a') then return;" in sql
    assert "-- Reverse:" in EB01
