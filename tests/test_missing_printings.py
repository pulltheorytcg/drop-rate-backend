"""R6 item 1: printings a scan read but the reference library lacks (queue fed by scans)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app import missing_printings as mp
from app.reference_library import number_key

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)


def read(game, number, *, language="English", set_code=None, minutes=0):
    return {"id": uuid4(), "created_at": T0 + timedelta(minutes=minutes), "game": game, "language": language,
            "card_number": number, "set_code": set_code}


class Conn:
    """The scans' reads, and the library as (system, language, number_key) rows."""

    def __init__(self, reads, library):
        self.reads, self.library = reads, library
        self.asked = []

    async def fetch(self, sql, *args):
        self.asked.append(sql)
        if sql == mp.RECENT_READS_SQL:
            assert args == (mp.WINDOW_DAYS, mp.MIN_NUMBER_CONFIDENCE)
            return self.reads
        assert sql == mp.IN_LIBRARY_SQL
        out = []
        for i, (system, language, key, partial) in enumerate(zip(*args), start=1):
            for lib_system, lib_language, lib_key in self.library:
                if lib_system == system and lib_language in (language, "Unknown") and (
                        lib_key == key or (partial and lib_key.split(":/:")[0] == key)):
                    out.append({"i": i})
                    break
        return out


def entries(reads, library):
    return asyncio.run(mp.open_entries(Conn(reads, library)))


def test_a_confident_number_the_library_lacks_becomes_one_entry_with_its_scan_count():
    reads = [read("One Piece", "ST30-007", set_code="ST30", minutes=m) for m in (0, 5, 9)]
    reads.append(read("One Piece", "OP16-087", language="Japanese"))
    library = [("ONE_PIECE_CARD_GAME", "Japanese", number_key("OP16-087"))]
    out = entries(reads, library)
    assert len(out) == 1
    entry = out[0]
    assert (entry["system_code"], entry["language"], entry["card_number"]) == ("ONE_PIECE_CARD_GAME", "English",
                                                                              "ST30-007")
    assert entry["scan_count"] == 3 and entry["set_codes"] == ["ST30"]
    assert entry["first_seen"] == T0 and entry["last_seen"] == T0 + timedelta(minutes=9)
    assert entry["sources"] == ["punk", "one_piece_official"] and len(entry["run_ids"]) == 3


def test_the_scan_number_rule_is_reused_padding_unknown_language_and_pokemon_partial_reads():
    library = [("POKEMON_TCG", "English", number_key("076/103")),
               ("ONE_PIECE_CARD_GAME", "Unknown", number_key("P-040"))]
    reads = [read("Pokemon", "76/103"),            # padding differs: same printing
             read("Pokemon", "076"),               # Pokemon read without /total: matches 076/103
             read("One Piece", "P-040")]           # library row in 'Unknown' language
    assert entries(reads, library) == []


def test_partial_reads_and_games_without_a_daily_sync_are_not_entries():
    reads = [read("Dragon Ball Super Fusion World", "FB05-0"),   # partial: set prefix only
             read("Yu-Gi-Oh!", "LOB-001"),                       # no daily reference sync
             read("Not a game", "1")]
    conn = Conn(reads, [])
    assert asyncio.run(mp.open_entries(conn)) == [] and conn.asked == [mp.RECENT_READS_SQL]


def test_an_entry_leaves_the_queue_once_the_library_has_the_printing():
    reads = [read("One Piece", "ST30-007")]
    assert len(entries(reads, [])) == 1
    assert entries(reads, [("ONE_PIECE_CARD_GAME", "English", number_key("ST30-007"))]) == []


def test_sources_of_games_with_open_entries_run_first_and_nothing_else_changes():
    daily = ("cardtrader_sealed", "tcgdex", "punk", "one_piece_official", "dragon_ball_masters")
    open_ = [{"sources": ["punk", "one_piece_official"]}, {"sources": ["dragon_ball_masters"]}]
    assert mp.sources_first(daily, open_) == ["punk", "one_piece_official", "dragon_ball_masters",
                                              "cardtrader_sealed", "tcgdex"]
    assert mp.sources_first(daily, []) == list(daily)
    # A source that is not due is never added.
    assert mp.sources_first(("tcgdex",), open_) == ["tcgdex"]


def test_reads_use_the_window_confidence_floor_and_a_numeric_guard():
    sql = " ".join(mp.RECENT_READS_SQL.split())
    assert "make_interval(days => $1)" in sql and "::numeric >= $2" in sql
    assert "~ '^[0-9.]+$'" in sql
    assert mp.MIN_NUMBER_CONFIDENCE == 0.85 and mp.WINDOW_DAYS == 30
    lib = " ".join(mp.IN_LIBRARY_SQL.split())
    assert "c.language in (k.language,'Unknown')" in lib
    assert "split_part(c.number_key,':/:',1)=k.number_key" in lib


def test_the_daily_pass_orders_due_sources_with_a_guard_and_the_founder_route_is_admin_only():
    source = (ROOT / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    body = source.split("async def daily_pass(", 1)[1].split("\nasync def ", 1)[0]
    order = body.index("due_sources=sources_first(due_sources,missing)")
    assert order < body.index("for source in due_sources:")
    assert "MISSING_PRINTINGS_ORDER_FAILED" in body
    from app.access_control import require_platform_admin_request
    route = next(r for r in mp.router.routes if r.path == "/api/v1/founder/recognition/missing-printings")
    assert any(getattr(d.dependency, "__name__", "") == require_platform_admin_request.__name__
               for d in route.dependencies)
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(missing_printings_router)" in main


def test_the_scan_path_is_untouched():
    for name in ("recognition.py", "recognition_engine.py", "reference_library.py"):
        assert "missing_printings" not in (ROOT / "backend/app" / name).read_text(encoding="utf-8")
