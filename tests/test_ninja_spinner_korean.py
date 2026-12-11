"""Korean Ninja Spinner cards (migration 20261209190000, owner's yes 11 Dec 2026): exactly five catalogue rows, the
founder's five copies and one test-seller draft; audited before values; refuses while anything is for sale or
listed; a fresh database is left alone; the reverse is written down."""
from __future__ import annotations

import re
from pathlib import Path

SQL = (Path(__file__).resolve().parents[1] / "database/migrations/20261209190000_ninja_spinner_korean.sql"
       ).read_text(encoding="utf-8")
BODY = "\n".join(line for line in SQL.splitlines() if not line.lstrip().startswith("--"))
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CARDS = {"9ab4c57d-f21d-4ce5-ad4f-d7bb46986af6", "4bf0021f-0131-4bce-a11f-94050469975f",
         "15f2e868-3746-43ba-bc9b-b88160518188", "8d6156f2-e756-49d1-80c7-b878d5d176da",
         "951fbed2-c637-4982-a219-a3cda7c01776"}
FOUNDER = {"a7157364-c6a1-4807-9431-42d4b1053854", "b1c1729b-6da5-4c04-b68f-b2636be14f7e",
           "04141604-9f42-49c6-bb29-a846e29ddc37", "166bf62b-0b9a-4b4e-a39e-320d9685d7d7",
           "9ab2d79d-c235-4fee-b9ea-466cf3010d4f"}
TEST = {"ea31e479-d806-4f0c-981f-fd1e4d99e2d9"}


def test_exactly_these_rows():
    assert set(re.findall(UUID, BODY)) == CARDS | FOUNDER | TEST
    assert BODY.count("update tcg.catalogue_products") == 1 and BODY.count("update tcg.inventory_items") == 1
    assert "set language = 'Korean' where id = any(v_cards) and language is null" in BODY
    change = BODY.split("update tcg.inventory_items", 1)[1].split(";", 1)[0]
    assert "sale_intent" not in change and "status" not in change and "owner_id" not in change and "delete" not in BODY


def test_refuses_while_anything_is_for_sale_or_listed_and_leaves_a_fresh_database_alone():
    assert "if not exists (select 1 from tcg.catalogue_products where id = any(v_cards)) then\n        return;" in BODY
    assert "i.sale_intent = 'FOR_SALE'" in BODY and "l.sync_state = 'PUBLISHED'" in BODY
    assert "e.state in ('LIVE', 'ERROR')" in BODY
    assert "status = 'APPROVED' and sale_intent = 'PERSONAL_COLLECTION' and language = 'Japanese') <> 5" in BODY
    assert BODY.count("raise exception") == 3


def test_audited_like_the_founder_tool_with_before_values_and_a_written_reverse():
    assert "'LEGACY_CARD_LANGUAGE_SET', 'catalogue_products'" in BODY
    assert "jsonb_build_object('language', null), jsonb_build_object('language', 'Korean', 'evidence', v_evidence)" in BODY
    assert "'LANGUAGE_CORRECTION', 'inventory_item'" in BODY
    assert "'store_price_minor', i.store_price_minor" in BODY
    assert "update tcg.catalogue_products set language = null" in SQL
    assert "set language = 'Japanese', store_price_minor = 100" in SQL and "set language = 'Unknown'" in SQL
