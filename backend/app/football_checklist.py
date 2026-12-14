"""Football (soccer) card checklists from Sports Card Checklist, into the R2-first catalogue.

Owner decision 14 Dec 2026: collect the football card library from an online card database,
www.sportscardchecklist.com. Scope: Soccer only, seasons 2018 onwards, Topps and Panini lines
(Donruss is a Panini brand).

How it works
------------
1. **Crawl** (``crawl``): soccer index -> year pages -> line indexes -> one page per subset
   (``/set-<id>/<slug>``), which lists every card of that subset or parallel. Each subset page
   is parsed in full and checked against the card count the page itself declares; anything that
   does not add up fails closed and that set is not stored.
2. **Stage** (``PgStageStore``): one row per subset page in ``tcg_private.football_checklist_sets``
   (migration 20261215100000), written only through SECURITY DEFINER functions. A set already
   staged with the same parser revision is skipped on the next run (resumable); re-staging the
   same content is a no-op (idempotent). Every run leaves a receipt in ``tcg.reference_sync_runs``.
3. **Publish** (``publish_staged``): the staged rows become one R2-first catalogue partition
   (provider ``sportscardchecklist``, ``SPORTS_CARDS``, English), uploaded and read back through
   the same codec and compare-and-swap pointer as every other R2-first source. That partition is
   what catalogue search/browse, add-by-reference and the scanner's reference lookup read today.

Politeness and safety: a plain, named user agent (no browser disguise, no personal details);
robots.txt is fetched and obeyed on every run; at most one request per 2.5 seconds; bounded
response sizes; no redirects followed; any 403/429/503, block or challenge page stops the whole
run at once and is never retried around. Dry run by default; writing needs
``TCG_FOOTBALL_CHECKLIST_LOAD_ENABLED=true`` as well as the script's explicit ``--write``.

Pictures: a card's front picture URL is kept only when the page shows a picture of that exact
card (same subset id and same checklist id in the picture path). A parallel never inherits the
base card's picture (CLAUDE.md section 9). No picture is downloaded here.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import html
import json
import logging
import os
import re
import time
from typing import Awaitable, Callable, Iterable
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)

PROVIDER = "sportscardchecklist"
PROVIDER_NAME = "Sports Card Checklist"
SYSTEM_CODE = "SPORTS_CARDS"
LANGUAGE = "English"
SPORT = "Football"
HOST = "www.sportscardchecklist.com"
BASE = "https://" + HOST
ROBOTS_URL = BASE + "/robots.txt"
SOCCER_INDEX_URL = BASE + "/sport-soccer/vintage-and-new-release-trading-card-checklists"
PERMISSION_REF = ROBOTS_URL
PICTURE_HOST = "stock-photos.gletech.com"
# Bump whenever parsing changes: staged sets from an older revision are re-read on the next run.
PARSER_REVISION = "scc-soccer-v1"
USER_AGENT = "DropRateCatalogueBot/1.0 (+https://app.droprate.co.uk; football checklist metadata)"
MIN_REQUEST_INTERVAL_SECONDS = 2.5
MIN_SEASON_YEAR = 2018
MAX_INDEX_BYTES = 1_500_000
MAX_SET_PAGE_BYTES = 8_000_000
MAX_ROBOTS_BYTES = 64_000
MAX_CARDS_PER_SET = 5_000
REQUEST_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
REFERENCE_SCOPE = "CHECKLIST_REFERENCE_PHYSICAL_COPY_UNVERIFIED"
LOAD_FLAG = "TCG_FOOTBALL_CHECKLIST_LOAD_ENABLED"

MANUFACTURER_BY_PREFIX = (("topps-", "Topps"), ("panini-", "Panini"), ("donruss-", "Panini"))
LEAGUES = (("premier league", "Premier League"), ("uefa", "UEFA Club Competitions"),
           ("champions league", "UEFA Club Competitions"), ("la liga", "La Liga"),
           ("serie a", "Serie A"), ("bundesliga", "Bundesliga"), ("ligue 1", "Ligue 1"),
           ("major league soccer", "MLS"), ("mls", "MLS"), ("efl", "EFL"),
           ("nwsl", "NWSL"), ("world cup", "FIFA World Cup"))
_AUTOGRAPH = re.compile(r"\b(?:autograph\w*|autos?|signatures?|signed|ink)\b", re.I)
_MEMORABILIA = re.compile(r"\b(?:relics?|patch(?:es)?|jerseys?|memorabilia|swatch(?:es)?|materials?|kits?)\b", re.I)
_CHALLENGE_MARKERS = ("cf-chl", "challenge-platform", "/cdn-cgi/challenge", "just a moment...",
                      "attention required!", "captcha", "access denied", "are you a robot",
                      "unusual traffic", "request blocked")
_BLOCK_STATUSES = frozenset({401, 403, 407, 429, 503})


def load_enabled() -> bool:
    return os.getenv(LOAD_FLAG, "false").strip().lower() in {"1", "true"}


class CrawlError(RuntimeError):
    """Base class for crawl failures."""


class CrawlBlocked(CrawlError):
    """The site refused or challenged us. The run stops; nothing is retried."""


class RobotsDisallowed(CrawlError):
    """robots.txt does not allow this address. The run stops."""


class ParseError(CrawlError):
    """A page did not have the expected structure. That page fails closed."""


class PageUnavailable(CrawlError):
    """A non-blocking error (for example 404). That page is skipped, not marked finished."""


# --------------------------------------------------------------------------- robots.txt

@dataclass(frozen=True)
class RobotsRules:
    rules: tuple[tuple[bool, str], ...]  # (allow, pattern)

    @classmethod
    def parse(cls, text: str, agent: str = USER_AGENT) -> "RobotsRules":
        """Rules of the most specific group for our agent, else the ``*`` group."""
        token = agent.split("/", 1)[0].strip().casefold()
        groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
        agents: list[str] = []
        rules: list[tuple[bool, str]] = []
        in_rules = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            name, value = (part.strip() for part in line.split(":", 1))
            name = name.casefold()
            if name == "user-agent":
                if in_rules:
                    groups.append((agents, rules))
                    agents, rules, in_rules = [], [], False
                agents.append(value.casefold())
            elif name in {"allow", "disallow"}:
                in_rules = True
                if value:
                    rules.append((name == "allow", value))
        if agents:
            groups.append((agents, rules))
        own = [r for a, r in groups if any(x != "*" and x in token for x in a)]
        star = [r for a, r in groups if "*" in a]
        chosen = own or star
        return cls(tuple(rule for group in chosen for rule in group))

    @staticmethod
    def _matches(pattern: str, path: str) -> bool:
        anchored = pattern.endswith("$")
        body = pattern[:-1] if anchored else pattern
        regex = "".join(".*" if char == "*" else re.escape(char) for char in body)
        return re.match(regex + ("$" if anchored else ""), path) is not None

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        best: tuple[int, bool] | None = None
        for allow, pattern in self.rules:
            if self._matches(pattern, path):
                candidate = (len(pattern), allow)
                # Longest match wins; on a tie, allow wins (RFC 9309).
                if best is None or candidate[0] > best[0] or (candidate[0] == best[0] and allow):
                    best = candidate
        return True if best is None else best[1]


# --------------------------------------------------------------------------- polite fetcher

def _looks_like_challenge(text: str) -> bool:
    head = text[:20000].casefold()
    return any(marker in head for marker in _CHALLENGE_MARKERS)


class PoliteFetcher:
    """One request at a time, at most one per ``interval`` seconds, only to the one host."""

    def __init__(self, client: httpx.AsyncClient, *, interval: float = MIN_REQUEST_INTERVAL_SECONDS,
                 max_requests: int | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        if interval < MIN_REQUEST_INTERVAL_SECONDS:
            raise ValueError("The request interval cannot be shorter than 2.5 seconds")
        self.client = client
        self.interval = interval
        self.max_requests = max_requests
        self.clock = clock
        self.sleep = sleep
        self.requests = 0
        self.robots: RobotsRules | None = None
        self._last: float | None = None

    async def _wait_turn(self) -> None:
        if self._last is not None:
            remaining = self.interval - (self.clock() - self._last)
            if remaining > 0:
                await self.sleep(remaining)
        self._last = self.clock()

    async def _get(self, url: str, max_bytes: int) -> str:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname != HOST or parts.username or parts.port not in (None, 443):
            raise RobotsDisallowed("Only https://" + HOST + " may be fetched")
        if self.max_requests is not None and self.requests >= self.max_requests:
            raise CrawlBlocked("Request budget for this run reached")
        await self._wait_turn()
        self.requests += 1
        headers = {"User-Agent": USER_AGENT, "Accept": "text/html,text/plain"}
        async with self.client.stream("GET", url, headers=headers, follow_redirects=False,
                                      timeout=REQUEST_TIMEOUT) as response:
            if response.status_code in _BLOCK_STATUSES:
                raise CrawlBlocked(f"HTTP {response.status_code} from {HOST}; run stopped")
            if 300 <= response.status_code < 400:
                raise PageUnavailable(f"Redirect ({response.status_code}) not followed")
            if response.status_code != 200:
                raise PageUnavailable(f"HTTP {response.status_code}")
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise PageUnavailable("Response larger than its bound")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise PageUnavailable("Response larger than its bound")
        text = body.decode("utf-8", errors="replace")
        if _looks_like_challenge(text):
            raise CrawlBlocked("Challenge or block page received; run stopped")
        return text

    async def load_robots(self) -> RobotsRules:
        """Re-read robots.txt (every run). A missing or unreadable file stops the run."""
        try:
            text = await self._get(ROBOTS_URL, MAX_ROBOTS_BYTES)
        except PageUnavailable as exc:
            raise CrawlBlocked("robots.txt could not be read; run stopped") from exc
        self.robots = RobotsRules.parse(text)
        return self.robots

    async def page(self, url: str, max_bytes: int) -> str:
        if self.robots is None:
            raise RobotsDisallowed("robots.txt must be read first")
        if not self.robots.allowed(url):
            raise RobotsDisallowed("robots.txt disallows " + urlsplit(url).path)
        return await self._get(url, max_bytes)


# --------------------------------------------------------------------------- parsing

@dataclass(frozen=True)
class LineRef:
    season: str
    slug: str
    manufacturer: str
    url: str


@dataclass(frozen=True)
class SetRef:
    set_id: int
    url: str
    title: str
    declared_count: int | None


@dataclass
class ChecklistCard:
    checklist_id: int
    card_number: str
    athlete: str
    team: str | None
    variation: str | None
    print_run: int | None
    is_autograph: bool
    is_memorabilia: bool
    is_rookie: bool
    is_short_print: bool
    image_url: str | None


@dataclass
class SetPage:
    set_id: int
    season: str
    release_year: int
    manufacturer: str
    line_slug: str
    product_line: str
    subset: str
    parallel: str
    league: str | None
    source_url: str
    declared_count: int
    cards: list[ChecklistCard] = field(default_factory=list)

    def to_json(self) -> dict:
        return asdict(self)

    def content_sha256(self) -> str:
        return hashlib.sha256(json.dumps(self.to_json(), sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":")).encode()).hexdigest()


_SEASON = re.compile(r"(\d{4})(?:-{1,2}(\d{2}))?\Z")


def normalise_season(raw: str) -> tuple[str, int]:
    """'2025-26' -> ('2025-26', 2025); '2023' -> ('2023', 2023); the site's '2022--23' typo too."""
    match = _SEASON.fullmatch(raw.strip())
    if not match:
        raise ParseError("Unrecognised season " + raw[:20])
    year = int(match.group(1))
    return (f"{year}-{match.group(2)}" if match.group(2) else str(year)), year


def manufacturer_for(line_slug: str) -> str | None:
    for prefix, name in MANUFACTURER_BY_PREFIX:
        if line_slug.startswith(prefix):
            return name
    return None


def league_for(product_line: str) -> str | None:
    lowered = product_line.casefold()
    for needle, league in LEAGUES:
        if re.search(r"\b" + re.escape(needle) + r"\b", lowered):
            return league
    return None


def _clean(value: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value)).split())


_YEAR_LINK = re.compile(r'href="https://www\.sportscardchecklist\.com/sport-soccer/year-([0-9-]+)/'
                        r'trading-card-checklists-and-product-information"')


def parse_soccer_index(text: str, *, min_year: int = MIN_SEASON_YEAR) -> list[str]:
    """Raw season slugs (as the site spells them) from min_year onwards, oldest first."""
    seasons = []
    for raw in dict.fromkeys(_YEAR_LINK.findall(text)):
        try:
            _, year = normalise_season(raw)
        except ParseError:
            continue
        if year >= min_year:
            seasons.append(raw)
    if not seasons:
        raise ParseError("Soccer index lists no seasons")
    return sorted(seasons, key=lambda s: normalise_season(s))


def parse_year_page(text: str, raw_season: str) -> list[LineRef]:
    """Topps and Panini line indexes for one season; other makers are left out."""
    pattern = re.compile(r'href="(https://www\.sportscardchecklist\.com/sport-soccer/year-'
                         + re.escape(raw_season) + r'/index-([a-z0-9.\-]+)/trading-card-checklists-and-product-information)"')
    season, _ = normalise_season(raw_season)
    lines = []
    for url, slug in dict.fromkeys(pattern.findall(text)):
        maker = manufacturer_for(slug)
        if maker:
            lines.append(LineRef(season, slug, maker, url))
    return lines


_SET_LINK = re.compile(r'<a href="(https://www\.sportscardchecklist\.com/set-(\d+)/[^"]+)" rel="bookmark" '
                       r'title="[^"]*">([^<]*)</a>')
_DECLARED = re.compile(r"\((\d+) Cards?\)\s*$")


def parse_line_index(text: str) -> list[SetRef]:
    refs: dict[int, SetRef] = {}
    for url, set_id, label in _SET_LINK.findall(text):
        label = _clean(label)
        declared = _DECLARED.search(label)
        refs.setdefault(int(set_id), SetRef(int(set_id), html.unescape(url), label,
                                            int(declared.group(1)) if declared else None))
    if not refs:
        raise ParseError("Line index lists no subsets")
    return sorted(refs.values(), key=lambda ref: ref.set_id)


_BREADCRUMB_ITEM = re.compile(r'<li class="breadcrumb-item[^"]*"[^>]*>(.*?)</li>', re.S)
_ITEM_HREF = re.compile(r'(?:href|itemid)="([^"]+)"')
_ITEM_NAME = re.compile(r'<span itemprop="name">(.*?)</span>\s*</a>', re.S)
_HEADING = re.compile(r'<h2 class="small_caps_heading">(.*?)<br>\s*-\s*(\d+) Cards?</h2>', re.S)
_CARD_HEAD = re.compile(r'<h5 class="h4"><a href="https://www\.sportscardchecklist\.com/set-(\d+)/[^"]*"[^>]*>'
                        r'(.*?)</a>(.*?)</h5>', re.S)
_TEAM = re.compile(r'<div class="border-muted border-bottom mb-3 pb-1">(.*?)<small>(.*?)</small></div>', re.S)
_BADGE = re.compile(r'<div class="badge[^"]*">(.*?)</div>', re.S)
_CHECKLIST_ID = re.compile(r'name="checklist_id" id="checklist_id" value="(\d+)"')
_FRONT = re.compile(r'href="(https://stock-photos\.gletech\.com/Soccer/([0-9-]+)/(\d+)/front_(\d+)\.jpg)"')
_NUMBER = re.compile(r"#\s*([A-Za-z0-9][A-Za-z0-9.\-/]*)\s+(.*)\Z", re.S)
_SERIAL = re.compile(r"serial\s*/\s*(\d{1,7})", re.I)
_PAGE_SET = re.compile(r"/set-(\d+)/")


def _subset_label(raw: str) -> str:
    label = _clean(raw)
    label = re.sub(r"\s+Cards?\Z", "", label).strip()
    if not label:
        raise ParseError("Subset name missing")
    return label


def parse_set_page(text: str, url: str) -> SetPage:
    """Every card of one subset page, or ParseError (fail closed, nothing kept)."""
    if _looks_like_challenge(text):
        raise CrawlBlocked("Challenge or block page received")
    url_match = _PAGE_SET.search(urlsplit(url).path)
    if not url_match:
        raise ParseError("Not a subset page address")
    set_id = int(url_match.group(1))
    crumbs = _BREADCRUMB_ITEM.findall(text)
    if len(crumbs) < 5:
        raise ParseError("Breadcrumb missing")
    hrefs = [(_ITEM_HREF.findall(crumb) or [""])[0] for crumb in crumbs]
    names = [_clean((_ITEM_NAME.findall(crumb) or [""])[0]) for crumb in crumbs]
    sport_href = hrefs[1]
    if not sport_href.startswith(BASE + "/sport-"):
        raise ParseError("Sport missing from breadcrumb")
    if not sport_href.startswith(BASE + "/sport-soccer/"):
        raise ParseError("Not a soccer (football) checklist; refused")
    year_match = re.search(r"/sport-soccer/year-([0-9-]+)/", hrefs[2])
    line_match = re.search(r"/sport-soccer/year-([0-9-]+)/index-([a-z0-9.\-]+)/", hrefs[3])
    if not year_match or not line_match or line_match.group(1) != year_match.group(1):
        raise ParseError("Season or line missing from breadcrumb")
    season, release_year = normalise_season(year_match.group(1))
    line_slug = line_match.group(2)
    manufacturer = manufacturer_for(line_slug)
    if manufacturer is None:
        raise ParseError("Line is not a Topps or Panini line")
    if not str(hrefs[-1]).startswith(BASE + f"/set-{set_id}/"):
        raise ParseError("Breadcrumb names another subset")
    line_name = names[3]
    prefix = season + " "
    product_line = line_name[len(prefix):].strip() if line_name.startswith(prefix) else line_name
    if not product_line:
        raise ParseError("Product line missing")
    subset = _subset_label(names[-1])
    heading = _HEADING.search(text)
    if not heading:
        raise ParseError("Card count missing")
    declared = int(heading.group(2))
    if not 0 < declared <= MAX_CARDS_PER_SET:
        raise ParseError("Card count out of range")
    heads = list(_CARD_HEAD.finditer(text))
    cards: list[ChecklistCard] = []
    seen: set[int] = set()
    subset_autograph = bool(_AUTOGRAPH.search(subset))
    subset_memorabilia = bool(_MEMORABILIA.search(subset))
    for index, head in enumerate(heads):
        if int(head.group(1)) != set_id:
            raise ParseError("A card on the page belongs to another subset")
        end = heads[index + 1].start() if index + 1 < len(heads) else len(text)
        block = text[head.end():end]
        ids = set(_CHECKLIST_ID.findall(block))
        if len(ids) != 1:
            raise ParseError("Card without exactly one checklist id")
        checklist_id = int(ids.pop())
        if checklist_id in seen:
            raise ParseError("Duplicate checklist id on page")
        seen.add(checklist_id)
        rest = _clean(head.group(3))
        variation = None
        if " VAR:" in rest:
            rest, variation = (part.strip() for part in rest.split(" VAR:", 1))
            variation = variation or None
        number_match = _NUMBER.fullmatch(rest)
        number, athlete = (number_match.group(1), number_match.group(2).strip()) if number_match else ("", rest)
        if not athlete or len(athlete) > 140 or len(number) > 40:
            raise ParseError("Card without a player or subject")
        team_match = _TEAM.search(block)
        team = _clean(team_match.group(1)) if team_match else ""
        badges = [_clean(b) for b in _BADGE.findall(team_match.group(2))] if team_match else []
        serial = next((int(m.group(1)) for b in badges for m in [_SERIAL.search(b)] if m), None)
        upper = {b.upper() for b in badges}
        image_url = None
        for picture, picture_season, picture_set, picture_card in _FRONT.findall(block):
            # Only a picture of this exact card on this exact subset page; never a borrowed one.
            if int(picture_set) == set_id and int(picture_card) == checklist_id:
                image_url = picture
                break
        cards.append(ChecklistCard(
            checklist_id=checklist_id, card_number=number, athlete=athlete,
            team=team or None, variation=variation,
            print_run=serial if serial and serial > 0 else None,
            is_autograph=subset_autograph or "AU" in upper or "AUTO" in upper,
            is_memorabilia=subset_memorabilia or bool(upper & {"RELIC", "MEM", "PATCH"}),
            is_rookie="RC" in upper, is_short_print=bool(upper & {"SP", "SSP"}),
            image_url=image_url))
    if len(cards) != declared:
        raise ParseError(f"Page declares {declared} cards but {len(cards)} were read")
    parallel = "Base" if subset.casefold() in {"base", "base set"} else subset
    return SetPage(set_id=set_id, season=season, release_year=release_year, manufacturer=manufacturer,
                   line_slug=line_slug, product_line=product_line, subset=subset, parallel=parallel,
                   league=league_for(product_line), source_url=url, declared_count=declared, cards=cards)


# --------------------------------------------------------------------------- staging stores

class MemoryStageStore:
    """Dry runs and tests: same interface as the database store, kept in memory."""

    def __init__(self, done: Iterable[int] = ()):
        self.sets: dict[int, dict] = {}
        self.done = set(done)
        self.runs: list[dict] = []

    async def finished_set_ids(self, parser_revision: str) -> set[int]:
        return set(self.done) | {k for k, v in self.sets.items() if v["parser_revision"] == parser_revision}

    async def put_set(self, page: SetPage, *, parser_revision: str, fetched_at: datetime) -> str:
        digest = page.content_sha256()
        old = self.sets.get(page.set_id)
        if old and old["content_sha256"] == digest and old["parser_revision"] == parser_revision:
            return "UNCHANGED"
        self.sets[page.set_id] = {"page": page.to_json(), "content_sha256": digest,
                                  "parser_revision": parser_revision, "fetched_at": fetched_at}
        return "UPDATED" if old else "INSERTED"

    async def start_run(self) -> str:
        self.runs.append({"status": "RUNNING"})
        return str(len(self.runs))

    async def finish_run(self, run_id: str, status: str, report: dict) -> None:
        self.runs[int(run_id) - 1] = {"status": status, "report": report}

    async def staged_pages(self, seasons: frozenset[str] | None = None) -> list[dict]:
        return [v["page"] for _, v in sorted(self.sets.items())
                if seasons is None or v["page"]["season"] in seasons]


class PgStageStore:
    """Writes go through the migration's SECURITY DEFINER functions (platform admin only)."""

    def __init__(self, pool, actor):
        from uuid import UUID
        self.pool = pool
        self.actor = UUID(str(actor))

    def _connection(self, label: str):
        from .db import user_connection
        return user_connection(self.pool, self.actor, "football-checklist-" + label)

    async def finished_set_ids(self, parser_revision: str) -> set[int]:
        async with self._connection("done") as connection:
            rows = await connection.fetchval(
                "select tcg_private.football_checklist_finished_sets($1)", parser_revision)
        return {int(value) for value in (rows or [])}

    async def put_set(self, page: SetPage, *, parser_revision: str, fetched_at: datetime) -> str:
        async with self._connection("put") as connection:
            return await connection.fetchval(
                "select tcg_private.football_checklist_put_set($1,$2::jsonb,$3,$4,$5)",
                page.set_id, json.dumps(page.to_json(), ensure_ascii=False),
                page.content_sha256(), parser_revision, fetched_at)

    async def start_run(self) -> str:
        async with self._connection("run") as connection:
            return str(await connection.fetchval("""
                insert into tcg.reference_sync_runs(source,status,sets_loaded,cards_loaded,report)
                values($1,'RUNNING',0,0,$2::jsonb) returning id
                """, PROVIDER, json.dumps({"parser_revision": PARSER_REVISION, "provider": PROVIDER_NAME})))

    async def finish_run(self, run_id: str, status: str, report: dict) -> None:
        from uuid import UUID
        async with self._connection("run") as connection:
            await connection.execute("""
                update tcg.reference_sync_runs set status=$2, finished_at=now(),
                  sets_loaded=$3, cards_loaded=$4, report=$5::jsonb
                where id=$1 and source=$6
                """, UUID(run_id), status, int(report.get("sets_staged", 0)),
                int(report.get("cards_staged", 0)), json.dumps(report, sort_keys=True), PROVIDER)

    async def staged_pages(self, seasons: frozenset[str] | None = None) -> list[dict]:
        pages, after = [], 0
        while True:
            async with self._connection("read") as connection:
                rows = await connection.fetch(
                    "select set_id, page from tcg_private.football_checklist_staged_page($1, 200)", after)
            if not rows:
                return pages
            for row in rows:
                page = json.loads(row["page"]) if isinstance(row["page"], str) else dict(row["page"])
                if seasons is None or page.get("season") in seasons:
                    pages.append(page)
            after = int(rows[-1]["set_id"])


# --------------------------------------------------------------------------- crawl

@dataclass
class CrawlReport:
    status: str = "RUNNING"
    dry_run: bool = True
    requests: int = 0
    seasons: int = 0
    lines: int = 0
    sets_seen: int = 0
    sets_skipped_finished: int = 0
    sets_staged: int = 0
    sets_unchanged: int = 0
    sets_failed: int = 0
    cards_staged: int = 0
    cards_with_picture: int = 0
    stop_reason: str | None = None
    failures: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        result = asdict(self)
        result["failures"] = result["failures"][:50]
        result["parser_revision"] = PARSER_REVISION
        return result


async def stage_set(fetcher: PoliteFetcher, store, ref_url: str, report: CrawlReport) -> SetPage | None:
    """Fetch, parse and stage one subset page. Block pages propagate; parse errors are recorded."""
    try:
        text = await fetcher.page(ref_url, MAX_SET_PAGE_BYTES)
        page = parse_set_page(text, ref_url)
    except (ParseError, PageUnavailable) as exc:
        report.sets_failed += 1
        report.failures.append({"url": ref_url, "error": type(exc).__name__, "detail": str(exc)[:160]})
        return None
    outcome = await store.put_set(page, parser_revision=PARSER_REVISION, fetched_at=datetime.now(timezone.utc))
    if outcome == "UNCHANGED":
        report.sets_unchanged += 1
    else:
        report.sets_staged += 1
        report.cards_staged += len(page.cards)
        report.cards_with_picture += sum(1 for card in page.cards if card.image_url)
    return page


async def crawl(fetcher: PoliteFetcher, store, *, dry_run: bool = True,
                seasons: frozenset[str] | None = None, max_sets: int | None = None,
                set_urls: Iterable[str] = ()) -> CrawlReport:
    """Walk soccer -> seasons -> Topps/Panini lines -> subsets, staging each subset page.

    ``set_urls`` restricts the run to named subset pages (sample runs). Writing needs both
    ``dry_run=False`` and the environment flag; a dry run uses whatever store it is given
    (the script gives it an in-memory store).
    """
    if not dry_run and not load_enabled():
        raise PermissionError(LOAD_FLAG + " is not enabled; nothing written")
    report = CrawlReport(dry_run=dry_run)
    run_id = await store.start_run()
    try:
        await fetcher.load_robots()
        finished = await store.finished_set_ids(PARSER_REVISION)
        visited: set[int] = set()
        targets = list(set_urls)
        if targets:
            for url in targets:
                report.sets_seen += 1
                await stage_set(fetcher, store, url, report)
        else:
            index = await fetcher.page(SOCCER_INDEX_URL, MAX_INDEX_BYTES)
            for raw_season in parse_soccer_index(index):
                season, _ = normalise_season(raw_season)
                if seasons is not None and season not in seasons:
                    continue
                report.seasons += 1
                year = await fetcher.page(f"{BASE}/sport-soccer/year-{raw_season}/"
                                          "trading-card-checklists-and-product-information", MAX_INDEX_BYTES)
                for line in parse_year_page(year, raw_season):
                    report.lines += 1
                    try:
                        refs = parse_line_index(await fetcher.page(line.url, MAX_INDEX_BYTES))
                    except (ParseError, PageUnavailable) as exc:
                        report.failures.append({"url": line.url, "error": type(exc).__name__})
                        continue
                    for ref in refs:
                        if ref.set_id in visited:  # the site lists 2022-23 twice ("2022--23")
                            continue
                        visited.add(ref.set_id)
                        report.sets_seen += 1
                        if ref.set_id in finished:
                            report.sets_skipped_finished += 1
                            continue
                        if max_sets is not None and report.sets_staged + report.sets_unchanged + report.sets_failed >= max_sets:
                            report.stop_reason = "MAX_SETS_REACHED"
                            raise _Done()
                        await stage_set(fetcher, store, ref.url, report)
        report.status = "COMPLETE" if not report.sets_failed else "INCOMPLETE"
    except _Done:
        report.status = "INCOMPLETE"
    except (CrawlBlocked, RobotsDisallowed) as exc:
        report.status = "FAILED"
        report.stop_reason = type(exc).__name__ + ": " + str(exc)[:200]
        log.warning("FOOTBALL_CHECKLIST_STOPPED %s", report.stop_reason)
    finally:
        report.requests = fetcher.requests
        await store.finish_run(run_id, report.status if report.status != "RUNNING" else "FAILED",
                               report.as_dict())
    return report


class _Done(Exception):
    pass


# --------------------------------------------------------------------------- R2-first records + publish

def _set_key(page: dict) -> str:
    return f"scc-{page['set_id']}"


def records_from_pages(pages: Iterable[dict]) -> list[dict]:
    """R2-first catalogue rows: one per card per subset (a parallel is its own printing)."""
    from . import r2_first_sources as sources
    records = []
    for page in pages:
        set_name = f"{page['season']} {page['product_line']} · {page['subset']}"
        for card in page["cards"]:
            parallel = page["parallel"] + (f" ({card['variation']})" if card.get("variation") else "")
            details = {
                "player": card["athlete"], "team": card.get("team"), "sport": SPORT,
                "brand": page["manufacturer"], "manufacturer": page["manufacturer"],
                "product_line": page["product_line"], "season": page["season"],
                "league": page.get("league"), "subset": page["subset"], "parallel": parallel[:256],
                "variant": parallel[:256],
                "print_run": str(card["print_run"]) if card.get("print_run") else None,
                "is_autograph": "true" if card.get("is_autograph") else None,
                "is_memorabilia": "true" if card.get("is_memorabilia") else None,
                "is_rookie": "true" if card.get("is_rookie") else None,
                "image_source_url": card.get("image_url"),
                "source_record_id": str(card["checklist_id"]),
                "source_evidence_url": page["source_url"],
                "source_credit": PROVIDER_NAME, "source_year": str(page["release_year"]),
                "source_note": f"Variation: {card['variation']}" if card.get("variation") else None,
                "reference_scope": REFERENCE_SCOPE,
            }
            record = sources._record(PROVIDER, SYSTEM_CODE, LANGUAGE, f"{PROVIDER}:{card['checklist_id']}",
                                     name=card["athlete"], set_id=_set_key(page), set_name=set_name[:500],
                                     card_number=card["card_number"], source_url=page["source_url"])
            record["details"] = {key: value for key, value in details.items() if value}
            records.append(record)
    return records


async def publish_staged(pool, actor, *, seasons: frozenset[str] | None = None, object_store=None,
                         store=None) -> dict:
    """Publish the staged checklist as the football R2-first partition (platform admin only).

    Fails closed above the codec's row bound rather than silently publishing a partial
    catalogue: pass ``seasons`` to publish a chosen part.
    """
    if not load_enabled():
        raise PermissionError(LOAD_FLAG + " is not enabled; nothing published")
    from . import r2_first_catalogue as codec, r2_first_import, r2_first_service as service
    from .r2_first_sources import source_descriptor
    store = store or PgStageStore(pool, actor)
    pages = await store.staged_pages(seasons)
    records = records_from_pages(pages)
    if not records:
        return {"status": "NOTHING_STAGED"}
    if len(records) > codec.MAX_ROWS:
        raise ValueError(f"{len(records)} staged cards exceed the catalogue bound of {codec.MAX_ROWS}; "
                         "publish fewer seasons")
    descriptor = source_descriptor(PROVIDER)
    digest = hashlib.sha256("\n".join(sorted(
        json.dumps(page, sort_keys=True, ensure_ascii=False) for page in pages)).encode()).hexdigest()
    revision = f"{PARSER_REVISION};sets={len(pages)};sha256:{digest}"
    bundle = await asyncio.to_thread(codec.prepare_catalogue, records, provider=PROVIDER,
                                     system_code=SYSTEM_CODE, language=LANGUAGE,
                                     source_url=descriptor.source_url, source_revision=revision,
                                     permission_ref=descriptor.permission_ref)
    object_store = object_store or service.storage()
    manifest = await codec.upload_and_verify(bundle, object_store)
    snapshot = await codec.load_catalogue(manifest, object_store)
    try:
        smoke = await asyncio.to_thread(snapshot.search, limit=1)
        if smoke["total"] and not smoke["items"]:
            raise codec.R2FirstCatalogueError("Reconstructed search failed")
        async with _admin_connection(pool, actor) as connection:
            old = await connection.fetchval("""
                select generation from tcg_private.r2_first_catalogue_publications
                where provider=$1 and system_code=$2 and language=$3
                """, PROVIDER, SYSTEM_CODE, LANGUAGE)
        result = await r2_first_import.publish_verified(pool, actor, snapshot,
                                                        expected_generation=int(old or 0))
        return {**result, "source": PROVIDER, "sets": len(pages), "searchable_records": smoke["total"]}
    finally:
        snapshot.close()


_PICTURE_PATH = re.compile(r"/Soccer/[0-9]{4}(?:-[0-9]{2})?/([1-9][0-9]{0,9})/front_([1-9][0-9]{0,11})\.jpg")


def picture_source_for(record: dict) -> str | None:
    """The provider picture address of exactly this card, or None.

    For the on-demand copy only: a caller that is about to show this reference (opened in the
    app) or that holds it in a seller's stock passes the URL to the reference-image mirror,
    which copies that one picture into our storage. The address must pass the allowed-host gate
    (catalogue_browser.provider_reference_artwork_url) and name this record's own subset and
    checklist id, so a base-card picture can never be attached to a parallel.
    """
    if record.get("provider") != PROVIDER or record.get("system_code") != SYSTEM_CODE:
        return None
    details = record.get("details") or {}
    url = details.get("image_source_url")
    if not isinstance(url, str):
        return None
    parts = urlsplit(url)
    match = _PICTURE_PATH.fullmatch(parts.path or "")
    if (parts.scheme != "https" or parts.hostname != PICTURE_HOST or parts.query or parts.fragment
            or not match or record.get("set_id") != f"scc-{match.group(1)}"
            or details.get("source_record_id") != match.group(2)):
        return None
    from .catalogue_browser import provider_reference_artwork_url
    return url if provider_reference_artwork_url(url, PROVIDER, SYSTEM_CODE) else None


def _admin_connection(pool, actor):
    from uuid import UUID
    from .db import user_connection
    return user_connection(pool, UUID(str(actor)), "football-checklist-publish")
