"""Kaido P-040 is a Japanese card (owner checked it, 4 Dec 2026): a one-card fix that checks its state first."""
import re
from pathlib import Path

MIGRATION = (Path(__file__).resolve().parents[1] / "database" / "migrations"
             / "20261205130000_kaido_p040_is_japanese.sql")


def test_fix_is_one_card_guarded_and_never_relists_or_deletes():
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    assert not re.search(r"\bdelete\s+from\b|\btruncate\b|\bdrop\b", body)
    assert "ebay" not in body.split("$guard$;", 1)[1]          # nothing after the guard touches eBay
    for guard in ("tcg.shopify_inventory_links", "tcg.ebay_inventory_links", "tcg.order_items", "tcg.media_assets",
                  "<> 1", "language = 'english'", "provider_language = 'japanese'"):
        assert guard in body.split("$guard$;", 1)[0], guard
    changes = body.split("$guard$;", 1)[1]
    assert changes.count("where id = '9d880e4e-fb2b-4621-a38b-eb6016a781bc'") == 1
    assert changes.count("where id = '234d57c2-743c-478b-a1cf-71ff9411c3d3'") == 1
    assert "insert into tcg.audit_events" in body and "'deterministic_exact'" in body
