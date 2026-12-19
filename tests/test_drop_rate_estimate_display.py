"""Drop Rate estimates on every collector/seller read path (owner decisions of 19 Dec 2026).

A card with no observed price shows its stored Drop Rate estimate as a plain figure. The estimate is
a separate payload field; it never becomes a Market Value, a total, a coverage count, a prefill, a
listing or store price, a settlement or payout, or another estimate's peer.
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import card_pages as cp
from app import drop_rate_estimate_display as dd
from app import drop_rate_estimates as dre
from app import inventory_reference_values as irv
from app import set_guides

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
CAT_ID = "00000000-0000-4000-8000-00000000000a"
OTHER_CAT = "00000000-0000-4000-8000-00000000000b"
PRINTING = ("Bandai Official", "DRAGON_BALL_SUPER_MASTERS", "English", "BT1-001")


def run(coro):
    return asyncio.run(coro)


def stored(*, catalogue_id=None, printing=PRINTING, expires=NOW + timedelta(days=1), **over):
    row = {"catalogue_id": catalogue_id, "provider": printing[0], "system_code": printing[1],
           "language": printing[2], "provider_id": printing[3], "estimate_minor": 42, "low_minor": 30,
           "high_minor": 55, "method": "COHORT_MEDIAN", "evidence_class": "SET_RARITY_PEERS",
           "confidence": "MEDIUM", "sample_size": 6, "evidence_at": NOW - timedelta(days=1),
           "computed_at": NOW - timedelta(hours=2), "model_version": dre.MODEL_VERSION, "expires_at": expires}
    row.update(over)
    return row


class Connection:
    """Answers READ_SQL as the database would: printings by identity, catalogue ids by mapping."""

    def __init__(self, table=(), fail=None):
        self.table, self.fail, self.calls, self.savepoints = list(table), fail, [], 0

    async def fetch(self, sql, *args):
        self.calls.append(sql)
        if self.fail:
            raise self.fail
        assert sql is dd.READ_SQL
        wanted = {tuple(x.values()) for x in json.loads(args[0])}
        ids = set(args[1])
        out = []
        for row in self.table:
            if row["expires_at"] <= args[2]:
                continue
            if row["catalogue_id"] is None and (row["provider"], row["system_code"], row["language"],
                                                row["provider_id"]) in wanted:
                out.append(row)
            elif row["catalogue_id"] is not None and row["catalogue_id"] in ids:
                out.append(row)
        return out

    def transaction(self):
        @asynccontextmanager
        async def scope():
            self.savepoints += 1
            yield
        return scope()


class Untouchable:
    def __getattr__(self, name):
        raise AssertionError(f"switch off: no database call expected ({name})")


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(dre.DISPLAY_SETTING, "true")
    monkeypatch.delenv(dd.PUBLIC_PAGES_SETTING, raising=False)


@pytest.fixture
def off(monkeypatch):
    monkeypatch.delenv(dre.DISPLAY_SETTING, raising=False)
    monkeypatch.delenv(dd.PUBLIC_PAGES_SETTING, raising=False)


def candidate(**over):
    row = {"id": "c1", "source_kind": "PROVIDER", "catalogue_id": None, "hard_rejected": False,
           "market_value_minor": None, "shared_price": None, "candidate_snapshot": {"product_type": "CARD"},
           "reference_selection": json.dumps(dict(zip(("provider", "system_code", "language", "provider_id"),
                                                      PRINTING)))}
    row.update(over)
    return row


def item(**over):
    row = {"id": "i1", "catalogue_id": CAT_ID, "product_type": "CARD", "condition": "Near Mint",
           "grading_company": None, "grade": None, "seal_status": None, "market_value_minor": None,
           "reference_value": {"status": "UNAVAILABLE", "market_value_minor": None}}
    row.update(over)
    return row


# --- switch off: byte-identical, no read ---------------------------------------------------------

def test_switch_off_every_surface_is_byte_identical_and_reads_nothing(off):
    rows = [candidate(), candidate(reference_selection=None, catalogue_id=CAT_ID)]
    items = [item(), item(id="i2")]
    cards = [{"key": "k", "provider": PRINTING[0], "system_code": PRINTING[1], "language": PRINTING[2],
              "provider_id": PRINTING[3], "price": None}]
    before = json.dumps([rows, items, cards], default=str, sort_keys=True)
    assert run(dd.add_to_scan_candidates(Untouchable(), rows, now=NOW)) is rows
    assert run(dd.add_to_inventory_items(Untouchable(), items, now=NOW)) is items
    assert run(dd.add_to_page_cards(Untouchable(), cards, now=NOW)) is cards
    assert json.dumps([rows, items, cards], default=str, sort_keys=True) == before


def test_public_pages_need_their_own_switch_as_well(on):
    cards = [{"key": "k", "provider": PRINTING[0], "system_code": PRINTING[1], "language": PRINTING[2],
              "provider_id": PRINTING[3], "price": None}]
    assert run(dd.add_to_page_cards(Untouchable(), cards, now=NOW)) is cards and "drop_rate_estimate" not in cards[0]
    assert not dd.public_pages_enabled()


# --- scan result ---------------------------------------------------------------------------------

def test_scan_suggestion_with_no_price_gets_the_labelled_payload(on):
    connection = Connection([stored(), stored(catalogue_id=CAT_ID, estimate_minor=17, low_minor=12, high_minor=20)])
    rows = [candidate(), candidate(id="c2", reference_selection=None, catalogue_id=CAT_ID)]
    out = run(dd.add_to_scan_candidates(connection, rows, now=NOW))
    assert out[0]["drop_rate_estimate"]["estimate_minor"] == 42
    assert out[1]["drop_rate_estimate"]["estimate_minor"] == 17
    shown = out[0]["drop_rate_estimate"]
    assert shown["is_estimate"] is True and shown["use"] == "DISPLAY_ONLY_NOT_A_MARKET_PRICE"
    assert shown["method"] == "COHORT_MEDIAN" and shown["confidence"] == "MEDIUM"
    assert all(row["market_value_minor"] is None and row["shared_price"] is None for row in out)
    assert len(connection.calls) == 1 and connection.savepoints == 1      # one read for the whole result


def test_scan_suggestion_with_an_observed_price_keeps_it_and_gets_no_estimate(on):
    connection = Connection([stored(), stored(catalogue_id=CAT_ID)])
    rows = [candidate(market_value_minor=250), candidate(shared_price={"status": "AVAILABLE", "market_value_minor": 90}),
            candidate(hard_rejected=True), candidate(candidate_snapshot={"product_type": "SEALED"}),
            candidate(candidate_snapshot=json.dumps({"product_type": "CARD", "grading_company": "PSA", "grade": "10"}))]
    original = copy.deepcopy(rows)
    out = run(dd.add_to_scan_candidates(connection, rows, now=NOW))
    assert out == original and connection.calls == []


def test_the_scan_result_wires_the_estimate_after_the_one_price_rule_and_auto_accept_ignores_it():
    source = (APP / "recognition.py").read_text()
    assert source.index("candidates = await _apply_one_market_price(connection, candidates)") \
        < source.index("candidates = await add_to_scan_candidates(connection, candidates)")
    assert "drop_rate_estimate" not in (APP / "recognition_auto_accept.py").read_text()
    from app.recognition import _candidate_review_payload
    shown = _candidate_review_payload(dict(candidate(), drop_rate_estimate=dre.payload(stored())))
    assert shown["pricing_status"] == "NO_VERIFIED_VALUATION" and shown["market_value_minor"] is None


# --- collection and inventory --------------------------------------------------------------------

def test_inventory_row_with_no_value_gets_a_display_figure_and_valuation_fields_stay(on):
    connection = Connection([stored(catalogue_id=CAT_ID)])
    items = [item()]
    reference = copy.deepcopy(items[0]["reference_value"])
    run(dd.add_to_inventory_items(connection, items, now=NOW))
    assert items[0]["drop_rate_estimate"]["estimate_minor"] == 42
    assert items[0]["market_value_minor"] is None and items[0]["reference_value"] == reference


@pytest.mark.parametrize("over", [
    {"reference_value": {"status": "AVAILABLE", "market_value_minor": 250}},
    {"reference_value": {"status": "REFERENCE_ESTIMATE", "market_value_minor": 250}},
    {"reference_value": {"status": "STALE", "market_value_minor": None, "last_known_minor": 300}},
    {"reference_value": {"status": "NEEDS_DETAILS", "market_value_minor": None}},
    {"market_value_minor": 120},
    {"grading_company": "PSA", "grade": "10"},
    {"seal_status": "SEALED"},
    {"product_type": "SEALED"},
    {"product_type": "COMIC"},
    {"catalogue_id": None},
])
def test_inventory_rows_with_a_value_or_not_a_raw_card_get_nothing(on, over):
    connection = Connection([stored(catalogue_id=CAT_ID)])
    items = [item(**over)]
    run(dd.add_to_inventory_items(connection, items, now=NOW))
    assert "drop_rate_estimate" not in items[0] and connection.calls == []


def test_estimates_are_never_in_collection_totals_or_recommendations(on):
    plain = [item(), item(id="i2", market_value_minor=500,
                          reference_value={"status": "AVAILABLE", "market_value_minor": 500})]
    shown = copy.deepcopy(plain)
    run(dd.add_to_inventory_items(Connection([stored(catalogue_id=CAT_ID)]), shown, now=NOW))
    assert "drop_rate_estimate" in shown[0]
    assert irv.reference_totals(shown) == irv.reference_totals(plain)
    assert irv.reference_totals(shown)["total_minor"] == 500 and irv.reference_totals(shown)["unvalued_count"] == 1


def test_collection_list_item_page_and_founder_list_are_wired_after_the_valuation():
    portal = (APP / "owner_portal_api.py").read_text()
    assert portal.index("await add_shared_reference_values(connection, items)\n        # Display only") \
        < portal.index("await add_to_inventory_items(connection, items)")
    detail = (APP / "owner_inventory.py").read_text()
    assert "await add_shared_reference_values(connection, [item])\n        # Display only" in detail
    assert "await add_to_inventory_items(connection, [item])" in detail
    assert "await add_to_inventory_items(connection, items)" in (APP / "api.py").read_text()


# --- failure: missing table, failed read, ambiguity, expiry ----------------------------------------

@pytest.mark.parametrize("error", [RuntimeError('relation "tcg.drop_rate_price_estimates" does not exist'),
                                   TimeoutError("statement timeout"), PermissionError("permission denied")])
def test_a_missing_table_or_failed_read_leaves_every_surface_as_it_was(on, error, caplog):
    rows, items = [candidate()], [item()]
    before = copy.deepcopy([rows, items])
    broken = Connection(fail=error)
    assert run(dd.add_to_scan_candidates(broken, rows, now=NOW)) is rows
    assert run(dd.add_to_inventory_items(broken, items, now=NOW)) is items
    assert [rows, items] == before and broken.savepoints == 2       # each read in its own savepoint
    assert "DROP_RATE_ESTIMATES_READ_FAILED" in caplog.text


def test_cancellation_is_not_swallowed(on):
    with pytest.raises(asyncio.CancelledError):
        run(dd.add_to_inventory_items(Connection(fail=asyncio.CancelledError()), [item()], now=NOW))


def test_expired_malformed_or_ambiguous_estimates_are_not_shown(on):
    expired = Connection([stored(catalogue_id=CAT_ID, expires=NOW - timedelta(minutes=1))])
    items = [item()]
    run(dd.add_to_inventory_items(expired, items, now=NOW))
    assert "drop_rate_estimate" not in items[0]
    for bad in ({"estimate_minor": 5000, "high_minor": 6000}, {"method": "AI_GUESS"}, {"confidence": "HIGH"},
                {"estimate_minor": "42"}, {"low_minor": 50}):
        items = [item()]
        run(dd.add_to_inventory_items(Connection([stored(catalogue_id=CAT_ID, **bad)]), items, now=NOW))
        assert "drop_rate_estimate" not in items[0], bad
    twice = Connection([stored(catalogue_id=CAT_ID), stored(catalogue_id=CAT_ID, estimate_minor=50, high_minor=60)])
    items = [item()]
    run(dd.add_to_inventory_items(twice, items, now=NOW))
    assert "drop_rate_estimate" not in items[0]


def test_one_read_per_page_however_many_rows(on):
    connection = Connection([stored(catalogue_id=CAT_ID)])
    items = [item(id=f"i{n}", catalogue_id=CAT_ID if n % 2 else OTHER_CAT) for n in range(100)]
    run(dd.add_to_inventory_items(connection, items, now=NOW))
    assert len(connection.calls) == 1
    assert sum("drop_rate_estimate" in i for i in items) == 50


def test_the_read_is_read_only_expiry_bound_and_needs_one_verified_base_printing():
    sql = " ".join(dd.READ_SQL.split())
    assert not re.search(r"\b(insert|update|delete|truncate)\b", sql, flags=re.I)
    assert sql.count("e.expires_at > $3") == 2
    for rule in ("m.match_status = 'VERIFIED'", "m.provider_variant_key = ''", "m.provider_language = p.language",
                 "p.product_type = 'CARD'", "o.id <> m.id"):
        assert rule in sql, rule


# --- never a total, prefill, listing, store price, settlement, payout or peer -----------------------

ALLOWED_READERS = {"drop_rate_estimates.py", "drop_rate_estimate_display.py", "catalogue_browser.py",
                   "recognition.py", "owner_portal_api.py", "owner_inventory.py", "api.py", "card_pages.py",
                   "catalogue_maintenance.py", "price_history_reader.py",
                   # places unpriced rows by the figure the row shows; display order only
                   "catalogue_shown_prices.py"}


def test_only_display_paths_read_the_estimate():
    readers = {path.name for path in APP.rglob("*.py") if "drop_rate_estimate" in path.read_text(encoding="utf-8")}
    assert readers == ALLOWED_READERS, sorted(readers ^ ALLOWED_READERS)
    # The valuation, totals, sort, prefill, listing, store-price, settlement and payout modules among others.
    for name in ("inventory_reference_values.py", "scan_sell.py", "quick_sell.py", "market_price.py",
                 "inventory_value_sort.py", "catalogue_r2_value_rank.py", "set_guides.py", "price_index.py",
                 "price_marks.py", "card_demand.py", "library_coverage.py", "catalogue_coverage.py",
                 "recognition_auto_accept.py", "inventory_market_values.py", "founder_accounts.py"):
        assert (APP / name).is_file() and name not in readers, name
    for path in APP.rglob("*.py"):
        if re.search(r"shopify|ebay|whatnot|settlement|payout|store_price|ledger|listing", path.name):
            assert path.name not in readers, path.name


def test_inside_the_files_that_read_it_only_display_code_touches_it():
    # The owner/admin APIs carry it only through the display helper, after the valuation is done.
    for name in ("owner_portal_api.py", "owner_inventory.py", "api.py", "recognition.py"):
        mentions = [line.strip() for line in (APP / name).read_text().splitlines() if "drop_rate_estimate" in line]
        assert mentions and all("drop_rate_estimate_display import" in line for line in mentions), (name, mentions)
    # The engine never takes an estimate as a peer or as evidence: it reads observed tables only.
    assert "drop_rate_price_estimates" not in dre.EVIDENCE_SQL


# --- public card pages and set lists (own switch) -----------------------------------------------

def page_card(price=None):
    return {"key": "k1", "provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
            "provider_id": "OP99-001", "name": "Card", "name_en": "Card", "number": "OP99-001", "rarity": "Rare",
            "set_id": "OP99", "set_name_en": "BOOSTER PACK -TEST SET- [OP-99]", "price": price, "stock": []}


@pytest.fixture
def pages_on(monkeypatch):
    monkeypatch.setenv(dre.DISPLAY_SETTING, "true")
    monkeypatch.setenv(dd.PUBLIC_PAGES_SETTING, "true")


def test_public_card_page_with_its_switch_shows_the_plain_figure_and_keeps_search_rules(pages_on):
    card = page_card()
    run(dd.add_to_page_cards(Connection([stored(printing=("Punk Records", "ONE_PIECE_CARD_GAME", "English",
                                                          "OP99-001"))]), [card], now=NOW))
    fields = cp.card_fields(card, set_gid=None, related=[], now=NOW)
    text = " | ".join(str(v) for v in fields.values())
    assert "UK price: £0.42." in fields["intro"]  # owner decision 19 Dec 2026: no date beside a price
    assert "checked" not in fields["intro"] and "2026-12-19" not in fields["intro"]
    assert not re.search(r"estimate|Drop Rate (?:price|estimate)|Cardmarket|eBay|~", text, flags=re.I)
    # Structured price, search visibility and title still follow the observed price only.
    assert fields["price_gbp"] == "" and fields["price_checked"] == "" and fields["noindex"] == "true"
    assert "£" not in fields["seo_title"]
    table = cp.card_table([card], {})
    assert table[0]["p"] == 0.42
    entry = {"name_en": "BOOSTER PACK -TEST SET- [OP-99]", "language": "English", "system_code": "ONE_PIECE_CARD_GAME"}
    set_page = cp.set_fields(entry, [card], {}, now=NOW)
    assert set_page["priced_count"] == "0" and set_page["noindex"] == "true" and set_page["top_cards"] == ""
    assert set_guides.coverage([card]) == set_guides.coverage([page_card()])


def test_public_card_page_with_an_observed_price_ignores_any_estimate(pages_on):
    price = {"market_value_minor": 2499, "checked_at": NOW}
    card = page_card(price)
    connection = Connection([stored(printing=("Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP99-001"))])
    run(dd.add_to_page_cards(connection, [card], now=NOW))
    assert "drop_rate_estimate" not in card and connection.calls == []
    card["drop_rate_estimate"] = dre.payload(stored())       # even if one were attached
    fields = cp.card_fields(card, set_gid=None, related=[], now=NOW)
    assert fields["price_gbp"] == "24.99" and "UK price: £24.99" in fields["intro"]


def test_public_pages_switch_off_are_byte_identical(off):
    card = page_card()
    before = cp.card_fields(page_card(), set_gid=None, related=[], now=NOW)
    card["drop_rate_estimate"] = dre.payload(stored())       # attached by mistake: still not printed
    assert cp.card_fields(card, set_gid=None, related=[], now=NOW) == before
    assert cp.card_table([card], {}) == cp.card_table([page_card()], {})


def test_the_card_pages_pass_attaches_inside_its_read_and_after_its_prices():
    source = (APP / "card_pages.py").read_text()
    block = source[source.index("prices = await price_printings(connection, group_cards, now=now)"):
                   source.index("guide_marks = await set_guides.prepare(")]
    assert "await add_to_page_cards(connection, group_cards, now=now)" in block
    load_batch = source[source.index("async def load_batch"):source.index("def set_priority")]
    assert "add_to_page_cards" not in load_batch        # the wanted list's batch never sees it


# --- the written rule --------------------------------------------------------------------------

def test_pricing_rules_record_both_decisions():
    rules = (ROOT / "docs" / "PRICING_RULES.md").read_text(encoding="utf-8")
    assert "The internal Drop Rate model never supplies a displayed value." not in rules
    assert "never supplies a Market Value" in rules
    for words in ("## Owner decisions of 19 Dec 2026: Drop Rate estimates, and exact-product parallels",
                  "Only under £50", "never counted in collection or portfolio totals",
                  "never prefills a sell, quick-sell or listing price", "settlement or a payout",
                  "TCG_DROP_RATE_ESTIMATES_DISPLAY_ENABLED", "TCG_DROP_RATE_ESTIMATES_PUBLIC_PAGES_ENABLED",
                  "TCG_EXACT_PRINTING_PRICE_ENABLED", "30 Nov 2026"):
        assert words in rules, words
