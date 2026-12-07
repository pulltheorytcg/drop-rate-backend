"""Founders' printing pick and unknown-finish pick (7 Dec 2026); every language-unknown card listed."""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import catalogue_library_links as links
from app import printing_pick as pick

ROOT = Path(__file__).resolve().parents[1]
CID = uuid4()


class Connection:
    def __init__(self, card=None, candidate=True, owner=None, inserted=True):
        self.card = {"id": CID, "language": "English", "card_number": "P-104", "variant": "Foil",
                     "system_code": "ONE_PIECE_CARD_GAME", "held": True, "linked": False, "review": False,
                     **(card or {})}
        self.candidate, self.owner, self.inserted = candidate, owner, inserted
        self.inserts = []

    async def fetchrow(self, sql, *args):
        if sql == pick.PICK_CARD_SQL:
            return self.card
        if sql == pick.PICK_CANDIDATE_SQL:
            assert args == ("Punk Records", "ONE_PIECE_CARD_GAME", "English", "P-104", "P-104")
            return {"source_url": "https://example.test/card"} if self.candidate else None
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if sql == pick.PRINTING_OWNER_SQL:
            return self.owner
        if sql == pick.INSERT_SQL:
            self.inserts.append(args)
            return uuid4() if self.inserted else None
        raise AssertionError(sql)


def call(connection, monkeypatch, **body):
    @asynccontextmanager
    async def open_(pool, user_id, request_id, **kwargs):
        yield connection

    async def admin(_):
        return None
    monkeypatch.setattr(pick, "user_connection", open_)
    monkeypatch.setattr(pick, "require_platform_admin", admin)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    payload = pick.PrintingPick(catalogue_id=CID, provider="Punk Records", provider_id="P-104", **body)
    return asyncio.run(pick.pick_printing(payload, request, SimpleNamespace(user_id=uuid4())))


def test_a_pick_writes_the_verified_standard_link_through_the_shared_insert(monkeypatch):
    connection = Connection()
    out = call(connection, monkeypatch)
    assert out["status"] == "LINKED" and out["printing"] == "Punk Records:English:P-104"
    (args,) = connection.inserts
    assert args[0] == CID and args[1:5] == ("ONE_PIECE_CARD_GAME", "Punk Records", "P-104", "English")
    assert args[-1] == "", "the standard '' link"
    assert json.loads(args[7])["rule"] == "FOUNDER_PRINTING_PICK_20261207"
    assert pick.INSERT_SQL is links.INSERT_SQL and "'VERIFIED'" in pick.INSERT_SQL


@pytest.mark.parametrize("card, candidate, owner, inserted, status", [
    ({"held": False}, True, None, True, 409),
    ({"language": None}, True, None, True, 409),
    ({"linked": True}, True, None, True, 409),
    ({"review": True}, True, None, True, 409),
    ({}, False, None, True, 422),              # not one of the card's own printings
    ({}, True, "another-card", True, 409),     # possible duplicate: never merged
    ({}, True, None, False, 409),              # linked meanwhile
])
def test_a_pick_is_refused_unless_certain(monkeypatch, card, candidate, owner, inserted, status):
    connection = Connection(card, candidate, owner, inserted)
    with pytest.raises(HTTPException) as caught:
        call(connection, monkeypatch)
    assert caught.value.status_code == status
    if status != 409 or inserted:
        assert connection.inserts == [] or not inserted


def test_the_candidate_must_be_the_cards_own_number_system_and_language():
    sql = pick.PICK_CANDIDATE_SQL
    assert "(r.provider, r.system_code, r.language, r.provider_id) = ($1, $2, $3, $4)" in sql
    assert "r.card_number = $5" in sql
    assert "status not in ('WITHDRAWN', 'SOLD')" in pick.PICK_CARD_SQL
    assert "'taken', exists" in pick.NO_LINK_SQL and "'image_url'" in pick.NO_LINK_SQL


def test_finish_list_is_read_only_held_unknown_copies_with_the_games_finishes():
    sql = pick.FINISH_PICK_SQL.lower()
    assert sql.strip().startswith("select") and "p.variant = 'unknown'" in sql
    for word in ("insert", "update", "delete", "truncate", "alter", "drop", "create", "grant"):
        assert not re.search(rf"\b{word}\b", sql), word
    assert "status not in ('withdrawn', 'sold')" in sql
    # The same finishes tcg.set_inventory_finish allows (migration 20261207080000).
    assert pick.GAME_FINISHES == {"POKEMON_TCG": ["Normal", "Holofoil", "Reverse Holofoil"],
                                  "ONE_PIECE_CARD_GAME": ["Normal", "Foil"],
                                  "DRAGON_BALL_SUPER_MASTERS": ["Normal", "Foil"],
                                  "DRAGON_BALL_SUPER_FUSION_WORLD": ["Normal", "Foil"]}
    source = (ROOT / "backend/app/printing_pick.py").read_text(encoding="utf-8")
    assert "readonly_snapshot=True" in source
    js = (ROOT / "backend/app/static/founder-finish-pick.js").read_text(encoding="utf-8")
    assert "/api/v1/inventory/${encodeURIComponent(item.inventory_id)}/finish" in js
    html = (ROOT / "backend/app/static/owner.html").read_text(encoding="utf-8")
    assert '<script src="/assets/founder-finish-pick.js?v=' in html
    assert "founder-finish-pick.cjs" in (ROOT / "tests/ui/package.json").read_text(encoding="utf-8")


def test_every_language_unknown_card_is_in_the_owners_list_with_agreeing_words_pre_selected():
    entry = {"catalogue_id": "c", "game": "Pokemon", "matches_by_language": {"English": 1}}
    stock = [{"language": "English", "imported": True, "shopify_inventory_item_gid": "gid://shopify/InventoryItem/1"}]
    agrees = links.resolvability(entry, stock, {"English"})
    assert agrees["verdict"] == "RESOLVABLE_SHOPIFY_AGREES"
    assert agrees["suggestion"] == {"language": "English", "source": "SHOP_TITLE_UNCONFIRMED",
                                    "label": "from the shop title, unconfirmed"}
    assert agrees["shopify_picked_language"] is None, "the report-only pick stays as it was"
    source = (ROOT / "backend/app/catalogue_library_links.py").read_text(encoding="utf-8")
    assert '"for_the_owner": rows,' in source
