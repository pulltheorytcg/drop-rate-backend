"""R6 item 3: a founder alert when a source goes quiet (read-only checks, one item per source)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

from app import source_freshness as fresh

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
ACTOR = UUID("11111111-1111-4111-8111-111111111111")
OWNER = uuid4()
SOURCES = ["tcgdex", "punk", "naruto_kayou"]


class Conn:
    """Answers the module's own SQL; Action Required rows live in ``items``."""

    def __init__(self, syncs, files, *, admin=True):
        self.syncs, self.files, self.admin = syncs, files, admin
        self.items: dict[str, dict] = {}
        self.upserts = 0

    async def fetch(self, sql, *args):
        assert sql == fresh.LAST_COMPLETE_SQL and args[0] == SOURCES
        return [{"source": s, "last_at": self.syncs.get(s)} for s in args[0]]

    async def fetchrow(self, sql, *args):
        if "insert into tcg.action_required_items" in sql:
            self.upserts += 1
            row = {"dedupe_key": args[6], "code": args[2], "status": "OPEN", "title": args[7],
                   "detail": args[8], "metadata": json.loads(args[10])}
            self.items[args[6]] = row
            return row
        if "update tcg.action_required_items" in sql:
            row = self.items.get(args[1])
            if row and row["status"] == "OPEN":
                row["status"] = args[3]
                return row
            return None
        key = next(k for k, _label, q in fresh.PRICE_FILES if q == sql)
        return {"last_at": self.files.get(key)}

    async def fetchval(self, sql, *args):
        if sql == fresh.ADMIN_OWNER_SQL:
            return OWNER if self.admin else None
        if sql == fresh.OPEN_SQL:
            row = self.items.get(args[1])
            return 1 if row and row["status"] == "OPEN" else None
        raise AssertionError(sql)


def run(conn, now=NOW):
    return asyncio.run(fresh.check_and_alert(conn, now=now, sources=SOURCES, actor_user_id=ACTOR))


def fresh_world():
    syncs = {s: NOW - timedelta(hours=15) for s in SOURCES}
    files = {key: NOW - timedelta(hours=20) for key, _l, _q in fresh.PRICE_FILES}
    return syncs, files


def test_nothing_is_raised_while_every_source_is_fresh():
    conn = Conn(*fresh_world())
    report = run(conn)
    assert report == {"checked": len(SOURCES) + len(fresh.PRICE_FILES), "stale": [], "opened": 0, "closed": 0}
    assert conn.items == {}


def test_the_stale_cardmarket_files_of_2_december_raise_one_item_each_and_only_once():
    syncs, files = fresh_world()
    file_date = datetime(2026, 12, 2, 1, 41, tzinfo=timezone.utc)      # what production shows on 4 Dec
    for key in ("cardmarket:ONE_PIECE_CARD_GAME", "cardmarket:r2_first"):
        files[key] = file_date
    conn = Conn(syncs, files)
    report = run(conn)
    assert sorted(report["stale"]) == ["cardmarket:ONE_PIECE_CARD_GAME", "cardmarket:r2_first"]
    assert report["opened"] == 2
    item = conn.items["price_file_stale:cardmarket:ONE_PIECE_CARD_GAME"]
    assert item["code"] == fresh.PRICE_FILE_STALE and "02 Dec 01:41 UTC" in item["title"]
    assert item["metadata"]["age_hours"] == 64.3 and item["metadata"]["max_age_hours"] == 36
    # The next hour: still stale, already open, so nothing is written again.
    again = run(conn, NOW + timedelta(hours=1))
    assert again["opened"] == 0 and conn.upserts == 2


def test_an_item_closes_by_itself_once_the_file_is_fresh_again():
    syncs, files = fresh_world()
    files["cardmarket:ONE_PIECE_CARD_GAME"] = NOW - timedelta(hours=40)
    conn = Conn(syncs, files)
    run(conn)
    files["cardmarket:ONE_PIECE_CARD_GAME"] = NOW - timedelta(hours=1)
    report = run(conn)
    assert report["closed"] == 1
    assert conn.items["price_file_stale:cardmarket:ONE_PIECE_CARD_GAME"]["status"] == "RESOLVED"


def test_a_source_with_no_complete_run_for_48_hours_or_ever_is_raised():
    syncs, files = fresh_world()
    syncs["punk"] = NOW - timedelta(hours=49)
    syncs["naruto_kayou"] = None
    syncs["tcgdex"] = NOW - timedelta(hours=47)
    conn = Conn(syncs, files)
    report = run(conn)
    assert sorted(report["stale"]) == ["sync:naruto_kayou", "sync:punk"]
    assert "never" in conn.items["catalogue_source_stale:sync:naruto_kayou"]["title"]


def test_a_price_file_never_loaded_is_left_to_the_coverage_reports():
    syncs, files = fresh_world()
    files["cardmarket:r2_first"] = None
    assert run(Conn(syncs, files))["stale"] == []


def test_it_needs_a_platform_admin_actor():
    conn = Conn(*fresh_world(), admin=False)
    try:
        run(conn)
    except PermissionError:
        pass
    else:
        raise AssertionError("expected PermissionError")


def test_it_runs_hourly_from_the_daily_pass_after_the_capacity_guard_and_never_raises():
    source = (ROOT / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    body = source.split("async def daily_pass(", 1)[1].split(chr(10) + "async def ", 1)[0]
    # The capacity guard stays the first thing the pass does (test_database_capacity_guard).
    assert body.index("check_database_capacity(connection)") < body.index("await freshness_pass(pool,actor,now)")
    assert body.index("await freshness_pass(pool,actor,now)") < body.index("await sync_source(pool,actor,source,settings)")
    helper = source.split("async def freshness_pass(", 1)[1].split("\nasync def ", 1)[0]
    assert "hourly_slot(now)" in helper and "except Exception" in helper
    assert "sources=list(SOURCES)" in helper


def test_it_reads_only_and_calls_no_provider():
    text = (ROOT / "backend/app/source_freshness.py").read_text(encoding="utf-8")
    for word in ("httpx", "insert into tcg.reference", "update tcg.reference", "delete from"):
        assert word not in text
