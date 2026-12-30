"""The wanted list may count Google searches that showed a card's price page (30 Dec 2026, switch off).

Covers: the score and its cap, the switch default, the read being skipped when off, a refusal or a
missing function never spoiling the pass, invalid figures being ignored, in-stock cards never gaining
from it, the page's earlier address counting, and the migration being read-only and private."""
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import card_demand as cd

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "database" / "migrations"
MIGRATION = MIGRATIONS / "20261230210000_wanted_list_google_signal.sql"
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def _card(key, number, price, *, stock=None, language="English"):
    return {"key": key, "system_code": "ONE_PIECE_CARD_GAME", "language": language, "provider_id": number,
            "name": "Monkey.D.Luffy", "name_en": "Monkey.D.Luffy", "number": number,
            "set_name_en": "Romance Dawn", "stock": stock or [],
            "price": {"market_value_minor": price, "label": "UK price"}}


class _Savepoint:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Conn:
    def __init__(self, shown=None, *, refuse=False):
        self.shown, self.refuse, self.google_reads = shown, refuse, 0

    def transaction(self):
        return _Savepoint()

    async def fetch(self, sql, *args):
        return []

    async def fetchval(self, sql, *args):
        if "search_console_card_impressions" in sql:
            self.google_reads += 1
            if self.refuse:
                raise RuntimeError("function tcg_private.search_console_card_impressions does not exist")
            assert args == (cd.SIGNAL_DAYS,)
            return self.shown
        if "store_card_signal_counts" in sql:
            return json.dumps({"wants": {}, "views": {}})
        if "card_demand_past_prices" in sql:
            return {}
        raise AssertionError(sql)


def _rows(monkeypatch, cards, conn):
    async def load_batch(connection, *, now, scope=None):
        return {"sets": [], "cards": cards}
    monkeypatch.setattr(cd.card_pages, "load_batch", load_batch)
    built = asyncio.run(cd.build_rows(conn, {"terms": [], "landings": {}, "pages": None}, now=NOW))
    return {r["card_key"]: r for r in built["rows"]}


def test_switch_is_off_unless_set(monkeypatch):
    monkeypatch.delenv(cd.GOOGLE_SETTING, raising=False)
    assert cd.google_enabled() is False
    for value in ("true", "1", "ON", " yes "):
        monkeypatch.setenv(cd.GOOGLE_SETTING, value)
        assert cd.google_enabled() is True
    for value in ("", "false", "0", "maybe"):
        monkeypatch.setenv(cd.GOOGLE_SETTING, value)
        assert cd.google_enabled() is False


def test_google_showings_count_half_a_view_each_and_are_capped():
    assert cd.score(google=6) == (3.0, ["Shown in Google searches 6 times"])
    assert cd.score(google=1) == (0.5, ["Shown in Google searches 1 time"])
    assert cd.score(google=5000)[0] == cd.GOOGLE_MAX          # a flood of showings cannot swamp the list
    assert cd.GOOGLE_MAX <= 2 * cd.W_WANT                     # never outweighs two buyers asking
    assert cd.score(google=0) == (0.0, []) and cd.score() == (0.0, [])
    assert cd.score(wants=1, google=4)[0] == cd.W_WANT + 2.0


def test_off_means_no_read_and_the_same_rows_as_before(monkeypatch):
    monkeypatch.delenv(cd.GOOGLE_SETTING, raising=False)
    card = _card("k1", "OP01-024", 2500)
    conn = Conn(json.dumps({cd.card_pages.card_handle(card): 40}))
    row = _rows(monkeypatch, [card], conn)["k1"]
    assert conn.google_reads == 0 and row["demand_score"] == 0 and row["reasons"] == []


def test_on_adds_the_signal_to_cards_we_do_not_hold_only(monkeypatch):
    monkeypatch.setenv(cd.GOOGLE_SETTING, "true")
    wanted = _card("k1", "OP01-024", 2500)
    wanted["handle_legacy"] = "old-luffy-handle"
    held = _card("k2", "OP01-025", 2500, stock=["gid://shopify/Product/9"])
    other = _card("k3", "OP01-026", 2500)
    conn = Conn(json.dumps({cd.card_pages.card_handle(wanted): 6, "old-luffy-handle": 2,
                            cd.card_pages.card_handle(held): 50, "some-other-page": 9}))
    rows = _rows(monkeypatch, [wanted, held, other], conn)
    assert conn.google_reads == 1
    assert rows["k1"]["demand_score"] == 4.0                  # current and earlier address: 8 showings
    assert rows["k1"]["reasons"] == ["Shown in Google searches 8 times"]
    assert rows["k1"]["rank_score"] > 0
    assert rows["k2"]["demand_score"] == 0 and rows["k2"]["reasons"] == []   # in stock: nothing to chase
    assert rows["k3"]["demand_score"] == 0


def test_a_second_pass_gives_the_same_answer(monkeypatch):
    monkeypatch.setenv(cd.GOOGLE_SETTING, "true")
    card = _card("k1", "OP01-024", 2500)
    shown = json.dumps({cd.card_pages.card_handle(card): 6})
    first = _rows(monkeypatch, [card], Conn(shown))["k1"]
    second = _rows(monkeypatch, [card], Conn(shown))["k1"]
    assert first == second


def test_a_refusal_or_missing_function_is_skipped_not_raised(monkeypatch, caplog):
    monkeypatch.setenv(cd.GOOGLE_SETTING, "true")
    card = _card("k1", "OP01-024", 2500)
    conn = Conn(refuse=True)
    with caplog.at_level("WARNING"):
        row = _rows(monkeypatch, [card], conn)["k1"]
    assert conn.google_reads == 1 and row["demand_score"] == 0
    assert "WANTED_LIST_GOOGLE_SIGNAL_SKIPPED type=RuntimeError" in caplog.text


@pytest.mark.parametrize("bad", [None, "{}", "not json", json.dumps([1, 2]), json.dumps("text")])
def test_empty_or_unreadable_answers_add_nothing(monkeypatch, bad):
    monkeypatch.setenv(cd.GOOGLE_SETTING, "true")
    card = _card("k1", "OP01-024", 2500)
    assert _rows(monkeypatch, [card], Conn(bad))["k1"]["demand_score"] == 0


def test_invalid_figures_are_ignored(monkeypatch):
    monkeypatch.setenv(cd.GOOGLE_SETTING, "true")
    cards = [_card(f"k{i}", f"OP01-02{i}", 2500) for i in range(5)]
    handles = [cd.card_pages.card_handle(c) for c in cards]
    conn = Conn(json.dumps({handles[0]: -5, handles[1]: "12", handles[2]: 3.7, handles[3]: True, handles[4]: 2}))
    rows = _rows(monkeypatch, cards, conn)
    assert [rows[f"k{i}"]["demand_score"] for i in range(5)] == [0, 0, 0, 0, 1.0]


def test_migration_reads_only_keeps_search_terms_private_and_is_founders_only():
    sql = MIGRATION.read_text(encoding="utf-8")
    low = sql.lower()
    for word in ("insert into", "update ", "delete from", "truncate", "drop ", "alter table", "create table"):
        assert word not in low.split("-- rollback")[0].replace("or replace", "") or word == "drop ", word
    assert "delete from" not in low and "truncate" not in low and "create table" not in low
    assert "where query = ''" in sql                      # page totals only: no search terms leave the table
    assert "tcg.is_platform_admin()" in sql and "security definer" in sql and "\nstable\n" in sql
    assert "set search_path = pg_catalog, tcg" in sql
    assert ("revoke all on function tcg_private.search_console_card_impressions(integer)\n"
            "    from public, anon, authenticated, service_role, tcg_api;") in sql
    assert "grant execute on function tcg_private.search_console_card_impressions(integer) to tcg_api;" in sql
    assert "least(greatest(coalesce(p_days, 30), 1), 90)" in sql
    versions = [p.name.split("_", 1)[0] for p in MIGRATIONS.glob("*.sql")]
    assert versions.count(MIGRATION.name.split("_", 1)[0]) == 1
