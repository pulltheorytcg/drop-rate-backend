"""Books outside the owner's scope are hidden, never deleted (owner decision, 4 Dec 2026)."""
from datetime import date
import re
from pathlib import Path

from app import catalogue_browser, catalogue_r2_live
from app.catalogue_r2_browse import build_browse_index

from test_catalogue_r2_browse import fixture

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261204210000_hide_out_of_scope_books.sql"
MANGA = "10000000-0000-0000-0000-000000000002"


def hidden(shared):
    for profile in shared["catalogue_product_profiles"]:
        if profile["catalogue_id"] == MANGA:
            profile["identity_status"] = "HIDDEN_OUT_OF_SCOPE"
    return shared


def test_sql_and_published_index_skip_a_hidden_book_alike():
    assert "pr.identity_status is distinct from 'HIDDEN_OUT_OF_SCOPE'" in catalogue_browser.SOURCE_CTE
    assert "identity_status is distinct from 'HIDDEN_OUT_OF_SCOPE'" in catalogue_r2_live.chunk_sql(
        "catalogue_product_profiles")
    shown = build_browse_index(fixture(), today=date(2026, 12, 4)).entries
    assert any(row["catalogue_id"] == MANGA for row in shown)
    # Even if a hidden profile were published, the index still skips it.
    entries = build_browse_index(hidden(fixture()), today=date(2026, 12, 4)).entries
    assert not any(row["catalogue_id"] == MANGA for row in entries)
    # And once the profile is withheld from publication, the book has no row.
    withheld = fixture()
    withheld["catalogue_product_profiles"] = [p for p in withheld["catalogue_product_profiles"]
                                              if p["catalogue_id"] != MANGA]
    assert not any(row["catalogue_id"] == MANGA
                   for row in build_browse_index(withheld, today=date(2026, 12, 4)).entries)


def test_migration_hides_reversibly_and_never_deletes():
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    assert not re.search(r"\bdelete\s+from\b|\btruncate\b|\bdrop\s+table\b", body)
    assert "previous_identity_status" in body and "'hidden_out_of_scope'" in body
    # Kept: Marvel and DC in every format, Image / Dark Horse single issues,
    # Viz / Kodansha / Yen Press manga, and anything a seller holds.
    for kept in ("'marvel_comics', 'dc_comics'", "'single_issue'", "%image%", "%dark horse%",
                 "viz%", "%kodansha%", "yen press%", "tcg.inventory_items"):
        assert kept in body, kept
    assert "a hidden book is held by a seller" in body
    assert MIGRATION.name > "20261204190000"


def test_exact_barcode_look_up_still_finds_a_hidden_book():
    source = (ROOT / "backend" / "app" / "book_research.py").read_text(encoding="utf-8")
    assert "coalesce(hide.previous_identity_status,pr.identity_status)" in source
    assert "to_regclass('tcg.catalogue_scope_hides')" in source
