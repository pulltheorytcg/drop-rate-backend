"""Four test-seller drafts set to Korean (migration 20261209160000, owner's yes 11 Dec 2026): only those four rows,
no catalogue change, before values audited, the reverse written down, and a fresh database is left alone."""
from __future__ import annotations

import re
from pathlib import Path

SQL = (Path(__file__).resolve().parents[1] / "database/migrations/20261209160000_test_seller_korean_drafts.sql"
       ).read_text(encoding="utf-8")
IDS = {"c0fecf59-69a2-42d0-aad6-2df99f7e0d5a", "4f9b239d-5505-46f7-9d83-9f1340641965",
       "01cb3d2e-2722-49b3-b6ca-26fdaf792d73", "8bc146f9-e63e-43bc-9afc-47a97c42bc67"}
BODY = "\n".join(line for line in SQL.splitlines() if not line.lstrip().startswith("--"))


def test_only_the_four_test_seller_drafts_are_touched():
    assert set(re.findall(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", BODY)) == IDS | {
        "e6e1c6d9-4ebf-4491-abff-d17f95a8110e"}                                       # the test seller account
    assert BODY.count("update tcg.inventory_items") == 1
    assert "set language = 'Korean'" in BODY and "sale_intent =" not in BODY.split("update tcg.inventory_items")[1]
    assert "catalogue_products" not in BODY, "catalogue rows are held until the founder's copies are off sale"
    for word in ("status =", "owner_id =", "store_price", "delete"):
        assert word not in BODY.split("update tcg.inventory_items")[1].split("where")[0]


def test_before_values_are_audited_and_the_reverse_is_written_down():
    assert "insert into tcg.audit_events" in BODY and "'LANGUAGE_CORRECTION'" in BODY
    assert "jsonb_build_object('language', i.language, 'version', i.version)" in BODY
    assert "update tcg.inventory_items set language='Unknown'" in SQL and "and language='Korean';" in SQL


def test_a_database_without_these_rows_changes_nothing_and_a_wrong_state_stops():
    assert "if not exists (select 1 from tcg.inventory_items" in BODY and "return;" in BODY
    assert "status = 'DRAFT' and sale_intent <> 'FOR_SALE'" in BODY and "raise exception" in BODY
