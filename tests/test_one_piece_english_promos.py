"""English One Piece promotion cards that no source lists join the catalogue (7 Dec 2026)."""
import re
from pathlib import Path

from migration_statements import closes, needs_transaction_block, opens, statements

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "database/migrations/20261207020000_one_piece_english_promos.sql").read_text(encoding="utf-8")


def test_seventeen_english_rows_and_their_profiles_in_one_transaction():
    parts = statements(SQL)
    assert opens(parts[0]) and closes(parts[-1]) and len(parts) == 4
    assert not any(needs_transaction_block(p) for p in parts)
    keys = re.findall(r"\('(card:v1:one_piece_card_game:p-\d{3}:[a-z0-9_]+:en)'", parts[1])
    assert len(keys) == len(set(keys)) == 17
    numbers = sorted(set(re.findall(r"'(P-\d{3})'\)", parts[1])))
    assert numbers == ["P-038", "P-064", "P-066", "P-067", "P-072", "P-080", "P-093", "P-108", "P-114",
                       "P-116", "P-118", "P-152", "P-153", "P-154"]
    assert "'P-086'" not in SQL.split("begin;")[1]  # its Cardmarket link is for another number
    for value in ("'CARD'", "'One Piece'", "'One Piece Promotion Cards'", "'Foil'", "'PR'", "'English'"):
        assert value in parts[1], value
    assert "on conflict (identity_key) do nothing" in parts[1]
    assert "'STRUCTURED'" in parts[2] and "on conflict (catalogue_id) do nothing" in parts[2]


def test_nothing_existing_is_changed_or_removed():
    code = "\n".join(line for line in SQL.splitlines() if not line.lstrip().startswith("--")).lower()
    assert "update " not in code and "delete " not in code and "provider_catalogue_mappings" not in code
