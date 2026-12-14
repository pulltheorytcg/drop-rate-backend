"""Football checklist loader (football_checklist.py, football_checklist_api.py).

Fixtures in tests/fixtures/football_checklist are small, hand-trimmed copies of the site's page
structure (a few rows). No test makes a network request: httpx.MockTransport serves them.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path

import httpx
import pytest

from app import allowed_sports, football_checklist as fc, football_checklist_api as fca
from app import r2_first_catalogue as codec, r2_first_service, r2_first_sources

FIXTURES = Path(__file__).parent / "fixtures" / "football_checklist"
B = fc.BASE
BASE_URL = B + "/set-389815/2025-26-topps-premier-league-soccer-trading-card-checklist"
PARALLEL_URL = B + "/set-389816/2025-26-topps-premier-league-blue-rainbow-soccer-trading-card-checklist"
LINE_URL = B + "/sport-soccer/year-2025-26/index-topps-premier-league/trading-card-checklists-and-product-information"
DONRUSS_URL = B + "/sport-soccer/year-2025-26/index-donruss-road-to-world-cup/trading-card-checklists-and-product-information"
YEAR_URL = B + "/sport-soccer/year-2025-26/trading-card-checklists-and-product-information"
YEAR_2223_URL = B + "/sport-soccer/year-2022--23/trading-card-checklists-and-product-information"
ACTOR = "00000000-0000-0000-0000-000000000001"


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
        DONRUSS_URL: (200, fixture("line_index_donruss.html")),
        BASE_URL: (200, fixture("set_base.html")),
        PARALLEL_URL: (200, fixture("set_parallel.html")),
        DONRUSS_SET_URL: (200, fixture("set_donruss.html")),
    }
    pages.update(overrides)
    return pages


DONRUSS_SET_URL = B + "/set-391000/2025-26-donruss-road-to-world-cup-soccer-trading-card-checklist"


def run_crawl(pages, store=None, max_requests=None, **kwargs):
    handler, seen = site(pages)
    clock = FakeClock()
    store = store or fc.MemoryStageStore()

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            fetcher = fc.PoliteFetcher(client, clock=clock, sleep=clock.sleep, max_requests=max_requests)
            return await fc.crawl(fetcher, store, **kwargs)
    return asyncio.run(go()), store, seen, clock


def page(set_id, subset, cards, serial=None):
    """A parsed subset page built directly (classification tests)."""
    return fc.SetPage(set_id=set_id, season="2025-26", release_year=2025, manufacturer="Topps",
                      line_slug="topps-x", product_line="Topps X", subset=subset,
                      parallel="Base" if subset == "Base" else subset, league=None,
                      source_url=f"{B}/set-{set_id}/x", declared_count=len(cards),
                      cards=[fc.ChecklistCard(checklist_id=set_id * 100 + i, card_number=n, athlete=a,
                                              team=None, variation=None, print_run=serial,
                                              is_autograph=False, is_memorabilia=False, is_rookie=False,
                                              is_short_print=False, image_url=None)
                             for i, (n, a) in enumerate(cards)])


# --------------------------------------------------------------------------- parsing

def test_base_page_happy_path():
    parsed = fc.parse_set_page(fixture("set_base.html"), BASE_URL)
    assert (parsed.set_id, parsed.season, parsed.release_year) == (389815, "2025-26", 2025)
    assert (parsed.manufacturer, parsed.product_line, parsed.subset, parsed.parallel, parsed.league) == (
        "Topps", "Topps Premier League", "Base", "Base", "Premier League")
    first, rookie, variation = parsed.cards
    assert (first.card_number, first.athlete, first.team) == ("1", "Team Badge", "Arsenal")
    assert first.image_url == "https://stock-photos.gletech.com/Soccer/2025-26/389815/front_17436123.jpg"
    assert rookie.is_rookie and not rookie.is_autograph
    assert (variation.card_number, variation.athlete, variation.variation) == ("41", "Diego Maradona", "Player Variation")
    assert variation.team == "Legends & Icons" and variation.is_short_print and variation.image_url is None


def test_parallel_page_never_borrows_a_picture():
    parsed = fc.parse_set_page(fixture("set_parallel.html"), PARALLEL_URL)
    assert parsed.parallel == "Blue Rainbow" and len(parsed.cards) == 2
    # Card 1 shows the base card's picture, card 2 a picture of another card: neither is kept.
    assert [card.image_url for card in parsed.cards] == [None, None]
    assert {card.print_run for card in parsed.cards} == {150}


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
    assert [(ref.set_id, ref.declared_count) for ref in refs] == [(389815, 3), (389816, 2)]
    assert fc.normalise_season("2022--23") == ("2022-23", 2022)


def test_robots_rules():
    rules = fc.RobotsRules.parse(fixture("robots.txt"))
    assert rules.allowed(BASE_URL)
    assert not rules.allowed(B + "/?page=2")
    assert not rules.allowed(B + "/html/old_page.htm")
    assert rules.allowed(B + "/html/top_selling_trading_cards.html")
    own = fc.RobotsRules.parse("User-agent: *\nDisallow:\n\nUser-agent: DropRateCatalogueBot\nDisallow: /set-\n")
    assert not own.allowed(BASE_URL)


# --------------------------------------------------------------------------- base / insert / parallel

def test_parallel_is_attached_to_its_own_line_subset():
    base = fc.parse_set_page(fixture("set_base.html"), BASE_URL)
    parallel = fc.parse_set_page(fixture("set_parallel.html"), PARALLEL_URL)
    own, parallels = fc.classify_line([parallel, base])
    assert [p.set_id for p in own] == [389815]
    assert parallels == [{"set_id": 389816, "parent_set_id": 389815, "name": "Blue Rainbow", "print_run": 150,
                          "source_url": PARALLEL_URL, "card_count": 2, "numbers": ["1", "2"]}]


def test_insert_parallel_links_to_the_insert_not_the_base():
    base = page(1, "Base", [("1", "A"), ("2", "B")])
    autos = page(2, "Autographs", [("PA-1", "A"), ("PA-2", "B")])
    auto_gold = page(3, "Autographs Gold", [("PA-1", "A")], serial=10)
    blue = page(4, "Blue", [("1", "A"), ("2", "B")])
    own, parallels = fc.classify_line([auto_gold, blue, autos, base])
    assert [p.set_id for p in own] == [1, 2]
    by_id = {p["set_id"]: p for p in parallels}
    assert by_id[3]["parent_set_id"] == 2 and by_id[3]["name"] == "Gold" and by_id[3]["numbers"] == ["PA-1"]
    assert by_id[4]["parent_set_id"] == 1 and by_id[4]["numbers"] is None and by_id[4]["print_run"] is None


def test_ambiguous_or_unproven_pages_stay_their_own_subset():
    base = page(1, "Base", [("1", "A"), ("2", "B")])
    # Same players and numbers, but no colour/finish name and no serials: not proven a parallel.
    headliners = page(2, "Headliners", [("1", "A")])
    # Colour name, but a player the base does not have: not a parallel.
    stranger = page(3, "Gold", [("1", "Z")])
    # Two equally good parents ("Chrome" and "Chrome" twin with the same name length): ambiguous.
    chrome_a = page(4, "Chrome", [("C1", "A")])
    chrome_b = page(5, "Chrome", [("C1", "A")])
    chrome_red = page(6, "Chrome Red", [("C1", "A")])
    own, parallels = fc.classify_line([base, headliners, stranger, chrome_a, chrome_b, chrome_red])
    linked = {p["set_id"] for p in parallels}
    assert linked.isdisjoint({2, 3, 6})
    assert {2, 3, 6} <= {p.set_id for p in own}


# --------------------------------------------------------------------------- crawl behaviour

def test_full_dry_run_crawl_is_polite_newest_first_and_complete():
    report, store, seen, clock = run_crawl(default_pages())
    assert report.status == "COMPLETE", report.as_dict()
    assert seen[0] == fc.ROBOTS_URL
    assert seen.index(YEAR_URL) < seen.index(YEAR_2223_URL)  # newest season first
    assert report.rows_staged == 4 and report.parallels_linked == 1  # 3 base + 1 Donruss; Blue Rainbow is a list
    line = store.lines[("2025-26", "topps-premier-league")]["line"]
    assert [s["set_id"] for s in line["subsets"]] == [389815] and line["parallels"][0]["name"] == "Blue Rainbow"
    assert store.seasons["2025-26"]["status"] == "COMPLETE"
    assert store.seasons["2022-23"]["status"] == "STAGING"  # no lines listed: never "complete"
    assert report.requests == len(seen)
    assert all(pause >= fc.MIN_REQUEST_INTERVAL_SECONDS - 1e-9 for pause in clock.sleeps)
    assert store.runs[-1]["status"] == "COMPLETE"


def test_robots_disallow_is_respected():
    pages = default_pages(**{fc.ROBOTS_URL: (200, "User-agent: *\nDisallow: /set-\n")})
    report, store, seen, _ = run_crawl(pages)
    assert report.status == "FAILED" and "RobotsDisallowed" in report.stop_reason and report.blocked
    assert not any("/set-" in url for url in seen)
    assert store.lines == {}


def test_unreadable_robots_stops_the_run():
    report, _, seen, _ = run_crawl(default_pages(**{fc.ROBOTS_URL: (404, "")}))
    assert report.status == "FAILED" and seen == [fc.ROBOTS_URL]


@pytest.mark.parametrize("status", [403, 429, 503])
def test_block_status_stops_without_retry(status):
    report, store, seen, _ = run_crawl(default_pages(**{BASE_URL: (status, "blocked")}))
    assert report.status == "FAILED" and f"HTTP {status}" in report.stop_reason and report.blocked
    assert seen.count(BASE_URL) == 1 and PARALLEL_URL not in seen
    assert store.lines == {} and store.runs[-1]["report"]["blocked"] is True


def test_challenge_page_stops_the_run():
    report, store, seen, _ = run_crawl(default_pages(**{BASE_URL: (200, fixture("challenge.html"))}))
    assert report.status == "FAILED" and "Challenge" in report.stop_reason
    assert PARALLEL_URL not in seen and store.lines == {}


def test_malformed_base_page_keeps_the_season_unpublishable():
    report, store, _, _ = run_crawl(default_pages(**{BASE_URL: (200, fixture("set_short.html"))}))
    assert report.status == "INCOMPLETE" and report.sets_failed == 1
    line = store.lines[("2025-26", "topps-premier-league")]["line"]
    assert line["failed_sets"] == [389815] and line["parallels"] == []
    assert store.seasons["2025-26"]["status"] == "STAGING"


def test_rerun_is_idempotent_and_resumable():
    first, store, _, _ = run_crawl(default_pages())
    store.seasons["2025-26"]["status"] = "STAGING"  # force the season to be walked again
    second, store, seen, _ = run_crawl(default_pages(), store)
    assert first.lines_staged == 2
    assert second.lines_skipped == 2 and second.lines_staged == 0
    assert BASE_URL not in seen and PARALLEL_URL not in seen


def test_published_season_is_rechecked_at_most_weekly():
    _, store, _, _ = run_crawl(default_pages())
    store.seasons["2025-26"].update(status="PUBLISHED", checked_at=datetime.now(timezone.utc))
    _, store, seen, _ = run_crawl(default_pages(), store)
    assert YEAR_URL not in seen
    store.seasons["2025-26"]["checked_at"] = datetime.now(timezone.utc) - timedelta(days=8)
    report, store, seen, _ = run_crawl(default_pages(), store)
    assert YEAR_URL in seen and LINE_URL in seen and BASE_URL not in seen  # same sets: not re-read
    assert store.seasons["2025-26"]["status"] == "PUBLISHED"


def test_request_budget_never_leaves_half_a_line():
    report, store, seen, _ = run_crawl(default_pages(), max_requests=5)
    assert report.stop_reason == "DAILY_REQUEST_CEILING" and report.requests <= 5
    assert store.lines == {} and BASE_URL not in seen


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
    assert report.sets_failed == 1


# --------------------------------------------------------------------------- catalogue records

def _staged_lines():
    _, store, _, _ = run_crawl(default_pages())
    return [v["line"] for v in store.lines.values()], store


def test_records_are_base_and_insert_only_and_view_prefills_identity():
    lines, _ = _staged_lines()
    records = fc.records_from_lines(lines)
    assert {r["provider_id"] for r in records} == {
        "sportscardchecklist:17436123", "sportscardchecklist:17436124", "sportscardchecklist:17436125",
        "sportscardchecklist:18000001"}
    codec.prepare_catalogue(records, provider=fc.PROVIDER, system_code=fc.SYSTEM_CODE, language=fc.LANGUAGE,
                            source_url=fc.SOCCER_INDEX_URL, source_revision="test",
                            permission_ref=fc.PERMISSION_REF)
    raya = next(r for r in records if r["provider_id"] == "sportscardchecklist:17436124")
    key = codec.stable_key(fc.PROVIDER, fc.SYSTEM_CODE, fc.LANGUAGE, raya["provider_id"])
    view = r2_first_service._view({**raya, "key": key}, "0" * 64)
    card = view["sports_card"]
    assert card["sport"] == "Football" and card["parallel"] == "Base" and card["print_run"] is None
    assert card["set_name"] == "Topps Premier League" and card["season"] == "2025-26"
    assert view["image_url"] is None and "image_source_url" not in view["details"]
    assert view["reference_image_path"].startswith("/api/v1/catalogue-browser/reference-image?")
    assert "reference_kind=r2" in view["reference_image_path"] and key[2:] in view["reference_image_path"]
    assert view["football_parallels_path"] == "/api/v1/catalogue-browser/football-parallels?key=" + key
    maradona = next(r for r in records if r["provider_id"] == "sportscardchecklist:17436125")
    assert r2_first_service._view({**maradona, "key": "x:" + "1" * 64}, "0" * 64)["sports_card"]["parallel"] == "Player Variation"


def test_parallels_offered_only_where_they_exist_for_the_card():
    parallels = [{"name": "Blue Rainbow", "print_run": 150, "source_url": PARALLEL_URL, "numbers": ["1", "2"]},
                 {"name": "Foilfractor", "print_run": None, "source_url": BASE_URL, "numbers": None}]
    assert [p["name"] for p in fca.parallels_for_card(parallels, "2")] == ["Blue Rainbow", "Foilfractor"]
    assert [p["name"] for p in fca.parallels_for_card(parallels, "41")] == ["Foilfractor"]


def test_publication_plan_newest_first_inside_limits():
    lines = {"2025-26": [{"subsets": []}], "2024-25": [], "2023-24": []}
    one = fc.records_from_lines(_staged_lines()[0])
    by_season = {"2025-26": _staged_lines()[0], "2024-25": _staged_lines()[0], "2023-24": _staged_lines()[0]}
    included, held, records = fc.plan_publication(by_season, row_limit=len(one) * 2, byte_limit=10 ** 9)
    assert included == ["2025-26", "2024-25"] and held == ["2023-24"] and len(records) == len(one) * 2
    included, held, _ = fc.plan_publication(by_season, row_limit=10 ** 6, byte_limit=1)
    assert included == [] and held == ["2025-26", "2024-25", "2023-24"]
    assert lines  # keeps flake8 quiet about the shape example


def test_picture_source_is_exact_card_only():
    records = {r["provider_id"]: r for r in fc.records_from_lines(_staged_lines()[0])}
    base = records["sportscardchecklist:17436124"]
    assert fc.picture_source_for(base) == "https://stock-photos.gletech.com/Soccer/2025-26/389815/front_17436124.jpg"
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


def test_publish_needs_the_flag(monkeypatch):
    monkeypatch.delenv(fc.LOAD_FLAG, raising=False)
    with pytest.raises(PermissionError):
        asyncio.run(fc.publish_staged(None, ACTOR, store=fc.MemoryStageStore()))
    monkeypatch.setenv(fc.LOAD_FLAG, "true")
    assert asyncio.run(fc.publish_staged(None, ACTOR, store=fc.MemoryStageStore())) == {"status": "NOTHING_READY"}


# --------------------------------------------------------------------------- background job

class JobConn:
    def __init__(self, *, migration=True, used=0, blocked=False, lock=True):
        self.migration, self.used, self.blocked, self.lock = migration, used, blocked, lock
        self.unlocked = False

    async def fetchval(self, sql, *args):
        if "to_regprocedure" in sql:
            return self.migration
        if "pg_try_advisory_lock" in sql:
            return self.lock
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        return {"used": self.used, "blocked": self.blocked}

    async def execute(self, sql, *args):
        self.unlocked = "unlock" in sql


@pytest.fixture
def job(monkeypatch):
    from app import job_database
    monkeypatch.setenv(fc.LOAD_FLAG, "true")
    monkeypatch.delenv("DROP_RATE_CATALOGUE_BULK_HOLD", raising=False)
    conn = JobConn()

    @asynccontextmanager
    async def connection(*_args, **_kwargs):
        yield conn
    monkeypatch.setattr(fc, "_admin_connection", connection)
    monkeypatch.setattr(job_database, "lock_session", connection)
    published = []

    async def publish(pool, actor, *, store):
        published.append(sorted(s for s, v in store.seasons.items() if v["status"] == "COMPLETE"))
        return {"status": "PUBLISHED"}

    def run(pages=None, store=None):
        handler, seen = site(pages or default_pages())
        store = store or fc.MemoryStageStore()
        clock = FakeClock()

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await fc.run_job_once(object(), ACTOR, client=client, store=store,
                                             sleep=clock.sleep, publish=publish)
        return asyncio.run(go()), store, seen
    return conn, run, published, monkeypatch


def test_job_does_nothing_when_flag_off_or_migration_missing(job):
    conn, run, published, monkeypatch = job
    monkeypatch.delenv(fc.LOAD_FLAG)
    result, _, seen = run()
    assert result == {"status": "DISABLED"} and seen == []
    monkeypatch.setenv(fc.LOAD_FLAG, "true")
    conn.migration = False
    result, _, seen = run()
    assert result == {"status": "MIGRATION_MISSING"} and seen == []


def test_job_honours_bulk_hold(job):
    _, run, _, monkeypatch = job
    monkeypatch.setenv("DROP_RATE_CATALOGUE_BULK_HOLD", "true")
    result, _, seen = run()
    assert result == {"status": "BULK_HOLD"} and seen == []


def test_job_daily_ceiling(job, monkeypatch):
    conn, run, published, _ = job
    monkeypatch.setenv(fc.DAILY_REQUESTS_ENV, "100")
    conn.used = 95
    result, store, seen = run()
    assert len(seen) <= 5 and result["crawl"]["stop_reason"] == "DAILY_REQUEST_CEILING"
    conn.used = 100
    result, _, seen = run()
    assert seen == [] and result["crawl"] == {"status": "DAILY_REQUEST_CEILING"}


def test_job_block_stops_for_the_day(job):
    conn, run, published, _ = job
    result, store, _ = run(default_pages(**{BASE_URL: (429, "slow down")}))
    assert result["crawl"]["blocked"] is True and "HTTP 429" in result["crawl"]["stop_reason"]
    assert store.runs[-1]["report"]["blocked"] is True and published == []
    conn.blocked = True  # what TODAY_SQL reads back from that receipt
    result, _, seen = run()
    assert result["status"] == "STOPPED_FOR_TODAY" and seen == []


def test_job_never_runs_twice_at_once(job):
    conn, run, _, _ = job
    conn.lock = False
    result, _, seen = run()
    assert result == {"status": "ALREADY_RUNNING"} and seen == []


def test_job_publishes_only_complete_seasons(job):
    conn, run, published, _ = job
    result, store, _ = run(default_pages(**{BASE_URL: (200, fixture("set_short.html"))}))
    assert published == [] and store.seasons["2025-26"]["status"] == "STAGING"
    assert conn.unlocked
    result, store, _ = run()
    assert published == [["2025-26"]] and result["published"] == {"status": "PUBLISHED"}


# --------------------------------------------------------------------------- on-demand pictures

PICTURE = "https://stock-photos.gletech.com/Soccer/2025-26/389815/front_17436124.jpg"
KEY = "x:" + "a" * 64


def _jpeg() -> bytes:
    from PIL import Image
    buffer = io.BytesIO()
    Image.new("RGB", (400, 560), (20, 90, 160)).save(buffer, "JPEG")
    return buffer.getvalue()


class PictureConn:
    def __init__(self, mirror=None):
        self.mirror = mirror
        self.records = []
        self.links = []

    async def fetchval(self, sql, *args):
        if "picture_source" in sql:
            return PICTURE if args == (389815, 17436124) else None
        if "picture_get" in sql:
            return self.mirror
        if "picture_record" in sql:
            self.records.append(args)
            return "VERIFIED" if args[3] else "RETRY"
        if "link_reference" in sql:
            self.links.append(args)
            return True
        raise AssertionError(sql)


class FakeStorage:
    def __init__(self):
        self.objects = {}

    def put_verified_media(self, data):
        import hashlib
        digest = hashlib.sha256(data).hexdigest()
        key = f"drop-rate/private-media/{digest}.webp"
        self.objects[key] = data
        return {"key": key, "sha256": digest, "size_bytes": len(data), "verified": True}

    def read_verified_media(self, key, *, expected_sha256, expected_size):
        return self.objects[key]


@pytest.fixture
def picture(monkeypatch):
    conn = PictureConn()

    @asynccontextmanager
    async def connection(*_args, **_kwargs):
        yield conn

    async def resolve(_connection, key):
        if key != KEY:
            return None
        return {"provider": fc.PROVIDER, "system_code": fc.SYSTEM_CODE, "set_id": "scc-389815",
                "provider_id": "sportscardchecklist:17436124", "card_number": "2",
                "sports_card": {"subject_name": "David Raya", "card_number": "2"}}
    monkeypatch.setattr(fca, "user_connection", connection)
    monkeypatch.setattr(fca, "_resolve", resolve)
    return conn


def test_picture_copied_once_on_open_then_served_from_our_copy(picture):
    from app.recognition_images import ReferenceImagePayload
    storage, calls = FakeStorage(), []

    async def fetch(url, **_):
        calls.append(url)
        return ReferenceImagePayload("image/jpeg", _jpeg())
    data = asyncio.run(fca.copy_picture(None, ACTOR, "r", KEY, storage=storage, fetch_image=fetch))
    assert data and calls == [PICTURE] and len(storage.objects) == 1
    (_set, _card, url, object_key, sha, size, error) = picture.records[0]
    assert url == PICTURE and object_key in storage.objects and error is None
    picture.mirror = {"status": "VERIFIED", "source_url": PICTURE, "object_key": object_key,
                      "content_sha256": sha, "size_bytes": size}
    again = asyncio.run(fca.copy_picture(None, ACTOR, "r", KEY, storage=storage, fetch_image=fetch))
    assert again == data and calls == [PICTURE]  # served from our copy, not fetched again


def test_grid_tiles_never_fetch(picture):
    calls = []

    async def fetch(url, **_):
        calls.append(url)
    assert asyncio.run(fca.copy_picture(None, ACTOR, "r", KEY, fetch=False, storage=FakeStorage(),
                                        fetch_image=fetch)) is None
    assert calls == [] and picture.records == []


def test_blocked_picture_fetch_shows_no_picture_state(picture, monkeypatch):
    async def blocked(url, **_):
        return None
    assert asyncio.run(fca.copy_picture(None, ACTOR, "r", KEY, storage=FakeStorage(), fetch_image=blocked)) is None
    assert picture.records[0][3] is None and picture.records[0][6] == "SOURCE_UNAVAILABLE"
    picture.mirror = {"status": "RETRY", "source_url": PICTURE,
                      "next_retry_at": (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()}
    calls = []

    async def fetch(url, **_):
        calls.append(url)
    assert asyncio.run(fca.copy_picture(None, ACTOR, "r", KEY, storage=FakeStorage(), fetch_image=fetch)) is None
    assert calls == []  # waits for the retry time; no hammering

    class Req:
        class app:
            class state:
                db_pool = None

        class state:
            request_id = "r"

    async def no_copy(*_a, **_k):
        return None
    monkeypatch.setattr(fca, "copy_picture", no_copy)

    class User:
        user_id = ACTOR
    with pytest.raises(Exception) as caught:
        asyncio.run(fca.reference_picture_response(Req, User, provider=fc.PROVIDER, system_code=fc.SYSTEM_CODE,
                                                   language=fc.LANGUAGE, key=KEY, size="detail"))
    assert getattr(caught.value, "status_code", None) == 404


def test_seller_add_links_reference_and_copies_one_picture(picture, monkeypatch):
    copied = []

    async def copy(pool, user_id, request_id, key, **_):
        copied.append(key)
    monkeypatch.setattr(fca, "copy_picture", copy)
    catalogue_id = "11111111-1111-1111-1111-111111111111"
    assert asyncio.run(fca.after_seller_add(None, ACTOR, "r", catalogue_id=catalogue_id, reference_key=KEY,
                                            sports_card={"subject_name": "David Raya", "card_number": "2"}))
    assert copied == [KEY] and picture.links[0][1] == KEY
    # A different card than the reference picked: nothing linked, nothing copied.
    assert not asyncio.run(fca.after_seller_add(None, ACTOR, "r", catalogue_id=catalogue_id, reference_key=KEY,
                                                sports_card={"subject_name": "Someone Else", "card_number": "2"}))
    assert copied == [KEY]


def test_intake_request_accepts_reference_key_only_for_new_sports_cards():
    from app.owner_collectibles import CollectibleIntakeRequest
    base = {"category": "FIGURES", "reference_key": KEY, "acquisition_cost_minor": None,
            "new_catalogue": {"product_type": "FIGURE", "game": "Figures", "name": "X", "set_name": "Y",
                              "figure_details": {"manufacturer": "Funko", "franchise": "F", "character": "C",
                                                 "product_line": "Pop!", "edition": "Standard"}}}
    with pytest.raises(Exception):
        CollectibleIntakeRequest.model_validate(base)
