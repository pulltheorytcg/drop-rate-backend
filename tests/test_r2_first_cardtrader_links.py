import asyncio
import gzip
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import r2_first_cardmarket as cm
from app import r2_first_cardtrader_links as x


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)


def key(n):
    return "x:" + format(n, "064x")


def ygo(n, name, code, rarity):
    return {"key": key(n), "product_type": "CARD", "name": name, "set_id": code.split("-", 1)[0],
            "card_number": code, "rarity": rarity}


def lorcana(n, name, set_id, number, rarity="Common"):
    return {"key": key(n), "product_type": "CARD", "name": name, "set_id": set_id,
            "card_number": number, "rarity": rarity}


def printing(expansion, name, number, rarity, ids):
    return [expansion, name, number, rarity, list(ids)]


def product(pid, name, category="Yugioh Single"):
    return {"idProduct": pid, "name": name, "idExpansion": 1, "categoryName": category}


def ygo_set(prefix="ABC", size=6, start=1):
    """A set where every card has two rarities: the case the name-only rule cannot price."""
    rows, prints, products = [], [], {}
    for i in range(size):
        for j, rarity in enumerate(("Common", "Ultra Rare")):
            n = start + i * 2 + j
            rows.append(ygo(n, f"Card {i}", f"{prefix}-EN{i + 1:03d}", rarity))
            prints.append(printing(10, f"Card {i}", f"{i + 1:03d}", rarity, [1000 + n]))
            products[str(1000 + n)] = product(1000 + n, f"Card {i}")
    return rows, prints, products


def test_number_key_reads_both_ways_of_writing_a_number():
    assert x.number_key("YUGIOH", "LOB-EN001") == x.number_key("YUGIOH", "001") == "1"
    assert x.number_key("YUGIOH", "LOB-E012") == "12" and x.number_key("YUGIOH", "SDK-041") == "41"
    # Deck letters go with the language letters; the name in the key still tells the cards apart.
    assert x.number_key("YUGIOH", "LDK2-ENJ05") == "5" and x.number_key("YUGIOH", "000sec") == "sec"
    assert x.number_key("DISNEY_LORCANA", "007") == x.number_key("DISNEY_LORCANA", "7") == "7"
    assert x.number_key("DISNEY_LORCANA", "") == ""


def test_rarity_versions_of_one_card_each_get_their_own_product():
    rows, prints, products = ygo_set()
    links, report = x.cardtrader_links("YUGIOH", rows, prints, products)
    assert len(links) == 12 and report["sets_tied"] == 1 and report["not_linked"] == {}
    assert links[key(1)] == (1001, "trend") and links[key(2)] == (1002, "trend")
    # The name-only rule links none of them: every name appears twice.
    assert cm.unique_name_links(rows, products)[0] == {}


def test_lorcana_links_by_number_and_name_and_ignores_rarity_wording():
    rows = [lorcana(i, f"Hero {i} - Brave", "1", str(i), "Super_rare") for i in range(1, 6)]
    rows.append(lorcana(9, "Hero 1 - Brave", "1", "205", "Enchanted"))     # same name, other number
    prints = [printing(7, f"Hero {i} - Brave", f"{i:03d}", "Super Rare", [500 + i]) for i in range(1, 6)]
    prints.append(printing(7, "Hero 1 - Brave", "205", "Enchanted", [599]))
    products = {str(500 + i): product(500 + i, f"Hero {i} - Brave", "Lorcana Single") for i in range(1, 6)}
    products["599"] = product(599, "Hero 1 - Brave", "Lorcana Single")
    links, _ = x.cardtrader_links("DISNEY_LORCANA", rows, prints, products)
    assert links[key(1)] == (501, "trend") and links[key(9)] == (599, "trend") and len(links) == 6


def test_an_anniversary_reprint_with_the_same_numbers_ties_the_set_to_neither():
    rows, prints, products = ygo_set()
    twin = [printing(11, name, number, rarity, [ids[0] + 5000]) for _, name, number, rarity, ids in prints]
    links, report = x.cardtrader_links("YUGIOH", rows, prints + twin, products)
    assert links == {} and report["sets_tied"] == 0 and report["not_linked"] == {"set_not_tied": 12}


def test_a_reprint_pack_under_other_numbers_does_not_block_the_original():
    rows, prints, products = ygo_set()
    # A mega pack repeats most cards with the same rarity, numbered differently.
    pack = [printing(12, name, str(200 + i), rarity, [9000 + i])
            for i, (_, name, _, rarity, _) in enumerate(prints[:10])]
    links, report = x.cardtrader_links("YUGIOH", rows, prints + pack, products)
    assert len(links) == 12 and report["sets_tied"] == 1


def test_two_sets_claiming_one_expansion_tie_neither():
    rows, prints, products = ygo_set("ABC")
    other = [{**row, "key": key(500 + i), "set_id": "XYZ", "card_number": row["card_number"].replace("ABC", "XYZ")}
             for i, row in enumerate(rows)]
    links, report = x.cardtrader_links("YUGIOH", rows + other, prints, products)
    assert links == {} and report["sets_tied"] == 0


def test_too_few_printings_found_leaves_the_set_untied():
    rows, prints, products = ygo_set(size=6)
    links, report = x.cardtrader_links("YUGIOH", rows, prints[:6], products)   # half of the set
    assert links == {} and report["not_linked"] == {"set_not_tied": 12}
    assert x.cardtrader_links("YUGIOH", rows[:2], prints[:2], products)[0] == {}   # under MIN_ANCHORS


def test_each_printing_fails_closed_for_its_own_reason():
    rows, prints, products = ygo_set(size=10)
    prints[0][4] = [1001, 7777]                          # CardTrader names two Cardmarket products
    prints[1][4] = []                                    # ... or none
    products["1003"] = product(1003, "Another Card")     # Cardmarket's name disagrees
    products["1004"] = product(1004, "Card 1", "Yugioh Sealed")     # not a single
    del products["1005"]                                 # not in Cardmarket's file
    prints[7][4] = [1007]                                # both rarities of Card 3 name one product
    rows.append(ygo(90, "Card 4", "ABC-EN005", "Common"))            # we hold printing 9 twice
    prints.append(list(prints[9]))                       # CardTrader lists printing 10 twice
    rows.append(ygo(91, "Card 99", "ABC-EN099", "Common"))           # CardTrader has no such printing
    links, report = x.cardtrader_links("YUGIOH", rows, prints, products)
    assert set(links) == {key(n) for n in (6, *range(11, 21))}
    assert report["not_linked"] == {
        "cardmarket_name_differs": 1, "cardmarket_product_shared": 2, "no_cardtrader_printing": 1,
        "no_single_cardmarket_id": 2, "product_not_in_cardmarket_file": 2, "several_printings_share_key": 3}


def test_yugioh_falls_back_to_name_and_rarity_when_numbers_are_written_differently():
    rows, prints, products = ygo_set()
    prints[0][2] = "001u"                                # CardTrader's own suffix for this printing
    links, _ = x.cardtrader_links("YUGIOH", rows, prints, products)
    assert links[key(1)] == (1001, "trend") and len(links) == 12


def test_rows_without_a_usable_identity_are_never_linked():
    rows, prints, products = ygo_set()
    rows += [ygo(80, "Card 0", "ABC-EN001", None), ygo(81, "", "ABC-EN001", "Common"),
             {**ygo(82, "Card 0", "ABC-EN001", "Common"), "product_type": "SEALED"},
             lorcana(83, "No Number", "1", "")]
    links, _ = x.cardtrader_links("YUGIOH", rows, prints, products)
    assert not {key(80), key(81), key(82), key(83)} & set(links)


def test_reduce_blueprints_keeps_only_identity_and_drops_bad_rows():
    raw = [{"id": 1, "name": "Yata-Garasu", "expansion_id": 5, "image_url": "https://example.invalid/a.jpg",
            "fixed_properties": {"collector_number": "000sec", "yugioh_rarity": "Secret Rare"},
            "card_market_ids": [106466, "7", -1, True], "tcg_player_id": 3},
           {"name": "No expansion", "card_market_ids": [1]}, "text", None,
           {"name": "Bare", "expansion_id": 6, "fixed_properties": None, "card_market_ids": None},
           {"name": 5, "expansion_id": 6}, {"name": "Bool", "expansion_id": True}]
    assert x.reduce_blueprints(raw) == [[5, "Yata-Garasu", "000sec", "Secret Rare", [106466]],
                                        [6, "Bare", "", "", []]]


def test_merge_keeps_agreement_and_prices_nothing_where_the_rules_disagree():
    name_links = {key(1): (10, "trend"), key(2): (20, "trend"), key(3): (30, "trend")}
    exact = {key(1): (10, "trend"), key(2): (21, "trend"), key(4): (40, "trend"), key(5): (30, "trend")}
    merged, bases, conflicts = x.merge(name_links, exact)
    # 2: different products. 3 and 5: one product reached by two cards.
    assert merged == {key(1): (10, "trend"), key(4): (40, "trend")}
    assert bases == {key(1): x.BASIS, key(4): x.BASIS} and conflicts == 3


# ------------------------------------------------------------------ stored export
class Storage:
    def __init__(self, raw=None, fail_write=False):
        self.raw, self.writes, self.fail_write = raw, [], fail_write

    def read_job_state(self, name):
        assert name == "cardtrader-links-yugioh"
        return self.raw

    def put_job_state(self, name, payload):
        if self.fail_write:
            raise RuntimeError("storage down")
        self.writes.append((name, payload))
        self.raw = payload


class Client:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    async def list_expansions(self):
        self.calls.append("expansions")
        if self.fail:
            raise RuntimeError("down")
        return [{"id": 5, "game_id": 4}, {"id": 6, "game_id": 4}, {"id": 9, "game_id": 1},
                {"id": 0, "game_id": 4}, {"id": "7", "game_id": 4}]

    async def list_blueprints(self, *, expansion_id):
        self.calls.append(expansion_id)
        return [{"name": f"Card {expansion_id}", "expansion_id": expansion_id,
                 "fixed_properties": {"collector_number": "001", "yugioh_rarity": "Common"},
                 "card_market_ids": [expansion_id * 10]},
                {"name": "From another expansion", "expansion_id": 9, "card_market_ids": [1]}]


async def no_sleep(_):
    return None


def stored(age, rows=None):
    return gzip.compress(json.dumps({"schema": x.SCHEMA, "fetched_at": (NOW - age).isoformat(),
                                     "blueprints": rows or [[5, "Old", "001", "Common", [1]]]}).encode())


def run(storage, client):
    return asyncio.run(x.blueprints_for("YUGIOH", storage=storage, client=client, now=NOW, sleep=no_sleep))


def test_first_run_reads_this_games_expansions_only_and_stores_the_reduced_list():
    storage, client = Storage(), Client()
    rows, status = run(storage, client)
    assert status == "FETCHED" and client.calls == ["expansions", 5, 6]
    assert rows == [[5, "Card 5", "001", "Common", [50]], [6, "Card 6", "001", "Common", [60]]]
    name, payload = storage.writes[0]
    state = json.loads(gzip.decompress(payload))
    assert name == "cardtrader-links-yugioh" and state["blueprints"] == rows
    assert state["fetched_at"] == NOW.isoformat() and "image" not in json.dumps(state)


def test_a_stored_list_under_a_week_old_is_used_without_any_request():
    client = Client()
    rows, status = run(Storage(stored(timedelta(days=6))), client)
    assert status == "STORED" and rows[0][1] == "Old" and client.calls == []


def test_a_week_old_list_is_refreshed_and_replaced():
    storage, client = Storage(stored(timedelta(days=8))), Client()
    rows, status = run(storage, client)
    assert status == "FETCHED" and rows[0][1] == "Card 5" and len(storage.writes) == 1


def test_a_failed_refresh_keeps_the_stored_list_for_thirty_days_then_gives_none():
    rows, status = run(Storage(stored(timedelta(days=29))), Client(fail=True))
    assert status == "STORED_STALE" and rows[0][1] == "Old"
    assert run(Storage(stored(timedelta(days=31))), Client(fail=True)) == (None, "UNAVAILABLE")
    assert run(Storage(stored(timedelta(days=8))), None)[1] == "STORED_STALE"       # no token configured
    assert run(Storage(), None) == (None, "UNAVAILABLE")


@pytest.mark.parametrize("raw", [b"not gzip", gzip.compress(b"[]"), gzip.compress(b'{"schema":99}'),
                                 gzip.compress(json.dumps({"schema": 1, "fetched_at": "2026-12-25T00:00:00+00:00",
                                                           "blueprints": [[1, "a", "1", "c", [1]]]}).encode()),
                                 gzip.compress(json.dumps({"schema": 1, "fetched_at": "2026-12-18T00:00:00",
                                                           "blueprints": [[1, "a", "1", "c", [1]]]}).encode())])
def test_a_damaged_or_future_dated_record_is_not_trusted(raw):
    assert run(Storage(raw), Client(fail=True)) == (None, "UNAVAILABLE")
    assert run(Storage(raw), Client())[1] == "FETCHED"


def test_a_failed_store_still_returns_the_fresh_list():
    rows, status = run(Storage(fail_write=True), Client())
    assert status == "FETCHED" and len(rows) == 2


def test_an_empty_or_oversized_export_is_refused(monkeypatch):
    class Empty(Client):
        async def list_blueprints(self, *, expansion_id):
            return []
    with pytest.raises(ValueError):
        asyncio.run(x.fetch_blueprints(Empty(), "YUGIOH", sleep=no_sleep))
    monkeypatch.setattr(x, "MAX_BLUEPRINTS", 1)
    with pytest.raises(ValueError):
        asyncio.run(x.fetch_blueprints(Client(), "YUGIOH", sleep=no_sleep))


# ------------------------------------------------------------------ inside the guide job
OLD = range(50, 60)
OLD_KEYS = {key(n) for n in OLD}

def job(monkeypatch, *, blueprints, accepted=True, flag=None, source=None):
    import app.access_control as access
    import app.db as db

    statements = []

    class Conn:
        async def fetchval(self, query, *args):
            statements.append(("fetchval", query))
            return accepted if "pg_constraint" in query else NOW

        async def execute(self, query, *args):
            statements.append(("execute", query, args))

    class Ctx:
        async def __aenter__(self):
            return Conn()

        async def __aexit__(self, *exc):
            return False

    async def admin(connection):
        return None

    rows, prints, products = ygo_set()
    # A second set the old name-only rule links (unique names) and CardTrader does not list.
    for n in OLD:
        rows.append(ygo(n, f"Old Card {n}", f"OLD-EN{n:03d}", "Common"))
        products[str(2000 + n)] = {**product(2000 + n, f"Old Card {n}"), "idExpansion": 2}
    # Card 0 Ultra Rare exists only as a foil figure.
    guides = {pid: {"trend": 2.0} for pid in products}
    guides["1002"] = {"trend": 0, "trend-foil": 30.0}

    async def download(client, path, *, rows_key, now, max_age=None):
        return (products if "productList" in path else guides), NOW

    class FX:
        async def quote(self, **kwargs):
            return SimpleNamespace(rate=Decimal("0.5"), source="ECB", effective_at=NOW)

    calls = []

    async def blueprints_for(system_code, *, storage, client, now):
        calls.append(system_code)
        if source == "RAISES":
            raise RuntimeError("storage down")
        return prints, "STORED"

    monkeypatch.setattr(db, "user_connection", lambda *a, **k: Ctx())
    monkeypatch.setattr(access, "require_platform_admin", admin)
    monkeypatch.setattr(cm, "download", download)
    monkeypatch.setattr(x, "configured", lambda: (None, None))
    monkeypatch.setattr(x, "blueprints_for", blueprints_for)
    if flag is None:
        monkeypatch.delenv("TCG_R2_CARDTRADER_LINKS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("TCG_R2_CARDTRADER_LINKS_ENABLED", flag)
    snapshot = SimpleNamespace(manifest_digest="d" * 64, record_count=len(rows), iter_rows=lambda: iter(rows))
    report = asyncio.run(cm.refresh_r2_first_guides(
        None, "actor", FX(), snapshots={"YUGIOH": snapshot}, http_client=object(), now=NOW,
        cardtrader_blueprints=blueprints(prints) if blueprints else None))
    written = [row for s in statements if s[0] == "execute" and "insert into" in s[1]
               for row in json.loads(s[2][0])]
    return report["games"]["YUGIOH"], {row["reference_key"]: row for row in written}, calls


def test_job_writes_exact_links_with_their_own_basis_and_a_foil_only_figure(monkeypatch):
    entry, written, _ = job(monkeypatch, blueprints=lambda prints: {"YUGIOH": prints})
    assert entry["status"] == "COMPLETE" and entry["priced"] == 22
    assert entry["cardtrader"]["linked"] == 12 and entry["cardtrader"]["rules_disagree"] == 0
    assert written[key(1)]["match_basis"] == "CARDTRADER_CARDMARKET_ID"
    assert written[key(1)]["cardmarket_product_id"] == 1001 and written[key(1)]["market_value_minor"] == 100
    foil = written[key(2)]
    assert foil["market_value_minor"] == 1500 and foil["quotes"][0]["finish"] == "Foil"
    assert foil["quotes"][0]["physical_valuation_eligible"] is False
    # The card only the old rule reaches keeps the old basis.
    assert written[key(50)]["match_basis"] == "UNIQUE_NAME_IN_ANCHORED_EXPANSION"


def test_switch_off_changes_nothing_and_asks_cardtrader_nothing(monkeypatch):
    entry, written, calls = job(monkeypatch, blueprints=None)
    assert calls == [] and "cardtrader" not in entry and "cardtrader_source" not in entry
    assert set(written) == OLD_KEYS


def test_switch_on_reads_the_stored_export(monkeypatch):
    entry, written, calls = job(monkeypatch, blueprints=None, flag="true")
    assert calls == ["YUGIOH"] and entry["cardtrader_source"] == "STORED" and len(written) == 22


def test_before_the_migration_the_job_keeps_the_old_rule(monkeypatch):
    entry, written, calls = job(monkeypatch, blueprints=None, flag="true", accepted=False)
    assert calls == [] and entry["cardtrader_source"] == "MIGRATION_MISSING"
    assert entry["status"] == "COMPLETE" and set(written) == OLD_KEYS


def test_a_failure_reading_the_export_leaves_the_old_rule_working(monkeypatch):
    entry, written, _ = job(monkeypatch, blueprints=None, flag="true", source="RAISES")
    assert entry["cardtrader_source"] == "FAILED_RuntimeError"
    assert entry["status"] == "COMPLETE" and set(written) == OLD_KEYS


def test_a_name_only_link_never_takes_a_foil_figure(monkeypatch):
    rows = [{"reference_key": key(1)}]
    fx = SimpleNamespace(rate=Decimal("0.5"), source="ECB", effective_at=NOW)
    links = {key(1): (10, "trend")}
    guides = {"10": {"trend": 0, "trend-foil": 30.0}}
    assert cm.guide_rows("YUGIOH", "d" * 64, links, "UNIQUE_NAME_IN_ANCHORED_EXPANSION", guides, fx, NOW) == []
    assert len(cm.guide_rows("YUGIOH", "d" * 64, links, "B", guides, fx, NOW, bases={key(1): x.BASIS})) == 1
    assert rows


def test_migration_adds_one_value_and_touches_nothing_else():
    sql = (ROOT / "database/migrations/20261219120000_r2_guides_cardtrader_basis.sql").read_text()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--")).lower()
    assert "'mtgjson_mcm_id', 'unique_name_in_anchored_expansion', 'cardtrader_cardmarket_id'" in body
    assert body.count("alter table tcg.r2_first_cardmarket_guides") == 2
    for forbidden in ("drop table", "truncate", "delete ", "update ", "disable row level", "grant ", "policy"):
        assert forbidden not in body
    assert x.BASIS == "CARDTRADER_CARDMARKET_ID"
    assert "r2_first_cardmarket_guides_match_basis_check" in x.BASIS_ACCEPTED_SQL
