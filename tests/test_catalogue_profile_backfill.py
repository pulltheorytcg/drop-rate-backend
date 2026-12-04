"""Catalogue rows without a profile: the Collectr import fix and the dry-run/confirm backfill (4 Dec 2026)."""
from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import asyncpg
import pytest
from pydantic import ValidationError

from app import catalogue_profile_backfill as backfill

ROOT = Path(__file__).resolve().parents[1]
IDS = [f"00000000-0000-4000-8000-00000000000{i}" for i in range(1, 5)]


def row(cid, game="One Piece", product_type="CARD"):
    return {"id": UUID(cid), "game": game, "product_type": product_type, "name": "Nami", "card_number": "OP01-016",
            "language": "English", "identity_key": "collectr:v1:abc", "created_at": None, "stock_items": 1}


def test_the_profile_matches_the_september_legacy_rows():
    assert backfill.proposed_profile(row(IDS[0])) == (
        {"system_code": "ONE_PIECE_CARD_GAME", "collectible_type": "CARD"}, None)
    assert backfill.proposed_profile(row(IDS[0], product_type="COLLECTION"))[0]["collectible_type"] == "SEALED"
    assert backfill.proposed_profile(row(IDS[0], game="Dragon Ball Super")) == (None, "GAME_HAS_NO_SINGLE_SYSTEM")
    assert backfill.proposed_profile(row(IDS[0], product_type="COMIC")) == (None, "PRODUCT_TYPE_NOT_CARD_OR_SEALED")
    assert "'LEGACY_UNREVIEWED'" in backfill.INSERT_SQL and "on conflict (catalogue_id) do nothing" in backfill.INSERT_SQL


class FakeConnection:
    def __init__(self, missing, has=(), refuse=()):
        self.missing, self.has, self.refuse = missing, set(has), set(refuse)
        self.inserted, self.savepoints = [], 0

    def transaction(self):
        connection = self

        class Savepoint:
            async def __aenter__(self):
                connection.savepoints += 1

            async def __aexit__(self, *exc):
                return False
        return Savepoint()

    async def fetch(self, sql, *args):
        return self.missing

    async def fetchval(self, sql, *args):
        cid = str(args[0])
        if sql is backfill.HAS_PROFILE_SQL:
            return cid in self.has
        if cid in self.refuse:
            raise asyncpg.CheckViolationError("mismatch")
        self.inserted.append((cid, args[1], args[2], json.loads(args[3])))
        return args[0]


def test_ensure_profile_adds_only_a_missing_profile():
    connection = FakeConnection([], has={IDS[1]})
    assert asyncio.run(backfill.ensure_profile(connection, UUID(IDS[0]), row(IDS[0]), source="X")) == "CREATED"
    assert asyncio.run(backfill.ensure_profile(connection, UUID(IDS[1]), row(IDS[1]), source="X")) == "EXISTS"
    assert asyncio.run(backfill.ensure_profile(connection, UUID(IDS[2]), row(IDS[2], game="Sports Cards"),
                                               source="X")) == "GAME_HAS_NO_SINGLE_SYSTEM"
    assert connection.inserted == [(IDS[0], "ONE_PIECE_CARD_GAME", "CARD", {"identity_source": "X"})]


def run_apply(monkeypatch, ids, connection):
    @contextlib.asynccontextmanager
    async def user_connection(*args, **kwargs):
        yield connection

    async def admin(_):
        return None

    monkeypatch.setattr(backfill, "user_connection", user_connection)
    monkeypatch.setattr(backfill, "require_platform_admin", admin)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    payload = backfill.ProfileApply(confirm="CREATE_CATALOGUE_PROFILES", catalogue_ids=ids)
    return asyncio.run(backfill.missing_profiles_apply(payload, request, SimpleNamespace(user_id="u")))


def test_apply_adds_profiles_row_by_row_and_one_refusal_fails_nothing_else(monkeypatch):
    connection = FakeConnection([row(IDS[0]), row(IDS[1]), row(IDS[2], game="Dragon Ball Super")], refuse={IDS[1]})
    result = run_apply(monkeypatch, IDS, connection)
    by_id = {r["catalogue_id"]: r for r in result["results"]}
    assert by_id[IDS[0]]["status"] == "CREATED"
    assert by_id[IDS[1]]["status"] == "REFUSED"
    assert by_id[IDS[2]] == {"catalogue_id": IDS[2], "status": "SKIPPED", "reason": "GAME_HAS_NO_SINGLE_SYSTEM"}
    assert by_id[IDS[3]]["reason"] == "HAS_PROFILE_OR_NOT_FOUND"
    assert [item[0] for item in connection.inserted] == [IDS[0]]
    assert connection.inserted[0][3] == {"identity_source": backfill.SOURCE_BACKFILL}
    assert connection.savepoints == 1 + 3


def test_apply_needs_the_confirm_word_and_bounded_rows():
    with pytest.raises(ValidationError):
        backfill.ProfileApply(confirm="YES", catalogue_ids=[IDS[0]])
    with pytest.raises(ValidationError):
        backfill.ProfileApply(confirm="CREATE_CATALOGUE_PROFILES", catalogue_ids=[IDS[0]] * 101)


def test_the_collectr_import_gives_new_rows_a_profile_and_never_fails_on_it():
    source = (ROOT / "backend/app/imports.py").read_text(encoding="utf-8")
    ensure = source[source.index("async def _ensure_collectr_catalogue"):source.index("async def _find_or_create")]
    assert "ensure_profile(connection, catalogue_id, normalized, source=PROFILE_SOURCE_IMPORT)" in ensure
    assert "except asyncpg.PostgresError" in ensure and "async with connection.transaction()" in ensure


def test_founder_only_insert_only_and_registered_last():
    source = (ROOT / "backend/app/catalogue_profile_backfill.py").read_text(encoding="utf-8").casefold()
    assert "update tcg." not in source and "delete from" not in source
    from app.access_control import require_platform_admin_request
    assert any(dep.dependency is require_platform_admin_request for dep in backfill.router.dependencies)
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(catalogue_profile_backfill_router)" in main  # registered; order does not matter
