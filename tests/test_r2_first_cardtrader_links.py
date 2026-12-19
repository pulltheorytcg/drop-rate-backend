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

def job(monkeypatch, *, blueprints, accepted=True, flag=None, source=None, editions=None, shared=None,
        shared_accepted=True, extra=None):
    import app.access_control as access
    import app.db as db

    statements = []

    class Conn:
        async def fetchval(self, query, *args):
            statements.append(("fetchval", query))
            if "SHARED_PRINTS" in query:
                return shared_accepted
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
    prints = x.Export(prints)
    if extra:
        extra(rows, prints, products)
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
    for name, value in (("TCG_R2_CARDTRADER_LINKS_ENABLED", flag),
                        ("TCG_R2_CARDTRADER_EDITION_LINKS_ENABLED", editions),
                        ("TCG_R2_CARDTRADER_SHARED_PRINT_LINKS_ENABLED", shared)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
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


# ------------------------------------------------------------------ editions and regional prints
ALPHA = {10: ("abc", "Alpha"), 11: ("abc25", "Alpha (25th Anniversary Edition)")}


def export(prints, expansions):
    out = x.Export(prints)
    out.expansions = expansions
    return out


def old_and_new(size=6):
    """Set ABC: North American "ABC-001" and later "ABC-EN001" rows; CardTrader lists the original
    (10) and a 25th anniversary reprint (11) with the same numbers and its own products."""
    rows, prints, products = [], [], {}
    for i in range(1, size + 1):
        rows.append({**ygo(i, f"Card {i}", f"ABC-{i:03d}", "Common"), "set_name": "Alpha"})
        rows.append({**ygo(100 + i, f"Card {i}", f"ABC-EN{i:03d}", "Common"), "set_name": "Alpha"})
        prints.append(printing(10, f"Card {i}", f"{i:03d}", "Common", [1000 + i]))
        prints.append(printing(11, f"Card {i}", f"{i:03d}", "Common", [6000 + i]))
        products[str(1000 + i)] = product(1000 + i, f"Card {i}")
        products[str(6000 + i)] = {**product(6000 + i, f"Card {i}"), "idExpansion": 2}
    return rows, prints, products


def editions(rows, prints, products, expansions=ALPHA, **kwargs):
    return x.edition_links(rows, prints, products, expansions, **kwargs)


def test_print_class_reads_the_region_letters_of_a_set_code():
    assert [x.print_class(c) for c in ("LOB-001", "LOB-E001", "LOB-EN001", "LDK2-ENK01", "OP16-PT001",
                                       "IOC-SE1", "", None, "no code")] == \
        ["NA", "EU", "EN", "EN", "PT", "SE", None, None, None]


def test_a_reprint_under_the_same_code_never_shares_a_price_with_the_original():
    rows, prints, products = old_and_new()
    # One row is named as the reprint by its own set name.
    rows.append({**ygo(200, "Card 1", "ABC-EN001", "Rare"), "set_name": "Alpha (25th Anniversary Edition)"})
    prints.append(printing(11, "Card 1", "001r", "Rare", [6100]))
    products["6100"] = {**product(6100, "Card 1"), "idExpansion": 2}
    links, report, shared = editions(rows, prints, products, shared_prints=True)
    # "ABC-EN001" under the original's name could be either printing: never priced.
    assert not any(key(100 + i) in links for i in range(1, 7))
    assert report["not_linked"]["reprint_shares_set_code"] == 6 and report["sets_with_same_code_reprint"] == 1
    # The row named as the reprint takes the reprint's product and nothing else does.
    assert links[key(200)] == (6100, "trend") and key(200) not in shared
    assert {pid for pid, _ in links.values()} & set(range(6001, 6007)) == set()
    # The old regional code was never reprinted: it is the original, but it shares the original's
    # product with the ambiguous "-EN" row, so it is a shared-print link.
    assert all(links[key(i)] == (1000 + i, "trend") and shared[key(i)] == 1000 + i for i in range(1, 7))
    # Without the shared-print switch those stay unpriced too; the named reprint row is still exact.
    links, report, shared = editions(rows, prints, products)
    assert set(links) == {key(200)} and shared == {}


def test_an_old_regional_code_alone_on_its_printing_is_an_exact_link():
    rows, prints, products = old_and_new()
    rows = [row for row in rows if "-EN" not in row["card_number"]]
    links, report, shared = editions(rows, prints, products)
    assert links == {key(i): (1000 + i, "trend") for i in range(1, 7)} and shared == {}
    assert report["sets_tied_by_code"] == 1


def test_a_reprint_cardmarket_does_not_list_separately_does_not_block_the_set():
    rows, prints, products = old_and_new()
    rows = [row for row in rows if "-EN" in row["card_number"]]
    for row in prints:
        if row[0] == 11:
            row[4] = []                       # CardTrader names no Cardmarket product for the reprint
    links, report, _ = editions(rows, prints, products)
    assert links == {key(100 + i): (1000 + i, "trend") for i in range(1, 7)}
    assert report["sets_with_same_code_reprint"] == 0


def test_a_later_pack_with_another_code_and_the_same_numbers_ties_each_set_by_its_code():
    rows, prints, products = old_and_new()
    rows = [row for row in rows if "-EN" in row["card_number"]]
    twin = [{**row, "key": key(300 + i), "set_id": "XYZ", "card_number": row["card_number"].replace("ABC", "XYZ")}
            for i, row in enumerate(rows)]
    names = {10: ("abc", "Alpha"), 11: ("xyz", "Alpha Reinforcements")}
    links, report, _ = editions(rows + twin, prints, products, names)
    assert all(links[key(100 + i)] == (1000 + i, "trend") for i in range(1, 7))
    assert all(links[key(300 + i)] == (6001 + i, "trend") for i in range(6))
    assert report["sets_tied_by_code"] == 2
    # The first rule ties neither: both expansions score the same for both sets.
    assert x.cardtrader_links("YUGIOH", rows + twin, prints, products)[0] == {}


def test_the_japanese_release_is_not_a_reprint_and_a_set_without_its_own_expansion_stays_untied():
    rows, prints, products = old_and_new()
    rows = [row for row in rows if "-EN" in row["card_number"]]
    links, report, _ = editions(rows, prints, products, {10: ("abc", "Alpha"), 11: ("abc-jp", "Alpha OCG")})
    assert len(links) == 6 and report["sets_with_same_code_reprint"] == 0
    # CardTrader lists only the reprint: the score would tie the set to it; the code forbids that.
    only_reprint = [row for row in prints if row[0] == 11]
    links, report, _ = editions(rows, only_reprint, products, {10: ("abc", "Alpha"), 11: ("abc-2024", "Alpha (2024 Reprint)")})
    assert links == {} and report["not_linked"] == {"set_not_tied": 6}
    # A set another set's code names is not taken by score.
    other = [{**row, "key": key(400 + i), "set_id": "QQQ"} for i, row in enumerate(rows)]
    links, _, _ = editions(rows + other, [row for row in prints if row[0] == 10], products, {10: ("abc", "Alpha")})
    assert set(links) == {key(100 + i) for i in range(1, 7)}


def test_short_print_is_common_and_never_displaces_the_common_row():
    rows, prints, products = old_and_new()
    rows = [row for row in rows if "-EN" in row["card_number"]]
    prints = [row for row in prints if row[0] == 10]
    rows[0]["rarity"] = "Short Print"
    rows[1]["rarity"] = "Super Short Print"
    rows.append({**ygo(500, "Card 3", "ABC-EN003", "Short Print"), "set_name": "Alpha"})   # listed twice
    links, report, _ = editions(rows, prints, products, {10: ("abc", "Alpha")})
    assert links[key(101)] == (1001, "trend") and links[key(102)] == (1002, "trend")
    assert links[key(103)] == (1003, "trend") and key(500) not in links
    assert report["not_linked"] == {"several_printings_share_key": 1}
    # Two rows equally exact for one printing: neither.
    rows.append({**ygo(501, "Card 4", "ABC-EN004", "Common"), "set_name": "Alpha"})
    links, _, _ = editions(rows, prints, products, {10: ("abc", "Alpha")}, shared_prints=True)
    assert key(104) not in links and key(501) not in links


def test_duel_terminal_wording_matches_only_the_parallel_printing():
    names = {20: ("dt01", "Duel Terminal 1"), 21: ("hac1", "Hidden Arsenal")}
    rows, prints, products = [], [], {}
    for i in range(1, 5):
        rows.append(ygo(i, f"Card {i}", f"DT01-EN{i:03d}", "Duel Terminal Normal Parallel Rare"))
        prints.append(printing(20, f"Card {i}", f"{i:03d}", "Common", [2000 + i]))
        rows.append(ygo(10 + i, f"Card {i}", f"HAC1-EN{i:03d}", "Duel Terminal Normal Parallel Rare"))
        rows.append(ygo(20 + i, f"Card {i}", f"HAC1-EN{i:03d}", "Common"))
        prints.append(printing(21, f"Card {i}", f"{i:03d}", "Common", [3000 + i]))
        if i > 1:
            prints.append(printing(21, f"Card {i}", f"{i:03d}", "Parallel Rare", [4000 + i]))
    products = {str(row[4][0]): product(row[4][0], row[1]) for row in prints}
    links, _, _ = x.edition_links(rows, prints, products, names)
    assert all(links[key(i)] == (2000 + i, "trend") for i in range(1, 5))          # Duel Terminal set
    assert all(links[key(10 + i)] == (4000 + i, "trend") for i in range(2, 5))     # the parallel
    assert all(links[key(20 + i)] == (3000 + i, "trend") for i in range(1, 5))     # the common
    assert key(11) not in links          # CardTrader has no parallel of Card 1: never the common's price


def test_a_cardmarket_version_cardtrader_does_not_list_prices_nothing():
    rows, prints, products = old_and_new()
    rows = [row for row in rows if "-EN" not in row["card_number"]]
    prints = [row for row in prints if row[0] == 10]
    # Cardmarket split Card 1 into print versions; CardTrader names only one of them.
    products["9001"] = product(9001, "Card 1")
    links, report, _ = editions(rows, prints, products, {10: ("abc", "Alpha")})
    assert key(1) not in links and len(links) == 5
    assert report["not_linked"] == {"cardmarket_version_not_in_cardtrader": 1}
    # A same-named product in another Cardmarket expansion, or one CardTrader lists, is no version.
    products["9001"]["idExpansion"] = 77
    assert len(editions(rows, prints, products, {10: ("abc", "Alpha")})[0]) == 6


def english_and_portuguese(size=6):
    rows, prints, products = [], [], {}
    for i in range(1, size + 1):
        rows.append(ygo(i, f"Card {i}", f"OP16-EN{i:03d}", "Common"))
        rows.append(ygo(100 + i, f"Card {i}", f"OP16-PT{i:03d}", "Common"))
        prints.append(printing(30, f"Card {i}", f"{i:03d}", "Common", [1000 + i]))
        products[str(1000 + i)] = product(1000 + i, f"Card {i}")
    return rows, prints, products, {30: ("op16", "OTS Tournament Pack 16")}


def test_prints_sharing_one_cardmarket_product_are_linked_only_with_their_own_switch():
    rows, prints, products, names = english_and_portuguese()
    links, report, shared = x.edition_links(rows, prints, products, names)
    assert links == {} and report["not_linked"] == {"several_printings_share_key": 12}
    links, report, shared = x.edition_links(rows, prints, products, names, shared_prints=True)
    assert len(links) == 12 and report["linked_shared_prints"] == 12
    assert links[key(1)] == links[key(101)] == (1001, "trend") and shared[key(1)] == shared[key(101)] == 1001
    # merge keeps both printings on the product and marks them; without the mark they are a conflict.
    merged, bases, conflicts = x.merge({key(1): (1001, "trend")}, links, shared)
    assert len(merged) == 12 and conflicts == 0 and set(bases.values()) == {x.SHARED_BASIS}
    assert x.merge({}, links)[0] == {}
    # A third card reaching the product through the name rule voids all three.
    merged, _, conflicts = x.merge({key(900): (1001, "trend")}, links, shared)
    assert key(1) not in merged and key(101) not in merged and key(900) not in merged and conflicts == 3


def test_shared_prints_fail_closed_on_unknown_letters_repeats_and_split_products():
    rows, prints, products, names = english_and_portuguese()
    rows[1]["card_number"] = "OP16-SE001"                     # letters this rule does not know
    rows.append(ygo(700, "Card 2", "OP16-PT002", "Common"))   # the Portuguese print listed twice
    products["9003"] = product(9003, "Card 3")                # Cardmarket has a further version of Card 3
    links, report, shared = x.edition_links(rows, prints, products, names, shared_prints=True)
    assert not {key(1), key(101), key(2), key(102), key(700), key(3), key(103)} & set(links)
    assert len(links) == 6 and len(shared) == 6
    assert report["not_linked"] == {"cardmarket_version_not_in_cardtrader": 2, "several_printings_share_key": 5}


def test_an_artwork_suffix_is_not_read_as_another_cards_number():
    assert x.printing_number("YUGIOH", "001-v2") == "1v2" and x.printing_number("YUGIOH", "K01") == "1"
    assert x.printing_number("YUGIOH", "000sec") == "sec" and x.printing_number("DISNEY_LORCANA", "007") == "7"
    rows, prints, products = old_and_new()
    rows = [row for row in rows if "-EN" in row["card_number"]]
    prints = [row for row in prints if row[0] == 10]
    prints[1][2] = "002-v1"                                   # Card 2 exists in two artworks
    prints.append(printing(10, "Card 2", "002-v2", "Common", [1900]))
    products["1900"] = product(1900, "Card 2")
    links, report, _ = editions(rows, prints, products, {10: ("abc", "Alpha")})
    assert key(102) not in links and len(links) == 5
    assert report["not_linked"] == {"several_printings_share_key": 1}


def test_cardmarket_names_without_the_star_are_the_same_name():
    assert x._same_name("Cupsy☆Yummy", "CupsyYummy") and x._same_name("Live Twin Lil-la", "LiveTwin Lil-la")
    assert not x._same_name("Luster Dragon", "Luster Dragon #2") and not x._same_name("", "")
    rows, prints, products = old_and_new()
    rows = [{**row, "name": row["name"].replace("Card ", "Card☆")} for row in rows if "-EN" in row["card_number"]]
    prints = [[e, name.replace("Card ", "Card☆"), n, r, ids] for e, name, n, r, ids in prints if e == 10]
    products = {pid: {**value, "name": value["name"].replace("Card ", "Card")} for pid, value in products.items()}
    assert len(editions(rows, prints, products, {10: ("abc", "Alpha")})[0]) == 6


def test_linked_uses_the_edition_rule_only_with_its_switch_and_an_export_that_has_codes():
    rows, prints, products = old_and_new()
    first = x.cardtrader_links("YUGIOH", rows, prints, products)
    assert x.linked("YUGIOH", rows, export(prints, ALPHA), products) == (*first, {})
    links, report, _ = x.linked("YUGIOH", rows, prints, products, editions=True)      # a plain list
    assert links == first[0] and report["editions"] == "EXPORT_HAS_NO_EXPANSION_CODES"
    links, report, shared = x.linked("YUGIOH", rows, export(prints, ALPHA), products, editions=True,
                                     shared_prints=True)
    assert len(shared) == 6 and "sets_tied_by_code" in report
    # Lorcana keeps the first rule whatever the switches say.
    lorcana_rows = [lorcana(i, f"Hero {i}", "1", str(i)) for i in range(1, 6)]
    lorcana_prints = [printing(7, f"Hero {i}", f"{i:03d}", "Common", [500 + i]) for i in range(1, 6)]
    lorcana_products = {str(500 + i): product(500 + i, f"Hero {i}", "Lorcana Single") for i in range(1, 6)}
    assert x.linked("DISNEY_LORCANA", lorcana_rows, export(lorcana_prints, {7: ("tfc", "First")}),
                    lorcana_products, editions=True, shared_prints=True) == \
        (*x.cardtrader_links("DISNEY_LORCANA", lorcana_rows, lorcana_prints, lorcana_products), {})


def test_the_switches_build_on_each_other(monkeypatch):
    for name in ("TCG_R2_CARDTRADER_LINKS_ENABLED", "TCG_R2_CARDTRADER_EDITION_LINKS_ENABLED",
                 "TCG_R2_CARDTRADER_SHARED_PRINT_LINKS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    assert not x.enabled() and not x.editions_enabled() and not x.shared_prints_enabled()
    monkeypatch.setenv("TCG_R2_CARDTRADER_SHARED_PRINT_LINKS_ENABLED", "true")
    monkeypatch.setenv("TCG_R2_CARDTRADER_EDITION_LINKS_ENABLED", "true")
    assert not x.editions_enabled() and not x.shared_prints_enabled()        # the first switch is off
    monkeypatch.setenv("TCG_R2_CARDTRADER_LINKS_ENABLED", "true")
    assert x.editions_enabled() and x.shared_prints_enabled()
    monkeypatch.setenv("TCG_R2_CARDTRADER_EDITION_LINKS_ENABLED", "false")
    assert not x.shared_prints_enabled()


# ------------------------------------------------------------------ stored export with codes
class CodedClient(Client):
    async def list_expansions(self):
        self.calls.append("expansions")
        if self.fail:
            raise RuntimeError("down")
        return [{"id": 5, "game_id": 4, "code": "abc", "name": "Alpha"},
                {"id": 6, "game_id": 4, "code": "abc25", "name": "Alpha (25th Anniversary Edition)"}]


def test_the_export_is_stored_with_expansion_codes_and_read_back():
    storage = Storage()
    rows, status = run(storage, CodedClient())
    assert status == "FETCHED" and rows.expansions == {5: ["abc", "Alpha"], 6: ["abc25", "Alpha (25th Anniversary Edition)"]}
    again, status = run(storage, CodedClient(fail=True))
    assert status == "STORED" and again == rows
    assert again.expansions == {5: ("abc", "Alpha"), 6: ("abc25", "Alpha (25th Anniversary Edition)")}


def test_a_list_stored_without_codes_is_read_again_once_the_edition_switch_is_on(monkeypatch):
    old = stored(timedelta(days=1))
    assert run(Storage(old), CodedClient())[1] == "STORED"                 # switch off: as before
    monkeypatch.setenv("TCG_R2_CARDTRADER_LINKS_ENABLED", "true")
    monkeypatch.setenv("TCG_R2_CARDTRADER_EDITION_LINKS_ENABLED", "true")
    storage = Storage(old)
    rows, status = run(storage, CodedClient())
    assert status == "FETCHED" and rows.expansions and len(storage.writes) == 1
    assert run(storage, CodedClient(fail=True))[1] == "STORED"             # and not again
    # CardTrader down: the stored list still serves the first rule; the edition rule has no codes.
    rows, status = run(Storage(old), CodedClient(fail=True))
    assert status == "STORED_STALE" and rows.expansions is None
    assert x.linked("YUGIOH", [], rows, {}, editions=True)[1]["editions"] == "EXPORT_HAS_NO_EXPANSION_CODES"


@pytest.mark.parametrize("value", [None, {}, [], {"x": ["a", "b"]}, {"5": "abc"}, {"5": ["abc"]}, {"5": ["abc", 3]}])
def test_damaged_expansion_codes_are_not_used(value):
    assert x._expansions(value) is None


# ------------------------------------------------------------------ the two further switches in the job
def portuguese(rows, prints, products):
    """Adds set OP16 (English and Portuguese prints of six cards) and names the expansions."""
    more_rows, more_prints, more_products, names = english_and_portuguese()
    for i, row in enumerate(more_rows):
        row["key"] = key(600 + i)
        row["name"] = "Promo " + row["name"]
    for row in more_prints:
        row[1] = "Promo " + row[1]
        row[4] = [row[4][0] + 4000]
    rows.extend(more_rows)
    prints.extend(more_prints)
    products.update({str(pid + 4000): {**product(pid + 4000, "Promo " + value["name"]), "idExpansion": 3}
                     for pid, value in ((int(k), v) for k, v in more_products.items())})
    prints.expansions = {10: ("abc", "Alpha"), **names}


def test_job_writes_shared_prints_under_their_own_basis_and_says_so_in_the_quote(monkeypatch):
    entry, written, _ = job(monkeypatch, blueprints=None, flag="true", editions="true", shared="true",
                            extra=portuguese)
    assert entry["status"] == "COMPLETE" and entry["cardtrader"]["linked_shared_prints"] == 12
    english, other = written[key(600)], written[key(601)]
    assert english["match_basis"] == other["match_basis"] == x.SHARED_BASIS
    assert english["cardmarket_product_id"] == other["cardmarket_product_id"] == 5001
    assert english["quotes"][0]["print_scope"] == "ALL_REGIONAL_PRINTS"
    assert english["quotes"][0]["physical_valuation_eligible"] is False
    # Exact links keep their basis and carry no scope.
    assert written[key(1)]["match_basis"] == x.BASIS and "print_scope" not in written[key(1)]["quotes"][0]
    assert len(written) == 22 + 12


def test_job_keeps_shared_prints_off_without_their_switch_or_their_migration(monkeypatch):
    for arguments in ({"shared": None}, {"shared": "true", "shared_accepted": False}):
        entry, written, _ = job(monkeypatch, blueprints=None, flag="true", editions="true", extra=portuguese,
                                **arguments)
        assert entry["status"] == "COMPLETE" and entry["cardtrader"]["linked_shared_prints"] == 0
        assert len(written) == 22 and x.SHARED_BASIS not in {row["match_basis"] for row in written.values()}
    # The edition switch off: the first rule, exactly as before, though the export carries codes.
    entry, written, _ = job(monkeypatch, blueprints=None, flag="true", shared="true", extra=portuguese)
    assert "sets_tied_by_code" not in entry["cardtrader"] and len(written) == 22


def test_the_page_label_names_the_shared_prints(monkeypatch):
    class Conn:
        async def fetch(self, query, keys):
            return [{"reference_key": key(1), "source_manifest_sha256": "d" * 64, "match_basis": x.SHARED_BASIS,
                     "market_value_minor": 100, "quotes": "[]", "observed_at": NOW},
                    {"reference_key": key(2), "source_manifest_sha256": "d" * 64, "match_basis": x.BASIS,
                     "market_value_minor": 100, "quotes": "[]", "observed_at": NOW}]

    async def ready(connection):
        return True

    monkeypatch.setattr(cm, "_ready", ready)
    items = [{"key": key(1), "source_manifest_sha256": "d" * 64}, {"key": key(2), "source_manifest_sha256": "d" * 64}]
    asyncio.run(cm.attach_guides(Conn(), items))
    assert items[0]["basis_condition"] == "Raw · Cardmarket EU guide, all languages and regional prints"
    assert items[1]["basis_condition"] == "Raw · Cardmarket EU guide, all languages"


def test_second_migration_adds_one_value_and_touches_nothing_else():
    sql = (ROOT / "database/migrations/20261219130000_r2_guides_shared_prints_basis.sql").read_text()
    body = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--")).lower()
    assert ("'mtgjson_mcm_id', 'unique_name_in_anchored_expansion', 'cardtrader_cardmarket_id',\n"
            "                         'cardtrader_cardmarket_id_shared_prints'") in body
    assert body.count("alter table tcg.r2_first_cardmarket_guides") == 2
    assert body.strip().startswith("begin;") and body.strip().endswith("commit;")
    for forbidden in ("drop table", "truncate", "delete ", "update ", "disable row level", "grant ", "policy"):
        assert forbidden not in body
    assert x.SHARED_BASIS in x.SHARED_BASIS_ACCEPTED_SQL and x.SHARED_BASIS not in x.BASIS_ACCEPTED_SQL
