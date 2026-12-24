"""Pre-release stamped Dragon Ball printings (prerelease_printing_guides.py, switch off by default).

Every case builds a tiny library, CardTrader export and pair of Cardmarket files in memory,
shaped like the real 24 Dec 2026 data (Hit FB03-017 Release Event Pack, Son Goku BT7-004_PR, a
Series 7 Leader with two faces).
"""
import gzip
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import dragon_ball_market
from app import exact_printing_guides as x
from app import market_price as mp
from app import prerelease_printing_guides as pp
from app.dragon_ball_leader_market import IMAGE_ROOT
from app.fx import FxQuote

NOW = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
FX = SimpleNamespace(rate=Decimal("0.85"), source="ECB_EURO_REFERENCE_RATES", effective_at=NOW, retrieved_at=NOW)
FW, MS = pp.FUSION, pp.MASTERS
FW_PRE, FW_BASE, FW_JP = 5860, 5800, 5900
MS_PRE6, MS_PRE7, MS_BASE7 = 2539, 2547, 2500


def fw_ref(number="FB03-017", name="Hit", variant="_p1", set_id="583902",
           set_name="Release Event Pack [FB01 - FB05]"):
    return {"provider": "Bandai Official", "system_code": FW, "language": "English",
            "provider_id": f"{set_id}:{number}{variant}", "set_id": set_id, "set_name": set_name,
            "card_number": number, "name": name, "rarity": None, "evidence": {}, "image_url": None}


def ms_ref(number="BT7-004_PR", name="Son Goku, Heavenly Salvation", set_id="428007",
           set_name="Series 7 Booster -ASSAULT OF THE SAIYANS-", card_type="BATTLE", face=""):
    return {"provider": "Bandai Official", "system_code": MS, "language": "English",
            "provider_id": f"{set_id}:{number}{face}.png", "set_id": set_id, "set_name": set_name,
            "card_number": number, "name": name, "rarity": "Common[C]",
            "evidence": {"detail_level": "OFFICIAL_CHECKLIST", "card_type": card_type},
            "image_url": IMAGE_ROOT + f"{number}{face}.png"}


def leader_refs():
    common = dict(number="BT7-001_PR", card_type="LEADER")
    return [ms_ref(name="Son Goku", **common), ms_ref(name="Son Goku, Rising Power", face="_b", **common)]


def bp(expansion, name, number, ids, version="Pre-Release Stamped", languages=("en", "fr", "jp")):
    return [expansion, name, number, version, list(ids), list(languages)]


def single(pid, expansion, name):
    return {"idProduct": pid, "name": name, "idExpansion": expansion, "idCategory": 1049,
            "categoryName": "Dragon Ball Super Singles"}


def world():
    refs = [fw_ref(), ms_ref(), *leader_refs(),
            # Out of scope: a base card of the release and a promo checklist row.
            fw_ref(variant="", set_id="583003", set_name="BOOSTER PACK -RAGING ROAR- [FB03]"),
            ms_ref(number="P-003", set_id="428901", set_name="Promotion Cards")]
    blueprints = [bp(3856, "Hit", "FB03-017", [787222]),
                  bp(2707, "Son Goku, Heavenly Salvation", "004", [384017]),
                  bp(2707, "Son Goku // Son Goku, Rising Power", "BT7-001", [384001])]
    products = [single(787222, FW_PRE, "Hit (FB03-017) [Fusion World]"),
                single(787099, FW_BASE, "Hit (FB03-017) [Fusion World]"),
                single(788685, FW_JP, "Hit (FB03-017) [Fusion World]"),
                single(384017, MS_PRE7, "Son Goku, Heavenly Salvation"),
                single(384002, MS_BASE7, "Son Goku, Heavenly Salvation"),
                single(384001, MS_PRE7, "Son Goku // Son Goku, Rising Power")]
    singles = {str(p["idProduct"]): p for p in products}
    packs = [(FW_PRE, "Pre-Release Pack - FB03 Raging Roar", "Dragon Ball Super Boosters"),
             (FW_BASE, "Raging Roar Booster [Fusion World]", "Dragon Ball Super Boosters"),
             (FW_JP, "Raging Roar Booster [Fusion World] (Non-English)", "Dragon Ball Super Boosters"),
             (MS_PRE7, "Series 7 Pre-Release Set", "Dragon Ball Super Special Packs"),
             (MS_PRE6, "Series 6 Pre-Release Set", "Dragon Ball Super Special Packs")]
    packaging = {str(9000 + i): {"idProduct": 9000 + i, "name": name, "idExpansion": expansion,
                                 "categoryName": category} for i, (expansion, name, category) in enumerate(packs)}
    return refs, printings(blueprints), singles, packaging


def printings(blueprints, expansions=None):
    reviewed = pp.reviewed_expansions()
    expansions = expansions if expansions is not None else {str(e): list(v) for e, v in reviewed.items()}
    return {"expansions": expansions, "blueprints": blueprints}


def linked(refs, printed, singles, packaging):
    links, report = pp.prerelease_links(refs, printed, singles, packaging)
    return {key[2]: link["product"]["idProduct"] for key, link in links.items()}, report


# ------------------------------------------------------------------ linking
def test_stamped_printings_link_to_their_own_product():
    refs, printed, singles, packaging = world()
    links, report = linked(refs, printed, singles, packaging)
    assert links == {"583902:FB03-017_p1": 787222, "428007:BT7-004_PR.png": 384017,
                     "428007:BT7-001_PR.png": 384001, "428007:BT7-001_PR_b.png": 384001}
    assert report == {FW: {"linked": 1, "not_linked": {}}, MS: {"linked": 3, "not_linked": {}}}


def test_same_input_twice_gives_the_same_links():
    refs, printed, singles, packaging = world()
    assert linked(refs, printed, singles, packaging) == linked(deepcopy(refs), deepcopy(printed), singles, packaging)


def test_rows_outside_the_reviewed_sets_are_never_touched():
    refs, printed, singles, packaging = world()
    renamed = [dict(r, set_name=r["set_name"] + " ") for r in refs]
    assert linked(renamed, printed, singles, packaging) == ({}, {})
    japanese = [dict(r, language="Japanese") for r in refs]
    assert linked(japanese, printed, singles, packaging) == ({}, {})
    assert not any(pp.in_scope(r) for r in refs[4:])


@pytest.mark.parametrize("version", ["", "Alternate Art", "Winner Stamped", "Pre-Release Stamped | Foil",
                                     "Judge"])
def test_only_a_prerelease_stamp_version_links(version):
    refs, _, singles, packaging = world()
    printed = printings([bp(3856, "Hit", "FB03-017", [787222], version=version)])
    links, report = linked(refs[:1], printed, singles, packaging)
    assert links == {} and report[FW]["not_linked"] == {"not_a_prerelease_stamp": 1}


@pytest.mark.parametrize("ids,reason", [([], "no_cardmarket_id"), ([787222, 787099], "several_cardmarket_ids"),
                                        ([123], "product_not_in_cardmarket_file")])
def test_cardmarket_ids_must_be_one_known_product(ids, reason):
    refs, _, singles, packaging = world()
    links, report = linked(refs[:1], printings([bp(3856, "Hit", "FB03-017", ids)]), singles, packaging)
    assert links == {} and report[FW]["not_linked"] == {reason: 1}


def test_base_set_expansion_is_never_taken_for_the_stamped_card():
    refs, _, singles, packaging = world()
    # CardTrader wrongly pointing at the base product: the base expansion is not dedicated.
    for pid in range(1, 10):
        singles[str(pid)] = single(pid, FW_BASE, f"Other (FB03-00{pid}) [Fusion World]")
    links, report = linked(refs[:1], printings([bp(3856, "Hit", "FB03-017", [787099])]), singles, packaging)
    assert links == {} and report[FW]["not_linked"] == {"cardmarket_expansion_not_dedicated": 1}


def test_japanese_expansion_is_never_used_for_an_english_printing():
    refs, _, singles, packaging = world()
    links, report = linked(refs[:1], printings([bp(3856, "Hit", "FB03-017", [788685])]), singles, packaging)
    assert links == {} and report[FW]["not_linked"] == {"cardmarket_expansion_not_english": 1}


def test_masters_expansion_with_a_region_marker_is_not_english():
    refs, printed, singles, packaging = world()
    packaging["1"] = {"idProduct": 1, "name": "Series 7 Pre-Release Set (Japanese)", "idExpansion": MS_PRE7,
                      "categoryName": "Dragon Ball Super Special Packs"}
    links, report = linked([refs[1]], printed, singles, packaging)
    assert links == {} and report[MS]["not_linked"] == {"cardmarket_expansion_not_english": 1}


def test_names_and_numbers_must_agree_on_every_side():
    refs, printed, singles, packaging = world()
    other = deepcopy(singles)
    other["787222"]["name"] = "Hit (FB03-018) [Fusion World]"
    assert linked(refs[:1], printed, other, packaging)[1][FW]["not_linked"] == {"cardmarket_name_or_number_differs": 1}
    assert linked([dict(refs[0], name="Toppo")], printed, singles, packaging)[1][FW]["not_linked"] == {
        "name_differs": 1}
    renamed = printings([bp(2707, "Son Goku, Heavenly Salvo", "004", [384017]), printed["blueprints"][2]])
    assert linked([refs[1]], renamed, singles, packaging)[1][MS]["not_linked"] == {"name_differs": 1}


def test_masters_name_must_be_unique_in_the_prerelease_expansion():
    refs, printed, singles, packaging = world()
    singles["384999"] = single(384999, MS_PRE7, "Son Goku, Heavenly Salvation")
    printed["blueprints"].append(bp(2707, "Son Goku, Heavenly Salvation", "099", [384999]))
    links, report = linked([refs[1]], printed, singles, packaging)
    assert links == {} and report[MS]["not_linked"] == {"name_not_unique_in_cardmarket_expansion": 1}


def test_english_must_be_offered():
    refs, _, singles, packaging = world()
    links, report = linked(refs[:1], printings([bp(3856, "Hit", "FB03-017", [787222], languages=["jp"])]),
                           singles, packaging)
    assert links == {} and report[FW]["not_linked"] == {"language_not_offered": 1}


def test_two_blueprints_or_two_library_rows_of_one_number_link_neither():
    refs, printed, singles, packaging = world()
    twice = printings(printed["blueprints"] + [bp(4081, "Hit", "FB03-017", [787223])])
    assert linked(refs[:1], twice, singles, packaging)[1][FW]["not_linked"] == {"several_cardtrader_printings": 1}
    doubled = [refs[0], fw_ref(variant="_p2")]
    assert linked(doubled, printed, singles, packaging)[1][FW]["not_linked"] == {
        "several_printings_of_one_number": 2}


def test_a_second_masters_stamp_of_the_same_card_refuses_both():
    refs, printed, singles, packaging = world()
    links, report = linked([refs[1], ms_ref(number="BT7-004_PR02")], printed, singles, packaging)
    assert links == {} and report[MS]["not_linked"] == {"several_stamps_of_one_number": 1}


def test_printing_ids_that_are_not_understood_are_not_linked():
    refs, printed, singles, packaging = world()
    odd = [dict(refs[0], provider_id="583902:FB01-116"), dict(refs[0], card_number="E-01",
                                                               provider_id="583902:E-01_p1")]
    assert linked(odd, printed, singles, packaging)[1][FW]["not_linked"] == {"printing_id_not_understood": 2}
    leader_front_only = leader_refs()[:1]
    assert linked(leader_front_only, printed, singles, packaging)[1][MS]["not_linked"] == {
        "printing_id_not_understood": 1}


def test_changed_cardtrader_expansion_is_not_used():
    refs, printed, singles, packaging = world()
    expansions = {str(e): list(v) for e, v in pp.reviewed_expansions().items()}
    expansions["3856"] = ["fb03p", "Something else"]
    links, report = linked(refs[:1], printings(printed["blueprints"], expansions), singles, packaging)
    assert links == {} and report[FW]["not_linked"] == {"cardtrader_expansion_unavailable": 1}


def test_product_claimed_by_two_printings_prices_neither():
    refs, printed, singles, packaging = world()
    # CardTrader names one product for two different Series 7 stamped cards.
    other = ms_ref(number="BT7-005_PR", name="Son Goku, Heavenly Salvation")
    printed["blueprints"].append(bp(2707, "Son Goku, Heavenly Salvation", "005", [384017]))
    links, report = linked([refs[1], other], printed, singles, packaging)
    assert links == {} and report[MS]["not_linked"] == {"cardmarket_product_shared": 2}


def test_cards_of_releases_not_reviewed_are_refused():
    refs, printed, singles, packaging = world()
    stamped_fb01 = fw_ref(number="FB01-116", name="Zarbon")
    printed["blueprints"].append(bp(3620, "Zarbon", "FB01-116", [757222]))
    links, report = linked([stamped_fb01], printed, singles, packaging)
    assert links == {} and report[FW]["not_linked"] == {"release_not_reviewed": 1}
    for set_id, name in (("583903", "Release Event Pack [FB06 - FB09]"),
                         ("428008", "Series 8 Booster -MALICIOUS MACHINATIONS-")):
        assert not pp.in_scope(dict(refs[1], set_id=set_id, set_name=name))


def test_reduce_blueprints_drops_invalid_rows_and_ids():
    rows = [None, "x", {"expansion_id": "1", "name": "A"}, {"expansion_id": True, "name": "A"},
            {"expansion_id": 1, "name": "A", "fixed_properties": {"collector_number": " 004 "},
             "version": "Pre-Release Stamped", "card_market_ids": [5, "6"],
             "editable_properties": [{"name": "dragonball_language", "possible_values": ["en", 3]}]},
            {"expansion_id": 1, "name": "B", "card_market_ids": [7]}]
    assert pp.reduce_blueprints(rows) == [[1, "A", "004", "Pre-Release Stamped", [], ["en"]],
                                          [1, "B", "", "", [7], []]]
    assert pp.reduce_blueprints(None) == []


# ------------------------------------------------------------------ quotes
def test_quote_shape_is_an_exact_printing_quote_and_current_trend_only(monkeypatch):
    refs, printed, singles, packaging = world()
    links, _ = pp.prerelease_links(refs, printed, singles, packaging)
    link = links[("Bandai Official", "English", "583902:FB03-017_p1")]
    price = {"idProduct": 787222, "idCategory": 1049, "trend": 1.2, "trend-foil": None, "avg30": 9}
    quotes = pp.quotes_for(refs[0], link, price, NOW, FX)
    assert [(q["source_field"], q["finish"], q["price_gbp_minor"]) for q in quotes] == [("trend", "Normal", 102)]
    quote = quotes[0]
    assert quote["match_basis"] == pp.MATCH_BASIS and quote["exact_printing_basis"] == x.BASIS
    assert quote["exact_printing_route"] == pp.ROUTE and quote["physical_valuation_eligible"] is False
    assert quote["reference_identity"] == {k: refs[0][k] for k in ("name", "set_id", "card_number", "set_name")}
    assert quote["reference_language"] == "English" and quote["product_id"] == "787222"
    # The parallel id ("_p1") is shown only as an exact-printing quote, under its existing switch.
    monkeypatch.delenv(mp.EXACT_PRINTING_SETTING, raising=False)
    assert not mp.cardmarket_verified(quotes, refs[0]["provider_id"])
    monkeypatch.setenv(mp.EXACT_PRINTING_SETTING, "true")
    assert mp.cardmarket_verified(quotes, refs[0]["provider_id"])


@pytest.mark.parametrize("price", [None, {}, {"idProduct": 787222, "idCategory": 1, "trend": 1},
                                   {"idProduct": 1, "idCategory": 1049, "trend": 1},
                                   {"idProduct": 787222, "idCategory": 1049, "trend": "x", "trend-foil": -1},
                                   {"idProduct": 787222, "idCategory": 1049, "trend": True}])
def test_invalid_or_missing_trend_gives_no_quote(price):
    refs, printed, singles, packaging = world()
    links, _ = pp.prerelease_links(refs, printed, singles, packaging)
    assert pp.quotes_for(refs[0], links[("Bandai Official", "English", "583902:FB03-017_p1")], price, NOW, FX) == []


def test_reconcile_outcomes():
    refs, printed, singles, packaging = world()
    links, _ = pp.prerelease_links(refs, printed, singles, packaging)
    link = links[("Bandai Official", "English", "583902:FB03-017_p1")]
    price = {"idProduct": 787222, "idCategory": 1049, "trend": 1}
    assert pp.reconcile(refs[0], [{"product_id": "1"}], None, price, NOW, FX) == ([{"product_id": "1"}], "legacy")
    quotes, outcome = pp.reconcile(refs[0], [], link, price, NOW, FX)
    assert outcome == "added" and quotes
    assert pp.reconcile(refs[0], [], link, None, NOW, FX) == ([], "no_trend")
    assert pp.reconcile(refs[0], [{"product_id": "787099"}], link, price, NOW, FX) == ([], "disagree")
    kept, outcome = pp.reconcile(refs[0], [{"product_id": "787222", "match_basis": "OLD"}], link, price, NOW, FX)
    assert outcome == "confirmed" and kept[0]["match_basis"] == "OLD" and kept[0]["exact_printing_route"] == pp.ROUTE


def test_withhold_shared_keeps_leader_faces_and_clears_two_printings():
    def row(pid, number, quotes, system=MS, set_id="428007"):
        return ("Bandai Official", system, "English", pid, quotes, 1, 1, NOW, NOW, NOW, "n", set_id, number, "s")
    stamped = [{"product_id": "384001", "source_field": "trend", "exact_printing_route": pp.ROUTE}]
    values = [row("428007:BT7-001_PR.png", "BT7-001_PR", stamped), row("428007:BT7-001_PR_b.png", "BT7-001_PR", stamped)]
    assert pp.withhold_shared(values, NOW) == 0 and all(v[4] for v in values)
    values.append(row("428901:P-001.png", "P-001", [{"product_id": "384001", "source_field": "trend"}], set_id="428901"))
    assert pp.withhold_shared(values, NOW) == 2
    assert values[0][4] == [] and values[0][5] is None and values[2][4]  # an older row keeps its own rules


# ------------------------------------------------------------------ CardTrader export, stored
class Client:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    async def list_expansions(self):
        self.calls.append("expansions")
        if self.fail:
            raise RuntimeError("down")
        rows = [{"id": eid, "game_id": 9, "code": code, "name": name}
                for eid, (code, name) in pp.reviewed_expansions().items()]
        return rows + [{"id": 1, "game_id": 9, "code": "bt7", "name": "Assault of the Saiyans"}]

    async def list_blueprints(self, *, expansion_id):
        self.calls.append(expansion_id)
        if expansion_id == 3856:
            return [{"expansion_id": 3856, "name": "Hit", "version": "Pre-Release Stamped",
                     "fixed_properties": {"collector_number": "FB03-017"}, "card_market_ids": [787222],
                     "editable_properties": [{"name": "dragonball_language", "possible_values": ["en"]}]},
                    {"expansion_id": 9999, "name": "Elsewhere", "card_market_ids": [1]}]
        return []


class Storage:
    def __init__(self, raw=None, fail=False):
        self.raw, self.fail, self.puts = raw, fail, []

    def read_job_state(self, name):
        assert name == "exact-printings-prerelease-stamped"
        if self.fail:
            raise OSError("down")
        return self.raw

    def put_job_state(self, name, payload):
        self.puts.append((name, payload))


async def nosleep(_):
    return None


@pytest.mark.asyncio
async def test_fetch_reads_only_the_reviewed_expansions_and_their_own_rows():
    client = Client()
    fresh = await pp.fetch_printings(client, sleep=nosleep)
    assert sorted(c for c in client.calls if c != "expansions") == sorted(pp.reviewed_expansions())
    assert 1 not in client.calls
    assert fresh["blueprints"] == [[3856, "Hit", "FB03-017", "Pre-Release Stamped", [787222], ["en"]]]


@pytest.mark.asyncio
async def test_links_for_switch_off_asks_nothing(monkeypatch):
    monkeypatch.delenv(pp.SETTING, raising=False)
    client = Client()
    assert await pp.links_for([], {}, {}, client=client, storage=Storage()) == ({}, {"status": "DISABLED"})
    assert client.calls == []


@pytest.mark.asyncio
async def test_links_for_bulk_hold_keeps_stored_prices_and_asks_nothing(monkeypatch):
    monkeypatch.setenv(pp.SETTING, "true")
    monkeypatch.setattr("app.database_capacity.operator_bulk_hold_requested", lambda: True)
    client = Client()
    links, report = await pp.links_for([], {}, {}, client=client, storage=Storage())
    assert links == {} and report == {"status": "BULK_HOLD", "keep_stored": True} and client.calls == []


@pytest.mark.asyncio
async def test_links_for_fetches_stores_links_and_reuses_the_stored_copy(monkeypatch):
    monkeypatch.setenv(pp.SETTING, "true")
    monkeypatch.setattr("app.database_capacity.operator_bulk_hold_requested", lambda: False)
    refs, _, singles, packaging = world()
    storage = Storage()
    links, report = await pp.links_for(refs, singles, packaging, client=Client(), storage=storage,
                                       now=NOW, sleep=nosleep)
    assert report["status"] == "FETCHED" and report["keep_stored"] is False
    assert {key[2] for key in links} == {"583902:FB03-017_p1"} and len(storage.puts) == 1
    stored = Storage(raw=storage.puts[0][1])
    again, report = await pp.links_for(refs, singles, packaging, client=Client(fail=True), storage=stored,
                                       now=NOW + timedelta(days=1), sleep=nosleep)
    assert report["status"] == "STORED" and again.keys() == links.keys()


@pytest.mark.asyncio
async def test_links_for_unavailable_or_failing_never_raises(monkeypatch):
    monkeypatch.setenv(pp.SETTING, "true")
    monkeypatch.setattr("app.database_capacity.operator_bulk_hold_requested", lambda: False)
    links, report = await pp.links_for([], {}, {}, client=Client(fail=True), storage=Storage(fail=True),
                                       now=NOW, sleep=nosleep)
    assert links == {} and report == {"status": "UNAVAILABLE", "keep_stored": True}
    damaged = Storage(raw=gzip.compress(json.dumps({"schema": 1, "fetched_at": NOW.isoformat(),
                                                    "expansions": {"3856": list(pp.reviewed_expansions()[3856])},
                                                    "blueprints": [[3856, "Hit"]]}).encode()))
    links, report = await pp.links_for([fw_ref()], {}, {}, client=None, storage=damaged, now=NOW)
    assert links == {} and report["status"] == "FAILED" and report["keep_stored"] is True


def test_switch_defaults_off(monkeypatch):
    monkeypatch.delenv(pp.SETTING, raising=False)
    assert pp.enabled() is False


# ------------------------------------------------------------------ inside the Dragon Ball refresh
class RefreshFx:
    async def quote(self, **kwargs):
        now = datetime.now(timezone.utc)
        return FxQuote("EUR", "GBP", Decimal(".85"), now, now, "ECB_EURO_REFERENCE_RATES")


def harness(monkeypatch, refs, singles, packaging, prices, links_for):
    writes = []

    class Connection:
        async def fetch(self, sql, *args):
            return deepcopy(refs)

        async def executemany(self, sql, values):
            assert "reference_market_prices" in sql and "inventory" not in sql
            writes.extend(values)

    @asynccontextmanager
    async def connection(*args):
        yield Connection()

    async def download(client, path, **kwargs):
        now = datetime.now(timezone.utc)
        return (packaging if "nonsingles" in path else singles if "singles" in path else prices), now

    async def no_exact(*args, **kwargs):
        return {}, {"status": "DISABLED"}

    monkeypatch.setattr(dragon_ball_market, "download", download)
    monkeypatch.setattr(dragon_ball_market, "user_connection", connection)
    monkeypatch.setattr(x, "links_for", no_exact)
    monkeypatch.setattr(pp, "links_for", links_for)
    return writes


def base_match(monkeypatch, singles, extra=None):
    """The older adapters' plain match for the release's base card (they find none in this tiny file)."""
    monkeypatch.setattr(dragon_ball_market, "matched_products", lambda *a: {
        (FW, "583003:FB03-001"): singles["757000"], **(extra or {})})


def refresh_world():
    refs, printed, singles, packaging = world()
    # A base card of the release priced by the older adapter, so the refresh has a plain match.
    base = fw_ref(number="FB03-001", name="Son Goku", variant="", set_id="583003",
                  set_name="BOOSTER PACK -RAGING ROAR- [FB03]")
    singles["757000"] = single(757000, FW_BASE, "Son Goku (FB03-001) [Fusion World]")
    refs = [r for r in refs if r["set_id"] != "583003"] + [base]
    for r in refs:
        r["existing_match_basis"] = None
    prices = {pid: {"idProduct": int(pid), "idCategory": 1049, "trend": 2, "trend-foil": 5} for pid in singles}
    return refs, printed, singles, packaging, prices


def real_links(printed, status="STORED"):
    async def links_for(references, s, p, *, client):
        if not pp.enabled():
            return {}, {"status": "DISABLED"}
        links, report = pp.prerelease_links(references, printed, s, p)
        return links, {"status": status, "by_game": report, "keep_stored": False}
    return links_for


def stamped(writes):
    return {row[3]: row for row in writes if any(q.get("exact_printing_route") == pp.ROUTE for q in row[4])}


@pytest.mark.asyncio
async def test_refresh_switch_off_writes_exactly_what_it_wrote_before(monkeypatch):
    refs, printed, singles, packaging, prices = refresh_world()
    monkeypatch.delenv(pp.SETTING, raising=False)
    writes = harness(monkeypatch, refs, singles, packaging, prices, real_links(printed))
    base_match(monkeypatch, singles)
    report = await dragon_ball_market.refresh_dragon_ball_prices(object(), uuid4(), RefreshFx())
    assert "prerelease_printings" not in report and not stamped(writes) and len(writes) == 6
    off = [(row[3], row[5], [q.get("product_id") for q in row[4]]) for row in writes]

    async def absent(*args, **kwargs):  # the module as if it did not exist
        return {}, {"status": "DISABLED"}
    writes = harness(monkeypatch, refs, singles, packaging, prices, absent)
    base_match(monkeypatch, singles)
    await dragon_ball_market.refresh_dragon_ball_prices(object(), uuid4(), RefreshFx())
    assert [(row[3], row[5], [q.get("product_id") for q in row[4]]) for row in writes] == off
    # The stamped rows are written unpriced, exactly as before this change.
    by_id = {row[3]: row for row in writes}
    assert by_id["583902:FB03-017_p1"][5] is None and by_id["428007:BT7-004_PR.png"][5] is None


@pytest.mark.asyncio
async def test_refresh_switch_on_prices_the_stamped_rows_and_is_idempotent(monkeypatch):
    refs, printed, singles, packaging, prices = refresh_world()
    monkeypatch.setenv(pp.SETTING, "true")
    writes = harness(monkeypatch, refs, singles, packaging, prices, real_links(printed))
    report = await dragon_ball_market.refresh_dragon_ball_prices(object(), uuid4(), RefreshFx())
    rows = stamped(writes)
    assert set(rows) == {"583902:FB03-017_p1", "428007:BT7-004_PR.png", "428007:BT7-001_PR.png",
                         "428007:BT7-001_PR_b.png"}
    assert {pid: {q["product_id"] for q in row[4]} for pid, row in rows.items()} == {
        "583902:FB03-017_p1": {"787222"}, "428007:BT7-004_PR.png": {"384017"},
        "428007:BT7-001_PR.png": {"384001"}, "428007:BT7-001_PR_b.png": {"384001"}}
    assert report["prerelease_printings"]["outcomes"] == {"added": 4, "withheld_shared_product": 0}
    assert report["prerelease_printings"]["priced"] == 4
    assert all(q["physical_valuation_eligible"] is False for row in rows.values() for q in row[4])
    first = sorted((row[3], row[5], row[6]) for row in writes)
    writes.clear()
    await dragon_ball_market.refresh_dragon_ball_prices(object(), uuid4(), RefreshFx())
    assert sorted((row[3], row[5], row[6]) for row in writes) == first


@pytest.mark.asyncio
async def test_refresh_clears_a_printing_two_sources_disagree_about(monkeypatch):
    refs, printed, singles, packaging, prices = refresh_world()
    monkeypatch.setenv(pp.SETTING, "true")
    writes = harness(monkeypatch, refs, singles, packaging, prices, real_links(printed))
    # An older adapter names the base product for the stamped printing: neither is believed.
    base_match(monkeypatch, singles, {(FW, "583902:FB03-017_p1"): singles["787099"]})
    report = await dragon_ball_market.refresh_dragon_ball_prices(object(), uuid4(), RefreshFx())
    assert report["prerelease_printings"]["outcomes"] == {"added": 3, "disagree": 1, "withheld_shared_product": 0}
    by_id = {row[3]: row for row in writes}
    assert by_id["583902:FB03-017_p1"][4] == [] and by_id["583902:FB03-017_p1"][5] is None
    assert [q["product_id"] for q in by_id["583003:FB03-001"][4]] == ["757000", "757000"]


@pytest.mark.asyncio
async def test_refresh_keeps_stored_stamped_prices_when_the_rule_cannot_run(monkeypatch):
    refs, printed, singles, packaging, prices = refresh_world()
    for r in refs:
        if pp.in_scope(r):
            r["existing_match_basis"] = pp.MATCH_BASIS
    monkeypatch.setenv(pp.SETTING, "true")

    async def held(references, s, p, *, client):
        if not pp.enabled():
            return {}, {"status": "DISABLED"}
        return {}, {"status": "BULK_HOLD", "keep_stored": True}

    writes = harness(monkeypatch, refs, singles, packaging, prices, held)
    base_match(monkeypatch, singles)
    report = await dragon_ball_market.refresh_dragon_ball_prices(object(), uuid4(), RefreshFx())
    assert report["prerelease_printings"]["status"] == "BULK_HOLD"
    assert report["prerelease_printings"]["outcomes"] == {"kept_stored": 4}
    written = {row[3] for row in writes}
    assert not written & {r["provider_id"] for r in refs if pp.in_scope(r)}
    assert "583003:FB03-001" in written

    # Switch off again: the rows are written as before this change (unpriced), never kept.
    writes.clear()
    monkeypatch.delenv(pp.SETTING)
    report = await dragon_ball_market.refresh_dragon_ball_prices(object(), uuid4(), RefreshFx())
    assert "prerelease_printings" not in report
    assert {r["provider_id"] for r in refs if pp.in_scope(r)} <= {row[3] for row in writes}
