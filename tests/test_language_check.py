"""Language check at listing (12 Dec 2026, TCG_LANGUAGE_CHECK_ENABLED, off): our own reads vs the recorded language."""
from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import language_check as lc

ROOT = Path(__file__).resolve().parents[1]


def read(language, confidence=0.99, scans=1):
    return {"language": language, "confidence": confidence, "scans": scans}


def test_a_korean_read_on_a_copy_recorded_otherwise_is_korean():
    # The Ninja Spinner case: recorded Japanese, 30 scans read Korean at 0.99.
    answer = lc.verdict(recorded="Japanese", game="Pokemon", reads=[read("korean", 0.99, 30)])
    assert answer["result"] == "KOREAN" and answer["read"] == "Korean"
    assert lc.verdict(recorded="Korean", game="Pokemon", reads=[read("korean")])["result"] == "OK"
    assert lc.verdict(recorded="English", game="One Piece", reads=[read("korean")])["result"] == "KOREAN"


def test_weak_reads_and_no_reads_change_nothing():
    assert lc.verdict(recorded="Japanese", game="Pokemon", reads=[read("korean", 0.85)])["result"] == "OK"
    assert lc.verdict(recorded="Japanese", game="Pokemon", reads=[read("english", None)])["result"] == "OK"
    assert lc.verdict(recorded="Japanese", game="Pokemon", reads=[])["result"] == "OK"


def test_pokemon_english_japanese_asks_one_piece_never():
    asked = lc.verdict(recorded="Japanese", game="Pokemon", reads=[read("english")])
    assert asked["result"] == "ASK" and asked["read"] == "English"
    assert lc.verdict(recorded="English", game="Pokémon", reads=[read("japanese")])["result"] == "ASK"
    # One Piece language reads are unreliable (3 Dec measure): never used.
    assert lc.verdict(recorded="Japanese", game="One Piece", reads=[read("english")])["result"] == "OK"
    assert lc.verdict(recorded="English", game="Pokemon", reads=[read("english")])["result"] == "OK"


def test_a_recorded_check_stops_the_asking_for_that_language_only():
    kept = {"kept": "Japanese"}
    assert lc.verdict(recorded="Japanese", game="Pokemon", reads=[read("english")], checked=kept)["result"] == "OK"
    assert lc.verdict(recorded="Japanese", game="Pokemon", reads=[read("korean")], checked=kept)["result"] == "OK"
    # Recorded language changed since the check: asks again.
    assert lc.verdict(recorded="English", game="Pokemon", reads=[read("japanese")], checked=kept)["result"] == "ASK"


class Connection:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    async def fetch(self, sql, *args):
        self.calls.append(args)
        return self.rows


def run_check(rows, *, language="Japanese", game="Pokemon", confirmed=None, source=None):
    connection = Connection(rows)
    item = {"catalogue_id": uuid4(), "language": language, "game": game}
    locked = {"owner_id": uuid4(), "source_record": source or {"recognition_run_id": str(uuid4())}}
    return asyncio.run(lc.sell_check(connection, item, locked, language_confirmed=confirmed, user_id=uuid4())), connection


def test_sell_check_blocks_korean_asks_pokemon_and_records_the_confirmation():
    with pytest.raises(HTTPException) as korean:
        run_check([read("korean", 0.99, 30)])
    assert korean.value.status_code == 422 and korean.value.detail["needs"] == "language_check"
    with pytest.raises(HTTPException) as ask:
        run_check([read("english")])
    assert ask.value.detail["needs"] == "language_confirm"
    assert ask.value.detail["reasons"][0].startswith("Our scan read this card as English. Is it Japanese?")
    record, connection = run_check([read("english")], confirmed=True)
    assert record["read"] == "English" and record["kept"] == "Japanese" and record["role"] == "SELLER"
    nothing, _ = run_check([read("japanese")])
    assert nothing is None
    # The scan's run and the card are what is read, for this owner only.
    owner_scoped = " ".join(lc.READS_SQL.split())
    assert "r.owner_id = $1 and (r.id = $2 or r.top_catalogue_id = $3)" in owner_scoped
    # A confirmation never clears a Korean read.
    with pytest.raises(HTTPException):
        run_check([read("korean")], confirmed=True)


def test_off_by_default_and_wired_into_every_sell():
    assert lc.enabled() is False
    source = (ROOT / "backend/app/quick_sell.py").read_text(encoding="utf-8")
    assert "if language_check.enabled():" in source and "await language_check.sell_check(" in source
    assert source.index("sell_blockers(item, condition=condition") < source.index("language_check.enabled()")
    assert "|| coalesce($10::jsonb,'{}'::jsonb)" in source
    assert "language_confirmed: bool | None = None" in source
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(language_check_router)" in main


def test_the_founder_clear_needs_the_switch_and_a_founder():
    source = (ROOT / "backend/app/language_check.py").read_text(encoding="utf-8")
    clear = source[source.index("async def clear("):]
    assert "if not enabled():" in clear and "await require_platform_admin(connection)" in clear
    assert "where id = $1 and version = $2" in " ".join(lc.CLEAR_SQL.split())
