"""A restocked card's Shopify link must not keep the cancelled sale's date (4 Dec 2026)."""
import re
from pathlib import Path

MIGRATION = (Path(__file__).resolve().parents[1] / "database" / "migrations"
             / "20261204240000_clear_stale_shopify_sold_at.sql")


def test_only_restocked_unsold_published_links_are_cleared_and_audited():
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    assert not re.search(r"\bdelete\s+from\b|\btruncate\b|\bdrop\s+table\b", body)
    for guard in ("l.sync_state = 'published'", "i.status = 'approved'", "i.sale_intent = 'for_sale'",
                  "o.status not in ('cancelled', 'refunded')", "insert into tcg.audit_events"):
        assert guard in body, guard
    assert "a published shopify link still carries a sale date" in body
