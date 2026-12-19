"""Funko Pop! list and asking prices from UK eBay listings: stand-in eBay and database only.

No network, no real database. The listings below are invented for the tests.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import figure_identity as identity
from app import figure_market as market
from app import r2_first_catalogue as codec
from app import r2_first_import, r2_first_sources
from app.ebay_official_client import EbayApiError
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)  # after the reader v2 cut-off
ACTOR = uuid4()
Q1963, Q1964, Q1965 = (identity.search_query(n) for n in ("1963", "1964", "1965"))


def run(coroutine):
    return asyncio.run(coroutine)


def listing(item, seller, title, price="12.00", *, shipping="3.00", condition_id="1000", aspects=None,
            country="GB", options=("FIXED_PRICE",), gtin=None, image=True):
    row = {"itemId": f"v1|{item}|0", "title": title, "conditionId": condition_id, "condition": "New",
           "price": {"value": price, "currency": "GBP"}, "buyingOptions": list(options),
           "shippingOptions": [{"shippingCost": {"value": shipping, "currency": "GBP"}}],
           "itemLocation": {"country": country}, "seller": {"username": seller}}
    if aspects:
        row["localizedAspects"] = [{"name": name, "value": value} for name, value in aspects.items()]
    if gtin:
        row["gtin"] = gtin
    if image:
        row["image"] = {"imageUrl": f"https://i.ebayimg.com/images/g/abc{item}/s-l500.jpg"}
    return row


NARUTO = {"Franchise": "Naruto", "Character": "Naruto Uzumaki", "Brand": "Funko"}
COMMON = "Funko Pop! Animation Naruto Uzumaki with Scroll #1963"
CHASE = "Funko Pop! Animation Naruto Uzumaki with Scroll #1963 CHASE"


def product(**changes):
    base = {"product_id": identity.product_id("1963", "Naruto", "Naruto Uzumaki", (), None),
            "manufacturer": "Funko", "product_line": "Pop!", "box_number": "1963", "franchise": "Naruto",
            "character": "Naruto Uzumaki", "facets": [], "exclusive": None, "variant_label": "Common",
            "name": "Naruto Uzumaki", "gtin": None, "gtin_shared": False, "epid": None, "seller_count": 3,
            "status": "ADMITTED"}
    base.update(changes)
    if "facets" in changes or "exclusive" in changes:
        base["product_id"] = identity.product_id(base["box_number"], base["franchise"], base["character"],
                                                 base["facets"], base["exclusive"])
        base["variant_label"] = identity.variant_label(base["facets"], base["exclusive"])
    return base


# --- identity ----------------------------------------------------------------------------------------

def facts(title, **kwargs):
    return identity.listing_facts(listing("1", "s", title, **kwargs))


def test_a_common_figure_reads_as_number_and_no_marks():
    found, reason = facts(COMMON)
    assert reason is None and found["box_number"] == "1963"
    assert found["facets"] == frozenset() and found["exclusive"] is None


@pytest.mark.parametrize("title,marks,sticker", [
    (CHASE, {"CHASE"}, None),
    ("Funko Pop Pikachu #553 Flocked Chase", {"CHASE", "FLOCKED"}, None),
    ("Funko Pop Pikachu #553 Glow in the Dark Hot Topic Exclusive", {"GLOW"}, "Hot Topic"),
    ("Funko Pop Pikachu #553 GITD Special Edition", {"GLOW"}, "Special Edition"),
    ("Funko Pop Pikachu 10\" Jumbo #353", {"SIZE_10IN"}, None),
    ("Funko Pop Pikachu #553 Diamond Collection SDCC 2023 exclusive", {"DIAMOND"}, "San Diego Comic-Con"),
    ("Funko Pop Luffy #98 Metallic Funko Shop exclusive limited edition", {"METALLIC"}, "Funko Shop"),
])
def test_every_variant_mark_and_sticker_is_part_of_what_the_listing_is(title, marks, sticker):
    found, reason = facts(title)
    assert reason is None and found["facets"] == frozenset(marks) and found["exclusive"] == sticker


@pytest.mark.parametrize("title,reason", [
    ("Funko Pop Naruto #1963 Hot Topic and BoxLunch exclusive", "AMBIGUOUS_EXCLUSIVE"),
    ("Funko Pop Naruto #1963 #1964", "SEVERAL_BOX_NUMBERS"),
    ("Funko Pop bundle Naruto #1963", "MULTI_ITEM_OR_NOT_THE_FIGURE"),
    ("Funko Pop Naruto #1963 x3", "MULTI_ITEM_OR_NOT_THE_FIGURE"),
    ("Funko Pocket Pop Keychain Naruto #1963", "OTHER_PRODUCT_FORMAT"),
    ("Funko Pop Deluxe Naruto #1963", "OTHER_PRODUCT_FORMAT"),
    ("Funko Pop Rides Naruto #1963", "OTHER_PRODUCT_FORMAT"),
    ("Funko Pop Naruto #1963 signed by voice actor", "NOT_ONE_NEW_BOXED_FIGURE"),
    ("Funko Pop Naruto #1963 box damage", "NOT_ONE_NEW_BOXED_FIGURE"),
    ("Funko Pop Naruto #1963 loose no box", "NOT_ONE_NEW_BOXED_FIGURE"),
    ("Funko Pop Naruto #1963 custom", "MULTI_ITEM_OR_NOT_THE_FIGURE"),
    ("Funko Pop Naruto #1963 PSA 10 graded", "GRADED_OR_SLAB"),
    ("Naruto vinyl figure #1963", "NOT_FUNKO"),
    ("Funko Pop Naruto Uzumaki", "BOX_NUMBER_UNKNOWN"),
    ("", "MISSING_TITLE"),
])
def test_unclear_or_other_products_are_refused(title, reason):
    assert facts(title) == (None, reason)


def test_never_opened_is_not_read_as_opened():
    assert facts("Funko Pop Naruto #1963 never opened")[1] is None


def test_another_brand_in_the_item_specifics_is_refused():
    assert facts(COMMON, aspects={"Brand": "Youtooz"})[1] == "NOT_FUNKO"


def test_the_box_number_must_be_the_one_looked_for():
    row = listing("1", "s", COMMON)
    assert identity.listing_facts(row, wanted_number="1963")[1] is None
    assert identity.listing_facts(row, wanted_number="963")[1] == "BOX_NUMBER_MISMATCH"
    # Reader v2: a bare number is never a box number, whatever else the title says.
    assert identity.listing_facts(listing("1", "s", "Funko Pop Pikachu 553"), wanted_number="553")[1] == "BOX_NUMBER_MISMATCH"
    assert identity.listing_facts(listing("1", "s", "Funko Pop Marvel 80 Years Wolverine 547"),
                                  wanted_number="547")[1] == "BOX_NUMBER_MISMATCH"
    assert identity.listing_facts(listing("1", "s", "Funko Pop Naruto 1963"),
                                  wanted_number="1963")[1] == "BOX_NUMBER_MISMATCH"
    assert identity.listing_facts(listing("1", "s", "Funko Pop Pikachu 10 inch #353"), wanted_number="353")[1] is None
    # The item specific alone is enough evidence; it must agree with a title marker when both exist.
    assert identity.listing_facts(listing("1", "s", "Funko Pop Pikachu", aspects={"Item Number": "553"}),
                                  wanted_number="553")[1] is None
    assert identity.listing_facts(listing("1", "s", COMMON, aspects={"Item Number": "1964"}),
                                  wanted_number="1963")[1] == "BOX_NUMBER_CONFLICT"


def test_each_variant_has_its_own_product_id():
    ids = {identity.product_id("1963", "Naruto", "Naruto Uzumaki", marks, sticker)
           for marks, sticker in (((), None), (("CHASE",), None), (("FLOCKED",), None),
                                  (("CHASE", "FLOCKED"), None), (("GLOW",), None), (("SIZE_10IN",), None),
                                  ((), "Hot Topic"), ((), "Special Edition"), (("GLOW",), "Hot Topic"))}
    assert len(ids) == 9
    assert identity.product_id("1963", "Naruto", "Naruto Uzumaki", ("FLOCKED", "CHASE"), None) == \
        identity.product_id("1963", "Naruto", "Naruto Uzumaki", ("CHASE", "FLOCKED"), None)


@pytest.mark.parametrize("title,target,reason", [
    (CHASE, product(), "VARIANT_MISMATCH"),
    (COMMON, product(facets=["CHASE"]), "VARIANT_MISMATCH"),
    (COMMON + " Flocked", product(facets=["CHASE", "FLOCKED"]), "VARIANT_MISMATCH"),
    (COMMON + " Glow in the dark", product(), "VARIANT_MISMATCH"),
    (COMMON + " 10 inch", product(), "VARIANT_MISMATCH"),
    (COMMON + " Hot Topic exclusive", product(), "EXCLUSIVE_MISMATCH"),
    (COMMON, product(exclusive="Hot Topic"), "EXCLUSIVE_MISMATCH"),
    (COMMON + " Special Edition", product(exclusive="Hot Topic"), "EXCLUSIVE_MISMATCH"),
    ("Funko Pop Animation Sasuke Uchiha #1963", product(), "CHARACTER_MISMATCH"),
    (COMMON, product(), None),
    (CHASE, product(facets=["CHASE"]), None),
])
def test_a_listing_is_a_product_only_when_every_mark_agrees(title, target, reason):
    assert identity.match_listing(listing("1", "s", title), target) == reason


def test_condition_and_stated_specifics_are_checked():
    assert identity.match_listing(listing("1", "s", COMMON, condition_id="3000"), product()) == "CONDITION_NOT_NEW"
    assert identity.match_listing(listing("1", "s", COMMON, condition_id="1500"), product()) == "CONDITION_NOT_NEW"
    assert identity.match_listing(listing("1", "s", COMMON, aspects={"Franchise": "Marvel"}),
                                  product()) == "FRANCHISE_MISMATCH"
    assert identity.match_listing(listing("1", "s", COMMON, aspects={"Franchise": "Naruto Shippuden"}),
                                  product()) is None
    assert identity.match_listing(listing("1", "s", COMMON, aspects={"Character": "Sasuke Uchiha"}),
                                  product()) == "CHARACTER_MISMATCH"


def test_a_colour_in_the_characters_own_name_is_not_a_variant():
    surfer = product(box_number="19", franchise="Marvel", character="Silver Surfer")
    row = listing("1", "s", "Funko Pop Marvel Silver Surfer #19")
    assert identity.match_listing(row, surfer) is None
    assert identity.match_listing(listing("1", "s", "Funko Pop Marvel Silver Surfer #19 Chrome"),
                                  surfer) == "VARIANT_MISMATCH"
    assert identity.effective_facets({"SILVER", "CHASE"}, "Silver Surfer") == frozenset({"CHASE"})


def test_labels_keep_sized_pops_out_of_the_standard_postage_box():
    from app.postage_profiles import is_standard_funko_pop
    record = market.catalogue_record(product(facets=["SIZE_10IN"]))
    details = {**record["details"]}
    assert not is_standard_funko_pop(details)
    assert is_standard_funko_pop(market.catalogue_record(product())["details"])


# --- admission ---------------------------------------------------------------------------------------

def detail(item, seller, title=COMMON, aspects=NARUTO, **kwargs):
    observation, reason = market.observe({**listing(item, seller, title, aspects=aspects, **kwargs),
                                          "_evidence_acquisition": "GET_ITEM"}, "1963", NOW)
    assert reason is None, reason
    return observation


def test_three_sellers_who_agree_admit_one_product():
    products, held = market.admit([detail("1", "a"), detail("2", "b"), detail("3", "c")])
    assert held == {} and len(products) == 1
    assert products[0]["character"] == "Naruto Uzumaki" and products[0]["variant_label"] == "Common"
    assert products[0]["seller_count"] == 3 and products[0]["status"] == "ADMITTED"


def test_two_sellers_or_one_seller_three_times_admit_nothing():
    assert market.admit([detail("1", "a"), detail("2", "b")]) == ([], {"FEWER_THAN_3_SELLERS_AGREE": 1})
    assert market.admit([detail("1", "a"), detail("2", "a"), detail("3", "a")])[0] == []


def test_listings_without_item_specifics_never_admit():
    rows = [detail(str(n), seller, aspects={"Brand": "Funko"}) for n, seller in enumerate("abc")]
    assert market.admit(rows) == ([], {"NO_CHARACTER_OR_FRANCHISE_SPECIFIC": 3})


def test_chase_and_common_are_admitted_apart_and_share_no_barcode():
    rows = ([detail(str(n), seller, gtin="889698000017") for n, seller in enumerate("abc")]
            + [detail(str(10 + n), seller, CHASE, gtin="889698000017") for n, seller in enumerate("abc")])
    products, held = market.admit(rows)
    assert held == {} and sorted(p["variant_label"] for p in products) == ["Chase", "Common"]
    assert len({p["product_id"] for p in products}) == 2
    assert all(p["gtin"] == "889698000017" and p["gtin_shared"] for p in products)
    assert all("barcode_gtin" not in market.catalogue_record(p)["details"] for p in products)


def test_a_barcode_needs_two_sellers_and_no_disagreement():
    one = market.admit([detail("1", "a", gtin="889698000017"), detail("2", "b"), detail("3", "c")])[0][0]
    assert one["gtin"] is None
    split = market.admit([detail("1", "a", gtin="889698000017"), detail("2", "b", gtin="889698000024"),
                          detail("3", "c")])[0][0]
    assert split["gtin"] is None
    agreed = market.admit([detail("1", "a", gtin="889698000017"), detail("2", "b", gtin="889698000017"),
                           detail("3", "c")])[0][0]
    assert agreed["gtin"] == "889698000017" and not agreed["gtin_shared"]
    assert market.catalogue_record(agreed)["details"]["barcode_gtin"] == "889698000017"


def test_sellers_who_contradict_each_other_hold_the_product():
    sasuke = {"Franchise": "Naruto", "Character": "Sasuke Uchiha", "Brand": "Funko"}
    rows = ([detail(str(n), seller) for n, seller in enumerate("abc")]
            + [detail(str(10 + n), seller, "Funko Pop Animation Sasuke Uchiha #1963", aspects=sasuke)
               for n, seller in enumerate("def")])
    assert market.admit(rows) == ([], {"CHARACTER_CONFLICT": 2})


def test_shorter_and_longer_names_of_one_franchise_are_one_product():
    longer = {**NARUTO, "Franchise": "Naruto Shippuden"}
    products, held = market.admit([detail("1", "a"), detail("2", "b", aspects=longer), detail("3", "c")])
    assert held == {} and len(products) == 1 and products[0]["franchise"] == "Naruto"


def test_the_same_number_in_two_pop_lines_gives_two_products():
    marvel = {"Franchise": "Marvel", "Character": "Wolverine", "Brand": "Funko"}
    rows = ([detail(str(n), seller) for n, seller in enumerate("abc")]
            + [detail(str(10 + n), seller, "Funko Pop Marvel Wolverine #1963", aspects=marvel)
               for n, seller in enumerate("def")])
    products, held = market.admit(rows)
    assert held == {} and sorted(p["franchise"] for p in products) == ["Marvel", "Naruto"]


# --- price -------------------------------------------------------------------------------------------

def three(title=COMMON, start=1, prices=("12.00", "13.00", "14.00")):
    return [listing(str(start + n), f"seller{start + n}", title, price) for n, price in enumerate(prices)]


def test_three_sellers_make_a_price_and_two_do_not():
    estimate = market.estimate_figure_asking(product(), three(), observed_at=NOW, now=NOW)
    assert estimate["status"] == "READY" and estimate["estimate_minor"] == 1600 and estimate["seller_count"] == 3
    assert estimate["condition_basis"] == "NEW_IN_BOX" and estimate["method_version"] == market.METHOD_VERSION
    short = market.estimate_figure_asking(product(), three()[:2], observed_at=NOW, now=NOW)
    assert short["status"] == "INSUFFICIENT_COMPARABLES" and short["estimate_minor"] is None


def test_a_chase_never_prices_the_common_figure_or_the_other_way_round():
    rows = three() + three(CHASE, start=10, prices=("60.00", "62.00", "64.00"))
    common = market.estimate_figure_asking(product(), rows, observed_at=NOW, now=NOW)
    chase = market.estimate_figure_asking(product(facets=["CHASE"]), rows, observed_at=NOW, now=NOW)
    assert common["estimate_minor"] == 1600 and common["rejection_counts"] == {"VARIANT_MISMATCH": 3}
    assert chase["estimate_minor"] == 6500 and chase["rejection_counts"] == {"VARIANT_MISMATCH": 3}
    assert {row["item_id"] for row in common["comparables"]}.isdisjoint(row["item_id"] for row in chase["comparables"])
    # The picture offered for each is one of its own listings.
    assert market.listing_picture(common)["item_id"] in {"1", "2", "3"}
    assert market.listing_picture(chase)["item_id"] in {"10", "11", "12"}
    exclusive = market.estimate_figure_asking(product(exclusive="Hot Topic"), rows, observed_at=NOW, now=NOW)
    assert exclusive["status"] == "INSUFFICIENT_COMPARABLES" and exclusive["estimate_minor"] is None


def test_invalid_listings_are_left_out_of_the_price():
    rows = three() + [
        listing("20", "x", COMMON, "1.00", country="US"),
        listing("21", "y", COMMON, "1.00", options=("AUCTION",)),
        listing("22", "z", COMMON, "1.00", condition_id="3000"),
        {**listing("23", "w", COMMON, "1.00"), "price": {"value": "1.00", "currency": "USD"}},
        {**listing("24", "v", COMMON, "1.00"), "shippingOptions": []},
        "not a listing"]
    estimate = market.estimate_figure_asking(product(), rows, observed_at=NOW, now=NOW)
    assert estimate["status"] == "READY" and estimate["estimate_minor"] == 1600
    assert estimate["rejection_counts"] == {
        "CONDITION_NOT_NEW": 1, "INVALID_GBP_PRICE": 1, "INVALID_ROW": 1, "NON_GB_OR_UNKNOWN_LOCATION": 1,
        "NOT_FIXED_PRICE": 1, "UNKNOWN_OR_INVALID_SHIPPING": 1}


def test_stale_or_future_evidence_gives_no_price():
    late = market.estimate_figure_asking(product(), three(), observed_at=NOW, now=NOW + timedelta(days=4))
    assert late["status"] == "STALE_EVIDENCE" and late["estimate_minor"] is None
    future = market.estimate_figure_asking(product(), three(), observed_at=NOW + timedelta(hours=1), now=NOW)
    assert future["status"] == "INVALID_EVIDENCE_TIME"


def test_only_ebays_own_picture_address_is_kept():
    assert market.image_url({"imageUrl": "https://i.ebayimg.com/images/g/AbC~1/s-l1600.jpg"})
    for bad in ("http://i.ebayimg.com/images/g/a/s-l500.jpg", "https://evil.example/images/g/a/s-l500.jpg",
                "https://i.ebayimg.com/images/g/a/s-l500.jpg?x=1", "https://i.ebayimg.com/other.jpg", None, 5):
        assert market.image_url({"imageUrl": bad}) is None
    assert market.image_url("https://i.ebayimg.com/images/g/a/s-l500.jpg") is None


# --- catalogue rows ------------------------------------------------------------------------------------

def test_admitted_products_are_valid_catalogue_rows_with_no_price_or_picture():
    products, _ = market.admit([detail("1", "a"), detail("2", "b"), detail("3", "c")]
                               + [detail(str(10 + n), s, CHASE) for n, s in enumerate("abc")])
    records = market.catalogue_records(products + [{**products[0], "product_id": "x", "status": "HELD"}])
    assert [r["name"] for r in records] == ["Pop! Naruto Uzumaki (Chase)", "Pop! Naruto Uzumaki"]
    for record in records:
        assert record["product_type"] == "FIGURE" and record["card_number"] == "1963"
        assert record["details"]["edition"] in ("Chase", "Common")
        assert not {"price", "market_value_minor", "image_url"} & (set(record) | set(record["details"]))
    bundle = codec.prepare_catalogue(records, provider=market.PROVIDER, system_code=market.SYSTEM,
                                     language=market.LANGUAGE, source_url=market.SOURCE_URL,
                                     source_revision=market.revision_of(records),
                                     permission_ref=market.PERMISSION_REF)
    assert bundle is not None
    with pytest.raises(ValueError, match="DUPLICATE_FIGURE_PRODUCT_ID"):
        market.catalogue_records([products[0], products[0]])


def test_the_source_is_registered_like_the_other_staged_partition():
    descriptor = r2_first_sources.source_descriptor(market.PROVIDER, market.LANGUAGE)
    assert (descriptor.system_code, descriptor.source_url, descriptor.permission_ref) == (
        market.SYSTEM, market.SOURCE_URL, market.PERMISSION_REF)
    assert descriptor.download_url is None and descriptor.catalogue_language == market.LANGUAGE
    assert market.PROVIDER in r2_first_import.APPROVED_METADATA_SOURCES
    with pytest.raises(r2_first_sources.SourceError):
        r2_first_sources.source_descriptor(market.PROVIDER, "Japanese")


# --- the sweep (stand-in database and eBay) ------------------------------------------------------------

class FakeStore:
    def __init__(self, world):
        self.world = world

    async def ready(self):
        return self.world["ready"]

    async def swept(self, now):
        return dict(self.world["swept"])

    async def products(self, numbers):
        return [dict(p) for p in self.world["products"].values() if numbers is None or p["box_number"] in numbers]

    async def open_run(self, run_id, report):
        if self.world.get("capacity_stop"):
            raise market.StopPass(self.world["capacity_stop"])
        self.world["runs"][run_id] = {"status": "RUNNING", "reserved": 0}

    async def reserve(self, run_id):
        if self.world["runs"][run_id]["reserved"] >= self.world["ledger_left"]:
            raise market.StopPass("LEDGER_RESERVATION_REFUSED")
        self.world["runs"][run_id]["reserved"] += 1

    async def save_number(self, run_id, admitted, observations, prices, seen, observed, checked):
        if self.world.get("save_fails"):
            raise RuntimeError("database write failed")
        for item in admitted:
            self.world["products"].setdefault(item["product_id"], dict(item))
        self.world["observations"] += [(o["product_id"], o["item_id"], o["is_new"]) for o in observations]
        for item, estimate, evidence in prices:
            self.world["prices"][item["product_id"]] = {"estimate_minor": estimate["estimate_minor"],
                                                        "seller_count": estimate["seller_count"],
                                                        "evidence": evidence}
        self.world["seen"] |= set(seen)

    async def finish(self, run_id, status, report):
        self.world["runs"][run_id].update(status=status, report=dict(report))


class FakeConnection:
    def __init__(self, world):
        self.world = world

    async def fetchval(self, sql, *args):
        if "pg_try_advisory_lock" in sql:
            return not self.world.get("locked")
        return True


class FakePool:
    def __init__(self, world):
        self.world = world

    @asynccontextmanager
    async def acquire(self):
        yield FakeConnection(self.world)


class FakeEbay:
    def __init__(self, searches, *, fail_on=None, details=None):
        self.searches, self.fail_on, self.details = searches, fail_on, details or {}
        self.search_calls, self.detail_calls = [], []

    async def search_items(self, *, query, limit, item_location_country, fixed_price_only):
        assert limit == 200 and item_location_country == "GB" and fixed_price_only is True
        self.search_calls.append(query)
        if query == self.fail_on:
            raise EbayApiError("eBay is unavailable", status_code=503)
        return self.searches.get(query, {"itemSummaries": []})

    async def get_item(self, item_id):
        self.detail_calls.append(item_id)
        return self.details.get(item_id)


def world(**changes):
    state = {"ready": True, "swept": {}, "products": {}, "runs": {}, "ledger_left": 99, "observations": [],
             "prices": {}, "seen": set()}
    state.update(changes)
    return state


def market_1963():
    """Six sellers: three list the common figure, three the chase. Details repeat the summaries with specifics."""
    summaries = three() + three(CHASE, start=10, prices=("60.00", "62.00", "64.00"))
    details = {row["itemId"]: {**row, "localizedAspects": [{"name": k, "value": v} for k, v in NARUTO.items()],
                               "description": "never kept"} for row in summaries}
    return {"itemSummaries": summaries}, details


def sweep(state, client, **kwargs):
    kwargs.setdefault("numbers", ["1963"])
    kwargs.setdefault("max_calls", 8)
    return run(market.figure_market_pass(FakePool(state), ACTOR, client, postcode="AB1 2CD",
                                         clock=lambda: NOW, store_factory=lambda connection, actor: FakeStore(state),
                                         **kwargs))


def test_a_first_sweep_admits_both_variants_and_prices_each_from_its_own_listings():
    summaries, details = market_1963()
    state, client = world(), FakeEbay({Q1963: summaries}, details=details)
    report = sweep(state, client)
    assert report["status"] == "COMPLETE" and report["requests"] == 7 and report["box_numbers"] == ["1963"]
    assert report["admitted"] == 2 and report["priced"] == 2 and report["observations"] == 6
    common, chase = product()["product_id"], product(facets=["CHASE"])["product_id"]
    assert set(state["products"]) == {common, chase}
    assert state["prices"][common]["estimate_minor"] == 1600 and state["prices"][chase]["estimate_minor"] == 6500
    assert {i for p, i, _ in state["observations"] if p == common} == {"1", "2", "3"}
    assert {i for p, i, _ in state["observations"] if p == chase} == {"10", "11", "12"}
    assert state["prices"][chase]["evidence"]["picture"]["item_id"] in {"10", "11", "12"}
    assert next(iter(state["runs"].values()))["status"] == "COMPLETE"
    assert len(client.detail_calls) == 6


def test_a_repeat_sweep_admits_nothing_new_and_spends_one_call():
    summaries, details = market_1963()
    state, client = world(), FakeEbay({Q1963: summaries}, details=details)
    sweep(state, client)
    before = dict(state["products"])
    again = sweep(state, client)
    assert again["requests"] == 1 and again["admitted"] == 0 and again["priced"] == 2
    assert state["products"] == before and len(state["seen"]) == 2


def test_a_variant_waits_when_the_run_has_too_few_calls_left():
    summaries, details = market_1963()
    state, client = world(), FakeEbay({Q1963: summaries}, details=details)
    report = sweep(state, client, max_calls=5)
    assert report["requests"] == 4 and report["admitted"] == 1 and report["variants_waiting_for_calls"] == 1
    assert len(state["products"]) == 1 and len(state["prices"]) == 1
    # The unadmitted variant's listings are stored as observations with no product, and price nothing.
    assert sum(1 for p, _, _ in state["observations"] if p is None) == 3


def test_a_dry_run_makes_the_calls_and_stores_nothing():
    summaries, details = market_1963()
    state, client = world(), FakeEbay({Q1963: summaries}, details=details)
    report = sweep(state, client, apply=False)
    assert report["apply"] is False and report["admitted"] == 2 and report["priced"] == 2
    assert state["products"] == {} and state["prices"] == {} and state["observations"] == []


def test_invalid_search_data_stops_the_pass_and_stores_nothing():
    for payload in ({"itemSummaries": "oops"}, None, {"itemSummaries": [{}] * 201}):
        state = world()
        report = sweep(state, FakeEbay({Q1963: payload}))
        assert report["status"] == "STOPPED" and report["stop_reason"] == "INVALID_BROWSE_SUMMARIES"
        assert state["products"] == {} and state["prices"] == {} and state["observations"] == []


def test_an_item_detail_for_another_item_is_not_used():
    summaries, details = market_1963()
    wrong = {item_id: {**row, "itemId": "v1|999|0"} for item_id, row in details.items()}
    state = world()
    report = sweep(state, FakeEbay({Q1963: summaries}, details=wrong))
    assert report["status"] == "COMPLETE" and report["admitted"] == 0 and report["priced"] == 0
    assert report["rejections"]["INVALID_DETAIL"] == 6 and state["products"] == {}


def test_an_ebay_failure_keeps_earlier_numbers_and_stores_nothing_for_the_failing_one():
    summaries, details = market_1963()
    state = world()
    client = FakeEbay({Q1963: summaries}, details=details, fail_on=Q1964)
    report = sweep(state, client, numbers=["1963", "1964", "1965"], max_calls=8)
    assert report["status"] == "STOPPED" and report["stop_reason"] == "EBAY_PROVIDER_ERROR"
    assert report["provider_status"] == 503 and report["box_numbers"] == ["1963"]
    assert len(state["products"]) == 2 and client.search_calls == [Q1963, Q1964]
    assert next(iter(state["runs"].values()))["status"] == "STOPPED"


def test_a_failed_database_write_is_recorded_and_leaves_nothing_half_stored():
    summaries, details = market_1963()
    state = world(save_fails=True)
    report = sweep(state, FakeEbay({Q1963: summaries}, details=details))
    assert report["status"] == "FAILED" and report["stop_reason"] == "FIGURE_MARKET_FAILED"
    assert state["products"] == {} and state["prices"] == {} and report["box_numbers"] == []


def test_no_call_is_made_when_the_ledger_refuses_the_migration_is_missing_or_another_collector_runs():
    summaries, details = market_1963()
    for state, status, reason in ((world(ledger_left=0), "STOPPED", "LEDGER_RESERVATION_REFUSED"),
                                  (world(ready=False), "SKIPPED", "MIGRATION_MISSING"),
                                  (world(locked=True), "SKIPPED", "ASKING_COLLECTOR_RUNNING"),
                                  (world(capacity_stop="DATABASE_FULL"), "STOPPED", "DATABASE_FULL")):
        client = FakeEbay({Q1963: summaries}, details=details)
        report = sweep(state, client)
        assert (report["status"], report["stop_reason"]) == (status, reason)
        assert client.search_calls == [] and client.detail_calls == [] and state["products"] == {}
    assert sweep(world(), FakeEbay({}), max_calls=0)["stop_reason"] == "NO_CALLS"


def test_the_ledger_running_out_mid_number_stores_nothing_for_it():
    summaries, details = market_1963()
    state = world(ledger_left=3)
    report = sweep(state, FakeEbay({Q1963: summaries}, details=details))
    assert report["status"] == "STOPPED" and report["stop_reason"] == "LEDGER_RESERVATION_REFUSED"
    assert state["products"] == {} and state["prices"] == {}


def test_a_run_never_spends_more_than_its_own_ceiling():
    client = FakeEbay({})
    report = sweep(world(), client, numbers=[str(n) for n in range(1, 40)], max_calls=500)
    assert report["requests"] == market.MAX_CALLS_PER_RUN == len(client.search_calls)


def test_numbers_are_swept_never_swept_first_then_oldest():
    assert market.due_numbers({}, NOW, limit=3) == ["1", "2", "3"]
    swept = {str(n): NOW - timedelta(days=n) for n in range(1, 7)}
    assert market.due_numbers(swept, NOW, limit=4, highest=6) == ["6", "5", "4", "3"]
    assert market.due_numbers({"1": NOW, "2": NOW}, NOW, limit=4, highest=2) == []
    assert market.due_numbers({"1": NOW}, NOW, limit=4, highest=3) == ["2", "3"]


# --- switches and display --------------------------------------------------------------------------------

def test_every_switch_defaults_off_and_needs_a_real_true():
    fields = Settings.model_fields if hasattr(Settings, "model_fields") else Settings.__dataclass_fields__
    for name in (market.SETTING, market.DISPLAY_SETTING, market.PICTURE_SETTING):
        assert getattr(fields[name], "default", None) is False
    on = SimpleNamespace(asking_no_cardmarket_feed_enabled=True, figure_market_enabled=True)
    assert market.enabled(on)
    assert not market.enabled(SimpleNamespace(asking_no_cardmarket_feed_enabled=False, figure_market_enabled=True))
    assert not market.enabled(SimpleNamespace(asking_no_cardmarket_feed_enabled=True, figure_market_enabled="true"))
    assert not market.pictures_enabled(SimpleNamespace(figure_market_pictures_enabled=True))


class PriceConnection:
    def __init__(self, rows, ready=True):
        self.rows, self.ready, self.reads = rows, ready, 0

    async def fetchval(self, sql, *args):
        return self.ready

    async def fetch(self, sql, ids, now, cutoff):
        self.reads += 1
        return [row for row in self.rows if row["product_id"] in ids and row["expires_at"] > now
                and row["seller_count"] >= 3 and row["observed_at"] >= cutoff]


def price_row(product_id, amount=1600, sellers=3, expires=NOW + timedelta(days=2), item="123456789012"):
    return {"product_id": product_id, "estimate_minor": amount, "estimate_high_minor": amount + 100,
            "seller_count": sellers, "observed_at": NOW, "expires_at": expires,
            "picture": {"image_url": "https://i.ebayimg.com/images/g/abc/s-l500.jpg", "item_id": item,
                        "item_url": "https://www.ebay.co.uk/itm/" + item}}


def page():
    return [{"provider": market.PROVIDER, "provider_id": "funko-pop:common", "image_url": None,
             "market_value_minor": None},
            {"provider": market.PROVIDER, "provider_id": "funko-pop:chase", "image_url": None,
             "market_value_minor": None},
            {"provider": "reviewed_figures", "provider_id": "funko-pop:common", "image_url": None,
             "market_value_minor": None}]


def test_prices_show_only_with_the_switch_and_only_on_the_rows_own_product(monkeypatch):
    monkeypatch.setattr(market, "_table_ready", False)
    connection = PriceConnection([price_row("funko-pop:common")])
    off = SimpleNamespace(figure_market_display_enabled=False)
    assert run(market.attach_prices(connection, page(), off)) == page() and connection.reads == 0
    on = SimpleNamespace(figure_market_display_enabled=True, figure_market_pictures_enabled=False)
    items = run(market.attach_prices(connection, page(), on, now=NOW))
    assert items[0]["market_value_minor"] == 1600 and items[0]["market_value_source"] == "EBAY_UK_ASKING"
    assert items[0]["image_url"] is None                      # pictures have their own switch
    assert items[1]["market_value_minor"] is None             # the chase has no price of its own: blank
    assert items[2]["market_value_minor"] is None             # another source's row with the same id
    both = SimpleNamespace(figure_market_display_enabled=True, figure_market_pictures_enabled=True)
    shown = run(market.attach_prices(connection, page(), both, now=NOW))[0]
    assert shown["image_source"] == "EBAY_LISTING" and shown["image_link_url"].endswith("/itm/123456789012")


def test_expired_thin_or_malformed_prices_and_a_missing_table_show_nothing(monkeypatch):
    on = SimpleNamespace(figure_market_display_enabled=True, figure_market_pictures_enabled=True)
    monkeypatch.setattr(market, "_table_ready", False)
    missing = PriceConnection([price_row("funko-pop:common")], ready=False)
    assert run(market.attach_prices(missing, page(), on, now=NOW)) == page() and missing.reads == 0
    for row in (price_row("funko-pop:common", expires=NOW - timedelta(seconds=1)),
                price_row("funko-pop:common", sellers=2), price_row("funko-pop:common", amount=0)):
        monkeypatch.setattr(market, "_table_ready", False)
        assert run(market.attach_prices(PriceConnection([row]), page(), on, now=NOW)) == page()
    bad = price_row("funko-pop:common")
    bad["picture"] = {"image_url": "https://evil.example/x.jpg", "item_url": "https://www.ebay.co.uk/itm/1234567"}
    monkeypatch.setattr(market, "_table_ready", False)
    item = run(market.attach_prices(PriceConnection([bad]), page(), on, now=NOW))[0]
    assert item["market_value_minor"] == 1600 and item["image_url"] is None


def test_publishing_needs_the_display_switch():
    with pytest.raises(PermissionError):
        run(market.publish_products(None, ACTOR, SimpleNamespace(figure_market_display_enabled=False)))


def test_the_migration_keeps_history_append_only_and_private():
    sql = (ROOT / "database/migrations/20261219130000_figure_market.sql").read_text(encoding="utf-8")
    for table in ("figure_market_products", "figure_market_observations", "figure_market_price_history",
                  "figure_market_prices"):
        assert f"create table if not exists tcg.{table}" in sql
        assert f"alter table tcg.{table} force row level security" in sql
    assert "FIGURE_MARKET_HISTORY_IS_APPEND_ONLY" in sql and "FIGURE_MARKET_PRODUCT_IDENTITY_IS_FIXED" in sql
    assert "grant select,insert on tcg.figure_market_observations to tcg_api" in sql
    assert "seller_count>=3" in sql and "drop table" not in sql.rsplit("\nbegin;\n", 1)[1]
    assert "from public,anon,authenticated,service_role,tcg_api" in sql


# --- the scheduled run -----------------------------------------------------------------------------------

def test_the_scheduled_run_starts_the_sweep_only_with_both_switches_and_only_with_calls_left(monkeypatch):
    from app import reference_asking_schedule as schedule
    source = (ROOT / "backend/app/reference_asking_schedule.py").read_text(encoding="utf-8")
    block = source.split("if figure_market.enabled(settings)", 1)[1].split("log.warning", 1)[0]
    assert "figure_market.figure_market_pass(" in block and "NO_CALLS_LEFT_IN_RUN" in block
    assert "max_calls=left" in block and 'plan["max_queries"]' in block
    assert schedule.figure_market is market
