"""19 Dec 2026: Japanese Pokemon printings tied to their own Cardmarket product through CardTrader's
IDs (pokemon_japanese_exact.py), behind TCG_EXACT_ID_QUOTES_POKEMON_JP (default off)."""
from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from app import library_coverage as lc
from app import market_price as mp
from app import pokemon_japanese_exact as pj

NOW = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
SINGLES = {73}
EXPANSIONS = {"4188": "sv11B", "4189": "sv11W", "17": "sv11b-en"}


def ref(number="037", total="086", set_id="SV11B", **extra):
    return {"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "Japanese", "set_id": set_id,
            "provider_id": f"{set_id}-{number}", "card_number": f"{number}/{total}", "name": "ゼクロムex",
            "set_name": "ブラックボルト", **extra}


def blueprint(number="037", total="086", ids=(828486,), name="Zekrom ex", expansion=4188, language="jp",
              values=("jp", "kr", "zh-TW"), category=73, version=None, blueprint_id=332407):
    return {"id": blueprint_id, "name": name, "version": version if version is not None else f"Ultra Rare | {number}/{total}",
            "category_id": category, "expansion_id": expansion, "card_market_ids": list(ids) if ids is not None else None,
            "fixed_properties": {"collector_number": number, "pokemon_rarity": "Ultra Rare"},
            "editable_properties": [{"name": "condition", "default_value": "Near Mint"},
                                    {"name": "pokemon_language", "default_value": language,
                                     "possible_values": list(values)}]}


def single(product_id=828486, expansion=6130, name="Zekrom ex [Slash | Voltage Burst]"):
    return {"idProduct": product_id, "name": name, "idCategory": 51, "categoryName": "Pokémon Single",
            "idExpansion": expansion}


PACKAGING = {"1": {"idProduct": 1, "name": "Black Bolt JP Booster Box", "idExpansion": 6130},
             "2": {"idProduct": 2, "name": "Black Bolt JP Booster", "idExpansion": 6130},
             "3": {"idProduct": 3, "name": "Black Bolt Booster Box", "idExpansion": 7000},          # English
             "4": {"idProduct": 4, "name": "Celebration Simplified Chinese Booster", "idExpansion": 6603},
             "5": {"idProduct": 5, "name": "Mixed JP Booster", "idExpansion": 7100},
             "6": {"idProduct": 6, "name": "Mixed Booster", "idExpansion": 7100}}


def world(refs=None, blueprints=None, singles=None, held=None):
    refs = [ref()] if refs is None else refs
    rows = [blueprint()] if blueprints is None else blueprints
    singles = {"828486": single()} if singles is None else singles
    held = held or {}
    reduced = []
    for expansion in {4188, 4189, 17}:
        reduced += pj.reduce_blueprints(rows, expansion, SINGLES)  # the reducer keeps only its own expansion
    regions = pj.region_evidence(singles, PACKAGING, held)
    return pj.link_japanese(refs, EXPANSIONS, reduced, singles, regions, held)


class Fx:
    rate, source = Decimal("0.85"), "ECB_EURO_REFERENCE_RATES"
    effective_at = retrieved_at = NOW - timedelta(days=1)


PRICE = {"idProduct": 828486, "idCategory": 51, "trend": 0.16, "trend-holo": 0, "avg30": 0.22}


# ------------------------------------------------------------------ linking
def test_happy_path_links_the_one_japanese_product_and_quotes_its_trend():
    links, report = world()
    assert set(links) == {"SV11B-037"} and links["SV11B-037"]["product_id"] == "828486"
    assert report == {"linked": 1, "by_set": {"SV11B": 1}, "not_linked": {}}
    quotes = pj.quotes_for(ref(), links["SV11B-037"], PRICE, NOW, Fx)
    assert [(q["source_field"], q["finish"], q["original_minor"], q["price_gbp_minor"]) for q in quotes] == [
        ("trend", "Printing guide", 16, 14)], "a zero trend-holo is no price"
    quote = quotes[0]
    assert quote["match_basis"] == mp.POKEMON_JP_EXACT_BASIS and quote["reference_language"] == "Japanese"
    assert quote["physical_valuation_eligible"] is False and quote["source"] == "CARDMARKET_CATALOGUE"
    assert quote["reference_identity"] == {"name": "ゼクロムex", "set_id": "SV11B", "card_number": "037/086",
                                           "set_name": "ブラックボルト"}
    rows = pj.write_values([ref()], links, {"828486": PRICE}, NOW, Fx, NOW)
    assert len(rows) == 1 and rows[0][3] == "SV11B-037" and rows[0][5] == rows[0][6] == 14


def test_printed_total_is_compared_as_a_number_on_both_sides():
    links, _ = world(refs=[ref(total="86")])
    assert set(links) == {"SV11B-037"}
    links, report = world(refs=[ref(total="087")])
    assert links == {} and report["not_linked"] == {"printed_total_differs": 1}
    links, report = world(blueprints=[blueprint(version="Ultra Rare")])
    assert links == {} and report["not_linked"] == {"printed_total_differs": 1}
    links, report = world(refs=[dict(ref(), card_number="037")])
    assert links == {} and report["not_linked"] == {"no_printed_total": 1}


def test_set_with_two_candidate_expansions_is_not_linked():
    expansions = dict(EXPANSIONS, **{"99": "SV11B"})
    reduced = pj.reduce_blueprints([blueprint()], 4188, SINGLES)
    links, report = pj.link_japanese([ref()], expansions, reduced, {"828486": single()},
                                     pj.region_evidence({}, PACKAGING, {}), {})
    assert links == {} and report["not_linked"] == {"set_ties_to_several_expansions": 1}
    links, report = world(refs=[ref(set_id="SV99")])
    assert links == {} and report["not_linked"] == {"set_not_tied": 1}


@pytest.mark.parametrize("change, reason", [
    ({"language": "en", "values": ("en", "jp")}, "expansion_not_japanese"),
    ({"language": "jp", "values": ("jp", "en")}, "expansion_not_japanese"),     # offers English too
])
def test_english_language_blueprint_never_links_a_japanese_printing(change, reason):
    links, report = world(blueprints=[blueprint(**change)])
    assert links == {} and report["not_linked"] == {reason: 1}


def test_a_blueprint_that_states_no_language_is_not_linked():
    links, report = world(blueprints=[blueprint(language="", values=())])
    assert links == {} and report["not_linked"] == {"blueprint_not_japanese": 1}


def test_two_cardmarket_ids_or_none_is_not_linked():
    links, report = world(blueprints=[blueprint(ids=(828486, 900001))], singles={"828486": single(), "900001": single(900001)})
    assert links == {} and report["not_linked"] == {"cardmarket_ids_not_one": 1}
    links, report = world(blueprints=[blueprint(ids=())])
    assert links == {} and report["not_linked"] == {"cardmarket_ids_not_one": 1}


def test_product_missing_from_cardmarket_file_or_not_a_single_is_not_linked():
    links, report = world(singles={})
    assert links == {} and report["not_linked"] == {"product_not_in_cardmarket_file": 1}
    links, report = world(singles={"828486": dict(single(), idCategory=52, categoryName="Pokémon Booster")})
    assert links == {} and report["not_linked"] == {"product_not_in_cardmarket_file": 1}


@pytest.mark.parametrize("expansion", [7000, 6603, 7100, 7200])  # English, Chinese, mixed, no sealed products
def test_product_outside_an_expansion_cardmarket_marks_japanese_is_not_linked(expansion):
    links, report = world(singles={"828486": single(expansion=expansion)})
    assert links == {} and report["not_linked"] == {"cardmarket_expansion_not_japanese": 1}


def test_an_expansion_holding_an_english_printing_product_is_never_japanese():
    held = {"999": {("English", "sv11b-en-001", "TCGDEX_CARDMARKET")}}
    singles = {"828486": single(), "999": single(999)}
    links, report = world(singles=singles, held=held)
    assert links == {} and report["not_linked"] == {"cardmarket_expansion_not_japanese": 1}


def test_cardmarket_name_must_equal_cardtraders():
    links, report = world(singles={"828486": single(name="Reshiram ex [Blaze]")})
    assert links == {} and report["not_linked"] == {"cardmarket_name_differs": 1}


def test_product_shared_by_two_printings_links_neither():
    refs = [ref("037"), ref("038")]
    rows = [blueprint("037"), blueprint("038", blueprint_id=2)]
    links, report = world(refs=refs, blueprints=rows)
    assert links == {} and report["not_linked"] == {"cardmarket_product_shared": 2}


def test_product_already_held_by_another_printing_or_named_otherwise_by_tcgdex_is_not_linked():
    held = {"828486": {("Japanese", "SV11B-038", "TCGDEX_CARDMARKET")}}
    links, report = world(held=held)
    assert links == {} and report["not_linked"] == {"cardmarket_product_held_elsewhere": 1}
    # TCGdex names a different product for this printing (as with M6a, 19 Dec: a Chinese product).
    held = {"908179": {("Japanese", "SV11B-037", "TCGDEX_CARDMARKET")}}
    links, report = world(singles={"828486": single(), "908179": single(908179, expansion=6603)}, held=held)
    assert links == {} and report["not_linked"] == {"tcgdex_names_another_product": 1}
    # TCGdex names the same product: agreement, linked.
    held = {"828486": {("Japanese", "SV11B-037", "TCGDEX_CARDMARKET")}}
    links, _ = world(held=held)
    assert set(links) == {"SV11B-037"}


def test_parallel_of_a_number_and_unrecognised_ids_are_not_linked():
    mirror = blueprint(version="Master Ball Mirror | 037/086", ids=(828999,), blueprint_id=9)
    links, report = world(blueprints=[blueprint(), mirror])
    assert links == {} and report["not_linked"] == {"several_cardtrader_printings": 1}
    links, report = world(refs=[ref(), dict(ref(), provider_id="SV11B-037_mb")])
    assert set(links) == {"SV11B-037"} and report["not_linked"] == {"printing_id_not_understood": 1}
    links, report = world(refs=[dict(ref(), provider_id="SV11B-B", card_number="B/086")])
    assert links == {} and report["not_linked"] == {"printing_id_not_understood": 1}


@pytest.mark.parametrize("row", [
    "not a dict", None, {}, {"expansion_id": 4188},
    dict(blueprint(), card_market_ids=[True]), dict(blueprint(), card_market_ids=["828486"]),
    dict(blueprint(), card_market_ids=[-1]), dict(blueprint(), card_market_ids="828486"),
    dict(blueprint(), id="332407"),
    dict(blueprint(), fixed_properties={"collector_number": "37a"}),
    dict(blueprint(), category_id=66),
])
def test_invalid_export_rows_never_link(row):
    links, _ = world(blueprints=[row])
    assert links == {}


def test_other_languages_and_lines_are_ignored():
    for other in (dict(ref(), language="English"), dict(ref(), system_code="ONE_PIECE_CARD_GAME"),
                  dict(ref(), provider="PokeWallet")):
        assert world(refs=[other]) == ({}, {"linked": 0, "by_set": {}, "not_linked": {}})


def test_idempotent_rerun_gives_the_same_links_and_rows():
    first, second = world(), world()
    assert first == second
    assert (pj.write_values([ref()], first[0], {"828486": PRICE}, NOW, Fx, NOW)
            == pj.write_values([ref()], second[0], {"828486": PRICE}, NOW, Fx, NOW))
    sql = " ".join(pj.WRITE_SQL.split())
    assert "checked_at <= excluded.checked_at" in sql and mp.POKEMON_JP_EXACT_BASIS in sql
    assert "expires_at <= now()" in sql, "another source's live guide is never replaced"


def test_no_positive_trend_means_no_quotes():
    links, _ = world()
    for price in ({**PRICE, "trend": 0}, {**PRICE, "trend": None}, {**PRICE, "trend": "x"}, {**PRICE, "trend": True},
                  {**PRICE, "idProduct": 5}, {**PRICE, "idCategory": 52}, None):
        assert pj.quotes_for(ref(), links["SV11B-037"], price, NOW, Fx) == []
    both = pj.quotes_for(ref(), links["SV11B-037"], {**PRICE, "trend-holo": 0.5}, NOW, Fx)
    assert [q["source_field"] for q in both] == ["trend", "trend-holo"]


# ------------------------------------------------------------------ refresh: switch, provider failure
class Pool:
    def __init__(self, refs, held_rows=()):
        self.refs, self.held_rows, self.writes = refs, list(held_rows), []


class Conn:
    def __init__(self, pool):
        self.pool = pool

    async def fetch(self, sql, *args):
        if sql is pj.READ_SQL:
            return self.pool.refs
        if sql is pj.HELD_SQL:
            return self.pool.held_rows
        raise AssertionError(sql)

    async def executemany(self, sql, rows):
        assert sql is pj.WRITE_SQL
        self.pool.writes.extend(rows)


@contextlib.asynccontextmanager
async def fake_connection(pool, actor, request_id, **_):
    yield Conn(pool)


class Client:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    async def list_expansions(self):
        self.calls.append("expansions")
        if self.fail:
            raise RuntimeError("CardTrader down")
        return [{"id": 4188, "game_id": 5, "code": "sv11B"}, {"id": 5, "game_id": 15, "code": "sv11B"}]

    async def list_categories(self, *, game_id):
        return [{"id": 73, "game_id": 5, "name": "Pokémon Singles"}]

    async def list_blueprints(self, *, expansion_id):
        self.calls.append(expansion_id)
        return [blueprint()]


class Storage:
    def __init__(self, payload=None):
        self.payload, self.names = payload, []

    def read_job_state(self, name):
        self.names.append(name)
        return self.payload

    def put_job_state(self, name, payload):
        self.names.append(name)
        self.payload = payload


async def nosleep(_):
    return None


def refresh(pool, client, storage, monkeypatch):
    monkeypatch.setattr("app.db.user_connection", fake_connection)
    return asyncio.run(pj.refresh(pool, uuid4(), client, singles={"828486": single()}, packaging=PACKAGING,
                                  prices={"828486": PRICE}, observed=NOW, conversion=Fx, storage=storage,
                                  now=NOW, sleep=nosleep))


def test_switch_off_does_nothing_at_all(monkeypatch):
    monkeypatch.delenv(mp.POKEMON_JP_EXACT_SETTING, raising=False)
    pool, client = Pool([ref()]), Client()
    assert refresh(pool, client, Storage(), monkeypatch) == {"status": "DISABLED"}
    assert client.calls == [] and pool.writes == []
    monkeypatch.setenv(mp.POKEMON_JP_EXACT_SETTING, "maybe")
    assert refresh(pool, client, Storage(), monkeypatch) == {"status": "DISABLED"}


def test_switch_on_fetches_links_and_writes_once_per_run(monkeypatch):
    monkeypatch.setenv(mp.POKEMON_JP_EXACT_SETTING, "true")
    pool, client, storage = Pool([ref()]), Client(), Storage()
    report = refresh(pool, client, storage, monkeypatch)
    assert report["status"] == "FETCHED" and report["linked"] == 1 and report["written"] == 1
    assert client.calls == ["expansions", 4188], "only the tied Pokemon expansion is read"
    assert storage.names[-1] == "exact-printings-pokemon-tcg-japanese"
    assert len(pool.writes) == 1 and json.loads(pool.writes[0][4])[0]["product_id"] == "828486"
    # Re-run within the week: stored export, no CardTrader call, the same row again.
    again = refresh(pool, Client(fail=True), storage, monkeypatch)
    assert again["status"] == "STORED" and pool.writes[1][:4] == pool.writes[0][:4]


def test_cardtrader_failure_leaves_existing_links_untouched(monkeypatch):
    monkeypatch.setenv(mp.POKEMON_JP_EXACT_SETTING, "true")
    pool = Pool([ref()])
    report = refresh(pool, Client(fail=True), Storage(), monkeypatch)
    assert report == {"status": "UNAVAILABLE", "written": 0} and pool.writes == []
    # A broken stored copy is the same as none.
    report = refresh(pool, Client(fail=True), Storage(gzip.compress(b"{not json")), monkeypatch)
    assert report["status"] == "UNAVAILABLE" and pool.writes == []


def test_database_failure_is_reported_never_raised(monkeypatch):
    monkeypatch.setenv(mp.POKEMON_JP_EXACT_SETTING, "true")

    @contextlib.asynccontextmanager
    async def broken(*_, **__):
        raise RuntimeError("statement timeout")
        yield

    monkeypatch.setattr("app.db.user_connection", broken)
    report = asyncio.run(pj.refresh(Pool([]), uuid4(), Client(), singles={}, packaging={}, prices={},
                                    observed=NOW, conversion=Fx, storage=Storage(), now=NOW, sleep=nosleep))
    assert report == {"status": "FAILED", "reason": "RuntimeError"}


def test_held_product_query_ignores_this_modules_own_rows_and_is_read_only():
    sql = " ".join(pj.HELD_SQL.split()).lower()
    assert sql.startswith("select") and not any(w in sql for w in ("insert", "update ", "delete"))
    assert mp.POKEMON_JP_EXACT_BASIS.lower() in sql


# ------------------------------------------------------------------ the price rule and the receipt
def jp_guide(trend=1600, holo=None, **extra):
    base = {"source": "CARDMARKET_CATALOGUE", "product_id": "828486", "match_basis": mp.POKEMON_JP_EXACT_BASIS,
            "physical_valuation_eligible": False, "reference_language": "Japanese"}
    quotes = [{**base, "finish": "Printing guide", "source_field": "trend", "price_gbp_minor": trend, **extra}]
    if holo is not None:
        quotes.append({**base, "finish": "Alternative foil guide", "source_field": "trend-holo",
                       "price_gbp_minor": holo, **extra})
    return quotes


def jp_exact(quotes, finish="Normal", basis=mp.POKEMON_JP_EXACT_BASIS, tcgdex=None):
    return mp.pokemon_exact_guide(quotes, finish=finish, checked=NOW, now=NOW, tcgdex_quotes=tcgdex, basis=basis)


def test_price_rule_reads_the_japanese_guide_by_finish():
    assert jp_exact(jp_guide()) == 1600 and jp_exact(jp_guide(), "Holofoil") == 1600
    assert jp_exact(jp_guide(holo=50)) == 1600 and jp_exact(jp_guide(holo=50), "Holofoil") is None
    assert jp_exact(jp_guide(), "Reverse Holofoil") is None
    assert jp_exact(jp_guide(), basis=mp.POKEMON_EXACT_BASIS) is None, "a Japanese guide is never an English one"
    assert jp_exact(jp_guide(reference_language="English")) is None
    assert jp_exact(jp_guide(), basis="ANYTHING") is None
    english = [{**q, "match_basis": mp.POKEMON_EXACT_BASIS} for q in jp_guide()]
    assert jp_exact(english, basis=mp.POKEMON_EXACT_BASIS) is None, "English guides carry no Japanese language"
    other = [{"source": "TCGDEX_CARDMARKET", "product_id": "908179"}]
    assert jp_exact(jp_guide(), tcgdex=other) is None


class PriceConn:
    def __init__(self, guides):
        self.guides, self.seen = guides, []

    async def fetch(self, sql, *args):
        self.seen.append(sql)
        if sql == mp.LINK_SQL:
            return [{"catalogue_id": args[0][0], "provider": "TCGdex", "system_code": "POKEMON_TCG",
                     "language": "Japanese", "provider_id": "SV11B-037", "link_key": ""}]
        if sql == mp.POKEMON_JP_GUIDE_SQL:
            return self.guides
        return []


def test_market_price_uses_the_japanese_guide_only_with_its_switch(monkeypatch):
    guides = [{"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "Japanese",
               "provider_id": "SV11B-037", "quotes": json.dumps(jp_guide()), "pricing_updated_at": NOW}]
    card = {"catalogue_id": str(uuid4()), "variant": "Normal", "language": "Japanese"}
    monkeypatch.delenv(mp.POKEMON_JP_EXACT_SETTING, raising=False)
    monkeypatch.setenv(mp.POKEMON_EXACT_SETTING, "true")
    db = PriceConn(guides)
    assert asyncio.run(mp.market_prices(db, [card], now=NOW))[0]["market_value_minor"] is None
    assert mp.POKEMON_JP_GUIDE_SQL not in db.seen and mp.POKEMON_GUIDE_SQL not in db.seen
    monkeypatch.setenv(mp.POKEMON_JP_EXACT_SETTING, "true")
    db = PriceConn(guides)
    out = asyncio.run(mp.market_prices(db, [card], now=NOW))
    assert out[0]["market_value_minor"] == 1600 and mp.POKEMON_JP_GUIDE_SQL in db.seen
    sql = " ".join(mp.POKEMON_JP_GUIDE_SQL.split()).lower()
    assert "b.language = 'japanese'" in sql and mp.POKEMON_JP_EXACT_BASIS.lower() in sql and "b.expires_at > $2" in sql


def test_coverage_receipt_counts_japanese_only_with_its_switch(monkeypatch):
    calls = []

    class Conn:
        async def fetch(self, sql, *args):
            calls.append((sql, args))
            if sql is lc.LIBRARY_SYSTEMS_SQL:
                return [{"system_code": "POKEMON_TCG"}]
            if sql is lc.CARDS_SQL:
                return [{"language": "Japanese", "printings": 10, "with_picture": 10, "ebay_3_sellers": 0,
                         "cardmarket": 5, "guide_not_accepted": 1, "no_price": 4}]
            if sql is lc.EXACT_ID_SQL:
                return [{"language": "Japanese", "from_guide_not_accepted": 0, "from_no_price": 3}]
            return []

    for name in (mp.POKEMON_EXACT_SETTING, mp.MASTERS_EXACT_SETTING, mp.POKEMON_JP_EXACT_SETTING):
        monkeypatch.delenv(name, raising=False)
    report = asyncio.run(lc.measure(Conn()))
    assert all(sql is not lc.EXACT_ID_SQL for sql, _ in calls) and report["cards"][0]["cardmarket"] == 5
    monkeypatch.setenv(mp.POKEMON_JP_EXACT_SETTING, "true")
    calls.clear()
    report = asyncio.run(lc.measure(Conn()))
    assert [args for sql, args in calls if sql is lc.EXACT_ID_SQL] == [("POKEMON_TCG", False, False, True)]
    assert report["cards"][0]["cardmarket"] == 8 and report["rules"]["exact_id"]["pokemon_japanese"] is True
    sql = " ".join(lc.EXACT_ID_SQL.split())
    assert mp.POKEMON_JP_EXACT_BASIS in sql and "c.language = 'Japanese'" in sql
