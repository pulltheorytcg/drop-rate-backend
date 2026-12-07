"""Legacy printing links (7 Dec 2026): 101 approved links, exact count, no deletes; the rest on the pick list."""
from __future__ import annotations

import re
from pathlib import Path

from app import printing_pick as pick

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "database/migrations/20261207160000_legacy_printing_links.sql").read_text(encoding="utf-8")
BODY = "\n".join(line for line in SQL.splitlines() if not line.lstrip().startswith("--"))
ROWS = re.findall(r"\('([0-9a-f-]{36})'::uuid, '([^']+)', '([A-Z_]+)', '(English|Japanese)', '([^']+)'\)", BODY)


def test_exactly_the_101_approved_links_one_card_and_one_printing_each():
    assert len(ROWS) == 101
    assert len({r[0] for r in ROWS}) == 101, "one link per card"
    assert len({(r[1], r[2], r[3], r[4]) for r in ROWS}) == 101, "one card per printing"
    assert "select tcg.link_legacy_printings(101);" in BODY
    assert "if v_links <> p_expect or v_rows <> p_expect then" in BODY


def test_only_inserts_standard_verified_links_and_audits():
    assert not re.search(r"\b(delete|update|truncate)\b", BODY, re.I)
    drops = [line.strip() for line in BODY.splitlines() if re.search(r"\bdrop\b", line, re.I)]
    assert drops == ["language text, provider_id text) on commit drop;",
                     "drop function tcg.link_legacy_printings(integer);"], drops
    assert "'VERIFIED', 'DETERMINISTIC_EXACT'" in BODY and "l.provider_id, '', l.language" in BODY
    assert "insert into tcg.audit_events" in BODY
    # Re-checked on apply: language, printing in the library, number, no existing standard link.
    assert "p.language is distinct from l.language or r.provider_id is null" in BODY
    assert "A card or printing already holds a standard link; nothing changed" in BODY


def test_special_printings_and_duplicates_are_never_linked():
    printings = {r[4] for r in ROWS}
    # Unclear cards from the dry run (promo, tournament, pre-release, possible duplicates) stay out.
    for left in ("OP10-111_p1", "583007:FB07-010", "P-003", "P-104", "OP13-040", "EB01-003", "ST15-002",
                 "OP09-027", "P-070", "OP01-120", "P-073", "P-074"):
        assert left not in printings, left
    # Dragon Ball leaders link their front face only.
    assert not any(p.endswith("_b.png") for p in printings)


def test_pick_list_shows_unlinked_held_cards_and_possible_duplicates_read_only():
    sql = pick.NO_LINK_SQL.lower()
    assert sql.strip().startswith("select")
    for word in ("insert", "update", "delete", "truncate", "alter", "drop", "create", "grant"):
        assert not re.search(rf"\b{word}\b", sql), word
    assert "'possible_duplicate'" in sql and "'no_printing_link'" in sql
    assert "m.provider_variant_key in ('', p.variant)" in pick.NO_LINK_SQL, "a usable link keeps a card off"
    assert "status not in ('withdrawn', 'sold')" in sql
    source = (ROOT / "backend/app/printing_pick.py").read_text(encoding="utf-8")
    assert "connection.fetch(NO_LINK_SQL)" in source
