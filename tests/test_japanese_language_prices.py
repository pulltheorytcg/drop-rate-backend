"""Japanese-language figures in place of mixed Cardmarket guides on Japanese rows (24 Dec 2026)."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app import catalogue_browser as browser
from app import japanese_language_display as display
from app import japanese_language_prices as jl
from app.cardtrader_client import CardTraderApiError
from app.fx import FxQuote

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
SWITCHES = (jl.ENABLED_SETTING, jl.APPLY_SETTING, jl.WITHDRAW_SETTING, jl.LIMIT_SETTING)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in SWITCHES:
        monkeypatch.delenv(name, raising=False)


def on(monkeypatch, *names):
    for name in names:
        monkeypatch.setenv(name, "true")


# --------------------------------------------------------------------------------------- display

def browse_queries():
    queries = [browser.product_query(owner_id="o", **options)[0] for options in (
        {}, {"system_code": jl.ONE_PIECE}, {"sort": "value_desc"}, {"q": "Luffy"},
        {"keys": ["r:abc"], "sort": "name"}, {"language": "Japanese", "category": "TCG"})]
    return queries + [browser.SOURCE_CTE + "select * from entries where key=$2"]


def test_switches_off_every_query_is_sent_unchanged(monkeypatch):
    assert display.display_rule() == ""
    for query in browse_queries():
        assert display.ANCHOR in query  # the rule would have somewhere to go
        assert display.scoped_query(query) is query
    on(monkeypatch, jl.WITHDRAW_SETTING)  # withdraw alone does nothing: accurate figures land first
    assert not jl.withdraw_enabled() and display.display_rule() == ""
    for query in browse_queries():
        assert display.scoped_query(query) is query


def test_apply_prefers_a_fresh_japanese_figure_and_is_idempotent(monkeypatch):
    on(monkeypatch, jl.APPLY_SETTING)
    for query in browse_queries():
        scoped = display.scoped_query(query)
        assert scoped.count(display.PREFER_RULE) == query.count(display.ANCHOR) >= 1
        assert display.WITHDRAW_RULE not in scoped
        assert display.scoped_query(scoped) == scoped
        assert scoped.replace(display.PREFER_RULE, "") == query
    rule = display.PREFER_RULE
    assert "m.language='Japanese'" in rule and "MIXED_NON_ENGLISH_REFERENCE" in rule
    assert f"'{jl.SOURCE}'" in rule and "jl.expires_at>now()" in rule
    assert "jl.quotes->0->'reference_identity'=m.quotes->0->'reference_identity'" in rule
    assert "ONE_PIECE_CARD_GAME" in rule and "DRAGON_BALL_SUPER_FUSION_WORLD" in rule
    assert "POKEMON" not in rule  # Japanese Pokemon is not touched


def test_withdraw_with_apply_hides_every_mixed_japanese_guide(monkeypatch):
    on(monkeypatch, jl.APPLY_SETTING, jl.WITHDRAW_SETTING)
    assert jl.withdraw_enabled()
    for query in browse_queries():
        scoped = display.scoped_query(query)
        assert scoped.count(display.WITHDRAW_RULE) == query.count(display.ANCHOR)
        assert scoped.replace(display.WITHDRAW_RULE, "") == query


def test_queries_without_the_price_join_are_untouched(monkeypatch):
    on(monkeypatch, jl.APPLY_SETTING, jl.WITHDRAW_SETTING)
    other = "select 1 from tcg.reference_market_prices m"
    assert display.scoped_query(other) is other
    assert display.scoped_query(None) is None


def test_every_catalogue_price_reader_still_has_the_anchor():
    """If a reader's join changes shape the rule must not silently stop applying."""
    for path in ("backend/app/catalogue_browser.py", "backend/app/catalogue_r2_browse.py"):
        assert display.ANCHOR in (ROOT / path).read_text(), path


def test_wired_where_the_catalogue_reads_prices():
    live = (ROOT / "backend/app/catalogue_r2_live.py").read_text()
    assert "live_query=japanese_scoped(live_query)" in live
    assert "bounded=(japanese_scoped(bounded[0]),bounded[1])" in live
    assert "connection.fetch(japanese_scoped(sql),*args)" in live
    assert "connection.fetch(japanese_scoped(indexed_query),*indexed_args)" in live
    assert "japanese_language_display.scoped_query(query)" in (ROOT / "backend/app/catalogue_browser.py").read_text()
    shown = (ROOT / "backend/app/catalogue_shown_prices.py").read_text()
    assert shown.count("connection.fetch(scoped_query(query), *params)") == 2
    maintenance = (ROOT / "backend/app/catalogue_maintenance.py").read_text()
    assert "japanese_language_prices import maintenance_pass" in maintenance


def test_stock_values_never_read_this_source():
    assert jl.SOURCE not in (ROOT / "backend/app/inventory_catalogue_reference.py").read_text()


# --------------------------------------------------------------------------------------- identity

def ref(provider_id, *, system=jl.ONE_PIECE, number=None, product="900001", provider="Punk Records",
        set_id="jp-op12", **flags):
    row = {"provider": provider, "system_code": system, "language": "Japanese", "provider_id": provider_id,
           "name": "ルフィ", "set_id": set_id, "card_number": number or provider_id.split(":")[-1].split("_")[0],
           "rarity": "Rare", "image_url": None, "set_name": "ブースターパック 師弟の絆【OP-12】",
           "mixed_product_id": product, "mixed_minor": 30, "has_catalogue": False,
           "has_any_catalogue": False, "existing_catalogue_source": None}
    row.update(flags)
    return row


def printing(number, product, *, expansion=4240, rarity="Rare", version="", name="Monkey.D.Luffy"):
    return [expansion, name, number, rarity, version, [product - 1, product], ["en", "jp"]]


def test_row_kind_reads_base_parallel_and_reprint_rows():
    assert jl.row_kind(ref("OP12-001")) == ("OP12-001", False)
    assert jl.row_kind(ref("OP12-001_p2")) == ("OP12-001", True)
    assert jl.row_kind(ref("OP07-107_r1")) == ("OP07-107", True)
    assert jl.row_kind(ref("584009:FB09-001_p1", system=jl.FUSION, set_id="584009",
                           provider="Bandai Official")) == ("FB09-001", True)
    assert jl.row_kind(ref("OP12-001", number="OP12-002")) is None
    assert jl.row_kind(ref("OP12-001_x1")) is None
    assert jl.row_kind({**ref("OP12-001"), "language": "English"}) is None


@pytest.mark.parametrize("number,rarity,version,expected", [
    ("OP12-001", "Rare", "", ("OP12-001", False)),
    ("OP12-001", "Rare", "Foil", ("OP12-001", False)),
    ("OP12-001", "Rare", "Rare", ("OP12-001", False)),
    ("OP12-001a", "Alternate Art", "Alternate Art", ("OP12-001", True)),
    ("OP12-001sp", "Special Rare", "Special Rare", ("OP12-001", True)),
    ("OP12-001", "Special Rare", "Special Rare ", ("OP12-001", True)),   # SP with no suffix
    ("OP12-001", "Treasure Rare", "", ("OP12-001", True)),
    ("OP12-001", "Rare", "Reprint", ("OP12-001", True)),
    ("OP12-001", "Rare", "Fixed Reprint", ("OP12-001", True)),
    ("OP12-001TR", "Treasure Rare", "", ("OP12-001", True)),
    (" OP12-001 ", "Rare", None, ("OP12-001", False)),
    ("OP12-01", "Rare", "", None),
])
def test_blueprint_kind(number, rarity, version, expected):
    assert jl.blueprint_kind(jl.ONE_PIECE, number, rarity, version) == expected


def test_link_requires_one_printing_the_same_number_and_the_same_kind():
    printings = jl.index_printings([printing("OP12-001", 900001), printing("OP12-001a", 900003, version="Alternate Art"),
                                    printing("OP12-002", 900005), printing("OP12-009", 900005)])
    assert jl.link(ref("OP12-001"), printings) == (4240, "OP12-001")
    assert jl.link(ref("OP12-001_p1", product="900003"), printings) == (4240, "OP12-001a")
    assert jl.link(ref("OP12-001", product="900003"), printings) == (None, "base_and_parallel_disagree")
    assert jl.link(ref("OP12-001_p1"), printings) == (None, "base_and_parallel_disagree")
    assert jl.link(ref("OP12-003", product="900001"), printings) == (None, "number_disagrees")
    assert jl.link(ref("OP12-002", product="900005"), printings) == (None, "cardmarket_product_on_two_printings")
    assert jl.link(ref("OP12-001", product="123"), printings) == (None, "no_cardtrader_printing")
    assert jl.link(ref("OP12-001", product=None), printings) == (None, "no_cardmarket_product")
    assert jl.link(ref("OP12-001", number="OP12-009"), printings) == (None, "row_not_a_checklist_printing")


def test_index_ignores_malformed_printings():
    index = jl.index_printings([printing("OP12-001", 900001), [1, "x"], "bad",
                                [4240, "x", "OP12-002", "", "", ["900007", True, -1, 0]]])
    assert set(index) == {"900000", "900001"}


def test_candidates_refuse_a_shared_product_and_another_feeds_figure():
    rows = [ref("OP12-001"), ref("OP12-002", product="900002"), ref("OP12-003", product="900002"),
            ref("OP12-004", product="900004", has_any_catalogue=True,
                existing_catalogue_source="POKEWALLET_CARDMARKET_CATALOGUE"),
            ref("OP12-005", product="900005", has_catalogue=True, has_any_catalogue=True,
                existing_catalogue_source=jl.SOURCE),
            ref("OP12-006", product="900006", has_catalogue=True, has_any_catalogue=True,
                existing_catalogue_source="DROP_RATE_COMPUTED_MARKET_V1")]
    assert [r["provider_id"] for r in jl.candidates(rows)] == ["OP12-001", "OP12-005"]


def bp(bp_id, number, products, *, expansion=4240, category=192):
    return {"id": bp_id, "name": "x", "expansion_id": expansion, "category_id": category,
            "card_market_ids": products, "fixed_properties": {"collector_number": number}}


def test_live_blueprint_is_the_one_single_naming_the_product():
    blueprints = [bp(1, "OP12-001", [900000, 900001]), bp(2, "OP12-001", [900002]),
                  bp(3, "OP12-001", [900001], category=193), bp(4, "OP12-001", [900001], expansion=1)]
    assert jl.live_blueprint(blueprints, 4240, "OP12-001", "900001", {192}) == 1
    assert jl.live_blueprint(blueprints + [bp(5, "OP12-001", [900001])], 4240, "OP12-001", "900001", {192}) is None
    assert jl.live_blueprint(blueprints, 4240, "OP12-002", "900001", {192}) is None
    assert jl.live_blueprint([bp(6, "OP12-001", "900001")], 4240, "OP12-001", "900001", {192}) is None


GAMES = [{"id": 15, "name": "One Piece"}, {"id": 9, "name": "Dragon Ball Super"}]
CATEGORIES = [{"id": 192, "game_id": 15, "name": "One Piece Single Card"},
              {"id": 138, "game_id": 9, "name": "Dragon Ball Super Singles"}]


def test_categories_need_the_expected_game():
    assert jl.category_ids(jl.ONE_PIECE, GAMES, CATEGORIES) == {192}
    assert jl.category_ids(jl.FUSION, GAMES, CATEGORIES) == {138}
    assert jl.category_ids(jl.ONE_PIECE, [{"id": 99, "name": "One Piece"}], CATEGORIES) == set()
    assert jl.category_ids(jl.ONE_PIECE, GAMES + [{"id": 16, "name": "One Piece Card Game"}], CATEGORIES) == set()


# --------------------------------------------------------------------------------------- pass

def offer(bp_id, seller, pence, *, language="jp", expansion=4240, **extra):
    row = {"id": seller * 1000 + bp_id, "blueprint_id": bp_id, "graded": False, "bundle_size": None,
           "bundled_quantity": None, "quantity": 1, "price": {"cents": pence, "currency": "GBP"},
           "properties_hash": {"condition": "Near Mint", "signed": False, "altered": False,
                               "onepiece_language": language},
           "expansion": {"id": expansion}, "user": {"id": seller}, "on_vacation": None,
           "description": "", "tag": ""}
    row.update(extra)
    return row


class Fx:
    async def quote(self, *, base_currency, quote_currency, at):
        rate = Decimal("1") if base_currency == "GBP" else Decimal("0.85")
        return FxQuote(base_currency, quote_currency, rate, at, at, "ECB_EURO_REFERENCE_RATES")


class Client:
    def __init__(self, blueprints, offers, *, fail=None):
        self.blueprints, self.offers, self.fail, self.calls = blueprints, offers, fail or {}, []

    async def list_games(self):
        self.calls.append("games")
        return GAMES

    async def list_categories(self):
        self.calls.append("categories")
        return CATEGORIES

    async def list_blueprints(self, *, expansion_id):
        self.calls.append(("blueprints", expansion_id))
        if expansion_id in self.fail:
            raise self.fail[expansion_id]
        return self.blueprints.get(expansion_id, [])

    async def list_marketplace_expansion_products(self, *, expansion_id, language):
        assert language == "jp"
        self.calls.append(("offers", expansion_id))
        return self.offers.get(expansion_id, {})


class Conn:
    def __init__(self, refs, last=None, fail_write=False):
        self.refs, self.last, self.fail_write = refs, last, fail_write
        self.writes, self.receipts, self.reads = [], [], 0

    async def fetch(self, sql, *args):
        assert sql == jl.READ_SQL
        self.reads += 1
        return self.refs

    async def fetchrow(self, sql, *args):
        assert sql == jl.LAST_RUN_SQL and args == (jl.JOB,)
        return self.last

    async def executemany(self, sql, rows):
        assert sql is jl.WRITE_SQL and "insert into tcg.reference_catalogue_prices" in sql
        if self.fail_write:
            raise RuntimeError("database down")
        self.writes.extend(rows)

    async def fetchval(self, sql, *args):
        if sql == jl.WRITTEN_SQL:
            return len(args[2])
        assert sql == jl.RECEIPT_SQL
        self.receipts.append(args)
        return 1


@pytest.fixture
def conn(monkeypatch):
    holder = {}

    @asynccontextmanager
    async def connection(_pool, _actor, _request):
        yield holder["conn"]

    async def admin(_connection):
        holder["admin_checks"] = holder.get("admin_checks", 0) + 1

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(jl, "user_connection", connection)
    monkeypatch.setattr(jl, "require_platform_admin", admin)
    monkeypatch.setattr(jl.asyncio, "sleep", no_sleep)
    return holder


def case():
    """Two releases: OP12 (two priced rows, one thin) and OP13 (one row)."""
    refs = [ref("OP12-001", product="900001"), ref("OP12-002", product="900003"),
            ref("OP12-001_p1", product="900005"),
            ref("OP13-001", product="910001", set_id="jp-op13", set_name="ブースターパック【OP-13】")]
    printings = {jl.ONE_PIECE: jl.index_printings([
        printing("OP12-001", 900001), printing("OP12-002", 900003),
        printing("OP12-001a", 900005, version="Alternate Art"),
        printing("OP13-001", 910001, expansion=4300)]), jl.FUSION: None}
    blueprints = {4240: [bp(11, "OP12-001", [900000, 900001]), bp(12, "OP12-002", [900002, 900003]),
                         bp(13, "OP12-001a", [900004, 900005])],
                  4300: [bp(21, "OP13-001", [910000, 910001], expansion=4300)]}
    offers = {4240: {11: [offer(11, s, 100 + s) for s in (1, 2, 3)] + [offer(11, 9, 5, language="en")],
                     12: [offer(12, s, 50) for s in (1, 2)] + [offer(12, s, 40, language="en") for s in (3, 4, 5)],
                     13: [offer(13, s, 900 + 10 * s) for s in (1, 2, 3, 4)]},
              4300: {21: [offer(21, s, 300, expansion=4300) for s in (1, 2, 3)]}}
    return refs, printings, blueprints, offers


def run(conn, client, printings, **options):
    return asyncio.run(jl.run_pass("pool", "actor", client, Fx(), printings, now=NOW, **options))


def test_dry_run_reads_and_reports_but_writes_nothing(conn):
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    report = run(conn, Client(blueprints, offers), printings)
    assert report["dry_run"] and conn["conn"].writes == [] and report["writes_applied"] == 0
    assert report["linked"] == 4 and report["exact_printings"] == 4 and report["eligible_quotes"] == 3
    assert report["by_release"][f"{jl.ONE_PIECE}:4240"]["quotes"] == 2
    assert report["mixed_guide_writes"] == report["inventory_writes"] == report["store_price_writes"] == 0
    assert report["cycle_complete"] and conn["admin_checks"] >= 1


def test_apply_writes_one_guarded_row_per_priced_printing_from_japanese_offers_only(conn):
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    report = run(conn, Client(blueprints, offers), printings, dry_run=False)
    writes = {row[3]: row for row in conn["conn"].writes}
    assert set(writes) == {"OP12-001", "OP12-001_p1", "OP13-001"}  # OP12-002: two Japanese sellers only
    assert report["writes_applied"] == 3
    row = writes["OP12-001"]
    quote = json.loads(row[4])[0]
    assert row[5] == row[6] == 102  # median of 101, 102, 103: the English 5p offer is ignored
    assert row[15] == jl.SOURCE and row[9] == NOW + jl.LIFE
    assert quote["source"] == jl.SOURCE and quote["offer_language"] == "jp"
    assert quote["match_basis"] == jl.MATCH_BASIS and quote["source_blueprint_id"] == 11
    assert quote["cardmarket_product_id"] == "900001" and quote["mixed_guide_minor_at_pricing"] == 30
    assert quote["physical_valuation_eligible"] is False and quote["reference_language"] == "Japanese"
    assert quote["reference_identity"] == {"name": "ルフィ", "set_id": "jp-op12", "card_number": "OP12-001",
                                           "set_name": "ブースターパック 師弟の絆【OP-12】"}
    assert json.loads(writes["OP12-001_p1"][4])[0]["source_blueprint_id"] == 13


def test_rerun_writes_the_same_rows_again(conn):
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    run(conn, Client(blueprints, offers), printings, dry_run=False)
    first = list(conn["conn"].writes)
    conn["conn"].writes.clear()
    run(conn, Client(blueprints, offers), printings, dry_run=False)
    assert conn["conn"].writes == first  # the guarded write replaces only its own older row


def test_a_product_named_by_two_live_blueprints_or_claimed_twice_is_not_priced(conn):
    refs, printings, blueprints, offers = case()
    blueprints[4240].append(bp(14, "OP12-001", [900001]))
    conn["conn"] = Conn(refs)
    report = run(conn, Client(blueprints, offers), printings, dry_run=False)
    assert "OP12-001" not in {row[3] for row in conn["conn"].writes}
    assert report["by_release"][f"{jl.ONE_PIECE}:4240"]["rejection_counts"]["no_single_live_blueprint"] == 1


def test_rate_limit_keeps_the_cursor_and_writes_nothing_more(conn):
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    limited = CardTraderApiError("Too many requests", status_code=429, retryable=True)
    client = Client(blueprints, offers, fail={4300: limited})
    report = run(conn, client, printings, dry_run=False)
    assert report["cursor"] == f"{jl.ONE_PIECE}:4240" and report["provider_failures"] == 1
    assert {row[3] for row in conn["conn"].writes} == {"OP12-001", "OP12-001_p1"}  # partial: first release kept
    assert not report["cycle_complete"] and report["cycle_seen"] == [f"{jl.ONE_PIECE}:4240"]


def test_first_release_failing_leaves_the_cursor_where_it_was(conn):
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    client = Client(blueprints, offers, fail={4240: CardTraderApiError("Unauthorized", status_code=401)})
    report = run(conn, client, printings, dry_run=False, previous_cursor=f"{jl.ONE_PIECE}:4300")
    assert report["cursor"] == f"{jl.ONE_PIECE}:4300" and conn["conn"].writes == []
    assert report["by_release"][f"{jl.ONE_PIECE}:4240"]["http_status"] == 401


@pytest.mark.parametrize("bad", [[], [bp(1, "OP12-001", [1])] * 10_001])
def test_invalid_provider_data_is_a_failure_not_a_price(conn, bad):
    refs, printings, blueprints, offers = case()
    blueprints[4240] = bad
    conn["conn"] = Conn(refs)
    report = run(conn, Client(blueprints, offers), printings, dry_run=False, limit=1)
    assert report["provider_failures"] == 1 and conn["conn"].writes == []


def test_cursor_rotates_and_a_cycle_completes_across_passes(conn):
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    first = run(conn, Client(blueprints, offers), printings, limit=1)
    assert first["cursor"] == f"{jl.ONE_PIECE}:4240" and not first["cycle_complete"]
    second = run(conn, Client(blueprints, offers), printings, limit=1, previous_cursor=first["cursor"],
                 cycle_seen=first["cycle_seen"])
    assert list(second["by_release"]) == [f"{jl.ONE_PIECE}:4300"] and second["cycle_complete"]


def test_no_cardtrader_export_prices_nothing(conn):
    refs, _printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    client = Client(blueprints, offers)
    report = run(conn, client, {jl.ONE_PIECE: None, jl.FUSION: None})
    assert report["link_rejections"] == {"no_cardtrader_export": 4} and client.calls == []


def test_limit_is_bounded(monkeypatch):
    assert jl.expansion_limit() == jl.DEFAULT_LIMIT
    monkeypatch.setenv(jl.LIMIT_SETTING, "99")
    assert jl.expansion_limit() == jl.MAX_LIMIT
    with pytest.raises(ValueError):
        asyncio.run(jl.run_pass(None, "a", None, None, {}, limit=31))


# --------------------------------------------------------------------------------------- maintenance

class Settings:
    cardtrader_api_token = "dummy"


def maintain(monkeypatch, conn, *, client, printings=None, last=None, hold=False, settings=Settings()):
    monkeypatch.setattr("app.database_capacity.operator_bulk_hold_requested", lambda: hold)

    async def load(_storage, _now):
        return printings, {jl.ONE_PIECE: "STORED", jl.FUSION: "STORED"}
    monkeypatch.setattr(jl, "load_printings", load)
    return asyncio.run(jl.maintenance_pass("pool", "actor", settings, client=client, fx_provider=Fx(),
                                           storage=object(), now=NOW))


def test_switch_off_makes_no_call_and_no_read(monkeypatch, conn):
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    client = Client(blueprints, offers)
    assert maintain(monkeypatch, conn, client=client, printings=printings) is None
    assert client.calls == [] and conn["conn"].reads == 0 and conn["conn"].receipts == []


def test_bulk_hold_and_missing_token_stop_before_any_call(monkeypatch, conn):
    on(monkeypatch, jl.ENABLED_SETTING)
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    client = Client(blueprints, offers)
    assert maintain(monkeypatch, conn, client=client, printings=printings, hold=True)["reason"] == "OPERATOR_BULK_HOLD"
    assert client.calls == [] and conn["conn"].reads == 0

    class NoToken:
        cardtrader_api_token = None
    result = asyncio.run(jl.maintenance_pass("pool", "actor", NoToken(), now=NOW))
    assert result["reason"] == "NO_API_TOKEN"


def test_not_due_within_the_hour(monkeypatch, conn):
    on(monkeypatch, jl.ENABLED_SETTING)
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs, last={"started_at": NOW - timedelta(minutes=10), "report": {}})
    client = Client(blueprints, offers)
    assert maintain(monkeypatch, conn, client=client, printings=printings)["reason"] == "NOT_DUE"
    assert client.calls == []


def test_dry_run_receipt_then_apply_replays_the_window(monkeypatch, conn):
    on(monkeypatch, jl.ENABLED_SETTING)
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    report = maintain(monkeypatch, conn, client=Client(blueprints, offers), printings=printings)
    source, status, _sets, written, body = conn["conn"].receipts[-1]
    assert source == jl.JOB and status == "COMPLETE" and written == 0
    assert json.loads(body)["dry_run"] and report["display"] == {"apply": False, "withdrawn": False}
    assert conn["conn"].writes == []
    on(monkeypatch, jl.APPLY_SETTING, jl.WITHDRAW_SETTING)
    conn["conn"].last = {"started_at": NOW - timedelta(hours=2),
                         "report": json.dumps({"dry_run": True, "input_cursor": None, "cursor": "x"})}
    report = maintain(monkeypatch, conn, client=Client(blueprints, offers), printings=printings)
    assert report["input_cursor"] is None and report["writes_applied"] == 3
    assert report["display"] == {"apply": True, "withdrawn": True}


def test_no_export_is_recorded_without_calling_cardtrader(monkeypatch, conn):
    on(monkeypatch, jl.ENABLED_SETTING)
    refs, _printings, blueprints, offers = case()
    conn["conn"] = Conn(refs)
    client = Client(blueprints, offers)
    report = maintain(monkeypatch, conn, client=client, printings={jl.ONE_PIECE: None, jl.FUSION: None})
    assert report["reason"] == "NO_CARDTRADER_EXPORT" and client.calls == []
    assert conn["conn"].receipts[-1][1] == "INCOMPLETE"


def test_database_failure_is_recorded_and_never_raised(monkeypatch, conn):
    on(monkeypatch, jl.ENABLED_SETTING, jl.APPLY_SETTING)
    refs, printings, blueprints, offers = case()
    conn["conn"] = Conn(refs, fail_write=True)
    report = maintain(monkeypatch, conn, client=Client(blueprints, offers), printings=printings)
    assert report["reason"] == "RuntimeError" and conn["conn"].receipts[-1][1] == "FAILED"
