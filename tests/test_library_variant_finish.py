"""Library printings get a finish in "variant", never the provider id (7 Dec 2026)."""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import inventory_finish
from app.auth import AuthenticatedUser, require_user

ROOT = Path(__file__).resolve().parents[1]
SQL = (ROOT / "database/migrations/20261207080000_library_variant_finish.sql").read_text(encoding="utf-8")
BODY = "\n".join(line for line in SQL.splitlines() if not line.lstrip().startswith("--"))


def fn(name: str) -> str:
    start = BODY.index(f"create or replace function tcg.{name}(")
    return BODY[start:BODY.index("revoke all on function", start)]


def test_variant_is_a_finish_or_unknown_and_identity_carries_the_printing():
    printing = fn("materialize_reference_printing")
    assert "v_variant := coalesce(v_finish, 'Unknown');" in printing
    assert re.search(r"lower\(p_provider_id\) \|\| ':' \|\| lower\(p_language\) \|\| ':' \|\| lower\(v_variant\)", printing)
    assert "values(v_key,'CARD',v_game,v_ref.name,v_ref.reference_set_name,v_ref.card_number,v_variant," in printing
    assert "'VERIFIED', 'HUMAN', 1, v_user, clock_timestamp()" in printing
    candidate = fn("materialize_recognition_provider_candidate")
    assert "'Parallel'" not in candidate and "art_treatment" not in candidate
    assert "tcg.reference_certain_finish(v_candidate.provider" in candidate
    assert "lower(v_candidate.provider_id) || ':' ||\n        lower(v_candidate.provider_language) || ':' ||\n        lower(v_variant)" in candidate
    # The scanner's correction keeps its run checks and goes through the shared function.
    select = fn("select_recognition_reference")
    assert "Completed owner scan required" in select and "tcg.materialize_reference_printing(" in select


def test_certain_finish_rules_never_guess():
    certain = fn("reference_certain_finish")
    assert "coalesce(array_length(v_finishes,1),0)=1" in certain          # Pokemon: exactly one quoted finish
    assert "if p_provider_id ~ '^P-' then\n            return null;" in certain  # One Piece promos never assumed
    assert "v_code in ('SR','SPR','SCR','SEC','GDR')" in certain           # Dragon Ball foil-only rarities


def test_finish_pick_guards():
    pick = fn("set_inventory_finish")
    for guard in ("m.owner_id=v_item.owner_id and m.user_id=v_user and m.active",
                  "coalesce(tcg.current_access_role(),'')<>'PLATFORM_ADMIN'",
                  "v_item.status in ('SOLD','RESERVED') or v_item.sale_intent='FOR_SALE'",
                  "tcg.shopify_inventory_links", "tcg.ebay_inventory_links", "tcg.whatnot_inventory_links",
                  "tcg.listing_inventory_members", "if v_item.variant = p_finish then\n        return v_item.catalogue_id;",
                  "if v_item.variant <> 'Unknown' then", "'INVENTORY_FINISH_PICKED'",
                  "update tcg.inventory_items set identity_confirmed=true"):
        assert guard in pick, guard
    assert not re.search(r"\b(delete\s+from|drop\s+(table|function|index)|truncate)\b", BODY, re.I)
    for signature in ("materialize_reference_printing(text,text,text,text,jsonb)", "set_inventory_finish(uuid,text)",
                      "select_recognition_reference(uuid,text,text,text,text)"):
        assert f"grant execute on function tcg.{signature} to tcg_api;" in BODY, signature
    assert "grant execute on function tcg.reference_certain_finish" not in BODY


def test_browse_and_slab_paths_use_the_database_function_and_valuer_knows_masters():
    browser = (ROOT / "backend/app/catalogue_browser.py").read_text(encoding="utf-8")
    assert 'select tcg.materialize_reference_printing($1,$2,$3,$4,$5::jsonb)' in browser
    assert 'await materialize_library_printing(connection, item, "CATALOGUE_BROWSE_INTAKE")' in browser
    assert 'await materialize_library_printing(connection, item, "SLAB_SELECTION")' in browser
    valuer = (ROOT / "backend/app/cardmarket_valuations.py").read_text(encoding="utf-8")
    assert "'Dragon Ball Super Masters':db.MASTERS" in valuer
    assert "p.game in ('Dragon Ball Super','Dragon Ball Super Masters')" in valuer
    assert "app.include_router(inventory_finish_router)" in (ROOT / "backend/app/main.py").read_text(encoding="utf-8")


def client_with(monkeypatch, outcome):
    app = FastAPI(); app.include_router(inventory_finish.router)
    app.dependency_overrides[require_user] = lambda: AuthenticatedUser(user_id=uuid4(), session_id=None)
    app.state.db_pool = object()
    db = SimpleNamespace(fetchval=AsyncMock(side_effect=outcome if isinstance(outcome, Exception) else None,
                                            return_value=outcome if not isinstance(outcome, Exception) else None))

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield db
    monkeypatch.setattr(inventory_finish, "user_connection", connection)

    @app.middleware("http")
    async def request_id(request, call_next):
        request.state.request_id = "test"
        return await call_next(request)
    return TestClient(app), db


def test_endpoint_calls_the_function_and_maps_refusals(monkeypatch):
    item, target = uuid4(), uuid4()
    client, db = client_with(monkeypatch, target)
    answer = client.post(f"/api/v1/inventory/{item}/finish", json={"finish": "Reverse Holofoil"})
    assert answer.status_code == 200 and answer.json()["catalogue_id"] == str(target)
    assert db.fetchval.call_args.args == ("select tcg.set_inventory_finish($1,$2)", item, "Reverse Holofoil")
    assert client.post(f"/api/v1/inventory/{item}/finish", json={"finish": "Shiny"}).status_code == 422
    for error, status in ((asyncpg.InsufficientPrivilegeError("x"), 403), (asyncpg.NoDataFoundError("x"), 404),
                          (asyncpg.InvalidParameterValueError("x"), 422), (asyncpg.CheckViolationError("listed"), 409)):
        client, _ = client_with(monkeypatch, error)
        assert client.post(f"/api/v1/inventory/{item}/finish", json={"finish": "Normal"}).status_code == status
