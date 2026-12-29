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
2. **Classify** (``classify_line``): within one product line, a subset page that repeats an
   own subset's numbers and players under a colour/finish name (or with every card serial
   numbered) is a *parallel* of it. Parallels are kept as a short list on their parent subset
   (name, print run, source page, which numbers), never as card rows; anything ambiguous stays
   its own subset with no parallel link.
3. **Stage** (``PgStageStore``): one row per product line in ``tcg_private.football_checklist_lines``
   plus one row per season in ``tcg_private.football_checklist_seasons`` (migration
   20261215100000), written only through SECURITY DEFINER functions. Staged lines are skipped on
   the next run (resumable); re-staging the same content is a no-op (idempotent). Every run leaves
   a receipt in ``tcg.reference_sync_runs``.
4. **Publish** (``publish_staged``): complete seasons, newest first, become one R2-first catalogue
   partition (provider ``sportscardchecklist``) of base and insert cards only, inside the row and
   shared index-byte limits. That partition is what catalogue search/browse, add-a-card and the
   scanner's reference lookup read. ``run_loop`` (started in main.py) does all of this daily.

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
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import logging
import os
import re
import time
from typing import Awaitable, Callable, Iterable
from urllib.parse import quote, urlsplit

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
# 20 Dec 2026 (football_parallel_links.py): parallel and duplicate subset pages published as a
# parallel / alias of their parent instead of extra rows. Default off: publication unchanged.
PARALLEL_LINKING_FLAG = "TCG_FOOTBALL_CHECKLIST_PARALLEL_LINKING_ENABLED"
# 20 Dec 2026: a season held OVER_BUDGET is not put back into the publication when space frees up
# (owner has not decided on older seasons). Default off: held seasons stay held.
HELD_REENTRY_FLAG = "TCG_FOOTBALL_CHECKLIST_HELD_SEASONS_REENTRY_ENABLED"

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


def _switch(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in {"1", "true", "yes", "on"}


def parallel_linking_enabled() -> bool:
    return _switch(PARALLEL_LINKING_FLAG)


def held_reentry_enabled() -> bool:
    return _switch(HELD_REENTRY_FLAG)


class CrawlError(RuntimeError):
    """Base class for crawl failures."""


class CrawlBlocked(CrawlError):
    """The site refused or challenged us. The run stops; nothing is retried."""


class RequestBudgetReached(CrawlError):
    """This run's own request budget is used up. Our limit, not the site's: never a block."""


class RobotsDisallowed(CrawlError):
    """robots.txt does not allow this address. The run stops."""


class ParseError(CrawlError):
    """A page did not have the expected structure. That page fails closed."""


class PageUnavailable(CrawlError):
    """A non-blocking error (for example 404). That page is skipped, not marked finished."""


class SiteUnavailable(PageUnavailable):
    """The site itself is having trouble (HTTP 5xx other than 503, or no connection).

    Not a block: nothing is retried around it in this run, and the next hourly run tries again.
    An index or year page failing this way stops the run (or skips its season) without marking
    anything finished; a run of them on subset pages stops the run before half a line is staged.
    """


MAX_CONSECUTIVE_SITE_ERRORS = 3
DO_NOT_USE = re.compile(r"\(\s*do\s+not\s+use\s*\)", re.I)


def is_do_not_use(card: dict | "ChecklistCard") -> bool:
    """The site marks withdrawn/erroneous checklist entries '(do not use)'. They are not cards."""
    athlete = card.get("athlete") if isinstance(card, dict) else card.athlete
    return bool(DO_NOT_USE.search(athlete or ""))


def _reason(exc: BaseException) -> str:
    """Exception type and a short message for receipts (no request headers, no secrets)."""
    detail = " ".join(str(exc).split())[:200]
    return type(exc).__name__ + (": " + detail if detail else "")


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
            raise RequestBudgetReached("Request budget for this run reached")
        await self._wait_turn()
        self.requests += 1
        headers = {"User-Agent": USER_AGENT, "Accept": "text/html,text/plain"}
        try:
            async with self.client.stream("GET", url, headers=headers, follow_redirects=False,
                                          timeout=REQUEST_TIMEOUT) as response:
                if response.status_code in _BLOCK_STATUSES:
                    raise CrawlBlocked(f"HTTP {response.status_code} from {HOST}; run stopped")
                if 300 <= response.status_code < 400:
                    raise PageUnavailable(f"Redirect ({response.status_code}) not followed")
                if response.status_code >= 500:
                    raise SiteUnavailable(f"HTTP {response.status_code}")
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
        except httpx.TransportError as exc:  # no connection, timeout, broken response
            raise SiteUnavailable(_reason(exc)) from exc
        text = body.decode("utf-8", errors="replace")
        if _looks_like_challenge(text):
            raise CrawlBlocked("Challenge or block page received; run stopped")
        return text

    async def load_robots(self) -> RobotsRules:
        """Re-read robots.txt (every run). A missing or unreadable file stops the run."""
        try:
            text = await self._get(ROBOTS_URL, MAX_ROBOTS_BYTES)
        except SiteUnavailable:
            raise  # the site is down: the run stops (not a block) and the next hour tries again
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


def canonical_page_url(url: str) -> str:
    """The site's slugs can contain '#', '?', spaces or non-ASCII text (for example
    'that-#ucl-feeling', 'femen?-power'). Percent-encode the path so the address names the
    same page, is fetched as written (no fragment dropped, no query invented) and passes the
    catalogue's public-HTTPS source URL check. Scheme and host are kept as they are."""
    parts = urlsplit(url)
    path = url[len(f"{parts.scheme}://{parts.netloc}"):] if parts.netloc else url
    return f"{parts.scheme}://{parts.netloc}" + quote(path, safe="/-._~!$&'()*+,;=:@%")


def parse_line_index(text: str) -> list[SetRef]:
    refs: dict[int, SetRef] = {}
    for url, set_id, label in _SET_LINK.findall(text):
        label = _clean(label)
        declared = _DECLARED.search(label)
        refs.setdefault(int(set_id), SetRef(int(set_id), canonical_page_url(html.unescape(url)), label,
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


# --------------------------------------------------------------------------- base / insert / parallel

# A parallel's own name (what follows its parent subset's name) must say a colour or finish,
# or every card on it must carry a serial number. Otherwise it stays its own subset.
_FINISH = re.compile(
    r"\b(?:red|blue|green|gold|golden|orange|black|white|purple|pink|aqua|yellow|silver|bronze|teal|"
    r"sky|ruby|emerald|sapphire|platinum|rose|magenta|lime|neon|copper|camo|refractors?|prizms?|"
    r"sparkle|rainbow|foil\w*|\w*fractors?|mini-diamond|diamond|wave|shimmer|mojo|speckle|ice|holo|"
    r"lava|atomic|pulsar|mosaic|scope|snakeskin|velocity|disco|laser|lazer|blackout|plates?|tie-dye|"
    r"zebra|tiger|parallels?)\b", re.I)


def _name_key(value: str) -> str:
    return " ".join(value.casefold().split())


def _card_keys(page: SetPage) -> set[tuple[str, str]]:
    # Entries the site marks "(do not use)" are withdrawn listings, not cards: they must not
    # stop a parallel page (which often still carries them) from matching its parent.
    return {(card.card_number.casefold(), _name_key(card.athlete)) for card in page.cards
            if not is_do_not_use(card)}


def _uniform_serial(page: SetPage) -> int | None:
    serials = {card.print_run for card in page.cards if not is_do_not_use(card)}
    return serials.pop() if len(serials) == 1 else None


def classify_line(pages: list[SetPage], *, keep_own: Iterable[int] = ()) -> tuple[list[SetPage], list[dict]]:
    """Split one line's subset pages into own subsets (base and inserts) and parallels.

    A page is a parallel of subset Q when Q's name is a word prefix of its name (the base set
    counts as an empty prefix), every (number, player) on it also appears on Q, Q is itself
    an own subset, and the extra name says a colour/finish or every card is serial numbered.
    If two parents qualify equally, or nothing qualifies, the page stays its own subset with
    no parallel link (fail safe: never attach a card to the wrong parallel list).
    """
    own: dict[int, SetPage] = {}
    parallels: list[dict] = []
    fixed = set(keep_own)
    base = [p for p in pages if p.parallel == "Base" or p.set_id in fixed]
    rest = sorted((p for p in pages if p.parallel != "Base" and p.set_id not in fixed),
                  key=lambda p: (len(p.subset.split()), len(p.subset), p.set_id))
    for page in base:
        own[page.set_id] = page
    for page in rest:
        words = page.subset.split()
        keys = _card_keys(page)
        candidates = []
        for parent in own.values():
            if parent.parallel == "Base":
                depth, remainder = 0, page.subset
            else:
                parent_words = parent.subset.split()
                if (len(parent_words) >= len(words)
                        or [w.casefold() for w in words[:len(parent_words)]] != [w.casefold() for w in parent_words]):
                    continue
                depth, remainder = len(parent_words), " ".join(words[len(parent_words):])
            if not remainder or not keys or not keys <= _card_keys(parent):
                continue
            if not (_FINISH.search(remainder)
                    or all(card.print_run for card in page.cards if not is_do_not_use(card))):
                continue
            candidates.append((depth, parent, remainder))
        candidates.sort(key=lambda item: -item[0])
        if not candidates or (len(candidates) > 1 and candidates[0][0] == candidates[1][0]):
            own[page.set_id] = page
            continue
        _, parent, remainder = candidates[0]
        parent_numbers = {card.card_number for card in parent.cards}
        numbers = sorted({card.card_number for card in page.cards})
        parallels.append({"set_id": page.set_id, "parent_set_id": parent.set_id, "name": remainder[:100],
                          "print_run": _uniform_serial(page), "source_url": page.source_url,
                          "card_count": len(page.cards),
                          "numbers": None if set(numbers) == parent_numbers else numbers})
    return sorted(own.values(), key=lambda p: p.set_id), sorted(parallels, key=lambda p: p["set_id"])


@dataclass
class LineStage:
    season: str
    raw_season: str
    line_slug: str
    line_name: str
    manufacturer: str
    source_url: str
    set_ids: list[int]
    failed_sets: list[int]
    subsets: list[dict]
    parallels: list[dict]

    def to_json(self) -> dict:
        return asdict(self)

    def content_sha256(self) -> str:
        return hashlib.sha256(json.dumps(self.to_json(), sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":")).encode()).hexdigest()

    @property
    def row_count(self) -> int:
        return sum(len(subset["cards"]) for subset in self.subsets)


def build_line(line: LineRef, raw_season: str, line_name: str, set_ids: list[int],
               pages: list[SetPage], failed: list[int]) -> LineStage:
    own, parallels = classify_line(pages)
    # A parallel whose parent page failed cannot be linked; a failed page is retried next run.
    subsets = [{**page.to_json(), "kind": "BASE" if page.parallel == "Base" else "INSERT"} for page in own]
    return LineStage(line.season, raw_season, line.slug, line_name, line.manufacturer, line.url,
                     sorted(set_ids), sorted(failed), subsets, parallels)


_PAGE_FIELDS = frozenset(SetPage.__dataclass_fields__)


def _page_from_json(subset: dict) -> SetPage:
    values = {key: subset[key] for key in _PAGE_FIELDS if key != "cards"}
    return SetPage(**values, cards=[ChecklistCard(**card) for card in subset["cards"]])


def reclassify_staged_line(line: dict) -> dict:
    """Apply the current parallel rules to a line staged by an earlier run, without re-crawling.

    Lines staged on 15 Dec kept some parallels as their own subsets because the site lists
    withdrawn "(do not use)" entries on the parallel pages (2026 Panini FIFA Prizm World Cup:
    27 parallels of the 500-card base). Subsets that already have parallels stay own subsets, so
    no existing parallel link changes parent. Returns the same dict when nothing changes.
    """
    if not line.get("subsets"):
        return line
    has_children = {int(p["parent_set_id"]) for p in line.get("parallels") or []}
    pages = [_page_from_json(subset) for subset in line["subsets"]]
    own, new_parallels = classify_line(pages, keep_own=has_children)
    if not new_parallels:
        return line
    kinds = {subset["set_id"]: subset.get("kind") for subset in line["subsets"]}
    subsets = [{**page.to_json(), "kind": kinds.get(page.set_id) or
                ("BASE" if page.parallel == "Base" else "INSERT")} for page in own]
    parallels = sorted([*line.get("parallels", []), *new_parallels], key=lambda p: p["set_id"])
    return {**line, "subsets": subsets, "parallels": parallels}


def line_stage_from_json(line: dict) -> LineStage:
    return LineStage(**{key: line[key] for key in LineStage.__dataclass_fields__})


# --------------------------------------------------------------------------- staging stores

SEASON_STATUSES = ("STAGING", "COMPLETE", "PUBLISHED", "OVER_BUDGET")


class MemoryStageStore:
    """Dry runs and tests: same interface as the database store, kept in memory."""

    def __init__(self):
        self.lines: dict[tuple[str, str], dict] = {}
        self.seasons: dict[str, dict] = {}
        self.runs: list[dict] = []

    async def finished_lines(self, parser_revision: str) -> dict[tuple[str, str], dict]:
        return {key: {"set_ids": v["line"]["set_ids"], "failed_sets": v["line"]["failed_sets"],
                      "attempts": v["attempts"]}
                for key, v in self.lines.items() if v["parser_revision"] == parser_revision}

    async def put_line(self, line: LineStage, *, parser_revision: str, fetched_at: datetime) -> str:
        key, digest = (line.season, line.line_slug), line.content_sha256()
        old = self.lines.get(key)
        attempts = (old["attempts"] + 1) if old and line.failed_sets else (1 if line.failed_sets else 0)
        if old and old["content_sha256"] == digest and old["parser_revision"] == parser_revision:
            old["attempts"] = attempts
            return "UNCHANGED"
        self.lines[key] = {"line": line.to_json(), "content_sha256": digest, "attempts": attempts,
                           "parser_revision": parser_revision, "fetched_at": fetched_at}
        return "UPDATED" if old else "INSERTED"

    async def seasons_state(self) -> dict[str, dict]:
        return {k: dict(v) for k, v in self.seasons.items()}

    async def put_season(self, season: str, raw_season: str, line_slugs: list[str]) -> None:
        old = self.seasons.get(season)
        slugs = sorted(set(line_slugs))
        if old and old["line_slugs"] == slugs:
            return
        self.seasons[season] = {"season": season, "raw_season": raw_season, "line_slugs": slugs,
                                "status": "STAGING", "checked_at": None, "published_revision": None,
                                "note": None}

    async def mark_season(self, season: str, status: str, *, note: str | None = None,
                          revision: str | None = None) -> None:
        state = self.seasons[season]
        state["status"] = status
        state["note"] = note
        if status in {"COMPLETE", "PUBLISHED", "OVER_BUDGET"}:
            state["checked_at"] = datetime.now(timezone.utc)
        if revision:
            state["published_revision"] = revision

    async def start_run(self) -> str:
        self.runs.append({"status": "RUNNING"})
        return str(len(self.runs))

    async def finish_run(self, run_id: str, status: str, report: dict) -> None:
        self.runs[int(run_id) - 1] = {"status": status, "report": report}

    async def staged_lines(self, seasons: Iterable[str]) -> list[dict]:
        wanted = set(seasons)
        return [v["line"] for k, v in sorted(self.lines.items()) if k[0] in wanted]

    async def hidden_lines(self) -> dict[tuple[str, str], dict]:
        return {key: dict(value) for key, value in getattr(self, "hides", {}).items()}


class PgStageStore:
    """Writes go through the migration's SECURITY DEFINER functions (platform admin only)."""

    def __init__(self, pool, actor):
        from uuid import UUID
        self.pool = pool
        self.actor = UUID(str(actor))

    def _connection(self, label: str):
        from .db import user_connection
        return user_connection(self.pool, self.actor, "football-checklist-" + label)

    @staticmethod
    def _json(value):
        return json.loads(value) if isinstance(value, str) else value

    async def finished_lines(self, parser_revision: str) -> dict[tuple[str, str], dict]:
        async with self._connection("done") as connection:
            value = self._json(await connection.fetchval(
                "select tcg_private.football_checklist_finished_lines($1)", parser_revision)) or []
        return {(item["season"], item["line_slug"]): item for item in value}

    async def put_line(self, line: LineStage, *, parser_revision: str, fetched_at: datetime) -> str:
        async with self._connection("put") as connection:
            return await connection.fetchval(
                "select tcg_private.football_checklist_put_line($1::jsonb,$2,$3,$4)",
                json.dumps(line.to_json(), ensure_ascii=False), line.content_sha256(),
                parser_revision, fetched_at)

    async def seasons_state(self) -> dict[str, dict]:
        async with self._connection("seasons") as connection:
            value = self._json(await connection.fetchval(
                "select tcg_private.football_checklist_seasons_get()")) or []
        for item in value:
            if item.get("checked_at"):
                item["checked_at"] = datetime.fromisoformat(item["checked_at"])
        return {item["season"]: item for item in value}

    async def put_season(self, season: str, raw_season: str, line_slugs: list[str]) -> None:
        async with self._connection("season") as connection:
            await connection.execute("select tcg_private.football_checklist_season_put($1,$2,$3::text[])",
                                     season, raw_season, sorted(set(line_slugs)))

    async def mark_season(self, season: str, status: str, *, note: str | None = None,
                          revision: str | None = None) -> None:
        async with self._connection("season") as connection:
            await connection.execute("select tcg_private.football_checklist_season_mark($1,$2,$3,$4)",
                                     season, status, note, revision)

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
                """, UUID(run_id), status, int(report.get("sets_fetched", 0)),
                int(report.get("rows_staged", 0)), json.dumps(report, sort_keys=True, default=str), PROVIDER)

    async def staged_lines(self, seasons: Iterable[str]) -> list[dict]:
        lines = []
        for season in seasons:
            after = ""
            while True:
                async with self._connection("read") as connection:
                    rows = await connection.fetch(
                        "select line_slug, line from tcg_private.football_checklist_staged_lines($1,$2,50)",
                        season, after)
                if not rows:
                    break
                lines.extend(self._json(row["line"]) for row in rows)
                after = rows[-1]["line_slug"]
        return lines

    async def hidden_lines(self) -> dict[tuple[str, str], dict]:
        from . import football_line_hides as hides
        async with self._connection("hides") as connection:
            return await hides.active(connection)


# --------------------------------------------------------------------------- crawl

RECHECK_SECONDS = 7 * 86400
MAX_LINE_ATTEMPTS = 3


@dataclass
class CrawlReport:
    status: str = "RUNNING"
    dry_run: bool = True
    requests: int = 0
    request_budget: int | None = None
    seasons: int = 0
    lines_staged: int = 0
    lines_unchanged: int = 0
    lines_skipped: int = 0
    sets_fetched: int = 0
    sets_failed: int = 0
    parallels_linked: int = 0
    rows_staged: int = 0
    rows_with_picture: int = 0
    seasons_completed: list[str] = field(default_factory=list)
    lines_left_out: list[dict] = field(default_factory=list)
    blocked: bool = False
    stop_reason: str | None = None
    failures: list[dict] = field(default_factory=list)
    run_id: str | None = None
    publish: dict | None = None

    def as_dict(self) -> dict:
        result = asdict(self)
        result["failures"] = result["failures"][:50]
        result["lines_left_out"] = result["lines_left_out"][:100]
        result["parser_revision"] = PARSER_REVISION
        return result


class _Stop(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _budget_left(fetcher: PoliteFetcher) -> int | None:
    return None if fetcher.max_requests is None else fetcher.max_requests - fetcher.requests


def line_skip_reason(line: dict) -> str | None:
    """Why one staged line must be left out of publishing (its season still publishes), or None.

    A line is left out when none of its subset pages could be read, or when some pages failed
    and no base page was read: then a parallel of the missing base could be mistaken for an
    insert. Otherwise the failed pages alone are left out (each is listed in the receipt) and
    retried on the weekly re-check.
    """
    total, failed = len(line.get("set_ids") or []), len(line.get("failed_sets") or [])
    if not line.get("subsets"):
        return f"no base or insert subset could be read ({failed} of {total} pages failed)"
    if failed and not any(subset.get("parallel") == "Base" for subset in line["subsets"]):
        return f"base page not read ({failed} of {total} pages failed)"
    return None


def publishable_lines(lines: Iterable[dict]) -> list[dict]:
    return [line for line in lines if line_skip_reason(line) is None]


def validate_season(lines: list[dict], expected_slugs: list[str], *,
                    unreadable: dict[str, str] | None = None) -> tuple[str | None, list[dict]]:
    """(None, skipped lines) when a staged season can be published, else (reason, skipped).

    One bad line or page never blocks the rest of its season: lines whose own index page could
    not be parsed in this run (``unreadable``) and lines that fail ``line_skip_reason`` are
    listed and left out. A line that simply has not been crawled yet still blocks the season,
    so a half-crawled season is never published.
    """
    unreadable = unreadable or {}
    if not expected_slugs:
        return "no Topps or Panini lines listed", []
    by_slug = {line["line_slug"]: line for line in lines}
    skipped, missing = [], 0
    for slug in sorted(set(expected_slugs)):
        line = by_slug.get(slug)
        if line is None:
            if slug in unreadable:
                skipped.append({"line_slug": slug, "reason": unreadable[slug][:160]})
            else:
                missing += 1
            continue
        reason = line_skip_reason(line)
        if reason:
            skipped.append({"line_slug": slug, "reason": reason})
    if missing:
        return f"{missing} lines not staged", skipped
    if len(skipped) >= len(set(expected_slugs)):
        return "no line of this season could be read", skipped
    return None, skipped


def _season_note(skipped: list[dict]) -> str | None:
    if not skipped:
        return None
    return ("skipped " + "; ".join(f"{item['line_slug']}: {item['reason']}" for item in skipped))[:200]


async def _crawl_line(fetcher, store, line: LineRef, raw_season: str, refs: list[SetRef],
                      report: CrawlReport) -> None:
    pages, failed = [], []
    site_errors = 0
    for ref in refs:
        try:
            pages.append(parse_set_page(await fetcher.page(ref.url, MAX_SET_PAGE_BYTES), ref.url))
            report.sets_fetched += 1
            site_errors = 0
        except (ParseError, PageUnavailable) as exc:
            if isinstance(exc, SiteUnavailable):
                site_errors += 1
                if site_errors >= MAX_CONSECUTIVE_SITE_ERRORS:
                    # The site is down, not this page: stop before staging half a line.
                    raise _Stop("SITE_UNAVAILABLE: " + _reason(exc)) from exc
            else:
                site_errors = 0
            report.sets_failed += 1
            failed.append(ref.set_id)
            report.failures.append({"url": ref.url, "error": type(exc).__name__, "detail": str(exc)[:160]})
    line_name = next((f"{p.season} {p.product_line}" for p in pages), line.slug)
    stage = build_line(line, raw_season, line_name, [ref.set_id for ref in refs], pages, failed)
    outcome = await store.put_line(stage, parser_revision=PARSER_REVISION, fetched_at=datetime.now(timezone.utc))
    if outcome == "UNCHANGED":
        report.lines_unchanged += 1
    else:
        report.lines_staged += 1
        report.rows_staged += stage.row_count
        report.parallels_linked += len(stage.parallels)
        report.rows_with_picture += sum(1 for s in stage.subsets for c in s["cards"] if c.get("image_url"))


async def crawl(fetcher: PoliteFetcher, store, *, dry_run: bool = True,
                seasons: frozenset[str] | None = None, now: datetime | None = None) -> CrawlReport:
    """Newest season first: list its Topps/Panini lines, stage each whole line, mark seasons.

    A line is fetched only when it can be finished within the request budget (its index page
    names how many subset pages it has), so stopping for the day never leaves half a line.
    Staged lines are skipped; a published season is re-checked for new sets at most weekly.
    """
    if not dry_run and not load_enabled():
        raise PermissionError(LOAD_FLAG + " is not enabled; nothing written")
    now = now or datetime.now(timezone.utc)
    report = CrawlReport(dry_run=dry_run, request_budget=fetcher.max_requests)
    run_id = await store.start_run()
    try:
        await fetcher.load_robots()
        finished = await store.finished_lines(PARSER_REVISION)
        state = await store.seasons_state()
        index = await fetcher.page(SOCCER_INDEX_URL, MAX_INDEX_BYTES)
        by_season: dict[str, list[str]] = {}
        for raw_season in parse_soccer_index(index):
            by_season.setdefault(normalise_season(raw_season)[0], []).append(raw_season)
        for season in sorted(by_season, key=normalise_season, reverse=True):
            if seasons is not None and season not in seasons:
                continue
            known = state.get(season)
            recheck = bool(known and known["status"] != "STAGING")
            if (recheck and known.get("checked_at")
                    and (now - known["checked_at"]).total_seconds() < RECHECK_SECONDS):
                continue
            report.seasons += 1
            lines: dict[str, tuple[LineRef, str]] = {}
            year_failed = False
            for raw_season in by_season[season]:  # the site lists 2022-23 twice ("2022--23")
                if _budget_left(fetcher) is not None and _budget_left(fetcher) < 1:
                    raise _Stop("DAILY_REQUEST_CEILING")
                year_url = (f"{BASE}/sport-soccer/year-{raw_season}/"
                            "trading-card-checklists-and-product-information")
                try:
                    year = await fetcher.page(year_url, MAX_INDEX_BYTES)
                except (ParseError, PageUnavailable) as exc:
                    # One unreadable year page skips that season only; nothing is changed for it.
                    report.failures.append({"url": year_url, "error": type(exc).__name__,
                                            "detail": str(exc)[:160]})
                    year_failed = True
                    break
                for line in parse_year_page(year, raw_season):
                    lines.setdefault(line.slug, (line, raw_season))
            if year_failed:
                continue
            if not lines and known and known.get("line_slugs"):
                # A year page that suddenly lists nothing must not wipe a known season's line list
                # (that would send a published season back to STAGING and drop it from search).
                report.failures.append({"url": season, "error": "ParseError",
                                        "detail": "year page lists no Topps or Panini lines; season left as it was"})
                continue
            await store.put_season(season, by_season[season][0], list(lines))
            changed_before = report.lines_staged
            unreadable: dict[str, str] = {}
            for line, raw_season in lines.values():
                done = finished.get((season, line.slug))
                if done and (not done["failed_sets"] or done["attempts"] >= MAX_LINE_ATTEMPTS) and not recheck:
                    report.lines_skipped += 1
                    continue
                if _budget_left(fetcher) is not None and _budget_left(fetcher) < 1:
                    raise _Stop("DAILY_REQUEST_CEILING")
                try:
                    refs = parse_line_index(await fetcher.page(line.url, MAX_INDEX_BYTES))
                except (ParseError, PageUnavailable) as exc:
                    report.failures.append({"url": line.url, "error": type(exc).__name__,
                                            "detail": str(exc)[:160]})
                    if not isinstance(exc, SiteUnavailable):
                        # The line's own index is broken (not the site being down): leave the
                        # line out and let the rest of its season publish.
                        unreadable[line.slug] = "line index unreadable: " + _reason(exc)
                    continue
                if (done and recheck and not done["failed_sets"]
                        and sorted(ref.set_id for ref in refs) == sorted(done["set_ids"])):
                    report.lines_skipped += 1
                    continue
                if _budget_left(fetcher) is not None and _budget_left(fetcher) < len(refs):
                    raise _Stop("DAILY_REQUEST_CEILING")
                await _crawl_line(fetcher, store, line, raw_season, refs, report)
            problem, left_out = await asyncio.to_thread(validate_season, await store.staged_lines([season]),
                                                        list(lines), unreadable=unreadable)
            report.lines_left_out.extend({"season": season, **item} for item in left_out)
            if problem is not None:
                await store.mark_season(season, "STAGING", note=problem[:200])
            elif recheck and report.lines_staged == changed_before and known["status"] in {"PUBLISHED", "OVER_BUDGET"}:
                await store.mark_season(season, known["status"], note=known.get("note"))  # nothing new: refresh the check time
            else:
                await store.mark_season(season, "COMPLETE", note=_season_note(left_out))
                report.seasons_completed.append(season)
        report.status = "COMPLETE" if not report.sets_failed and not report.failures else "INCOMPLETE"
    except _Stop as stop:
        report.status, report.stop_reason = "INCOMPLETE", stop.reason
    except RequestBudgetReached:
        report.status, report.stop_reason = "INCOMPLETE", "DAILY_REQUEST_CEILING"
    except (CrawlBlocked, RobotsDisallowed) as exc:
        report.status, report.blocked = "FAILED", True
        report.stop_reason = _reason(exc)
        log.warning("FOOTBALL_CHECKLIST_STOPPED %s", report.stop_reason)
    except SiteUnavailable as exc:
        # The soccer index itself could not be read: the site is down. Not a block; next hour retries.
        report.status, report.stop_reason = "INCOMPLETE", "SITE_UNAVAILABLE: " + _reason(exc)
        log.warning("FOOTBALL_CHECKLIST_STOPPED %s", report.stop_reason)
    except (ParseError, PageUnavailable) as exc:
        report.status, report.stop_reason = "FAILED", _reason(exc)
        log.warning("FOOTBALL_CHECKLIST_STOPPED %s", report.stop_reason)
    except Exception as exc:  # noqa: BLE001 - every failure must leave its reason in the receipt
        report.status, report.stop_reason = "FAILED", _reason(exc)
        log.error("FOOTBALL_CHECKLIST_CRAWL_FAILED %s", report.stop_reason)
    finally:
        report.requests = fetcher.requests
        if report.status == "RUNNING":  # only a cancellation gets here
            report.status, report.stop_reason = "FAILED", report.stop_reason or "CANCELLED"
        report.run_id = run_id
        try:
            await store.finish_run(run_id, report.status, report.as_dict())
        except Exception as exc:  # noqa: BLE001 - do not hide the crawl's own outcome
            log.error("FOOTBALL_CHECKLIST_RECEIPT_FAILED %s", _reason(exc))
    return report


async def sample_sets(fetcher: PoliteFetcher, urls: Iterable[str]) -> list[SetPage]:
    """Dry-run helper: robots.txt, then each named subset page parsed (nothing staged)."""
    await fetcher.load_robots()
    return [parse_set_page(await fetcher.page(url, MAX_SET_PAGE_BYTES), url) for url in urls]


# --------------------------------------------------------------------------- R2-first records + publish

ROW_TARGET = 200_000  # well under the codec's 250,000-row bound


def records_from_lines(lines: Iterable[dict], *, rejected: list[dict] | None = None,
                       linking: bool | None = None) -> list[dict]:
    """R2-first catalogue rows: one per base or insert card. Parallels are not rows.

    Each row is checked with the catalogue's own row rules here, so one bad card is left out
    (and listed in ``rejected``) instead of failing the whole publication. Entries the site
    marks "(do not use)" are not cards and are left out.

    ``linking`` (default: TCG_FOOTBALL_CHECKLIST_PARALLEL_LINKING_ENABLED): subset pages that are a
    parallel or a duplicate of another page of the line are not rows (football_parallel_links).
    Surviving rows are exactly the rows of today, same ids and same content.
    """
    from . import r2_first_catalogue as codec, r2_first_sources as sources
    from .football_parallel_links import view_line
    linking = parallel_linking_enabled() if linking is None else linking
    scope = (PROVIDER, SYSTEM_CODE, LANGUAGE)
    rejected = rejected if rejected is not None else []
    records, seen = [], set()
    for line in lines:
        line = view_line(line, linking=linking)
        for subset in line["subsets"]:
            set_name = f"{subset['season']} {subset['product_line']}" + (
                "" if subset["parallel"] == "Base" else f" · {subset['subset']}")
            source_url = canonical_page_url(subset["source_url"])
            for card in subset["cards"]:
                if is_do_not_use(card):
                    rejected.append({"checklist_id": card["checklist_id"], "set_id": subset["set_id"],
                                     "reason": "marked (do not use) by the site"})
                    continue
                details = {
                    "player": card["athlete"], "team": card.get("team"), "sport": SPORT,
                    "manufacturer": subset["manufacturer"], "product_line": subset["product_line"],
                    "season": subset["season"], "league": subset.get("league"),
                    "subset": None if subset["parallel"] == "Base" else subset["subset"],
                    "variation": card.get("variation"),
                    "print_run": str(card["print_run"]) if card.get("print_run") else None,
                    "is_autograph": "true" if card.get("is_autograph") else None,
                    "is_memorabilia": "true" if card.get("is_memorabilia") else None,
                    "is_rookie": "true" if card.get("is_rookie") else None,
                    "image_source_url": card.get("image_url"),
                    "source_record_id": str(card["checklist_id"]),
                    "source_year": str(subset["release_year"]),
                }
                provider_id = f"{PROVIDER}:{card['checklist_id']}"
                try:
                    record = sources._record(PROVIDER, SYSTEM_CODE, LANGUAGE, provider_id,
                                             name=card["athlete"].strip()[:512].strip(),
                                             set_id=f"scc-{subset['set_id']}",
                                             set_name=set_name[:500].strip(),
                                             card_number=card["card_number"].strip(),
                                             source_url=source_url)
                    record["details"] = {key: str(value)[:256].strip() for key, value in details.items()
                                         if value and str(value)[:256].strip()}
                    codec._row(record, scope)  # the same check prepare_catalogue applies
                    if provider_id in seen:
                        raise codec.R2FirstCatalogueError("Duplicate exact catalogue identity")
                except Exception as exc:  # noqa: BLE001 - one bad card never fails the season
                    rejected.append({"checklist_id": card.get("checklist_id"), "set_id": subset["set_id"],
                                     "reason": _reason(exc)[:120]})
                    continue
                seen.add(provider_id)
                records.append(record)
    return records


def _approx_bytes(records: list[dict]) -> int:
    return sum(len(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()) + 160
               for record in records)


def plan_publication(lines_by_season: dict[str, list[dict]], *, row_limit: int, byte_limit: int,
                     rejected: list[dict] | None = None, linking: bool | None = None,
                     held_back: Iterable[str] = (), reentry: bool = True,
                     sizes: dict | None = None) -> tuple[list[str], list[str], list[dict]]:
    """Newest season first; add older seasons while rows and bytes stay inside the limits.

    The row limit is the 200k target (under the codec's 250k bound); the byte limit is the
    smaller of the codec's per-partition bound and what the shared index budget has left.
    A season either fits whole or is held (OVER_BUDGET); once one is held, older ones are too.

    ``held_back``: seasons held OVER_BUDGET by an earlier publication. With ``reentry`` false they
    stay held even when they would now fit (the owner decides on older seasons), and so do the
    older seasons after them. ``sizes`` (optional) receives {season: rows} for the report.
    """
    held_back = set(held_back)
    included, held, records, used_bytes, over = [], [], [], 0, False
    for season in sorted(lines_by_season, key=normalise_season, reverse=True):
        season_rejected: list[dict] = []
        candidate = records_from_lines(lines_by_season[season], rejected=season_rejected, linking=linking)
        size = _approx_bytes(candidate)
        if sizes is not None:
            sizes[season] = {"rows": len(candidate), "bytes": size}
        if not candidate:
            held.append(season)  # nothing publishable; does not hold back older seasons
            continue
        if season in held_back and not reentry:
            over = True
            held.append(season)
            continue
        if (not over and len(records) + len(candidate) <= row_limit
                and used_bytes + size <= byte_limit):
            included.append(season)
            records.extend(candidate)
            used_bytes += size
            if rejected is not None:
                rejected.extend({"season": season, **item} for item in season_rejected)
        else:
            over = True
            held.append(season)
    return included, held, records


async def restage_reclassified(store, lines: list[dict]) -> dict[tuple[str, str], dict]:
    """Re-apply the parallel rules to staged lines and store the lines that change (no crawl).

    The staged line is what the parallels list and picture look-ups read, so it is updated too,
    not only the published rows.
    """
    changed = {}
    restaged = await asyncio.to_thread(lambda: [reclassify_staged_line(line) for line in lines])
    for line, new in zip(lines, restaged):
        if new is line:
            continue
        await store.put_line(line_stage_from_json(new), parser_revision=PARSER_REVISION,
                             fetched_at=datetime.now(timezone.utc))
        changed[(line["season"], line["line_slug"])] = new
    return changed


async def recheck_staging_seasons(store) -> list[str]:
    """Mark STAGING seasons COMPLETE when every listed line is staged and the season now passes
    ``validate_season`` (for example 2023-24, held only by one unreadable line). No requests."""
    if not load_enabled():
        raise PermissionError(LOAD_FLAG + " is not enabled; nothing changed")
    state = await store.seasons_state()
    finished = await store.finished_lines(PARSER_REVISION)
    completed = []
    for season, known in state.items():
        slugs = list(known.get("line_slugs") or [])
        if known.get("status") != "STAGING" or not slugs:
            continue
        if any((season, slug) not in finished for slug in slugs):
            continue  # still being crawled: never publish half a season
        problem, left_out = await asyncio.to_thread(validate_season, await store.staged_lines([season]), slugs)
        if problem is None:
            await store.mark_season(season, "COMPLETE", note=_season_note(left_out))
            completed.append(season)
    return completed


LINKS_MARKER = ";links=v1"
HIDES_MARKER = ";hides="


def publication_modes(*, linking: bool, hidden: Iterable[tuple[str, str]] | None) -> str:
    """Marker written after PARSER_REVISION in the revision: empty with every switch off, so the
    revision (and the publication) is exactly today's. A change of mode makes the job republish."""
    from .football_line_hides import hidden_digest
    marker = LINKS_MARKER if linking else ""
    if hidden:
        marker += HIDES_MARKER + hidden_digest(hidden)
    return marker


def _published_modes(state: dict) -> set[str]:
    modes = set()
    for value in state.values():
        revision = str(value.get("published_revision") or "")
        if value.get("status") == "PUBLISHED" and revision.startswith(PARSER_REVISION):
            modes.add(revision[len(PARSER_REVISION):].split(";seasons=", 1)[0])
    return modes


async def _hidden_lines(store) -> dict[tuple[str, str], dict]:
    """Active line hides while TCG_FOOTBALL_CHECKLIST_LINE_HIDES_ENABLED is on, else {}.

    With the switch on and the hides unreadable (migration missing) this raises, so nothing is
    published and the live generation stays as it is (fail closed)."""
    from . import football_line_hides as hides
    if not hides.enabled():
        return {}
    reader = getattr(store, "hidden_lines", None)
    if reader is None:
        raise hides.MigrationMissing("this stage store cannot read line hides")
    return await reader()


def _publication_inputs(staged: list[dict], hidden) -> tuple[list[dict], list[dict], list[dict]]:
    lines = [line for line in publishable_lines(staged) if (line["season"], line["line_slug"]) not in hidden]
    left_out = [{"season": line["season"], "line_slug": line["line_slug"], "reason": line_skip_reason(line)}
                for line in staged if line_skip_reason(line)]
    hidden_out = [{"season": line["season"], "line_slug": line["line_slug"], "reason": "hidden: non-UK product",
                   "rows": sum(len(s.get("cards") or []) for s in line.get("subsets") or [])}
                  for line in staged if (line["season"], line["line_slug"]) in hidden]
    return lines, left_out, hidden_out


def _lines_digest(lines: Iterable[dict]) -> str:
    return hashlib.sha256("\n".join(sorted(
        json.dumps(line, sort_keys=True, ensure_ascii=False) for line in lines)).encode()).hexdigest()


async def publish_staged(pool, actor, *, store=None, object_store=None) -> dict:
    """Publish every COMPLETE/PUBLISHED season as the football partition, newest first.

    Seasons that do not fit the row target or the remaining shared index budget are marked
    OVER_BUDGET (never a silent partial season). Platform admin only, flag required.

    20 Dec 2026 switches (each default off; all off = exactly the publication of before):
      * PARALLEL_LINKING_FLAG: parallel / duplicate pages are not rows (football_parallel_links).
        After the new generation is live, each changed staged line gets the new parallels and
        aliases ADDED to its parallels list (no subset page is removed from staging), so the
        signed-in parallels list offers them.
      * football_line_hides.FLAG: hidden lines are left out.
      * HELD_REENTRY_FLAG: seasons held OVER_BUDGET may come back in when they now fit; off, they
        stay held whatever space the two switches above free.
    """
    if not load_enabled():
        raise PermissionError(LOAD_FLAG + " is not enabled; nothing published")
    from . import r2_first_catalogue as codec, r2_first_import, r2_first_service as service
    from .football_parallel_links import stored_line
    from .r2_first_sources import source_descriptor
    store = store or PgStageStore(pool, actor)
    linking, reentry = parallel_linking_enabled(), held_reentry_enabled()
    state = await store.seasons_state()
    ready = [s for s, v in state.items() if v["status"] in {"COMPLETE", "PUBLISHED", "OVER_BUDGET"}]
    if not ready:
        return {"status": "NOTHING_READY"}
    hidden = await _hidden_lines(store)
    staged = await store.staged_lines(ready)
    restaged = await restage_reclassified(store, staged)
    staged = [restaged.get((line["season"], line["line_slug"]), line) for line in staged]
    lines, left_out, hidden_out = await asyncio.to_thread(_publication_inputs, staged, hidden)
    by_season: dict[str, list[dict]] = {}
    for line in lines:
        by_season.setdefault(line["season"], []).append(line)
    other_bytes = 0
    if pool is not None:
        async with _admin_connection(pool, actor) as connection:
            other_bytes = int(await connection.fetchval("""
                select coalesce(sum(raw_bytes),0) from tcg_private.r2_first_catalogue_publications
                where active and (provider,system_code,language)<>($1,$2,$3)
                """, PROVIDER, SYSTEM_CODE, LANGUAGE))
    byte_limit = min(codec.MAX_RAW_BYTES, service.MAX_ACTIVE_RAW_BYTES - other_bytes)
    rejected: list[dict] = []
    held_back = {s for s, v in state.items() if v["status"] == "OVER_BUDGET"}
    included, held, records = await asyncio.to_thread(
        plan_publication, by_season, row_limit=min(ROW_TARGET, codec.MAX_ROWS), byte_limit=byte_limit,
        rejected=rejected, linking=linking, held_back=held_back, reentry=reentry)
    for season in held:
        await store.mark_season(season, "OVER_BUDGET", note="does not fit the catalogue limits"
                                if season not in held_back or reentry else
                                "held: older seasons are not re-entered (owner decision pending)")
    if not records:
        return {"status": "NOTHING_FITS", "held": held, "lines_left_out": left_out[:100],
                "cards_left_out": len(rejected)}
    descriptor = source_descriptor(PROVIDER)
    digest = await asyncio.to_thread(_lines_digest, [line for line in lines if line["season"] in included])
    modes = publication_modes(linking=linking, hidden=list(hidden))
    revision = f"{PARSER_REVISION}{modes};seasons={','.join(included)};sha256:{digest}"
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
    finally:
        snapshot.close()
    notes = {}
    for item in left_out:
        notes.setdefault(item["season"], []).append(item)
    for season in included:
        await store.mark_season(season, "PUBLISHED", revision=revision[:200],
                                note=_season_note(notes.get(season, [])))
    links_recorded, links_error = [], None
    if linking:
        # Only now that the new generation is live: record the parallels on the staged lines.
        for line in lines:
            if line["season"] not in included:
                continue
            try:
                new = await asyncio.to_thread(stored_line, line)
                if new is not line:
                    await store.put_line(line_stage_from_json(new), parser_revision=PARSER_REVISION,
                                         fetched_at=datetime.now(timezone.utc))
                    links_recorded.append(f"{line['season']}/{line['line_slug']}")
            except Exception as exc:  # noqa: BLE001 - the publication is live; the next publish retries
                links_error = f"{line['season']}/{line['line_slug']}: {_reason(exc)}"[:300]
                log.error("FOOTBALL_CHECKLIST_LINKS_NOT_RECORDED %s", links_error)
    # Production shows WARNING and above only: the outcome is one short warning line.
    log.warning("%s", "FOOTBALL_CHECKLIST_PUBLISHED " + json.dumps({
        "generation": result.get("generation"), "record_count": len(records),
        "searchable_records": smoke["total"], "seasons": included, "held": held,
        "parallel_linking": linking, "lines_links_recorded": len(links_recorded) if linking else None,
        "links_record_error": links_error, "lines_hidden": len(hidden_out),
        "rows_hidden": sum(i["rows"] for i in hidden_out), "revision_modes": modes}, sort_keys=True, default=str)[:900])
    return {**result, "source": PROVIDER, "seasons": included, "held": held,
            "rows": len(records), "searchable_records": smoke["total"],
            "lines_restaged": sorted(f"{s}/{slug}" for s, slug in restaged),
            "lines_left_out": left_out[:100], "cards_left_out": len(rejected),
            "cards_left_out_sample": rejected[:20],
            **({"parallel_linking": True, "lines_links_recorded": len(links_recorded),
                "links_record_error": links_error} if linking else {}),
            **({"lines_hidden": len(hidden_out), "rows_hidden": sum(i["rows"] for i in hidden_out)}
               if hidden else {})}


async def dry_run_report(store, *, other_bytes: int, hidden: dict | None = None,
                         linking: bool = True) -> dict:
    """What publishing with parallel linking (and the given hides) would change. Writes nothing.

    Reads the staged lines of every COMPLETE/PUBLISHED/OVER_BUDGET season and compares, per line,
    today's rows with the rows after linking; then the season plan today vs with linking, with
    held seasons kept held, and which held seasons WOULD re-enter if HELD_REENTRY_FLAG were on.
    """
    state = await store.seasons_state()
    ready = [s for s, v in state.items() if v["status"] in {"COMPLETE", "PUBLISHED", "OVER_BUDGET"}]
    staged = await store.staged_lines(ready)
    return await asyncio.to_thread(_dry_run_result, state, staged, other_bytes=other_bytes,
                                   hidden=hidden, linking=linking)


def _dry_run_result(state: dict, staged: list[dict], *, other_bytes: int, hidden: dict | None,
                    linking: bool) -> dict:
    """dry_run_report's sums: minutes of pure Python on the full library, so never on the event loop."""
    from . import r2_first_catalogue as codec, r2_first_service as service
    from .football_parallel_links import line_report
    # The older rule's restage, applied in memory only (publishing would store it).
    staged = [reclassify_staged_line(line) for line in staged]
    hidden = hidden or {}
    current_lines, _, _ = _publication_inputs(staged, {})
    new_lines, left_out, hidden_out = _publication_inputs(staged, hidden)
    per_line = [line_report(line) for line in current_lines]
    for item in per_line:
        item["hidden"] = (item["season"], item["line_slug"]) in hidden
        item["season_status"] = state.get(item["season"], {}).get("status")
    byte_limit = min(codec.MAX_RAW_BYTES, service.MAX_ACTIVE_RAW_BYTES - other_bytes)
    row_limit = min(ROW_TARGET, codec.MAX_ROWS)
    held_back = {s for s, v in state.items() if v["status"] == "OVER_BUDGET"}

    def plan(lines, use_links, reentry):
        by_season: dict[str, list[dict]] = {}
        for line in lines:
            by_season.setdefault(line["season"], []).append(line)
        sizes: dict = {}
        included, held, records = plan_publication(by_season, row_limit=row_limit, byte_limit=byte_limit,
                                                   linking=use_links, held_back=held_back,
                                                   reentry=reentry, sizes=sizes)
        return {"seasons": included, "held": held, "rows": len(records),
                "bytes": _approx_bytes(records), "season_rows": sizes}
    today = plan(current_lines, False, False)
    after = plan(new_lines, linking, False)
    if_reentry = plan(new_lines, linking, True)
    published = [i for i in per_line if i["season"] in today["seasons"] and not i["hidden"]]
    totals = {key: sum(i[key] for i in published) for key in (
        "rows_before", "rows_after", "distinct_cards", "parallel_pages_attached", "parallel_rows_removed",
        "duplicate_pages_collapsed", "duplicate_rows_removed", "pages_kept_unsure", "rows_kept_unsure")}
    return {"writes": "NONE", "parallel_linking": linking, "lines_hidden": len(hidden_out),
            "rows_hidden": sum(i["rows"] for i in hidden_out),
            "today": today, "after": after,
            "published_seasons_totals": totals,
            "would_reenter_if_allowed": [
                {"season": s, "rows": if_reentry["season_rows"].get(s, {}).get("rows")}
                for s in if_reentry["seasons"] if s not in after["seasons"]],
            "reentry_switch": HELD_REENTRY_FLAG, "reentry_enabled": held_reentry_enabled(),
            "lines": sorted(per_line, key=lambda i: i["rows_after"] - i["rows_before"]),
            "lines_left_out": left_out[:100]}


# --------------------------------------------------------------------------- background job
# This job runs inside the web server. Anything that walks the whole library must go through
# asyncio.to_thread: on 24 and 29 Dec 2026 the dry-run report ran on the event loop, so every
# request waited for up to four minutes (tests/test_football_off_event_loop.py).

JOB_LOCK = 847220131
DAILY_REQUESTS_ENV = "TCG_FOOTBALL_CHECKLIST_DAILY_REQUESTS"
DEFAULT_DAILY_REQUESTS = 6000
LOOP_FIRST_DELAY_SECONDS = 600
LOOP_SECONDS = 3600


def daily_request_ceiling() -> int:
    raw = os.getenv(DAILY_REQUESTS_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_DAILY_REQUESTS
    except ValueError:
        value = DEFAULT_DAILY_REQUESTS
    return max(0, min(value, 30000))


TODAY_SQL = """
select coalesce(sum(coalesce((report->>'requests')::integer,0)),0)::integer as used,
       coalesce(bool_or(coalesce((report->>'blocked')::boolean,false)),false) as blocked
from tcg.reference_sync_runs
where source=$1 and started_at >= date_trunc('day', now())
"""

# Block back-off (20 Dec 2026). The site answered with a challenge page at the same point on
# 17, 18, 19 and 20 Dec; stopping only "for today" sent the job back into the block every
# night. Owner rule: a block is never worked around. After a block the crawl now rests
# 1, 2, 4, 8, 16 then 30 days (doubling per block in a row, from the last block). Only runs
# that asked the site count (publish-only receipts ask nothing), and a run that stopped on our
# own request budget is not a block. Publishing what is already staged carries on meanwhile.
BLOCK_BACKOFF_FIRST_DAYS = 1
BLOCK_BACKOFF_MAX_DAYS = 30
BLOCK_HISTORY_SQL = """
select started_at, coalesce((report->>'blocked')::boolean,false)
       and coalesce(report->>'stop_reason','') not like '%Request budget for this run reached%' as blocked
from tcg.reference_sync_runs
where source=$1 and coalesce((report->>'requests')::integer,0)>0
order by started_at desc limit 12
"""


def block_backoff(history, now: datetime) -> tuple[int, datetime | None]:
    """``(blocks in a row, crawl allowed again at)`` from the newest crawl receipts first.

    No block in the newest receipt means no back-off: ``(0, None)``.
    """
    streak, last = 0, None
    for row in history:
        if not row["blocked"]:
            break
        streak += 1
        last = last or row["started_at"]
    if not streak:
        return 0, None
    days = min(BLOCK_BACKOFF_MAX_DAYS, BLOCK_BACKOFF_FIRST_DAYS * 2 ** (streak - 1))
    until = last + timedelta(days=days)
    return streak, (until if until > now else None)


async def _migration_ready(connection) -> bool:
    return bool(await connection.fetchval(
        "select to_regprocedure('tcg_private.football_checklist_put_line(jsonb,text,text,timestamp with time zone)') is not null"))


async def run_job_once(pool, actor, *, client: httpx.AsyncClient | None = None, store=None,
                       sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                       publish=publish_staged, now: datetime | None = None) -> dict:
    """One pass: crawl within today's remaining requests, then publish newly complete seasons."""
    from .database_capacity import operator_bulk_hold_requested
    from .job_database import lock_session
    if not load_enabled():
        return {"status": "DISABLED"}
    if operator_bulk_hold_requested():
        return {"status": "BULK_HOLD"}
    async with _admin_connection(pool, actor) as connection:
        if not await _migration_ready(connection):
            return {"status": "MIGRATION_MISSING"}
        today = await connection.fetchrow(TODAY_SQL, PROVIDER)
        history = await connection.fetch(BLOCK_HISTORY_SQL, PROVIDER)
    blocks, resting_until = block_backoff(history, now or datetime.now(timezone.utc))
    remaining = daily_request_ceiling() - int(today["used"])
    if resting_until is not None or today["blocked"]:
        # The site refused us: it is not asked again until the back-off ends. Nothing staged is
        # lost; publishing below needs no request to the site.
        remaining = 0
    backoff = ({"blocks_in_a_row": blocks, "crawl_resumes_at": resting_until.isoformat()}
               if resting_until is not None else None)
    async with lock_session(pool) as lock:
        if not await lock.fetchval("select pg_try_advisory_lock($1)", JOB_LOCK):
            return {"status": "ALREADY_RUNNING"}
        try:
            store = store or PgStageStore(pool, actor)
            report = None
            if remaining > 0:
                own_client = client is None
                http = client or httpx.AsyncClient()
                try:
                    fetcher = PoliteFetcher(http, max_requests=remaining, sleep=sleep)
                    # crawl() records every failure in its own receipt and does not raise.
                    report = await crawl(fetcher, store, dry_run=False)
                finally:
                    if own_client:
                        await http.aclose()
            # Publishing never depends on the crawl succeeding: seasons already COMPLETE (or
            # STAGING seasons that now pass the line-skipping rules) publish even when the site
            # is down. A publish failure is written into the same receipt with its reason.
            published, run_id = None, report.run_id if report else None
            # Owner-approved non-UK hides, recorded by the job itself (switch, default off).
            await apply_line_hides_job(pool, actor, store)
            try:
                rechecked = await recheck_staging_seasons(store)
                state = await store.seasons_state()
                if any(v["status"] == "COMPLETE" for v in state.values()) or await _modes_changed(store, state):
                    published = await publish(pool, actor, store=store)
                    if rechecked:
                        published = {**published, "seasons_rechecked": rechecked}
            except Exception as exc:  # noqa: BLE001 - recorded below, retried next hour
                published = {"status": "FAILED", "reason": _reason(exc)}
                log.error("FOOTBALL_CHECKLIST_PUBLISH_FAILED %s", published["reason"])
            if published is not None:
                await _record_publish(store, report, run_id, published)
            await log_dry_run_job(pool, actor, store)
            if report is None and (backoff or today["blocked"]):
                crawl_state = {"status": "BLOCKED_BACKOFF", **(backoff or {"reason": "blocked earlier today"})}
                if published is None:
                    return {"status": "BLOCKED_BACKOFF", "crawl": crawl_state}
            else:
                crawl_state = report.as_dict() if report else {"status": "DAILY_REQUEST_CEILING"}
            return {"status": "RAN", "crawl": crawl_state, "published": published}
        finally:
            await lock.execute("select pg_advisory_unlock($1)", JOB_LOCK)


async def _modes_changed(store, state: dict) -> bool:
    """True when the live publication was made under other switches (linking / hides) than now,
    so turning a switch on or off republishes on the next hourly pass. All switches off and a
    publication made before 20 Dec: no change (nothing republishes)."""
    modes = _published_modes(state)
    if not modes:
        return False
    try:
        hidden = await _hidden_lines(store)
    except Exception as exc:  # noqa: BLE001 - unreadable hides: do not republish (fail closed)
        log.error("FOOTBALL_CHECKLIST_HIDES_UNREADABLE %s", _reason(exc))
        return False
    return modes != {publication_modes(linking=parallel_linking_enabled(), hidden=list(hidden))}


# --------------------------------------------------------------------------- job-side dry run / hides
# 20 Dec 2026: the lead cannot call founder routes, so the hourly job can (1) log the
# parallel-linking and line-hides dry runs in bounded Railway log lines, changing nothing, and
# (2) record the owner-approved hide list through the migration's own functions as the
# maintenance actor (a platform admin: checked read-only in production on 20 Dec 2026).
DRY_RUN_LOG_FLAG = "TCG_FOOTBALL_CHECKLIST_DRY_RUN_LOG_ENABLED"
HIDES_APPLY_FLAG = "TCG_FOOTBALL_CHECKLIST_LINE_HIDES_APPLY_ENABLED"
DRY_RUN_SAMPLE_LINKS = 40
LOG_LINE_LIMIT = 900
_DRY_RUN_SEEN: dict[str, str | None] = {"digest": None}


class _CachedStage:
    """Reads the stage store once; every read after that comes from memory (no writes possible)."""

    def __init__(self, store):
        self._store, self._state, self._lines = store, None, {}

    async def seasons_state(self):
        if self._state is None:
            self._state = await self._store.seasons_state()
        return self._state

    async def staged_lines(self, seasons):
        wanted = list(seasons)
        missing = [s for s in wanted if s not in self._lines]
        if missing:
            for line in await self._store.staged_lines(missing):
                self._lines.setdefault(line["season"], []).append(line)
            for season in missing:
                self._lines.setdefault(season, [])
        return [line for season in wanted for line in self._lines[season]]


def _bounded(text: str) -> str:
    return text if len(text) <= LOG_LINE_LIMIT else text[:LOG_LINE_LIMIT - 3] + "..."


def linked_pages_sample(lines: Iterable[dict], limit: int = DRY_RUN_SAMPLE_LINKS) -> list[dict]:
    """A deterministic sample of linked pages: page -> parent, parallel name, cards moved / kept."""
    from .football_parallel_links import KIND_PARALLEL, LINK_VIA, plan_parallel_links
    found = []
    for line in lines:
        plan = plan_parallel_links(line)
        if not plan["pages"]:
            continue
        names = {s.get("set_id"): str(s.get("subset") or "") for s in line.get("subsets") or [] if isinstance(s, dict)}
        page_of = {c.get("checklist_id"): s.get("set_id") for s in line.get("subsets") or [] if isinstance(s, dict)
                   for c in s.get("cards") or [] if isinstance(c, dict)}
        moved: dict[int, int] = {}
        for checklist_id in plan["absorbed"]:
            moved[page_of.get(checklist_id)] = moved.get(page_of.get(checklist_id), 0) + 1
        for sid, kind in plan["pages"].items():
            entries = [p for p in plan["parallels"] if p.get("set_id") == sid and p.get("via") == LINK_VIA]
            if kind != KIND_PARALLEL:
                alias = next((a for a in plan["aliases"] if a["set_id"] == sid), None)
                parent, parallel = (names.get(alias["parent_set_id"]) if alias else None), "(duplicate page)"
            else:
                parent = " + ".join(sorted({names.get(e["parent_set_id"], "?") for e in entries})) or "?"
                parallel = entries[0]["name"] if entries else "?"
            total = sum(1 for c in page_of.values() if c == sid)
            key = hashlib.sha256(f"{line.get('season')}/{line.get('line_slug')}/{sid}".encode()).hexdigest()
            found.append((key, {"season": line.get("season"), "line_slug": line.get("line_slug"),
                                "page": names.get(sid, "?"), "parent": parent, "parallel": parallel,
                                "kind": kind, "cards_moved": moved.get(sid, 0),
                                "cards_kept": total - moved.get(sid, 0)}))
    return [item for _, item in sorted(found, key=lambda pair: pair[0])[:limit]]


async def _other_bytes(pool, actor) -> int:
    if pool is None:
        return 0
    async with _admin_connection(pool, actor) as connection:
        return int(await connection.fetchval("""
            select coalesce(sum(raw_bytes),0) from tcg_private.r2_first_catalogue_publications
            where active and (provider,system_code,language)<>($1,$2,$3)
            """, PROVIDER, SYSTEM_CODE, LANGUAGE) or 0)


def _dry_run_digest(state: dict, staged: list[dict], active: Iterable[tuple[str, str]]) -> str:
    # Line by line: one json.dumps of the whole library holds the interpreter lock throughout.
    digest = hashlib.sha256()
    for part in (state, sorted(f"{s}/{l}" for s, l in active), *staged):
        digest.update(json.dumps(part, sort_keys=True, default=str, ensure_ascii=False).encode() + b"\n")
    return digest.hexdigest()


async def log_dry_run_job(pool, actor, store, *, force: bool = False) -> dict:
    """Log the parallel-linking and line-hides dry runs (TCG_FOOTBALL_CHECKLIST_DRY_RUN_LOG_ENABLED).

    Once per process, and again only when the staged data or the active hides change. Reads
    only; a failure logs FOOTBALL_CHECKLIST_DRY_RUN_FAILED and changes nothing. Never raises.
    """
    if not _switch(DRY_RUN_LOG_FLAG):
        return {"status": "DISABLED"}
    from . import football_line_hides as hides
    try:
        reader = _CachedStage(store)
        state = await reader.seasons_state()
        staged = await reader.staged_lines(sorted(state))
        try:
            active = await store.hidden_lines() if hasattr(store, "hidden_lines") else {}
        except hides.MigrationMissing:
            active = {}
        digest = await asyncio.to_thread(_dry_run_digest, state, staged, active)
        if digest == _DRY_RUN_SEEN["digest"] and not force:
            return {"status": "UNCHANGED"}
        report = await dry_run_report(reader, other_bytes=await _other_bytes(pool, actor), hidden=active,
                                      linking=True)
        plan = await asyncio.to_thread(hides.dry_run, staged, state, active.keys())
        totals = report["published_seasons_totals"]
        log.warning("%s", _bounded("FOOTBALL_CHECKLIST_DRY_RUN_TOTALS " + json.dumps({
            "rows_before": totals["rows_before"], "rows_after": totals["rows_after"],
            "distinct_cards": totals["distinct_cards"], "pages_linked": totals["parallel_pages_attached"],
            "rows_linked": totals["parallel_rows_removed"], "duplicate_pages": totals["duplicate_pages_collapsed"],
            "duplicate_rows": totals["duplicate_rows_removed"], "kept_unsure_rows": totals["rows_kept_unsure"],
            "seasons_today": report["today"]["seasons"], "publication_rows_today": report["today"]["rows"],
            "publication_rows_after": report["after"]["rows"],
            "would_reenter_if_allowed": report["would_reenter_if_allowed"],
            "hides_planned": {"lines": plan["lines"], "rows": plan["rows"],
                              "by_category": {k: f"{v['lines']}/{v['rows']}" for k, v in plan["by_category"].items()}},
            "hides_active": len(active), "hides_held_season_matches": len(plan["held_season_matches"]),
            "hides_ambiguous": len(plan["ambiguous"])}, sort_keys=True)))
        changed = [item for item in report["lines"] if item["rows_after"] != item["rows_before"]]
        for item in changed:
            log.warning("%s", _bounded(
                f"FOOTBALL_CHECKLIST_DRY_RUN_LINE season={item['season']} slug={item['line_slug']} "
                f"status={item.get('season_status')} before={item['rows_before']} after={item['rows_after']} "
                f"distinct={item['distinct_cards']} pages_linked={item['parallel_pages_attached']} "
                f"duplicates={item['duplicate_pages_collapsed']} kept_unsure={item['rows_kept_unsure']}"))
        published = set(report["today"]["seasons"])
        sample = await asyncio.to_thread(
            linked_pages_sample, [line for line in staged if line.get("season") in published])
        for item in sample:
            log.warning("%s", _bounded(
                f"FOOTBALL_CHECKLIST_DRY_RUN_LINK season={item['season']} slug={item['line_slug']} "
                f"page=\"{item['page']}\" -> parent=\"{item['parent']}\" parallel=\"{item['parallel']}\" "
                f"kind={item['kind']} cards_moved={item['cards_moved']} cards_kept={item['cards_kept']}"))
        for item in plan["included"] + plan["held_season_matches"] + plan["ambiguous"]:
            log.warning("%s", _bounded(
                f"FOOTBALL_CHECKLIST_DRY_RUN_HIDE season={item['season']} slug={item['line_slug']} "
                f"rows={item['rows']} status={item['season_status']} "
                f"decision={'HIDE' if item in plan['included'] else 'LISTED_ONLY'} "
                f"category={item.get('category') or '-'} already={item['already_hidden']}"
                + (f" why=\"{item['why']}\"" if item.get("why") else "")))
        _DRY_RUN_SEEN["digest"] = digest
        return {"status": "LOGGED", "lines_changed": len(changed), "links_sampled": len(sample)}
    except Exception as exc:  # noqa: BLE001 - a log-only job never changes anything or fails the pass
        log.error("FOOTBALL_CHECKLIST_DRY_RUN_FAILED type=%s", type(exc).__name__)
        return {"status": "FAILED", "error_class": type(exc).__name__}


async def apply_line_hides_job(pool, actor, store) -> dict:
    """Record the owner-approved hide list (TCG_FOOTBALL_CHECKLIST_LINE_HIDES_APPLY_ENABLED).

    Exactly football_line_hides.dry_run's ``included`` lines (published seasons; never held-season
    or ambiguous matches), through tcg_private.football_line_hide_put as the maintenance actor,
    idempotently. Fails closed (logged, nothing written) when the migration is missing or the
    actor is not a platform admin. Showing or hiding still waits for the hides switch. Never raises.
    """
    if not _switch(HIDES_APPLY_FLAG):
        return {"status": "DISABLED"}
    from . import football_line_hides as hides
    try:
        state = await store.seasons_state()
        staged = await store.staged_lines(sorted(state))
        async with _admin_connection(pool, actor) as connection:
            try:
                current = await hides.active(connection)
            except hides.MigrationMissing:
                log.error("FOOTBALL_LINE_HIDES_APPLY_SKIPPED reason=MIGRATION_MISSING")
                return {"status": "MIGRATION_MISSING"}
            plan = await asyncio.to_thread(hides.dry_run, staged, state, current.keys())
            async with connection.transaction():
                result = await hides.apply(connection, plan, confirm=hides.CONFIRM_WORD)
        written = result["written"]
        log.warning("FOOTBALL_LINE_HIDES_APPLIED lines=%s rows=%s already=%s refused=%s",
                    len(written), sum(i["rows"] for i in written), len(result["unchanged"]),
                    ",".join(f"{i['season']}/{i['line_slug']}" for i in result["refused_held"])[:600] or 0)
        return {"status": "APPLIED", "written": len(written), "already": len(result["unchanged"]),
                "refused": len(result["refused_held"])}
    except Exception as exc:  # noqa: BLE001 - fail closed: the transaction rolled back, nothing hidden
        sqlstate = getattr(exc, "sqlstate", None)
        reason = "NOT_PLATFORM_ADMIN" if sqlstate == "42501" else "ERROR"
        log.error("FOOTBALL_LINE_HIDES_APPLY_FAILED reason=%s type=%s sqlstate=%s", reason,
                  type(exc).__name__, sqlstate or "-")
        return {"status": "FAILED", "reason": reason}


async def _record_publish(store, report: CrawlReport | None, run_id: str | None, published: dict) -> None:
    """Add the publish outcome to this run's receipt (or a publish-only receipt when no crawl ran)."""
    try:
        if report is None or run_id is None:
            report = CrawlReport(dry_run=False, status="COMPLETE", stop_reason="DAILY_REQUEST_CEILING")
            run_id = await store.start_run()
        report.publish = json.loads(json.dumps(published, default=str))
        status = report.status
        if published.get("status") == "FAILED":
            status = "FAILED"
            report.stop_reason = (report.stop_reason + "; " if report.stop_reason else "") + \
                "publish " + str(published.get("reason"))[:200]
        await store.finish_run(run_id, status, report.as_dict())
    except Exception as exc:  # noqa: BLE001 - the log line still carries the outcome
        log.error("FOOTBALL_CHECKLIST_RECEIPT_FAILED %s", _reason(exc))


async def run_loop(pool, actor) -> None:
    """Started from main.py. Hourly; does nothing while the flag is off or the migration is missing."""
    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    while True:
        try:
            result = await run_job_once(pool, actor)
            if result.get("status") == "RAN":
                log.warning("FOOTBALL_CHECKLIST_JOB %s", json.dumps(result, sort_keys=True, default=str)[:2000])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - background loop must keep running
            log.error("FOOTBALL_CHECKLIST_JOB_FAILED type=%s detail=%s", type(exc).__name__, str(exc)[:300])
        await asyncio.sleep(LOOP_SECONDS)


# --------------------------------------------------------------------------- pictures

_PICTURE_PATH = re.compile(r"/Soccer/[0-9]{4}(?:-[0-9]{2})?/([1-9][0-9]{0,9})/front_([1-9][0-9]{0,11})\.jpg")


def picture_source_for(record: dict) -> str | None:
    """The provider picture address of exactly this card, or None.

    Must pass the allowed-host gate (catalogue_browser.provider_reference_artwork_url) and name
    this record's own subset and checklist id, so a base-card picture can never be attached to
    a parallel or another card.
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
    return user_connection(pool, UUID(str(actor)), "football-checklist-job")
