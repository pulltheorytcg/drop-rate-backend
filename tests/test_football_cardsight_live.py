"""Football pictures and prices from CardSight, on demand only (football_cardsight_live.py).

Synthetic fixtures of CardSight's documented shapes only; the live API is never called here.
"""
from __future__ import annotations

import asyncio
import inspect
import re
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app import cardsight
from app import football_cardsight_live as live
from app import football_cardsight_api as api

ROOT = Path(__file__).resolve().parents[1]
RELEASE = "11111111-1111-4111-8111-111111111111"
OTHER_RELEASE = "22222222-2222-4222-8222-222222222222"
CARD = "33333333-3333-4333-8333-333333333333"
AUTO = "44444444-4444-4444-8444-444444444444"
BLUE = "55555555-5555-4555-8555-555555555555"
FOIL_A = "66666666-6666-4666-8666-666666666666"
FOIL_B = "77777777-7777-4777-8777-777777777777"
JPEG = None


def jpeg() -> bytes:
    global JPEG
    if JPEG is None:
        import io
        from PIL import Image
        out = io.BytesIO()
        Image.new("RGB", (20, 28), (10, 120, 40)).save(out, format="JPEG")
        JPEG = out.getvalue()
    return JPEG


RELEASES = {"releases": [
    {"id": RELEASE, "name": "Topps Premier League", "year": "2025-26"},
    {"id": OTHER_RELEASE, "name": "Topps Chrome Premier League", "year": "2025-26"},
    {"id": "88888888-8888-4888-8888-888888888888", "name": "Finest UEFA Club Competitions", "year": "2025-26"},
]}
CARDS_23 = {"cards": [
    {"id": CARD, "number": "23", "name": "Matty Cash", "setName": "Base Set", "releaseId": RELEASE,
     "releaseYear": "2025-26", "parallels": [
         {"id": BLUE, "name": "Blue Rainbow", "numberedTo": 150},
         {"id": FOIL_A, "name": "FoilFractor", "numberedTo": 1},
         {"id": FOIL_B, "name": "FoilFractor", "numberedTo": 1}]},
    {"id": AUTO, "number": "23", "name": "Someone Else", "setName": "Autographs", "releaseId": RELEASE,
     "releaseYear": "2025-26", "parallels": []},
]}


def record(**over) -> dict:
    base = {"key": "x:" + "a" * 64, "provider": "sportscardchecklist", "system_code": "SPORTS_CARDS",
            "set_id": "scc-389815", "provider_id": "sportscardchecklist:9001", "card_number": "23",
            "name": "Matty Cash", "details": {"season": "2025-26", "product_line": "Topps Premier League",
                                              "player": "Matty Cash"}}
    details = over.pop("details", None)
    base.update(over)
    if details is not None:
        base["details"] = {**base["details"], **details}
    return base


def card(**kwargs) -> live.OurCard:
    parallel = kwargs.pop("parallel", None)
    print_run = kwargs.pop("print_run", None)
    result, reason = live.our_card(record(**kwargs), parallel=parallel, print_run=print_run)
    assert result is not None, reason
    return result


def config(**over) -> live.LiveConfig:
    values = dict(pictures=True, grid_pictures=True, prices=True, api_key="test-key",
                  max_pacing_wait_seconds=10.0, requests_per_second=50.0)
    values.update(over)
    return live.LiveConfig(**values)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Provider:
    """A fake CardSight. Records every request; answers by path."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.image_status = 200
        self.pricing: dict = {"raw": {"records": []}}
        self.fail: dict[str, httpx.Response] = {}
        self.delay = 0.0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        path = request.url.path
        for prefix, response in self.fail.items():
            if path.startswith(prefix):
                return response
        if path == "/v1/catalog/releases":
            return httpx.Response(200, json=RELEASES)
        if path == "/v1/catalog/cards":
            return httpx.Response(200, json=CARDS_23 if request.url.params.get("number") == "23" else {"cards": []})
        if path.startswith("/v1/images/cards/"):
            if self.image_status != 200:
                return httpx.Response(self.image_status, json={"error": "x"})
            return httpx.Response(200, content=jpeg(), headers={"content-type": "image/jpeg"})
        if path.startswith("/v1/pricing/"):
            return httpx.Response(200, json=self.pricing)
        return httpx.Response(500)

    def paths(self, prefix: str = "") -> list[str]:
        return [r.url.path for r in self.requests if r.url.path.startswith(prefix)]


class Store:
    """The cache table's contract in memory (expiry by a fake wall clock), shared across 'restarts'."""

    def __init__(self, wall):
        self.rows: dict = {}
        self.wall = wall
        self.writes: list = []

    async def get(self, kind, key):
        row = self.rows.get((kind, key))
        if row is None or row["expires_at"] <= self.wall():
            return None
        return {k: row[k] for k in ("payload", "picture", "content_type")}

    async def put(self, kind, key, card, *, payload, picture, content_type, ttl_seconds, config):
        self.writes.append(kind)
        self.rows[(kind, key)] = {"payload": payload, "picture": picture, "content_type": content_type,
                                  "expires_at": self.wall() + ttl_seconds, "source": live.SOURCE}
        return "STORED"


def main_client(clock, *, used=0, limit=5000):
    client = cardsight.CardSightClient(clock=clock)
    client.allowance.period = time.strftime("%Y-%m", time.gmtime())
    client.allowance.used, client.allowance.limit = used, limit
    client.allowance.checked_at = clock()
    return client


def layer(provider, clock=None, *, main=None, fx=Decimal("0.80")):
    clock = clock or Clock()

    async def rate(currency):
        return fx
    return live.FootballCardSight(transport=httpx.MockTransport(provider.handler), clock=clock,
                                  main_client=main or main_client(clock), fx_rate=rate)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- normalising
@pytest.mark.parametrize("ours,theirs", [
    ("Topps Premier League", "Topps Premier League"),
    ("2025-26/topps-premier-league", "Topps Premier League"),
    ("Topps Finest Premier League", "Finest Premier League"),
    ("Topps Finest UEFA Club Competions", "Finest UEFA Club Competitions"),
    ("Topps Merlin UEFA Club Competitions", "Merlin UEFA Club Competitions"),
    ("Topps Chrome Sapphire Premier League", "Topps Chrome Sapphire Edition Premier League"),
    ("Topps Chrome UEFA Womens Champioship League", "Topps Chrome UEFA Women's Champions League"),
    ("Topps UEFA Chrome Sapphire Club Competitions", "Topps Chrome Sapphire Edition UEFA Club Competitions"),
    ("Topps Stadium Club Chrome UEFA Champions League", "Stadium Club Chrome UEFA Champions League"),
])
def test_line_names_agree(ours, theirs):
    assert live.line_key(ours, "2025-26") == live.line_key(theirs, "2025-26")


@pytest.mark.parametrize("ours,theirs", [
    ("Topps Premier League", "Topps Chrome Premier League"),
    ("Topps Chrome Premier League", "Topps Chrome Sapphire Edition Premier League"),
    ("Topps Chrome UEFA Club Competitions", "Topps Chrome Bundesliga"),
    ("Panini Prizm Premier League", "Panini Prizm FIFA"),
    ("Topps UEFA Stadium Club Chrome", "Stadium Club Chrome UEFA Champions League"),
    ("Topps Premier League", "Topps Gold Premier League"),
])
def test_line_names_that_differ_never_agree(ours, theirs):
    assert live.line_key(ours, "2025-26") != live.line_key(theirs, "2025-26")


def test_season_and_subset_keys():
    assert live.season_key("2025-26") == live.season_key("2025/2026") == live.season_key("2025--26") == "2025-26"
    assert live.season_key("2025-27") is None
    assert live.set_key(None) == live.set_key("Base") == live.set_key("Base Set") == ("base",)
    line = live.line_key("Topps Finest Premier League", "2025-26")
    assert live.subset_core(live.set_key("Finest Autographs"), line) == live.subset_core(live.set_key("Autographs"), line)
    assert live.subset_core(live.set_key("Finest"), line) == ("finest",)  # never every word


def test_rows_we_cannot_pin_to_one_printing_are_not_matched():
    assert live.our_card(record(details={"variation": "Image Variation"}))[1] == "ROW_PRINTING_UNVERIFIABLE"
    assert live.our_card(record(details={"print_run": "150"}))[1] == "ROW_PRINTING_UNVERIFIABLE"
    assert live.our_card(record(), print_run=99)[1] == "PRINT_RUN_WITHOUT_PARALLEL"
    assert live.our_card(record(provider="mtgjson"))[1] == "NOT_FOOTBALL_CHECKLIST"
    assert live.our_card(record(card_number=""))[1] == "INCOMPLETE_ROW"


# ---------------------------------------------------------------- matching
def test_exact_resolve_base_and_parallel():
    base = card()
    release, _ = live.match_release(base, RELEASES["releases"])
    assert release == RELEASE
    assert live.match_card(base, RELEASE, CARDS_23["cards"]) == (live.Resolution(CARD, None), "")
    blue = card(parallel="Blue Rainbow", print_run=150)
    assert live.match_card(blue, RELEASE, CARDS_23["cards"]) == (live.Resolution(CARD, BLUE), "")


@pytest.mark.parametrize("parallel,run,reason", [
    ("Blue Rainbow", 99, "NO_PARALLEL_MATCH"),      # print run disagrees
    ("Blue Rainbow", None, "NO_PARALLEL_MATCH"),
    ("Green Rainbow", 150, "NO_PARALLEL_MATCH"),    # name disagrees
    ("FoilFractor", 1, "AMBIGUOUS_PARALLEL"),       # two CardSight parallels fit
])
def test_parallel_mismatch_gives_nothing(parallel, run, reason):
    assert live.match_card(card(parallel=parallel, print_run=run), RELEASE, CARDS_23["cards"]) == (None, reason)


def test_ambiguous_or_missing_resolves_to_nothing():
    two = RELEASES["releases"] + [{"id": "99999999-9999-4999-8999-999999999999",
                                   "name": "Premier League Topps", "year": "2025-26"}]
    assert live.match_release(card(), two) == (None, "AMBIGUOUS_RELEASE")
    assert live.match_release(card(details={"product_line": "Topps Royalty Premier League"}),
                              RELEASES["releases"]) == (None, "NO_RELEASE")
    duplicate = CARDS_23["cards"] + [{**CARDS_23["cards"][0], "id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"}]
    assert live.match_card(card(), RELEASE, duplicate) == (None, "AMBIGUOUS_CARD")
    assert live.match_card(card(name="Matty Cashh", details={"player": "Matty Cashh"}), RELEASE,
                           CARDS_23["cards"]) == (None, "NAME_MISMATCH")
    assert live.match_card(card(details={"subset": "Autographs"}), RELEASE, CARDS_23["cards"])[1] == "NAME_MISMATCH"
    assert live.match_card(card(card_number="24"), RELEASE, CARDS_23["cards"]) == (None, "NO_NUMBER_MATCH")
    assert live.match_card(card(), RELEASE, [{"id": "not-a-uuid", "number": "23"}]) == (None, "NO_NUMBER_MATCH")


# ---------------------------------------------------------------- pictures
def test_viewing_one_card_caches_exactly_one_picture_and_asks_nothing_else():
    provider, clock = Provider(), Clock()
    store = Store(time.time)
    data, kind, _ = run(layer(provider, clock).picture(config(), card(), store))
    assert data == jpeg() and kind == "image/jpeg"
    assert provider.paths() == ["/v1/catalog/releases", "/v1/catalog/cards", f"/v1/images/cards/{CARD}"]
    assert sorted(store.writes) == ["PICTURE", "RESOLUTION"]
    assert [k for k, _ in store.rows].count("PICTURE") == 1
    assert all(row["source"] == "CARDSIGHT" for row in store.rows.values())
    assert provider.requests[-1].headers["X-API-Key"] == "test-key"


def test_restart_keeps_the_cache():
    provider, store = Provider(), Store(time.time)
    run(layer(provider).picture(config(), card(), store))
    run(layer(provider).price(config(), card(), store))
    before = len(provider.requests)
    restarted = layer(provider)   # a new process: memory empty, same table
    data, _, _ = run(restarted.picture(config(), card(), store))
    run(restarted.price(config(), card(), store))
    assert data == jpeg() and len(provider.requests) == before


def test_stored_picture_expires_and_is_fetched_again_on_the_next_view():
    provider, wall = Provider(), [time.time()]
    store = Store(lambda: wall[0])
    run(layer(provider).picture(config(picture_ttl_seconds=7 * 86400), card(), store))
    wall[0] += 8 * 86400
    run(layer(provider).picture(config(), card(), store))
    assert provider.paths("/v1/images/").__len__() == 2


def test_memory_ttl_expiry_and_purge():
    provider, clock = Provider(), Clock()
    instance = layer(provider, clock)
    run(instance.picture(config(), card()))
    run(instance.picture(config(), card()))
    assert len(provider.paths("/v1/images/")) == 1
    clock.now += live.MEMORY_TTL_SECONDS + 1
    assert instance.purge() >= 1 and len(instance.cache) == 0
    run(instance.picture(config(), card()))
    assert len(provider.paths("/v1/images/")) == 2


def test_parallel_never_gets_the_base_picture():
    provider = Provider()
    data, reason, _ = run(layer(provider).picture(config(), card(parallel="Blue Rainbow", print_run=150)))
    assert data is None and reason == "PARALLEL_HAS_NO_OWN_PICTURE" and provider.requests == []


def test_image_404_is_remembered_as_missing():
    provider, store = Provider(), Store(time.time)
    provider.image_status = 404
    instance = layer(provider)
    assert run(instance.picture(config(), card(), store))[:2] == (None, "MISSING")
    assert run(instance.picture(config(), card(), store))[2] == 0
    assert run(layer(provider).picture(config(), card(), store))[0] is None   # after a restart too
    assert len(provider.paths("/v1/images/")) == 1


@pytest.mark.parametrize("response,reason", [
    (httpx.Response(503), "HTTP_503"),
    (httpx.Response(429, headers={"Retry-After": "7"}), "RATE_LIMITED"),
])
def test_provider_failures_answer_retry_later_and_store_nothing(response, reason):
    provider, store = Provider(), Store(time.time)
    provider.fail["/v1/images/"] = response
    data, why, retry_after = run(layer(provider).picture(config(), card(), store))
    assert data is None and why == reason and retry_after > 0
    assert "PICTURE" not in store.writes


def test_timeout_is_a_passing_fault():
    provider = Provider()

    async def slow(request):
        raise httpx.ReadTimeout("slow", request=request)
    instance = live.FootballCardSight(transport=httpx.MockTransport(slow), clock=Clock(), main_client=main_client(Clock()))
    data, reason, retry_after = run(instance.picture(config(), card()))
    assert data is None and reason == "TIMEOUT" and retry_after > 0


def test_single_flight_under_concurrent_views():
    provider = Provider()
    provider.delay = 0.05
    instance = layer(provider)

    async def many():
        return await asyncio.gather(*(instance.picture(config(), card()) for _ in range(12)))
    answers = run(many())
    assert all(a[0] == jpeg() for a in answers)
    assert len(provider.paths("/v1/images/")) == 1 and len(provider.paths("/v1/catalog/cards")) == 1


def test_football_allowance_used_means_no_call():
    provider = Provider()
    data, reason, _ = run(layer(provider).picture(config(monthly_calls=0), card()))
    assert data is None and reason == "FOOTBALL_ALLOWANCE_USED" and provider.requests == []


def test_plan_allowance_used_means_no_call():
    provider, clock = Provider(), Clock()
    full = main_client(clock, used=5000, limit=5000)
    data, reason, _ = run(layer(provider, clock, main=full).picture(config(), card()))
    assert data is None and reason == "PLAN_ALLOWANCE_USED" and provider.requests == []


def test_picture_cap_is_its_own_and_billed_calls_count_against_both():
    provider, clock = Provider(), Clock()
    main = main_client(clock)
    instance = layer(provider, clock, main=main)
    run(instance.picture(config(), card()))
    assert instance.used == 2 and main.allowance.used == 2    # releases + cards (billed)
    assert instance.pictures_used == 1                        # the picture: own cap only
    provider2 = Provider()
    assert run(layer(provider2).picture(config(monthly_pictures=0), card()))[1] == "FOOTBALL_PICTURE_ALLOWANCE_USED"
    assert provider2.paths("/v1/images/") == []


def test_switch_off_means_zero_calls():
    provider = Provider()
    off = config(pictures=False, prices=False, grid_pictures=False)
    assert run(layer(provider).picture(off, card()))[1] == "SWITCHED_OFF"
    assert run(layer(provider).price(off, card()))["status"] == "SWITCHED_OFF"
    assert provider.requests == []


# ---------------------------------------------------------------- prices
def records(*rows):
    today = date.today().isoformat()
    return [{"price": price, "date": today, "listing_type": kind, "source": "ebay",
             "url": f"https://example.invalid/{i}-{price}-{kind}", "title": "Matty Cash 2025-26 Topps #23",
             **extra} for i, (price, kind, extra) in enumerate(rows)]


def test_base_and_parallel_prices_never_cross():
    resolution = live.Resolution(CARD, None)
    mixed = records((2.0, "fixed", {}), (2.1, "fixed", {}), (2.2, "fixed", {}),
                    (50, "fixed", {"parallel_id": BLUE}), (52, "fixed", {"parallel_id": BLUE}),
                    (55, "fixed", {"parallel_id": BLUE}))
    base = live.price_from_records(mixed, resolution, rate=Decimal("1"), today=date.today(), window_days=90)
    assert base["status"] == "READY" and base["price_gbp_minor"] == 210
    blue = live.price_from_records(mixed, live.Resolution(CARD, BLUE), rate=Decimal("1"), today=date.today(),
                                   window_days=90)
    assert blue["price_gbp_minor"] == 5200
    other = live.price_from_records(mixed, live.Resolution(CARD, FOIL_A), rate=Decimal("1"), today=date.today(),
                                    window_days=90)
    assert other["status"] == "NO_PRICE"


def test_sales_preferred_outliers_dropped_minimum_count_window_and_titles():
    resolution, today = live.Resolution(CARD, None), date.today()
    rows = records((10, "auction", {}), (11, "auction", {}), (12, "auction", {}), (200, "auction", {}),
                   (40, "fixed", {}), (41, "fixed", {}), (42, "fixed", {}))
    result = live.price_from_records(rows, resolution, rate=Decimal("1"), today=today, window_days=90)
    assert result == {"status": "READY", "price_gbp_minor": 1100, "listing_type": "auction", "count": 3}
    old = [{**r, "date": (today - timedelta(days=120)).isoformat()} for r in records(*[(5, "fixed", {})] * 3)]
    assert live.price_from_records(old, resolution, rate=Decimal("1"), today=today, window_days=90)["status"] == "NO_PRICE"
    two = records((5, "fixed", {}), (5.5, "fixed", {}))
    assert live.price_from_records(two, resolution, rate=Decimal("1"), today=today, window_days=90)["status"] == "NO_PRICE"
    graded = [{**r, "title": "Matty Cash PSA 10"} for r in records(*[(30, "fixed", {})] * 3)]
    assert live.price_from_records(graded, resolution, rate=Decimal("1"), today=today, window_days=90)["status"] == "NO_PRICE"
    same_listing = [{**r, "url": "https://example.invalid/1"} for r in records(*[(5, "fixed", {})] * 3)]
    assert live.price_from_records(same_listing, resolution, rate=Decimal("1"), today=today,
                                   window_days=90)["status"] == "NO_PRICE"   # one listing counts once


def test_usd_converted_with_the_rate_and_other_currency_records_dropped():
    rows = records((10, "fixed", {}), (10, "fixed", {}), (10, "fixed", {}))
    assert live.price_from_records(rows, live.Resolution(CARD, None), rate=Decimal("0.80"), today=date.today(),
                                   window_days=90)["price_gbp_minor"] == 800
    eur = [{**r, "currency": "EUR"} for r in rows]
    assert live.price_from_records(eur, live.Resolution(CARD, None), rate=Decimal("0.80"), today=date.today(),
                                   window_days=90)["status"] == "NO_PRICE"


def test_invalid_provider_data_gives_no_price():
    bad = [None, "x", {"price": "10"}, {"price": True, "listing_type": "fixed", "date": date.today().isoformat()},
           {"price": -1, "listing_type": "fixed", "date": date.today().isoformat()},
           {"price": 10, "listing_type": "other", "date": date.today().isoformat()},
           {"price": 10, "listing_type": "fixed", "date": "not a date"}]
    assert live.price_from_records(bad, live.Resolution(CARD, None), rate=Decimal("1"), today=date.today(),
                                   window_days=90)["status"] == "NO_PRICE"
    provider = Provider()
    provider.pricing = {"raw": "nonsense"}
    assert run(layer(provider).price(config(), card()))["status"] == "UNAVAILABLE"


def test_unknown_currency_means_no_price_and_no_pricing_call():
    provider = Provider()
    assert run(layer(provider).price(config(price_currency=""), card()))["status"] == "CURRENCY_UNKNOWN"
    assert run(layer(provider, fx=None).price(config(), card()))["status"] == "CURRENCY_UNKNOWN"
    assert provider.paths("/v1/pricing/") == []


def test_price_end_to_end_asks_for_exactly_the_printing_and_stores_only_the_figure():
    provider, store = Provider(), Store(time.time)
    provider.pricing = {"raw": {"records": records((10, "fixed", {}), (10.5, "fixed", {}), (11, "fixed", {}))}}
    result = run(layer(provider).price(config(), card(parallel="Blue Rainbow", print_run=150), store))
    request = [r for r in provider.requests if r.url.path.startswith("/v1/pricing/")][0]
    assert request.url.params["parallel_id"] == BLUE and request.url.params["grade_id"] == "null"
    assert result["status"] == "NO_PRICE"   # base records are never a parallel's price
    provider.pricing = {"raw": {"records": records((10, "fixed", {}), (10.5, "fixed", {}), (11, "fixed", {}))}}
    result = run(layer(provider).price(config(), card(), store))
    assert result == {"status": "READY", "price_gbp_minor": 840, "listing_type": "fixed", "count": 3}
    stored = [row["payload"] for (kind, _), row in store.rows.items() if kind == "PRICE"]
    assert stored and all(set(p) <= {"status", "price_gbp_minor", "listing_type", "count"} for p in stored)


def test_price_answer_seller_sees_the_figure_only_founder_sees_the_basis():
    ready = {"status": "READY", "price_gbp_minor": 2499, "listing_type": "fixed", "count": 4}
    seller = api.price_answer(ready, founder=False, config=config())
    assert seller == {"status": "READY", "price_minor": 2499, "currency": "GBP", "display": "REGIONAL_CONTEXT"}
    founder = api.price_answer(ready, founder=True, config=config())
    assert founder["basis"]["source"] == "CARDSIGHT" and founder["basis"]["use"] == "DISPLAY_ONLY_NOT_A_MARKET_PRICE"
    assert api.price_answer({"status": "NO_MATCH", "reason": "NO_RELEASE"}, founder=False, config=config()) == {
        "status": "NO_PRICE"}


def test_a_stored_price_always_wins():
    assert live.has_stored_price({"market_value_minor": 1200})
    assert live.has_stored_price({"football_price": {"price_minor": 900}})
    assert live.has_stored_price({"shared_price": {"status": "AVAILABLE"}})
    assert not live.has_stored_price({"market_value_minor": None, "shared_price": None})
    source = inspect.getsource(api.football_live_price)
    assert source.index("has_stored_price") < source.index(".price(config")


# ---------------------------------------------------------------- API rows
def test_rows_are_unchanged_with_the_switches_off(monkeypatch):
    for name in ("TCG_FOOTBALL_CARDSIGHT_PICTURES_ENABLED", "TCG_FOOTBALL_CARDSIGHT_PRICES_ENABLED",
                 "TCG_FOOTBALL_CARDSIGHT_GRID_PICTURES_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TCG_CARDSIGHT_API_KEY", "k")
    row = record()
    live.decorate_view(row)
    assert row == record()


def test_rows_get_live_paths_and_grid_follows_its_switch(monkeypatch):
    monkeypatch.setenv("TCG_CARDSIGHT_API_KEY", "k")
    monkeypatch.setenv("TCG_FOOTBALL_CARDSIGHT_PICTURES_ENABLED", "true")
    monkeypatch.setenv("TCG_FOOTBALL_CARDSIGHT_PRICES_ENABLED", "true")
    monkeypatch.delenv("TCG_FOOTBALL_CARDSIGHT_GRID_PICTURES_ENABLED", raising=False)
    row = record()
    live.decorate_view(row)
    assert row["reference_image_path"] == live.PICTURE_ROUTE + "?key=" + row["key"]
    assert row["reference_image_detail_only"] is True
    assert row["football_live_price_path"] == live.PRICE_ROUTE + "?key=" + row["key"]
    monkeypatch.setenv("TCG_FOOTBALL_CARDSIGHT_GRID_PICTURES_ENABLED", "true")
    grid = record()
    live.decorate_view(grid)
    assert "reference_image_detail_only" not in grid
    own = record(reference_image_path="/api/v1/catalogue-browser/reference-image?x=1")
    live.decorate_view(own)
    assert own["reference_image_path"].endswith("x=1")   # the checklist's own picture stays first


def test_settings_cap_the_cache_lifetimes(monkeypatch):
    monkeypatch.setenv("TCG_FOOTBALL_CARDSIGHT_PICTURE_TTL_DAYS", "365")
    monkeypatch.setenv("TCG_FOOTBALL_CARDSIGHT_PRICE_TTL_HOURS", "100")
    monkeypatch.setenv("TCG_FOOTBALL_CARDSIGHT_PRICE_CURRENCY", "XYZ")
    loaded = live.LiveConfig.from_env()
    assert loaded.picture_ttl_seconds == 30 * 86400 and loaded.price_ttl_seconds == 24 * 3600
    assert loaded.price_currency == "" and loaded.pictures is False and loaded.prices is False
    cache = live.TTLCache(Clock())
    cache.put("k", 1, 10 * 86400, 10)
    assert cache._data["k"][0] <= Clock()() + live.MEMORY_TTL_SECONDS  # noqa: SLF001


# ---------------------------------------------------------------- what never happens
MODULES = ("football_cardsight_live.py", "football_cardsight_api.py")


def test_no_prefetch_crawl_or_bulk_path_exists():
    source = "\n".join((ROOT / "backend/app" / m).read_text() for m in MODULES)
    for forbidden in ("/v1/catalog/sets", "client.post(", "await client.post", "skip", "random",
                      "for release in", "for card in"):
        assert forbidden not in source, forbidden
    # The only CardSight paths asked: one release list, one card number, one picture, one price.
    paths = set(re.findall(r'"(/v1/[a-z/]+)', (ROOT / "backend/app/football_cardsight_live.py").read_text()))
    assert paths == {"/v1/catalog/releases", "/v1/catalog/cards", "/v1/images/cards/", "/v1/pricing/"}


def test_nothing_is_written_except_the_cache_functions():
    source = "\n".join((ROOT / "backend/app" / m).read_text() for m in MODULES)
    sql = re.findall(r'"(select [^"]+)"', source)
    assert sql and all("tcg_private.football_cardsight_cache_" in q or "from tcg.catalogue_product_profiles" in q
                       for q in sql), sql
    lowered = source.lower()
    for verb in ("insert into", "update tcg", "delete from", "put_verified_media", "object_storage", "write_text", "write_bytes"):
        assert verb not in lowered, verb


def test_never_reaches_prices_on_file_sort_coverage_evidence_settlement_or_listings():
    app_dir = ROOT / "backend/app"
    allowed = {"football_cardsight_live.py", "football_cardsight_api.py", "r2_first_service.py", "main.py",
               "owner_inventory.py", "football_checklist_api.py"}
    for path in app_dir.rglob("*.py"):
        if path.name in allowed:
            continue
        assert "football_cardsight" not in path.read_text(encoding="utf-8"), path.name
    # owner_inventory uses it only in the collection/item reference picture, never a listing picture.
    owner = (app_dir / "owner_inventory.py").read_text(encoding="utf-8")
    assert owner.count("football_cardsight") == 3   # the config read, the item picture (import + comment)
    # football_checklist_api uses it only inside the reference-picture fallback (a display route).
    checklist_api = (app_dir / "football_checklist_api.py").read_text(encoding="utf-8")
    start = checklist_api.index("async def cardsight_fallback(")
    body = checklist_api[start:checklist_api.index("\nasync def ", start + 1)]
    assert checklist_api.count("football_cardsight") == body.count("football_cardsight") == 2
    assert "football_cardsight" not in (app_dir / "stock_listing_image.py").read_text(encoding="utf-8")


def test_migration_keeps_the_terms_limits():
    sql = (ROOT / "database/migrations/20261220120000_football_cardsight_cache.sql").read_text()
    assert "force row level security" in sql
    assert "revoke all on tcg_private.football_cardsight_cache from public, anon, authenticated, service_role, tcg_api" in sql
    assert "interval '30 days'" in sql and "kind <> 'PRICE' or expires_at <= fetched_at + interval '1 day'" in sql
    assert "(v_group + 1) * 2 > v_subset_size" in sql            # never half or more of a subset
    assert "tcg.is_platform_admin()" in sql.split("function tcg_private.football_cardsight_cache_purge_all(p_confirm text)")[1].split("$function$;")[0]
    assert "source = 'CARDSIGHT'" in sql
    assert "create table if not exists" in sql and "create or replace function" in sql   # idempotent


def test_route_paths_match_the_module_constants():
    source = inspect.getsource(api)
    assert f'@router.get("{live.PICTURE_ROUTE}")' in source and f'@router.get("{live.PRICE_ROUTE}")' in source


def test_picture_route_switched_off_or_grid_off_answers_404_without_any_work(monkeypatch):
    from fastapi import HTTPException
    monkeypatch.setenv("TCG_CARDSIGHT_API_KEY", "k")
    monkeypatch.setenv("TCG_FOOTBALL_CARDSIGHT_PICTURES_ENABLED", "true")
    monkeypatch.delenv("TCG_FOOTBALL_CARDSIGHT_GRID_PICTURES_ENABLED", raising=False)
    with pytest.raises(HTTPException) as grid:
        run(api.football_live_picture(request=None, user=None, key="x:" + "a" * 64, size="grid"))
    assert grid.value.status_code == 404
    monkeypatch.delenv("TCG_FOOTBALL_CARDSIGHT_PICTURES_ENABLED")
    with pytest.raises(HTTPException) as off:
        run(api.football_live_picture(request=None, user=None, key="x:" + "a" * 64, size="detail"))
    assert off.value.status_code == 404
    monkeypatch.delenv("TCG_FOOTBALL_CARDSIGHT_PRICES_ENABLED", raising=False)
    assert run(api.football_live_price(request=None, user=None, key="x:" + "a" * 64)) == {"status": "NO_PRICE"}


def test_browser_shows_the_figure_only_and_tiles_follow_the_grid_switch():
    js = (ROOT / "backend/app/static/catalogue-browser.js").read_text(encoding="utf-8")
    block = js[js.index("footballLivePrice(content,row) {"):js.index("renderMarketDetails(content,row) {")]
    assert 'money(reply.price_minor)' in block
    for word in ("CardSight", "eBay", "checked", "Updated", "Date", "basis", "estimate"):
        assert word not in block, word
    assert 'row.reference_image_detail_only===true&&cls!=="dr-browse-detail-image"' in js


# The old football picture route falls back to CardSight when the checklist's own picture cannot
# be served (production 20 Dec 2026: 23 tile requests, 23 x 404, CardSight never asked, because a
# row that names a checklist picture kept that path).
def _fallback_setup(monkeypatch, *, pictures=True, grid=True, record=True):
    import asyncio as _asyncio
    from contextlib import asynccontextmanager
    from fastapi import Response
    from app import football_cardsight_api as api
    from app import football_checklist_api as fca
    from app import football_cardsight_live as live_mod

    calls = []

    async def no_copy(*_a, **_k):
        return None

    @asynccontextmanager
    async def connection(*_a, **_k):
        yield object()

    async def _record(_connection, key):
        return {"provider": live_mod.PROVIDER, "key": key} if record else None

    async def picture_for(_connection, rec, **_k):
        calls.append(rec["key"])
        return Response(b"jpeg", media_type="image/jpeg")

    monkeypatch.setattr(fca, "copy_picture", no_copy)
    monkeypatch.setattr(fca, "user_connection", connection)
    monkeypatch.setattr(api, "_record", _record)
    monkeypatch.setattr(api, "picture_for", picture_for)
    monkeypatch.setattr(live_mod.LiveConfig, "from_env", classmethod(
        lambda cls: cls(pictures=pictures, grid_pictures=pictures and grid, api_key="k")))

    class Req:
        class app:
            class state:
                db_pool = None

        class state:
            request_id = "r"

    class User:
        user_id = "u"

    def ask(size):
        from app import football_checklist as fc
        return _asyncio.run(fca.reference_picture_response(
            Req, User, provider=fc.PROVIDER, system_code=fc.SYSTEM_CODE, language=fc.LANGUAGE,
            key="x:" + "a" * 64, size=size))
    return ask, calls


def test_old_picture_route_falls_back_to_cardsight_for_tiles_and_details(monkeypatch):
    ask, calls = _fallback_setup(monkeypatch)
    assert ask("grid").body == b"jpeg" and ask("detail").body == b"jpeg"
    assert len(calls) == 2


def test_old_picture_route_fallback_obeys_the_switches(monkeypatch):
    import pytest
    ask, calls = _fallback_setup(monkeypatch, pictures=False)
    with pytest.raises(Exception) as caught:
        ask("detail")
    assert getattr(caught.value, "status_code", None) == 404 and calls == []
    ask, calls = _fallback_setup(monkeypatch, grid=False)
    with pytest.raises(Exception) as caught:
        ask("grid")
    assert getattr(caught.value, "status_code", None) == 404 and calls == []
    assert ask("detail").body == b"jpeg"


def test_old_picture_route_fallback_is_a_404_for_a_key_that_is_not_our_card(monkeypatch):
    import pytest
    ask, calls = _fallback_setup(monkeypatch, record=False)
    with pytest.raises(Exception) as caught:
        ask("detail")
    assert getattr(caught.value, "status_code", None) == 404 and calls == []


def test_a_page_of_tiles_waits_its_turn_instead_of_being_refused(monkeypatch):
    # Production 20 Dec 2026: 15 of 23 tile pictures answered 502 because the wait limit was 1.5 s.
    from app import football_cardsight_live as live_mod
    for name in ("TCG_FOOTBALL_CARDSIGHT_REQUESTS_PER_SECOND", "TCG_FOOTBALL_CARDSIGHT_MAX_PACING_WAIT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    config = live_mod.LiveConfig.from_env()
    # 24 tiles, about two calls each, all asked at once, must fit inside the wait.
    assert 48 / config.requests_per_second <= config.max_pacing_wait_seconds
    monkeypatch.setenv("TCG_FOOTBALL_CARDSIGHT_MAX_PACING_WAIT_SECONDS", "999")
    assert live_mod.LiveConfig.from_env().max_pacing_wait_seconds <= 40.0
