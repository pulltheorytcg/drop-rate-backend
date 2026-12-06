"""English Kaido P-040 (Event Pack Vol.9) joins the catalogue next to the Japanese row (6 Dec 2026)."""
from pathlib import Path

from migration_statements import closes, needs_transaction_block, opens, statements

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "database/migrations/20261207010000_one_piece_p040_kaido_english.sql").read_text(encoding="utf-8")


def test_one_english_card_row_and_its_profile_in_one_transaction():
    parts = statements(SQL)
    assert opens(parts[0]) and closes(parts[-1]) and len(parts) == 4
    assert not any(needs_transaction_block(p) for p in parts)
    row, profile = parts[1], parts[2]
    for value in ("'CARD'", "'One Piece'", "'Kaido (Event Pack Vol. 9)'", "'One Piece Promotion Cards'",
                  "'P-040'", "'Foil'", "'PR'", "'English'"):
        assert value in row, value
    assert "on conflict (identity_key) do nothing" in row
    assert "'ONE_PIECE_CARD_GAME'" in profile and "'STRUCTURED'" in profile
    assert "on conflict (catalogue_id) do nothing" in profile


def test_nothing_existing_is_changed_or_removed():
    code = "\n".join(line for line in SQL.splitlines() if not line.lstrip().startswith("--")).lower()
    assert "update " not in code and "delete " not in code and "provider_catalogue_mappings" not in code
