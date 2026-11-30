"""The graded asking job: budget first, exact printing only, fail closed."""
import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import graded_asking_schedule as job
from app.ebay_official_client import EbayApiError
from app.reference_asking_backfill import MAX_DAILY
from app.reference_asking_schedule import DAILY_HEADROOM

NOW = datetime(2026, 11, 30, 9, tzinfo=timezone.utc)
ACTOR = UUID("00000000-0000-0000-0000-0000000000aa")
CATALOGUE = UUID("11111111-1111-4111-8111-111111111111")


def settings(**changes):
    value = dict(grading_check_enabled=True, grading_daily_calls=200, grading_refresh_days=7,
                 ebay_asking_schedule_enabled=False, ebay_client_id="id", ebay_client_secret="secret",
                 ebay_marketplace_id="EBAY_GB", ebay_origin_postcode="AB1 2CD",
                 catalogue_maintenance_actor_user_id=str(ACTOR))
    value.update(changes)
    return SimpleNamespace(**value)


def card(**changes):
    value = {"catalogue_id": CATALOGUE, "language": "English", "game": "Pokemon", "name": "Pikachu",
             "set_name": "Base Set (Unlimited)", "card_number": "58", "variant": "Normal", "rarity": "Common"}
    value.update(changes)
    return value


def reference(**changes):
    value = {"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "English", "provider_id": "base1-58",
             "set_id": "base1", "name": "Pikachu", "card_number": "58", "set_name": "Base Set", "finish": None,
             "rarity": "Common", "evidence": None, "same_number_printings": 1}
    value.update(changes)
    return value


def listing(number, title, price, seller):
    return {"itemId": f"v1|{number}|0", "title": title, "price": {"value": str(price), "currency": "GBP"},
            "shippingOptions": [{"shippingCost": {"value": "2.00", "currency": "GBP"}}],
            "buyingOptions": ["FIXED_PRICE"], "itemLocation": {"country": "GB"},
            "seller": {"username": seller}, "conditionId": "2750"}


@pytest.mark.parametrize("change", [
    {"grading_check_enabled": False}, {"ebay_client_id": None}, {"ebay_marketplace_id": "EBAY_US"},
    {"ebay_origin_postcode": None}, {"catalogue_maintenance_actor_user_id": None}])
def test_the_job_is_off_unless_switched_on_with_the_uk_ebay_application(change):
    assert job.enabled(settings()) is True, "independent of the raw asking collector's own switch"
    assert job.enabled(settings(**change)) is False


def test_calls_stay_inside_the_shared_day_and_the_jobs_own_allowance():
    assert job.calls_allowed(0, 0, 200) == 200
    assert job.calls_allowed(1000, 150, 200) == 50
    assert job.calls_allowed(1000, 200, 200) == 0
    assert job.calls_allowed(MAX_DAILY - DAILY_HEADROOM - 3, 0, 200) == 3
    assert job.calls_allowed(MAX_DAILY, 0, 200) == 0


def test_the_reference_is_the_same_number_in_the_same_release():
    chosen, reason = job.choose_reference(card(), [reference(), reference(provider_id="base1-60", card_number="60")])
    assert reason is None and chosen["provider_id"] == "base1-58"
    assert chosen["finish"] == "Normal" and chosen["reference_group_count"] == 1
    padded, _ = job.choose_reference(card(card_number="058/102"), [reference(card_number="58/102")])
    assert padded["provider_id"] == "base1-58"


def test_a_number_in_brackets_is_not_a_special_treatment():
    chosen, reason = job.choose_reference(card(name="Pikachu (58)"), [])
    assert reason is None and chosen["name"] == "Pikachu"


def test_without_a_checklist_row_a_pokemon_card_uses_its_own_catalogue_identity():
    chosen, reason = job.choose_reference(card(), [])
    assert reason is None and chosen["provider"] == "Drop Rate Catalogue"
    assert (chosen["set_name"], chosen["name"], chosen["card_number"]) == ("Base Set", "Pikachu", "58")


@pytest.mark.parametrize("change,references,reason", [
    ({"name": "Stussy (Alternate Art)"}, [reference()], "SPECIAL_TREATMENT_NOT_SEARCHED"),
    ({"variant": "Parallel"}, [reference()], "SPECIAL_TREATMENT_NOT_SEARCHED"),
    ({}, [reference(), reference(provider_id="base1-58b")], "SEVERAL_REFERENCE_PRINTINGS"),
    ({"game": "One Piece", "card_number": "OP07-085", "variant": "Foil"}, [], "NO_REFERENCE_PRINTING"),
    ({"game": "Sports Cards"}, [reference()], "MISSING_CATALOGUE_IDENTITY"),
    ({"card_number": ""}, [reference()], "MISSING_CATALOGUE_IDENTITY"),
])
def test_an_uncertain_printing_is_never_searched_as_its_base_card(change, references, reason):
    assert job.choose_reference(card(**change), references) == (None, reason)


def test_one_piece_keeps_its_parallel_count_for_the_check_the_printing_warning():
    stussy = reference(provider="Punk Records", system_code="ONE_PIECE_CARD_GAME", provider_id="OP07-085",
                       card_number="OP07-085", name="Stussy", same_number_printings=6,
                       set_name="BOOSTER PACK -500 YEARS IN THE FUTURE- [OP-07]", set_id="569107")
    chosen, reason = job.choose_reference(
        card(game="One Piece", name="Stussy", card_number="OP07-085", variant="Foil",
             set_name="500 Years in the Future"), [stussy])
    assert reason is None and chosen["same_number_printings"] == 6 and chosen["finish"] is None


class Store:
    def __init__(self, references=None):
        self.references_rows = [reference()] if references is None else references
        self.events, self.saved = [], []

    async def references(self, _card):
        return self.references_rows

    async def reserve(self, run_id):
        self.events.append("reserve")

    async def save(self, card, status, checked_at, identity, grades, rejections, printings, requests, run_id):
        self.events.append("save")
        self.saved.append({"status": status, "grades": grades, "rejections": rejections,
                           "printings": printings, "requests": requests, "identity": identity})


class Client:
    def __init__(self, store, pages=None, error=None):
        self.store, self.pages, self.error, self.queries = store, pages or {}, error, []

    async def search_items(self, *, query, limit, item_location_country, fixed_price_only):
        self.store.events.append("search")
        self.queries.append(query)
        assert (limit, item_location_country, fixed_price_only) == (200, "GB", True)
        if self.error:
            raise self.error
        return {"itemSummaries": self.pages.get(query.rsplit(" ", 1)[1], [])}


async def no_sleep(_seconds):
    return None


def check(store, client, *, budget=10, target=None):
    return asyncio.run(job.check_card(store, client, target or card(), "run", budget,
                                      clock=lambda: NOW, sleep=no_sleep))


def test_every_call_is_reserved_before_it_is_made_and_the_estimate_is_saved():
    store = Store()
    client = Client(store, {"PSA": [listing(1, "Pokemon Base Set Pikachu 58/102 PSA 10", 460, "a"),
                                    listing(2, "Pokemon Base Set 1st Edition Pikachu 58/102 PSA 10", 5000, "b")],
                            "CGC": [listing(3, "Pokemon Base Set Pikachu 58/102 CGC 10", 300, "c")]})
    assert check(store, client) == (3, "PRICED")
    assert store.events == ["reserve", "search", "reserve", "search", "reserve", "search", "save"]
    assert client.queries == ["Pokemon Pikachu 58 PSA", "Pokemon Pikachu 58 BGS", "Pokemon Pikachu 58 CGC"]
    saved = store.saved[0]
    assert saved["status"] == "CHECKED" and saved["requests"] == 3
    assert saved["grades"]["PSA 10"]["asking_minor"] == 46200 and saved["grades"]["PSA 10"]["seller_count"] == 1
    assert saved["grades"]["CGC 10"]["asking_minor"] == 30200
    assert saved["rejections"]["VARIANT_MISMATCH"] >= 1
    assert saved["identity"]["reference"]["provider_id"] == "base1-58"


def test_no_psa_listing_means_bgs_and_cgc_are_not_asked_about():
    store = Store()
    assert check(store, Client(store)) == (1, "NO_LISTINGS")
    assert store.events == ["reserve", "search", "save"]
    assert store.saved[0]["status"] == "CHECKED"
    assert all(grade["status"] == "NONE" for grade in store.saved[0]["grades"].values())


def test_the_remaining_budget_caps_the_calls_for_one_card():
    store = Store()
    client = Client(store, {"PSA": [listing(1, "Pokemon Base Set Pikachu 58/102 PSA 10", 460, "a")]})
    assert check(store, client, budget=1) == (1, "PRICED")
    assert store.events == ["reserve", "search", "save"]
    assert check(Store(), client, budget=0) == (0, "NO_BUDGET")


def test_an_unsupported_printing_is_recorded_without_spending_a_call():
    store = Store()
    assert check(store, Client(store), target=card(name="Pikachu (Stamped)")) == (0, "PRINTING_UNSUPPORTED")
    assert store.events == ["save"]
    saved = store.saved[0]
    assert saved["status"] == "PRINTING_UNSUPPORTED" and saved["grades"] == {} and saved["requests"] == 0
    assert saved["identity"]["reason"] == "SPECIAL_TREATMENT_NOT_SEARCHED"


def test_a_provider_failure_keeps_the_charge_and_saves_nothing():
    store = Store()
    with pytest.raises(EbayApiError):
        check(store, Client(store, error=EbayApiError("limited", status_code=429)))
    assert store.events == ["reserve", "search"], "the reserved call stays charged; no estimate is written"


class Connection:
    def __init__(self, locked=True):
        self.locked, self.unlocked = locked, False

    async def fetchval(self, sql, *args):
        if "pg_try_advisory_lock" in sql:
            return self.locked
        if "pg_advisory_unlock" in sql:
            self.unlocked = True
            return True
        raise AssertionError(sql)


class Pool:
    def __init__(self, connection):
        self.connection = connection

    def acquire(self):
        connection = self.connection

        class Context:
            async def __aenter__(self):
                return connection

            async def __aexit__(self, *_):
                return False
        return Context()


class PassStore(Store):
    state_value, cards = (0, 0), None

    def __init__(self, connection, actor):
        super().__init__()
        self.actor, self.opened, self.finished = actor, [], []
        PassStore.last = self

    async def state(self):
        return self.state_value

    async def targets(self, refresh_days, limit):
        assert (refresh_days, limit) == (7, job.CARDS_PER_PASS)
        return self.cards if self.cards is not None else [card()]

    async def open_run(self, run_id, report):
        self.opened.append(json.loads(json.dumps(report)))

    async def finish(self, run_id, status, report):
        self.finished.append((status, dict(report)))


def run_pass(monkeypatch, *, connection=None, state=(0, 0), cards=None, client=None, **changes):
    monkeypatch.setattr(job, "Store", PassStore)
    PassStore.state_value, PassStore.cards, PassStore.last = state, cards, None
    connection = connection or Connection()

    class Lazy:
        async def search_items(self, **kwargs):
            return await (client or Client(PassStore.last)).search_items(**kwargs)
    report = asyncio.run(job.graded_asking_pass(Pool(connection), ACTOR, settings(**changes), client=Lazy(),
                                                clock=lambda: NOW, sleep=no_sleep))
    return report, connection


def test_a_pass_records_a_receipt_in_the_shared_ledger_and_releases_the_lock(monkeypatch):
    report, connection = run_pass(monkeypatch)
    store = PassStore.last
    assert store.opened == [{"version": 1, "job": "GRADED_ASKING_V1", "status": "RUNNING", "cards": 0,
                             "requests": 0, "outcomes": {}}]
    assert store.finished[0][0] == "COMPLETE"
    assert report["cards"] == 1 and report["requests"] == 1 and report["outcomes"] == {"NO_LISTINGS": 1}
    assert connection.unlocked is True


def test_nothing_is_asked_when_switched_off_out_of_allowance_or_nothing_is_due(monkeypatch):
    assert run_pass(monkeypatch, grading_check_enabled=False)[0] is None
    assert run_pass(monkeypatch, state=(0, 200))[0] is None
    assert run_pass(monkeypatch, state=(MAX_DAILY - DAILY_HEADROOM, 0))[0] is None
    assert run_pass(monkeypatch, cards=[])[0] is None
    assert PassStore.last.opened == []


def test_the_job_waits_while_the_raw_asking_collector_holds_the_lock(monkeypatch):
    report, connection = run_pass(monkeypatch, connection=Connection(locked=False))
    assert report == {"status": "SKIPPED", "stop_reason": "ASKING_COLLECTOR_RUNNING"}
    assert PassStore.last.opened == [] and PassStore.last.events == [] and connection.unlocked is False


def test_the_pass_stops_at_its_allowance_and_on_a_provider_error(monkeypatch):
    report, _ = run_pass(monkeypatch, state=(0, 199), cards=[card(), card(name="Raichu")])
    assert report["status"] == "INCOMPLETE" and report["stop_reason"] == "DAILY_ALLOWANCE"
    assert report["requests"] == 1 and report["cards"] == 1

    class Failing:
        async def search_items(self, **_):
            raise EbayApiError("limited", status_code=429)
    report, connection = run_pass(monkeypatch, client=Failing(), cards=[card(), card(name="Raichu")])
    assert report["status"] == "STOPPED" and report["stop_reason"] == "EBAY_PROVIDER_ERROR"
    assert report["provider_status"] == 429 and PassStore.last.saved == []
    assert PassStore.last.finished[0][0] == "STOPPED" and connection.unlocked is True
