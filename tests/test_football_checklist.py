"""Football checklist loader (backend/app/football_checklist.py): parsing, politeness, staging, publishing.

Fixtures in tests/fixtures/football_checklist are small, hand-trimmed copies of the site's page
structure (a few rows). No test makes a network request: httpx.MockTransport serves them.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from app import allowed_sports, football_checklist as fc, r2_first_catalogue as codec
from app import r2_first_service, r2_first_sources

FIXTURES = Path(__file__).parent / "fixtures" / "football_checklist"
B = fc.BASE
BASE_URL = B + "/set-389815/2025-26-topps-premier-league-soccer-trading-card-checklist"
PARALLEL_URL = B + "/set-389816/2025-26-topps-premier-league-blue-rainbow-soccer-trading-card-checklist"
LINE_URL = B + "/sport-soccer/year-2025-26/index-topps-premier-league/trading-card-checklists-and-product-information"
DONRUSS_URL = B + "/sport-soccer/year-2025-26/index-donruss-road-to-world-cup/trading-card-checklists-and-product-information"
YEAR_URL = B + "/sport-soccer/year-2025-26/trading-card-checklists-and-product-information"
YEAR_2223_URL = B + "/sport-soccer/year-2022--23/trading-card-checklists-and-product-information"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def site(pages: dict[str, tuple[int, str]]):
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        assert request.headers["user-agent"] == fc.USER_AGENT
        status, body = pages.get(url, (404, "not found"))
        return httpx.Response(status, text=body)
    return handler, seen


def default_pages(**overrides) -> dict[str, tuple[int, str]]:
    pages = {
        fc.ROBOTS_URL: (200, fixture("robots.txt")),
        fc.SOCCER_INDEX_URL: (200, fixture("soccer_index.html")),
        YEAR_URL: (200, fixture("year_2025_26.html")),
        YEAR_2223_URL: (200, "<html></html>"),
        LINE_URL: (200, fixture("line_index.html")),
        DONRUSS_URL: (200, "<html>no subsets</html>"),
        BASE_URL: (200, fixture("set_base.html")),
        PARALLEL_URL: (200, fixture("set_parallel.html")),
    }
    pages.update(overrides)
    return pages


def run_crawl(pages, store=None, **kwargs):
    handler, seen = site(pages)
    clock = FakeClock()
    store = store or fc.MemoryStageStore()

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            fetcher = fc.PoliteFetcher(client, clock=clock, sleep=clock.sleep)
            return await fc.crawl(fetcher, store, **kwargs)
    return asyncio.run(go()), store, seen, clock


# --------------------------------------------------------------------------- parsing

def test_base_page_happy_path():
    page = fc.parse_set_page(fixture("set_base.html"), BASE_URL)
    assert (page.set_id, page.season, page.release_year) == (389815, "2025-26", 2025)
    assert (page.manufacturer, page.product_line, page.subset, page.parallel, page.league) == (
        "Topps", "Topps Premier League", "Base", "Base", "Premier League")
    first, rookie, variation = page.cards
    assert (first.card_number, first.athlete, first.team) == ("1", "Team Badge", "Arsenal")
    assert first.image_url == "https://stock-photos.gletech.com/Soccer/2025-26/389815/front_17436123.jpg"
    assert rookie.is_rookie and not rookie.is_autograph
    assert (variation.card_number, variation.athlete, variation.variation) == ("41", "Diego Maradona", "Player Variation")
    assert variation.team == "Legends & Icons" and variation.is_short_print and variation.image_url is None


def test_parallel_page_never_borrows_a_picture():
    page = fc.parse_set_page(fixture("set_parallel.html"), PARALLEL_URL)
    assert page.parallel == "Blue Rainbow" and len(page.cards) == 3
    # Card 1 shows the base card's picture, card 2 a picture of another card: neither is kept.
    assert [card.image_url for card in page.cards] == [None, None, None]
    assert {card.print_run for card in page.cards} == {150}


def test_autograph_subset_flags_and_serial():
    url = B + "/set-389849/2025-26-topps-premier-league-autographs-soccer-trading-card-checklist"
    (card,) = fc.parse_set_page(fixture("set_autograph.html"), url).cards
    assert card.is_autograph and not card.is_memorabilia and card.print_run == 25
    assert card.card_number == "PLA-BS" and card.athlete == "Bukayo Saka"


def test_malformed_page_fails_closed():
    with pytest.raises(fc.ParseError, match="declares 450"):
        fc.parse_set_page(fixture("set_short.html"), BASE_URL)
    with pytest.raises(fc.ParseError):
        fc.parse_set_page("<html><body>nothing here</body></html>", BASE_URL)
    with pytest.raises(fc.ParseError, match="another subset"):
        fc.parse_set_page(fixture("set_base.html"), B + "/set-1/elsewhere")


def test_non_football_sport_is_refused():
    with pytest.raises(fc.ParseError, match="Not a soccer"):
        fc.parse_set_page(fixture("set_baseball.html"), B + "/set-500001/2025-topps-series-1-baseball")


def test_challenge_page_is_detected_when_parsing():
    with pytest.raises(fc.CrawlBlocked):
        fc.parse_set_page(fixture("challenge.html"), BASE_URL)


def test_index_parsers_scope_seasons_and_makers():
    assert fc.parse_soccer_index(fixture("soccer_index.html")) == ["2022--23", "2025-26"]
    lines = fc.parse_year_page(fixture("year_2025_26.html"), "2025-26")
    assert [(line.slug, line.manufacturer) for line in lines] == [
        ("topps-premier-league", "Topps"), ("donruss-road-to-world-cup", "Panini")]
    refs = fc.parse_line_index(fixture("line_index.html"))
    assert [(ref.set_id, ref.declared_count) for ref in refs] == [(389815, 3), (389816, 3)]
    assert fc.normalise_season("2022--23") == ("2022-23", 2022)


def test_robots_rules():
    rules = fc.RobotsRules.parse(fixture("robots.txt"))
    assert rules.allowed(BASE_URL)
    assert not rules.allowed(B + "/?page=2")
    assert not rules.allowed(B + "/html/old_page.htm")
    assert rules.allowed(B + "/html/top_selling_trading_cards.html")
    own = fc.RobotsRules.parse("User-agent: *\nDisallow:\n\nUser-agent: DropRateCatalogueBot\nDisallow: /set-\n")
    assert not own.allowed(BASE_URL)


# --------------------------------------------------------------------------- crawl behaviour

def test_full_dry_run_crawl_is_polite_and_complete():
    report, store, seen, clock = run_crawl(default_pages())
    assert report.status == "COMPLETE", report.as_dict()
    assert seen[0] == fc.ROBOTS_URL
    assert (report.sets_staged, report.cards_staged, report.cards_with_picture) == (2, 6, 2)
    assert report.requests == len(seen)
    assert len(clock.sleeps) == len(seen) - 1
    assert all(pause >= fc.MIN_REQUEST_INTERVAL_SECONDS - 1e-9 for pause in clock.sleeps)
    assert store.runs[-1]["status"] == "COMPLETE"


def test_robots_disallow_is_respected():
    pages = default_pages(**{fc.ROBOTS_URL: (200, "User-agent: *\nDisallow: /set-\n")})
    report, store, seen, _ = run_crawl(pages)
    assert report.status == "FAILED" and "RobotsDisallowed" in report.stop_reason
    assert not any("/set-" in url for url in seen)
    assert store.sets == {}


def test_unreadable_robots_stops_the_run():
    report, _, seen, _ = run_crawl(default_pages(**{fc.ROBOTS_URL: (404, "")}))
    assert report.status == "FAILED" and seen == [fc.ROBOTS_URL]


@pytest.mark.parametrize("status", [403, 429, 503])
def test_block_status_stops_without_retry(status):
    report, store, seen, _ = run_crawl(default_pages(**{BASE_URL: (status, "blocked")}))
    assert report.status == "FAILED" and f"HTTP {status}" in report.stop_reason
    assert seen.count(BASE_URL) == 1 and PARALLEL_URL not in seen
    assert store.sets == {} and store.runs[-1]["status"] == "FAILED"


def test_challenge_page_stops_the_run():
    report, store, seen, _ = run_crawl(default_pages(**{BASE_URL: (200, fixture("challenge.html"))}))
    assert report.status == "FAILED" and "Challenge" in report.stop_reason
    assert PARALLEL_URL not in seen and store.sets == {}


def test_malformed_set_is_recorded_and_not_staged():
    report, store, _, _ = run_crawl(default_pages(**{BASE_URL: (200, fixture("set_short.html"))}))
    assert report.status == "INCOMPLETE" and report.sets_failed == 1
    assert set(store.sets) == {389816}


def test_rerun_is_idempotent_and_resumable():
    store = fc.MemoryStageStore()
    first, store, _, _ = run_crawl(default_pages(), store)
    second, store, seen, _ = run_crawl(default_pages(), store)
    assert first.sets_staged == 2
    assert second.sets_skipped_finished == 2 and second.sets_staged == 0
    assert BASE_URL not in seen and PARALLEL_URL not in seen
    # Staging the same content again changes nothing.
    page = fc.parse_set_page(fixture("set_base.html"), BASE_URL)
    from datetime import datetime, timezone
    assert asyncio.run(store.put_set(page, parser_revision=fc.PARSER_REVISION,
                                     fetched_at=datetime.now(timezone.utc))) == "UNCHANGED"


def test_writing_needs_the_flag(monkeypatch):
    monkeypatch.delenv(fc.LOAD_FLAG, raising=False)
    with pytest.raises(PermissionError):
        run_crawl(default_pages(), dry_run=False)


def test_only_the_one_host_is_fetched():
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
            fetcher = fc.PoliteFetcher(client)
            fetcher.robots = fc.RobotsRules(())
            await fetcher.page("https://stock-photos.gletech.com/Soccer/2025-26/1/front_1.jpg", 100)
    with pytest.raises(fc.RobotsDisallowed):
        asyncio.run(go())
    with pytest.raises(ValueError):
        fc.PoliteFetcher(None, interval=1.0)


def test_oversized_response_is_refused():
    report, store, _, _ = run_crawl(default_pages(**{BASE_URL: (200, "x" * (fc.MAX_SET_PAGE_BYTES + 1))}))
    assert report.sets_failed == 1 and 389815 not in store.sets


# --------------------------------------------------------------------------- catalogue records

def _pages():
    return [fc.parse_set_page(fixture("set_base.html"), BASE_URL).to_json(),
            fc.parse_set_page(fixture("set_parallel.html"), PARALLEL_URL).to_json()]


def test_records_pass_the_catalogue_codec_and_view_prefills_identity():
    records = fc.records_from_pages(_pages())
    assert len({r["provider_id"] for r in records}) == 6
    bundle = codec.prepare_catalogue(records, provider=fc.PROVIDER, system_code=fc.SYSTEM_CODE,
                                     language=fc.LANGUAGE, source_url=fc.SOCCER_INDEX_URL,
                                     source_revision="test", permission_ref=fc.PERMISSION_REF)
    assert bundle is not None
    parallel = next(r for r in records if r["provider_id"] == "sportscardchecklist:17436484")
    view = r2_first_service._view({**parallel, "key": codec.stable_key(
        fc.PROVIDER, fc.SYSTEM_CODE, fc.LANGUAGE, parallel["provider_id"])}, "0" * 64)
    card = view["sports_card"]
    assert card["sport"] == "Football" and card["parallel"] == "Blue Rainbow" and card["print_run"] == 150
    assert card["set_name"] == "Topps Premier League" and card["season"] == "2025-26"
    assert card["subject_name"] == "David Raya" and card["manufacturer"] == "Topps"
    assert view["image_url"] is None and "image_source_url" not in view["details"]
    assert view["source_attribution"]["label"] == "Sports Card Checklist"
    assert view["browse_group"] == "TOPPS"


def test_variation_is_its_own_printing():
    records = fc.records_from_pages(_pages())
    variation = next(r for r in records if r["provider_id"] == "sportscardchecklist:17436125")
    assert variation["details"]["parallel"] == "Base (Player Variation)"


def test_picture_source_is_exact_card_only():
    records = {r["provider_id"]: r for r in fc.records_from_pages(_pages())}
    base = records["sportscardchecklist:17436124"]
    assert fc.picture_source_for(base) == "https://stock-photos.gletech.com/Soccer/2025-26/389815/front_17436124.jpg"
    assert fc.picture_source_for(records["sportscardchecklist:17436484"]) is None
    forged = {**base, "details": {**base["details"],
              "image_source_url": "https://stock-photos.gletech.com/Soccer/2025-26/389815/front_17436123.jpg"}}
    assert fc.picture_source_for(forged) is None
    assert fc.picture_source_for({**base, "provider": "cardcollectorcapital"}) is None


def test_football_publication_is_allowed_and_registered(monkeypatch):
    monkeypatch.delenv("TCG_ALLOWED_SPORTS", raising=False)
    publication = {"provider": fc.PROVIDER, "system_code": "SPORTS_CARDS"}
    assert allowed_sports.publication_allowed(publication)
    monkeypatch.setenv("TCG_ALLOWED_SPORTS", "Baseball")
    assert not allowed_sports.publication_allowed(publication)
    descriptor = r2_first_sources.source_descriptor(fc.PROVIDER)
    assert descriptor.download_url is None and descriptor.permission_status == "METADATA_ACCESS_DOCUMENTED"


def test_publish_needs_the_flag_and_respects_the_row_bound(monkeypatch):
    monkeypatch.delenv(fc.LOAD_FLAG, raising=False)
    with pytest.raises(PermissionError):
        asyncio.run(fc.publish_staged(None, "00000000-0000-0000-0000-000000000001", store=fc.MemoryStageStore()))
    monkeypatch.setenv(fc.LOAD_FLAG, "true")
    assert asyncio.run(fc.publish_staged(None, "00000000-0000-0000-0000-000000000001",
                                         store=fc.MemoryStageStore())) == {"status": "NOTHING_STAGED"}
    monkeypatch.setattr(codec, "MAX_ROWS", 2)
    store = fc.MemoryStageStore()
    store.sets = {p["set_id"]: {"page": p, "parser_revision": fc.PARSER_REVISION, "content_sha256": "x"}
                  for p in _pages()}
    with pytest.raises(ValueError, match="exceed the catalogue bound"):
        asyncio.run(fc.publish_staged(None, "00000000-0000-0000-0000-000000000001", store=store))
