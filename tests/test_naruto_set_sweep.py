"""Naruto eBay UK set sweep (naruto_set_sweep.py, 24 Dec 2026; switch off).

CLAUDE.md section 13. Payloads are synthetic Browse search summaries in the shape the football
sweep's recorded fixtures use (no eBay, database or network call): exact printed code + name,
never name alone, variants the code does not tell apart left unmatched, lots / sealed / graded /
non-UK refused, the football price rule (3 sellers, or 2 when set), dry run, idempotent rerun,
provider failure, invalid provider data, cap reached mid-pass, stale state, switch off identical,
and the eBay share that gives Naruto its calls.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import ebay_shares as shares
from app import naruto_set_sweep as ns
from app.catalogue_asking import StopPass
from app.ebay_official_client import EbayApiError

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
ACTOR = "11111111-1111-1111-1111-111111111111"
P = "Naruto Card Game Archive"


def ref(system, set_id, set_name, number, name, rarity=None, **extra):
    slug = number.lower().replace("◇", "").replace(" ", "-")
    return {"provider": P, "system_code": system, "language": "Unknown", "provider_id": f"{set_id}:{slug}-{name.lower()}",
            "name": name, "set_id": set_id, "card_number": number, "rarity": rarity, "image_url": f"https://img/{slug}",
            "set_name": set_name, "has_detail": False, "has_other_catalogue": False, "has_other_any": False, **extra}


K, B = ns.KAYOU, ns.BANDAI
REFS = [
    ref(K, "kayou-t1-w1", "Kayou T1 W1", "SR-055", "Gaara", "SR"),
    ref(K, "kayou-t1-w1", "Kayou T1 W1", "R-034", "Rock Lee", "R"),
    ref(K, "kayou-t2-w9", "Kayou T2 W9", "NRB09-R-034", "Neji Hyuga", "R"),
    ref(K, "kayou-t2-w9", "Kayou T2 W9", "NRB09-◇UR-001", "Naruto Uzumaki", "UR"),
    ref(K, "kayou-t3-w1", "Kayou T3 W1", "AR-001", "Pain Deva Path", "AR"),
    ref(K, "kayou-t3-w1", "Kayou T3 W1", "AR-001 (Silver)", "Pain Deva Path", "AR"),
    ref(K, "kayou-ninjaage", "Kayou Ninjaage", "◇CC-MR-001", "Sasori", "CC-MR"),
    ref(K, "kayou-ninjaage", "Kayou Ninjaage", "CC-MR-001", "Itachi Uchiha", "CC-MR"),
    ref(K, "kayou-t2-w1", "Kayou T2 W1", "UR-001", "A", "UR"),
    ref(B, "curse-of-the-sand", "Curse Of The Sand", "n145", "Gaara of the Desert", "Super Rare"),
    ref(B, "battle-of-destiny", "Battle Of Destiny", "c032", "Teyaki Uchiha", "Uncommon"),
    ref(B, "foretold-prophecy", "Foretold Prophecy", "c032", "Teyaki Uchiha", "Uncommon"),
    ref(B, "the-path-to-hokage", "The Path To Hokage", "j001", "Kunai", "Common"),
]
CAT = ns.Catalogue(REFS)
BY_ID = {r["provider_id"]: r for r in REFS}


def pid(number, name):
    return next(r["provider_id"] for r in REFS if r["card_number"] == number and r["name"] == name)


def listing(title, seller="seller-a", price="6.00", item=None, ship="1.20", **changes):
    row = {"itemId": f"v1|{item or abs(hash((title, seller, price))) % 10**11 + 10**11}|0", "title": title,
           "price": {"value": price, "currency": "GBP"}, "buyingOptions": ["FIXED_PRICE"],
           "itemLocation": {"country": "GB"}, "seller": {"username": seller},
           "shippingOptions": [{"shippingCost": {"value": ship, "currency": "GBP"}}],
           "condition": "Ungraded", "conditionId": "4000"}
    row.update(changes)
    return row


def match(title, system=K, **changes):
    return ns.match_listing(listing(title, **changes), CAT, system, now=NOW)


# --- units -------------------------------------------------------------------------------------------

def test_units_are_code_families_for_kayou_and_sets_for_bandai():
    assert set(CAT.units) == {f"{K}:SR", f"{K}:R", f"{K}:NRB09", f"{K}:AR", f"{K}:CC-MR", f"{K}:UR",
                              f"{B}:curse-of-the-sand", f"{B}:battle-of-destiny", f"{B}:foretold-prophecy",
                              f"{B}:the-path-to-hokage"}
    assert CAT.units[f"{K}:NRB09"]["query"] == "naruto kayou NRB09" and CAT.units[f"{K}:NRB09"]["rows"] == 2
    assert CAT.units[f"{B}:curse-of-the-sand"]["query"] == "naruto Curse Of The Sand"
    assert ns.unit_of(ref(B, "promo", "Promo", "ex001", "Naruto"))[1] == "naruto ccg Promo"
    assert ns.unit_of(ref(K, "x", "X", "nonsense", "Y")) is None
    assert ns.canonical("NRB09-◇UR-001") == "NRB09UR001" and ns.canonical("AR-001 (Silver)") == "AR001"


# --- identity ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("title", ["Naruto Kayou Gaara SR-055 Holo", "Kayou Naruto SR055 GAARA card",
                                   "Naruto Kayou SR 055 Gaara", "Gaara (SR-055) Naruto Kayou Tier 1"])
def test_printed_code_and_name_match_one_row(title):
    observation, reason = match(title)
    assert reason is None and observation["provider_id"] == pid("SR-055", "Gaara")
    assert observation["price_gbp_minor"] == 600 and observation["shipping_gbp_minor"] == 120


def test_longer_code_wins_over_the_code_inside_it():
    observation, reason = match("Naruto Kayou NRB09-R-034 Neji Hyuga")
    assert reason is None and observation["provider_id"] == pid("NRB09-R-034", "Neji Hyuga")
    observation, reason = match("Naruto Kayou NRB09 R 034 Neji Hyuga")
    assert reason is None and observation["provider_id"] == pid("NRB09-R-034", "Neji Hyuga")
    # The short code with the other card's name is not read out of the long code.
    assert match("Naruto Kayou NRB09-R-034 Rock Lee")[1] == "NAME_NOT_WRITTEN"


def test_diamond_code_is_read_without_the_mark():
    observation, reason = match("Naruto Kayou NRB09-UR-001 Naruto Uzumaki")
    assert reason is None and observation["provider_id"] == pid("NRB09-◇UR-001", "Naruto Uzumaki")


def test_two_rows_with_one_code_are_told_apart_by_name_only_when_names_differ():
    assert match("Naruto Kayou CC-MR-001 Sasori")[0]["provider_id"] == pid("◇CC-MR-001", "Sasori")
    assert match("Naruto Kayou CC-MR-001 Itachi Uchiha")[0]["provider_id"] == pid("CC-MR-001", "Itachi Uchiha")
    # Same code, same name: base and Silver cannot be told apart by the code.
    assert match("Naruto Kayou AR-001 Pain Deva Path")[1] == "VARIANT_SHARES_CODE"
    assert match("Naruto Kayou AR-001 Pain Deva Path Silver")[1] == "VARIANT_SHARES_CODE"


@pytest.mark.parametrize("title,reason", [
    ("Naruto Kayou Gaara Holo card", "CODE_NOT_WRITTEN"),                  # never by name alone
    ("Naruto Kayou SR-055 Sasuke", "NAME_NOT_WRITTEN"),
    ("Naruto Kayou SR-055 Gaara R-034 Rock Lee", "SEVERAL_CODES"),
    ("Naruto Kayou SR-056 Gaara", "OTHER_CODE_WRITTEN"),
    ("Naruto Kayou SR-055 Gaara SR-099", "OTHER_CODE_WRITTEN"),
    ("Naruto Kayou UR-001 A", "NAME_TOO_SHORT"),
    ("Naruto Kayou SR-055 Gaara Gold", "TREATMENT_NOT_IN_ROW"),
    ("Naruto Kayou SR-055 Gaara signed", "TREATMENT_NOT_IN_ROW"),
    ("Naruto Kayou SR-055 Gaara English", "OTHER_LANGUAGE_OR_LINE"),
    ("Naruto Kayou SR-055 Gaara bundle", "MULTI_ITEM_OR_NOT_THE_CARD"),
    ("Naruto Kayou SR-055 Gaara x3", "MULTI_ITEM_OR_NOT_THE_CARD"),
    ("Naruto Kayou choose your card SR-055 Gaara", "MULTI_ITEM_OR_NOT_THE_CARD"),
    ("Naruto Kayou SR-055 Gaara proxy", "MULTI_ITEM_OR_NOT_THE_CARD"),
    ("Naruto Kayou booster box SR-055 Gaara", "SEALED_OR_NOT_A_SINGLE"),
    ("Naruto Kayou SR-055 Gaara fan made", "SEALED_OR_NOT_A_SINGLE"),
    ("PSA 10 Naruto Kayou SR-055 Gaara", "GRADED"),
    ("", "MISSING_TITLE"),
])
def test_refusals_are_counted_by_reason(title, reason):
    assert match(title) == (None, reason)


def test_commercial_refusals():
    title = "Naruto Kayou SR-055 Gaara"
    assert match(title, itemLocation={"country": "CN"})[1] == "NON_GB_OR_UNKNOWN_LOCATION"
    assert match(title, buyingOptions=["AUCTION"])[1] == "NOT_FIXED_PRICE"
    row = listing(title)
    row["price"] = {"value": "6.00", "currency": "USD"}
    assert ns.match_listing(row, CAT, K, now=NOW)[1] == "INVALID_GBP_PRICE"
    row = listing(title)
    row["seller"] = {}
    assert ns.match_listing(row, CAT, K, now=NOW)[1] == "MISSING_SELLER_ID"


def test_bandai_number_name_and_set():
    observation, reason = match("Naruto CCG Gaara of the Desert N-145 Super Rare Foil", system=B)
    assert reason is None and observation["provider_id"] == pid("n145", "Gaara of the Desert")
    assert match("Naruto CCG Teyaki Uchiha C-032", system=B)[1] == "REPRINT_SET_NOT_WRITTEN"
    picked, reason = match("Naruto CCG Teyaki Uchiha C032 Foretold Prophecy", system=B)
    assert reason is None and picked["provider_id"] == BY_ID[[r for r in REFS if r["set_id"] == "foretold-prophecy"][0]["provider_id"]]["provider_id"]
    assert match("Naruto CCG Kunai J-001 1st Edition", system=B)[1] == "TREATMENT_NOT_IN_ROW"
    assert match("Naruto CCG Kunai J-001 Holo", system=B)[1] == "TREATMENT_NOT_IN_ROW"      # foil only on Super Rare
    assert match("Naruto CCG Kunai J-001 Japanese", system=B)[1] == "OTHER_LANGUAGE_OR_LINE"
    assert match("Naruto Kayou Kunai J-001", system=B)[1] == "OTHER_LANGUAGE_OR_LINE"


def test_a_plus_code_and_its_plain_code_are_never_told_apart_by_the_code():
    refs = [ref(K, "kayou-t4-w5", "Kayou T4 W5", "SLR-001", "Naruto Uzumaki", "SLR"),
            ref(K, "kayou-t4-w5", "Kayou T4 W5", "SLR+-001", "Naruto Uzumaki", "SLR+"),
            ref(K, "kayou-t4-w5", "Kayou T4 W5", "SLR-002", "Sasuke Uchiha", "SLR"),
            ref(K, "kayou-t4-w5", "Kayou T4 W5", "SLR+-002", "Kakashi Hatake", "SLR+")]
    cat = ns.Catalogue(refs)
    for title in ("Naruto Kayou SLR-001 Naruto Uzumaki", "Naruto Kayou SLR+ 001 Naruto Uzumaki"):
        assert ns.match_listing(listing(title), cat, K, now=NOW)[1] == "VARIANT_SHARES_CODE"
    assert ns.match_listing(listing("Naruto Kayou SLR+-002 Kakashi Hatake"), cat, K, now=NOW)[0]["provider_id"] \
        == refs[3]["provider_id"]
    assert ns.unit_of(refs[1]) == (f"{K}:SLR+", "naruto kayou SLR+")


def test_an_unsearchable_row_still_blocks_its_code():
    refs = [ref(K, "kayou-t1-w1", "Kayou T1 W1", "SR-055", "Gaara", "SR"),
            ref(K, "kayou-x", "Kayou X", "SR055", "Gaara", "SR")]          # no separator: no unit
    cat = ns.Catalogue(refs)
    assert set(cat.units) == {f"{K}:SR"}
    assert ns.match_listing(listing("Naruto Kayou SR-055 Gaara"), cat, K, now=NOW)[1] == "REPRINT_SET_NOT_WRITTEN"


def test_page_counts_an_item_once_and_survives_bad_rows():
    rows = [listing("Naruto Kayou SR-055 Gaara", item=1), listing("Naruto Kayou SR-055 Gaara", item=1),
            None, "x", {"title": 5}]
    observations, rejected = ns.match_page(rows, CAT, K, now=NOW)
    assert len(observations) == 1 and rejected == {"DUPLICATE_ITEM": 1, "INVALID_ROW": 2, "MISSING_TITLE": 1}


# --- the price ---------------------------------------------------------------------------------------

def obs(price, seller, provider="p1", condition="Ungraded", title="Naruto Kayou SR-055 Gaara", hours=0, ship=0):
    return {"provider_id": provider, "item_id": f"{provider}-{seller}-{price}", "seller_hash": f"{seller:064x}",
            "price_gbp_minor": price, "shipping_gbp_minor": ship, "condition": condition, "title": title,
            "observed_at": NOW - timedelta(hours=hours)}


def test_three_sellers_give_the_median_and_two_need_the_owner_setting():
    figures, _ = ns.price_rows([obs(500, 1), obs(550, 2), obs(600, 3)], now=NOW)
    assert figures["p1"]["price_minor"] == 550 and figures["p1"]["seller_count"] == 3
    assert figures["p1"]["expires_at"] == NOW + ns.LIFE and figures["p1"]["method_version"] == ns.METHOD_VERSION
    assert ns.price_rows([obs(500, 1), obs(550, 2)], now=NOW)[0] == {}
    two, report = ns.price_rows([obs(500, 1), obs(550, 2)], now=NOW, minimum=2)
    assert two["p1"]["price_minor"] == 500 and two["p1"]["method_version"] == ns.METHOD_VERSION_TWO
    assert report["outcomes"]["READY_TWO_SELLERS"] == 1
    assert ns.price_rows([obs(500, 1), obs(1500, 2)], now=NOW, minimum=2)[0] == {}     # spread
    assert ns.price_rows([obs(500, 1), obs(550, 1)], now=NOW, minimum=2)[0] == {}     # one seller


def test_condition_stale_and_outliers_follow_the_football_rule():
    figures, report = ns.price_rows([obs(500, 1, condition="Used"), obs(500, 2, title="SR-055 Gaara creased"),
                                     obs(500, 3, hours=80)], now=NOW)
    assert figures == {}
    assert report["observations_rejected"] == {"CONDITION_BELOW_MINT": 1, "CONDITION_NOT_STATED_RAW": 1,
                                               "STALE_OBSERVATION": 1}
    figures, _ = ns.price_rows([obs(1000, n) for n in range(1, 6)] + [obs(9000, 9)], now=NOW)
    assert figures["p1"]["price_minor"] == 1000 and figures["p1"]["sellers_before_outliers"] == 6
    with pytest.raises(ValueError):
        ns.price_rows([], now=NOW, minimum=1)


def test_quote_names_sellers_for_founders_and_carries_the_row_identity():
    r = REFS[0]
    figure = ns.price_rows([obs(500, 1), obs(550, 2)], now=NOW, minimum=2)[0]["p1"]
    quote = ns.quote_for(r, figure, CAT.units[f"{K}:SR"], NOW)
    assert quote["source"] == ns.SOURCE and quote["basis"] == "Raw · UK eBay asking · 2 sellers · lower ask"
    assert quote["reference_identity"] == {"name": "Gaara", "set_id": "kayou-t1-w1", "card_number": "SR-055",
                                           "set_name": "Kayou T1 W1"}
    assert quote["quote_type"] == "ACTIVE_ASKING_NOT_SOLD" and quote["physical_valuation_eligible"] is False


def test_rows_priced_by_another_source_are_not_written():
    other = dict(REFS[0], has_other_catalogue=True, has_other_any=True)
    figure = ns.price_rows([obs(500, 1), obs(550, 2), obs(600, 3)], now=NOW)[0]["p1"]
    values, skipped = ns.write_values({REFS[0]["provider_id"]: other}, {REFS[0]["provider_id"]: figure},
                                      CAT.units[f"{K}:SR"], NOW)
    assert values == [] and skipped == {"ANOTHER_SOURCE_PRICES_IT": 1}
    values, _ = ns.write_values({REFS[0]["provider_id"]: REFS[0]}, {REFS[0]["provider_id"]: figure},
                                CAT.units[f"{K}:SR"], NOW)
    (row,) = values
    assert row[:4] == (P, K, "Unknown", REFS[0]["provider_id"]) and row[5] == row[6] == 550
    assert row[9] == NOW + ns.LIFE and row[15] == ns.SOURCE and row[16] == REFS[0]["image_url"]


# --- the pass ----------------------------------------------------------------------------------------

class Session:
    def __init__(self, refuse_after=None, fail_write=False):
        self.reserved, self.writes, self.refuse_after, self.fail_write = 0, [], refuse_after, fail_write

    async def reserve(self):
        if self.refuse_after is not None and self.reserved >= self.refuse_after:
            raise StopPass("LEDGER_RESERVATION_REFUSED")
        self.reserved += 1

    async def write(self, system, values, observed):
        if self.fail_write:
            raise RuntimeError("database gone")
        self.writes.append((system, values))
        return len(values)


class Client:
    def __init__(self, pages_by_query, fail_at=None, status=500, bad=None):
        self.pages, self.fail_at, self.status, self.bad, self.calls = pages_by_query, fail_at, status, bad, []

    async def search_items(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_at is not None and len(self.calls) > self.fail_at:
            raise EbayApiError("eBay Browse request failed", status_code=self.status, retryable=True,
                               retry_after_seconds=None)
        if self.bad is not None:
            return self.bad
        pages = self.pages.get(kwargs["query"], [])
        index = kwargs["offset"] // ns.PAGE_SIZE
        page = pages[index] if index < len(pages) else []
        return {"total": sum(len(p) for p in pages), "itemSummaries": page}


def gaara_pages(sellers=3):
    first = [listing("Naruto Kayou SR-055 Gaara", seller=f"s{n}", price=f"{5 + n / 10:.2f}", item=100 + n)
             for n in range(sellers)]
    filler = [listing(f"Naruto Kayou random card {n}", seller=f"f{n}", item=1000 + n) for n in range(200 - sellers)]
    return [first + filler, [listing("Naruto Kayou SR-055 Gaara", seller="late", price="5.10", item=9999)]]


SR = CAT.units[f"{K}:SR"]
AR = CAT.units[f"{K}:AR"]


def run_pass(session, client, units, state=None, budget=30, apply=True, minimum=3):
    state = {} if state is None else state
    report = asyncio.run(ns.sweep_pass(session, client, CAT, units, state, budget, clock=lambda: NOW, apply=apply,
                                       minimum=minimum, refs=BY_ID, reset=NOW + timedelta(hours=4)))
    return report, state


def test_happy_path_reads_every_page_prices_and_writes_once():
    session, client = Session(), Client({SR["query"]: gaara_pages()})
    report, state = run_pass(session, client, [SR])
    assert (report["status"], report["requests"], report["listings"], report["matched"]) == ("COMPLETE", 2, 201, 4)
    assert [c["offset"] for c in client.calls] == [0, 200]
    assert client.calls[0]["item_location_country"] == "GB" and client.calls[0]["fixed_price_only"] is True
    assert client.calls[0]["limit"] == 200
    (system, values), = session.writes
    assert system == K and len(values) == 1 and values[0][3] == pid("SR-055", "Gaara")
    assert report["written"] == 1 and state[SR["key"]]["priced"] == 1 and state[SR["key"]]["pages"] == 2
    assert report["rejections"]["CODE_NOT_WRITTEN"] == 197


def test_dry_run_spends_calls_and_writes_nothing():
    session = Session()
    report, state = run_pass(session, Client({SR["query"]: gaara_pages()}), [SR], apply=False)
    assert report["dry_run"] is True and report["priced"] == 1 and report["written"] == 0 and session.writes == []


def test_rerun_writes_the_same_values():
    first, second = Session(), Session()
    run_pass(first, Client({SR["query"]: gaara_pages()}), [SR])
    run_pass(second, Client({SR["query"]: gaara_pages()}), [SR])
    assert first.writes == second.writes


def test_two_sellers_price_only_with_the_owner_setting():
    pages = [[listing("Naruto Kayou SR-055 Gaara", seller=f"s{n}", price="5.00", item=100 + n) for n in range(2)]]
    report, _ = run_pass(Session(), Client({SR["query"]: pages}), [SR])
    assert report["priced"] == 0 and report["outcomes"] == {"INSUFFICIENT_COMPARABLES": 1}
    report, _ = run_pass(Session(), Client({SR["query"]: pages}), [SR], minimum=2)
    assert report["priced"] == 1 and report["units"][SR["key"]]["two_seller"] == 1


def test_cap_reached_mid_unit_writes_nothing_for_it_and_keeps_its_state():
    session = Session(refuse_after=3)
    state = {AR["key"]: {"read_at": "old"}}
    pages_ar = [[listing("Naruto Kayou AR-001 Pain Deva Path", item=1)] * 1]
    client = Client({SR["query"]: gaara_pages(), AR["query"]: [pages_ar[0] * 200, pages_ar[0] * 200]})
    report, state = run_pass(session, client, [SR, AR], state=state)
    assert report["status"] == "STOPPED" and report["stop_reason"] == "LEDGER_RESERVATION_REFUSED"
    assert len(session.writes) == 1 and session.writes[0][1][0][3] == pid("SR-055", "Gaara")   # SR kept
    assert state[AR["key"]] == {"read_at": "old"} and report["requests"] == 3


def test_a_unit_is_not_started_without_the_calls_it_needs():
    session, client = Session(), Client({SR["query"]: gaara_pages()})
    report, _ = run_pass(session, client, [SR], budget=4)
    assert report["status"] == "INCOMPLETE" and report["stop_reason"] == "REQUEST_LIMIT" and client.calls == []
    report, _ = run_pass(Session(), Client({SR["query"]: gaara_pages()}), [SR], budget=2,
                         state={SR["key"]: {"pages": 2, "read_at": "2026-12-01T00:00:00+00:00"}})
    assert report["status"] == "COMPLETE" and report["requests"] == 2


def test_provider_failure_stops_and_writes_nothing_for_the_unit():
    session = Session()
    report, state = run_pass(session, Client({SR["query"]: gaara_pages()}, fail_at=1), [SR])
    assert report["status"] == "STOPPED" and report["provider_status"] == 500 and session.writes == []
    assert SR["key"] not in state and "resume_after" not in report


def test_429_sets_a_cool_down():
    report, _ = run_pass(Session(), Client({SR["query"]: gaara_pages()}, fail_at=0, status=429), [SR])
    assert report["provider_status"] == 429 and report["resume_after"] == (NOW + timedelta(hours=4)).isoformat()


@pytest.mark.parametrize("bad", [{"total": "many", "itemSummaries": []}, {"total": 5, "itemSummaries": "x"},
                                 {"total": 5, "itemSummaries": [{}] * 201}, ["not", "a", "dict"]])
def test_invalid_provider_data_stops_without_writing(bad):
    session = Session()
    report, _ = run_pass(session, Client({}, bad=bad), [SR])
    assert report["stop_reason"] == "INVALID_BROWSE_SUMMARIES" and session.writes == []


def test_a_failed_write_is_recorded_not_raised():
    report, state = run_pass(Session(fail_write=True), Client({SR["query"]: gaara_pages()}), [SR])
    assert report["status"] == "FAILED" and SR["key"] not in state


# --- order of work -----------------------------------------------------------------------------------

def test_plan_order_and_resweep_inside_the_price_life():
    state = {SR["key"]: {"read_at": (NOW - timedelta(hours=61)).isoformat(), "priced": 2},
             AR["key"]: {"read_at": (NOW - timedelta(hours=61)).isoformat(), "priced": 0}}
    order = [u["key"] for u in ns.plan_units(CAT, state, NOW)]
    assert SR["key"] in order and AR["key"] not in order
    assert order[:4] == [f"{K}:CC-MR", f"{K}:NRB09", f"{K}:R", f"{K}:UR"] or order[0].startswith(K)
    assert order.index(SR["key"]) > order.index(f"{B}:curse-of-the-sand")       # never-read units first
    assert ns.RESWEEP_PRICED < ns.LIFE
    fresh = {SR["key"]: {"read_at": (NOW - timedelta(hours=59)).isoformat(), "priced": 2}}
    assert SR["key"] not in [u["key"] for u in ns.plan_units(CAT, fresh, NOW)]
    assert SR["key"] in [u["key"] for u in ns.plan_units(CAT, {SR["key"]: {"read_at": "garbage"}}, NOW)]


# --- run_once gates -----------------------------------------------------------------------------------

@pytest.fixture
def env(monkeypatch):
    for name in (ns.ENABLED_SETTING, ns.APPLY_SETTING, ns.MIN_SELLERS_SETTING, shares.FLAG, "TCG_EBAY_SHARE_NARUTO",
                 "DROP_RATE_CATALOGUE_BULK_HOLD"):
        monkeypatch.delenv(name, raising=False)

    def set_(**values):
        for key, value in values.items():
            monkeypatch.setenv(key, value)
    return set_


class Pool:
    """Any use of the database is a failure for the 'no read' gates. With ``locked`` the pass reaches
    the asking collector's lock and finds it held: every gate before a call was passed."""

    def __init__(self, locked=False):
        self.locked = locked

    def acquire(self):
        if not self.locked:
            raise AssertionError("database used")
        pool = self

        class Lock:
            async def fetchval(self, sql, *args):
                assert "pg_try_advisory_lock" in sql
                return False

        @asynccontextmanager
        async def held():
            yield Lock()
        return held()


class NoClient:
    def __init__(self):
        self.calls = []

    async def search_items(self, **kwargs):
        self.calls.append(kwargs)
        raise AssertionError("eBay called")


def gate(monkeypatch, db=None):
    from app import db as db_module

    @asynccontextmanager
    async def user_connection(*_a, **_k):
        if db is None:
            raise AssertionError("database read")
        yield db
    monkeypatch.setattr(db_module, "user_connection", user_connection)

    async def admin(_c):
        return {}
    monkeypatch.setattr("app.access_control.require_platform_admin", admin)


def run(client=None, reader=None, settings=None, locked=False):
    async def default_reader(_client):
        raise AssertionError("allowance read")
    return asyncio.run(ns.run_once(Pool(locked), ACTOR, settings or SimpleNamespace(), client=client or NoClient(),
                                   clock=lambda: NOW, quota_reader=reader or default_reader))


def test_switch_off_makes_no_call_no_read_no_write(env, monkeypatch):
    gate(monkeypatch, db=None)
    client = NoClient()
    assert run(client) == {"status": "DISABLED"} and client.calls == []
    env(**{shares.FLAG: "true", "TCG_EBAY_SHARE_NARUTO": "150", ns.APPLY_SETTING: "true"})
    assert run(client) == {"status": "DISABLED"} and client.calls == []


def test_calls_come_only_from_a_named_share(env, monkeypatch):
    gate(monkeypatch, db=None)
    env(**{ns.ENABLED_SETTING: "true"})
    assert run() == {"status": "SHARES_OFF"}
    env(**{shares.FLAG: "true"})
    assert run() == {"status": "SHARE_ZERO"}
    env(**{"TCG_EBAY_SHARE_NARUTO": "0"})
    assert run() == {"status": "SHARE_ZERO"}
    env(**{"DROP_RATE_CATALOGUE_BULK_HOLD": "true"})


class Db:
    def __init__(self, receipt=None, refs=REFS, cooling=None, broken=False, usage_broken=False):
        self.receipt, self.refs, self.cooling, self.broken, self.usage_broken = receipt, refs, cooling, broken, usage_broken

    async def fetchval(self, sql, *args):
        if sql == ns.COOL_DOWN_SQL:
            return self.cooling
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        assert sql == ns.LAST_RECEIPT_SQL
        if self.broken:
            raise OSError("down")
        return self.receipt

    async def fetch(self, sql, *args):
        if sql == ns.READ_SQL:
            return self.refs
        if sql == shares.USAGE_SQL:
            if self.usage_broken:
                raise OSError("down")
            return []
        raise AssertionError(sql)


RESET = datetime(2026, 12, 25, 8, tzinfo=timezone.utc)


async def quota(_client):
    return {"rateLimits": [{"apiContext": "buy", "apiName": "browse", "resources": [
        {"name": "buy.browse", "rates": [{"limit": 5000, "remaining": 4000, "count": 1000,
                                          "timeWindow": 86400, "reset": RESET.isoformat()}]}]}]}


def on(env):
    env(**{ns.ENABLED_SETTING: "true", shares.FLAG: "true", "TCG_EBAY_SHARE_NARUTO": "150"})


def test_unreadable_state_cooling_down_or_counter_means_no_call(env, monkeypatch):
    on(env)
    client = NoClient()
    gate(monkeypatch, Db(broken=True))
    assert run(client)["stop_reason"] == "STATE_UNREADABLE"
    gate(monkeypatch, Db(cooling=NOW + timedelta(hours=1)))
    assert run(client)["status"] == "COOLING_DOWN"
    gate(monkeypatch, Db(receipt={"started_at": NOW, "report": "{not json"}))
    assert run(client)["stop_reason"] == "STATE_UNREADABLE"
    gate(monkeypatch, Db())
    assert run(client)["stop_reason"] == "BROWSE_QUOTA_UNREADABLE"
    gate(monkeypatch, Db(usage_broken=True))
    assert run(client, reader=quota)["stop_reason"] == "SHARE_COUNTER_UNREADABLE"
    assert client.calls == []


def test_nothing_due_and_waiting_for_calls(env, monkeypatch):
    on(env)
    state = {key: {"read_at": NOW.isoformat(), "priced": 1} for key in CAT.units}
    gate(monkeypatch, Db(receipt={"started_at": NOW, "report": json.dumps({"unit_state": state})}))
    assert run()["status"] == "NOTHING_DUE"
    gate(monkeypatch, Db())
    # 12:00 UTC, four hours into eBay's window: the paced share (150 a window) allows 27 calls, so the
    # pass goes as far as the asking collector's lock (held here) without a call.
    client = NoClient()
    assert run(client, reader=quota, locked=True) == {"status": "SKIPPED", "stop_reason": "ASKING_COLLECTOR_RUNNING"}
    assert client.calls == []
    # Just after eBay's reset the paced share is under a unit's five calls: wait, no call.
    early = RESET - timedelta(days=1) + timedelta(minutes=1)
    waited = asyncio.run(ns.run_once(Pool(), ACTOR, SimpleNamespace(), client=client, clock=lambda: early,
                                     quota_reader=quota))
    assert waited["status"] == "WAITING_FOR_UNIT_CALLS" and 0 < waited["budget"] < ns.UNIT_MAX_PAGES and client.calls == []


def test_dry_run_state_is_replayed_when_apply_is_switched_on(env, monkeypatch):
    on(env)
    state = {key: {"read_at": NOW.isoformat(), "priced": 1} for key in CAT.units}
    receipt = {"started_at": NOW, "report": json.dumps({"unit_state": state, "dry_run": True})}
    gate(monkeypatch, Db(receipt=receipt))
    assert run()["status"] == "NOTHING_DUE"
    env(**{ns.APPLY_SETTING: "true"})
    assert run(reader=quota, locked=True)["stop_reason"] == "ASKING_COLLECTOR_RUNNING"


# --- the share ----------------------------------------------------------------------------------------

CONFIG = {"shares": {shares.BOOKS: 500, shares.FOOTBALL: 300, shares.OTHER: 150}, "release_percent": 75}


def win(remaining=5000):
    return {"limit": 5000, "remaining": remaining, "reset": RESET, "seconds": 86400}


def test_naruto_share_zero_changes_nothing_for_the_others(env):
    assert shares.configured()["shares"] == CONFIG["shares"]
    late = RESET - timedelta(hours=3)
    for consumer in shares.CONSUMERS:
        assert shares.allowance(consumer, win(2000), {}, late, CONFIG) == shares.allowance(
            consumer, win(2000), {}, late, {**CONFIG, "shares": {**CONFIG["shares"], shares.NARUTO: 0}})
    budget, detail = shares.allowance(shares.NARUTO, win(), {}, NOW, CONFIG)
    assert budget == 0 and detail["reason"] == "SHARE_ZERO"
    assert shares.consumer_of("NARUTO_SET_SWEEP_V1") == shares.NARUTO


def test_naruto_share_is_protected_bounded_and_never_overspends(env):
    env(**{"TCG_EBAY_SHARE_NARUTO": "9999"})
    assert shares.configured()["shares"][shares.NARUTO] == 500
    env(**{"TCG_EBAY_SHARE_NARUTO": "abc"})
    assert shares.NARUTO not in shares.configured()["shares"]
    config = {**CONFIG, "shares": {**CONFIG["shares"], shares.NARUTO: 150}}
    mins = shares.minimums(5000, config["shares"])
    assert mins[shares.NARUTO] == 150 and mins[shares.CARDS] == 3875
    early = RESET - timedelta(hours=22)
    budget, detail = shares.allowance(shares.NARUTO, win(), {}, early, config)
    assert budget == 150 and detail["protected_own"] == 150
    # Cards cannot spend Naruto's protected calls.
    cards, _ = shares.allowance(shares.CARDS, win(1200), {shares.CARDS: 3800}, early, config)
    assert cards == 1200 - shares.SAFETY_MARGIN - (500 + 300 + 150 + 150)
    for remaining in (5000, 1200, 300, 30):
        for now in (early, RESET - timedelta(hours=3), RESET - timedelta(minutes=5)):
            total = sum(shares.allowance(n, win(remaining), {shares.CARDS: 5000 - remaining}, now, config)[0]
                        for n in shares.ALL_CONSUMERS)
            assert total <= max(0, remaining - shares.SAFETY_MARGIN)
    spent, _ = shares.allowance(shares.NARUTO, win(4850), {shares.NARUTO: 150}, early, config)
    assert spent == 0
    usage = shares.usage_by_consumer([{"job": "NARUTO_SET_SWEEP_V1", "calls": "12"}])
    assert usage[shares.NARUTO] == 12 and usage[shares.OTHER] == 0


# --- wiring -------------------------------------------------------------------------------------------

def test_wired_quietly_and_labelled_for_founders_and_never_a_stock_value():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    main = (root / "backend/app/main.py").read_text()
    assert "naruto_set_sweep.run_loop(" in main
    browser = (root / "backend/app/catalogue_browser.py").read_text()
    assert "when {entry}.market_quotes->0->>'source'='DROP_RATE_NARUTO_UK_ASKING_V1' then 'DROP_RATE_NARUTO_UK_ASKING_V1'" in browser
    assert "coalesce({entry}.market_quotes->0->>'basis','Raw · UK eBay asking')" in browser
    stock = (root / "backend/app/inventory_catalogue_reference.py").read_text()
    assert ns.SOURCE not in stock
    assert ns.READ_SQL.count("DROP_RATE_NARUTO_UK_ASKING_V1") == 2      # own rows never count as another source


def test_run_loop_is_quiet_while_off(env, monkeypatch):
    calls = []

    async def fake_run_once(*args, **kwargs):
        calls.append(1)

    async def no_sleep(_seconds):
        if len(sleeps) > 2:
            raise asyncio.CancelledError
        sleeps.append(_seconds)
    sleeps = []
    monkeypatch.setattr(ns, "run_once", fake_run_once)
    monkeypatch.setattr(ns.asyncio, "sleep", no_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ns.run_loop(None, SimpleNamespace(), ACTOR))
    assert calls == []
