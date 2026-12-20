"""Football pictures and prices from CardSight, on demand for the card a person views (20 Dec 2026).

Owner decisions (20 Dec 2026): football cards need pictures and prices; CardSight's official
pictures are THE football picture source (eBay listing photos are not shown); pictures of cards a
user has actually viewed may be kept on our side while we are a CardSight customer, and deleted if
we stop. Read with docs/FOOTBALL_CARDSIGHT_LIVE_20261220.md and docs/CARDSIGHT_STOPGAP_20261203.md.

CardSight's terms (https://cardsight.ai/terms, updated 29 Nov 2026, and the notice on its image
endpoint) shape everything here:

* Showing CardSight data and pictures in our app is allowed. "Cached Data" (3(c)) may be kept "on
  a limited, short-term basis for the sole purpose of improving the performance and user
  experience", regularly purged or refreshed, limited to what is strictly necessary, never the
  entirety of a database or an entire genre subset, and deleted when the subscription ends.
* Downloading, caching or storing data or pictures to create or populate a database, catalogue or
  dataset is forbidden (3(b)(xiii)-(xiv)); pictures are thumbprinted and programmatic extraction
  gets accounts banned.

So:

* CardSight is asked only about the one card a person is looking at (a tile that scrolled into
  view, a details sheet, an item screen). There is no batch, prefetch, crawl or warm-up path, and
  no code that walks a set or a release (tests pin this).
* Answers are kept twice, both short-lived: in this process's memory (at most 6 hours) and in
  ``tcg_private.football_cardsight_cache`` (migration 20261220120000) so a deploy does not refetch
  everything: the picture and the card match for 7 days (setting, at most 30), the computed price
  figure for 24 hours (never CardSight's raw records). Expired rows are purged on a schedule;
  the table refuses to hold more than half of any one of our checklist subsets, and has total
  caps. A founder purge-all deletes every row (subscription end).
* Nothing here reaches the shown-price table, the value sort, coverage counts, recognition,
  fingerprint or training evidence, settlement, Store Price, listings or listing pictures, and no
  log line carries CardSight's names, numbers, ids, titles, prices or pictures.
* Fail closed: an ambiguous or missing match, a provider error, an unknown currency or a used
  allowance means no picture (the normal placeholder) and no price.

Identity (CLAUDE.md section 9): one of our checklist cards is matched to exactly one CardSight
card only when season, product line, subset, card number and player all agree; a parallel only
when its name and print run agree with exactly one CardSight parallel of that card. A parallel
never gets the base card's picture or price, nor the reverse.

Switches (all default off): ``TCG_FOOTBALL_CARDSIGHT_PICTURES_ENABLED`` (details and item
screens), ``TCG_FOOTBALL_CARDSIGHT_GRID_PICTURES_ENABLED`` (browse and search tiles; needs the
pictures switch), ``TCG_FOOTBALL_CARDSIGHT_PRICES_ENABLED``. Allowance:
``TCG_FOOTBALL_CARDSIGHT_MONTHLY_CALLS`` (default 2,000 billed calls) inside the plan's
``TCG_CARDSIGHT_MONTHLY_ALLOWANCE`` (5,000, shared with the scanner): every billed call is counted
against both before it is made and refused when either is used. Picture calls (not billed when
measured) have their own cap, ``TCG_FOOTBALL_CARDSIGHT_MONTHLY_PICTURES`` (default 10,000).
"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import io
import json
import logging
import os
import re
import time
import unicodedata
from collections import Counter, OrderedDict, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Awaitable, Callable, Protocol

import httpx

from . import cardsight

log = logging.getLogger(__name__)

PROVIDER = "sportscardchecklist"
SYSTEM_CODE = "SPORTS_CARDS"
SOCCER_SEGMENT = "Soccer"
SOURCE = "CARDSIGHT"
PICTURE_ROUTE = "/api/v1/catalogue-browser/football-live-picture"
PRICE_ROUTE = "/api/v1/catalogue-browser/football-live-price"
MAX_IMAGE_BYTES = 2_000_000
MEMORY_TTL_SECONDS = 6 * 3600.0
NEGATIVE_TTL_SECONDS = 24 * 3600.0
_KEY = re.compile(r"x:[a-f0-9]{64}")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_SET_ID = re.compile(r"scc-([1-9][0-9]{0,9})")
_CHECKLIST_ID = re.compile(r"sportscardchecklist:([1-9][0-9]{0,11})")


# ------------------------------------------------------------------ settings
def _flag(name: str) -> bool:
    return (os.getenv(name) or "false").strip().lower() in {"1", "true", "yes", "on"}


def _number(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float((os.getenv(name) or "").strip() or default)
    except ValueError:
        log.warning("FOOTBALL_CARDSIGHT_CONFIG_INVALID name=%s", name)
        value = default
    return min(max(value, low), high)


@dataclasses.dataclass(frozen=True)
class LiveConfig:
    pictures: bool = False
    grid_pictures: bool = False
    prices: bool = False
    api_key: str | None = None
    base_url: str = cardsight.DEFAULT_BASE_URL
    monthly_calls: int = 2000
    monthly_pictures: int = 10000
    main_allowance: int | None = 5000
    allow_overage: bool = False
    picture_ttl_seconds: float = 7 * 86400.0      # pictures and card matches kept on our side
    price_ttl_seconds: float = 24 * 3600.0        # the computed figure only
    failure_ttl_seconds: float = 60.0
    requests_per_second: float = 3.0
    # A page of tiles asks for every picture at once: requests wait their turn (production
    # 20 Dec 2026: 15 of 23 tile pictures were refused at a 1.5 s wait and never asked again).
    max_pacing_wait_seconds: float = 25.0
    timeout_seconds: float = 4.0
    price_window_days: int = 90
    price_currency: str = "USD"
    price_display: str = "REGIONAL_CONTEXT"       # or VALUE: an owner decision, see the doc
    max_memory_entries: int = 2000
    max_stored_pictures: int = 5000
    max_stored_picture_bytes: int = 100_000_000
    max_stored_rows: int = 20000                  # per kind, for matches and prices

    @property
    def active(self) -> bool:
        return bool(self.api_key) and (self.pictures or self.prices)

    def scanner_config(self) -> cardsight.CardSightConfig:
        """The shared allowance's settings, with this module's key."""
        return dataclasses.replace(cardsight.CardSightConfig.from_env(), enabled=True,
                                   api_key=self.api_key, monthly_allowance=self.main_allowance,
                                   allow_overage=self.allow_overage)

    @classmethod
    def from_env(cls) -> "LiveConfig":
        base = cardsight.CardSightConfig.from_env()
        currency = (os.getenv("TCG_FOOTBALL_CARDSIGHT_PRICE_CURRENCY") or "USD").strip().upper()
        display = (os.getenv("TCG_FOOTBALL_CARDSIGHT_PRICE_DISPLAY") or "REGIONAL_CONTEXT").strip().upper()
        pictures = _flag("TCG_FOOTBALL_CARDSIGHT_PICTURES_ENABLED")
        return cls(
            pictures=pictures,
            grid_pictures=pictures and _flag("TCG_FOOTBALL_CARDSIGHT_GRID_PICTURES_ENABLED"),
            prices=_flag("TCG_FOOTBALL_CARDSIGHT_PRICES_ENABLED"),
            api_key=base.api_key, base_url=base.base_url,
            monthly_calls=int(_number("TCG_FOOTBALL_CARDSIGHT_MONTHLY_CALLS", 2000, 0, 5000)),
            # Picture calls did not move CardSight's call counter on 20 Dec 2026 (measured); they
            # are still bounded so football browsing never looks like extraction.
            monthly_pictures=int(_number("TCG_FOOTBALL_CARDSIGHT_MONTHLY_PICTURES", 10000, 0, 50000)),
            main_allowance=base.monthly_allowance, allow_overage=base.allow_overage,
            # Owner decision 20 Dec 2026: viewed cards' pictures kept 7 days by default; never past 30.
            picture_ttl_seconds=_number("TCG_FOOTBALL_CARDSIGHT_PICTURE_TTL_DAYS", 7, 1, 30) * 86400.0,
            price_ttl_seconds=_number("TCG_FOOTBALL_CARDSIGHT_PRICE_TTL_HOURS", 24, 1, 24) * 3600.0,
            requests_per_second=_number("TCG_FOOTBALL_CARDSIGHT_REQUESTS_PER_SECOND", 3.0, 0.1, 5.0),
            max_pacing_wait_seconds=_number("TCG_FOOTBALL_CARDSIGHT_MAX_PACING_WAIT_SECONDS", 25.0, 0.5, 40.0),
            timeout_seconds=_number("TCG_FOOTBALL_CARDSIGHT_TIMEOUT_SECONDS", 4.0, 0.5, 15.0),
            price_window_days=int(_number("TCG_FOOTBALL_CARDSIGHT_PRICE_WINDOW_DAYS", 90, 7, 365)),
            # CardSight documents every pricing record as "Price in USD" (OpenAPI, 20 Dec 2026).
            # A currency we cannot convert with the ECB rate means no price.
            price_currency=currency if currency in {"USD", "EUR", "GBP"} else "",
            price_display=display if display in {"REGIONAL_CONTEXT", "VALUE"} else "REGIONAL_CONTEXT",
            max_stored_pictures=int(_number("TCG_FOOTBALL_CARDSIGHT_MAX_STORED_PICTURES", 5000, 0, 20000)),
            max_stored_picture_bytes=int(_number("TCG_FOOTBALL_CARDSIGHT_MAX_STORED_MB", 100, 0, 500)) * 1_000_000,
        )


# ---------------------------------------------------------------- normalising
_SEASON = re.compile(r"\s*((?:19|20)\d{2})(?:\s*[-/]{1,2}\s*(\d{2}|(?:19|20)\d{2}))?\s*\Z")
# Words that only say who made a line, or that a release is an "Edition". CardSight sometimes
# names a line without its maker ("Finest Premier League"); our checklist always with it.
_LINE_NOISE = frozenset({"topps", "panini", "edition", "the", "and", "trading", "cards", "card", "soccer",
                         "football"})
# Spellings on our checklist source, whole phrases only, so nothing broader moves.
_LINE_ALIASES = (
    ("competions", "competitions"),
    ("womens champioship league", "womens champions league"),
    ("womens championship league", "womens champions league"),
)
_SET_NOISE = frozenset({"set", "cards", "card", "the"})


def _ascii(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("&", " and ").replace("’", "'").casefold()
    text = re.sub(r"'s\b", "s", text)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def season_key(value: object) -> str | None:
    """'2025-26', '2025/26', '2025-2026', '2025--26' -> '2025-26'; '2023' -> '2023'."""
    match = _SEASON.fullmatch(str(value or ""))
    if not match:
        return None
    start, end = match.group(1), match.group(2)
    if end is None:
        return start
    if int(end[-2:]) != (int(start) + 1) % 100:
        return None
    return f"{start}-{end[-2:]}"


def line_key(value: object, season: str | None = None) -> tuple[str, ...] | None:
    """A product line as the sorted tuple of its meaningful words, or None.

    Ours ("Topps Finest UEFA Club Competions", or "2025-26/topps-premier-league") and
    CardSight's ("Finest UEFA Club Competitions", "Topps Premier League") give the same key.
    Season and maker words are dropped; every other word must agree (as a set: order is free).
    """
    text = str(value or "")
    if "/" in text and season_key(text.split("/", 1)[0]):
        text = text.split("/", 1)[1]
    text = _ascii(text.replace("-", " "))
    if season:
        start = season.split("-")[0]
        text = re.sub(r"\b" + start + r"(?:\s+(?:\d{2}|" + start[:2] + r"\d{2}))?\b", " ", text)
    for wrong, right in _LINE_ALIASES:
        text = re.sub(r"\b" + wrong + r"\b", right, text)
    words = [word for word in text.split() if word not in _LINE_NOISE]
    return tuple(sorted(words)) if words else None


def set_key(value: object) -> tuple[str, ...]:
    """Subset names: None, 'Base', 'Base Set' -> ('base',)."""
    words = [word for word in _ascii(value).split() if word not in _SET_NOISE]
    return tuple(words) if words else ("base",)


def subset_core(subset: tuple[str, ...], line: tuple[str, ...]) -> tuple[str, ...]:
    """A subset without leading words of its own line's name: CardSight calls the Finest line's
    "Autographs" subset "Finest Autographs". Only leading line words go, and never all words."""
    words, line_words = list(subset), set(line)
    while len(words) > 1 and words[0] in line_words:
        words.pop(0)
    return tuple(words)


def number_key(value: object) -> str | None:
    text = re.sub(r"\s+", "", str(value or "")).lstrip("#").upper()
    return text if re.fullmatch(r"[A-Z0-9][A-Z0-9.\-/]{0,31}", text) else None


def name_key(value: object) -> str | None:
    words = _ascii(value).split()
    return " ".join(words) if words else None


def parallel_key(value: object) -> str | None:
    words = _ascii(value).split()
    if not words or words in (["base"], ["none"], ["base", "set"]):
        return None
    return " ".join(words)


def _print_run(value: object) -> int | None:
    if value in (None, "", 0):
        return None
    try:
        number = int(str(value).strip().lstrip("/"))
    except ValueError:
        return -1
    return number if number > 0 else -1


# ---------------------------------------------------------------- our card
@dataclasses.dataclass(frozen=True)
class OurCard:
    season: str
    line: tuple[str, ...]
    subset: tuple[str, ...]
    number: str
    player: str
    parallel: str | None = None
    print_run: int | None = None
    set_id: int = 0          # our subset (scc-<id>): the stored cache's cap group
    checklist_id: int = 0

    def cache_key(self, kind: str) -> str:
        text = json.dumps([kind, self.season, self.line, self.subset, self.number, self.player,
                           self.parallel, self.print_run], separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()


def our_card(record: dict, *, parallel: object = None, print_run: object = None) -> tuple[OurCard | None, str]:
    """Our checklist row as the fields a match needs, or why not.

    ``parallel``/``print_run`` are a copy's own (a seller's item); a checklist row is a base or
    insert card. A row with its own print run or a variation is not matched: CardSight could not
    show which of its printings that is.
    """
    if not isinstance(record, dict) or record.get("provider") != PROVIDER or record.get("system_code") != SYSTEM_CODE:
        return None, "NOT_FOOTBALL_CHECKLIST"
    details = record.get("details") or {}
    set_match = _SET_ID.fullmatch(str(record.get("set_id") or ""))
    card_match = _CHECKLIST_ID.fullmatch(str(record.get("provider_id") or ""))
    season = season_key(details.get("season"))
    line = line_key(details.get("product_line"), season)
    number = number_key(record.get("card_number"))
    player = name_key(details.get("player") or record.get("name"))
    if not (season and line and number and player and set_match and card_match):
        return None, "INCOMPLETE_ROW"
    if details.get("variation") or details.get("print_run") or details.get("is_memorabilia"):
        return None, "ROW_PRINTING_UNVERIFIABLE"
    parallel_name = parallel_key(parallel)
    run = _print_run(print_run)
    if run == -1:
        return None, "PRINT_RUN_INVALID"
    if parallel_name is None and run is not None:
        return None, "PRINT_RUN_WITHOUT_PARALLEL"
    return OurCard(season, line, set_key(details.get("subset")), number, player, parallel_name, run,
                   int(set_match.group(1)), int(card_match.group(1))), ""


@dataclasses.dataclass(frozen=True)
class Resolution:
    card_id: str
    parallel_id: str | None   # None: the base (or insert) card itself


# ---------------------------------------------------------------- matching (pure)
def match_release(card: OurCard, releases: list[dict]) -> tuple[str | None, str]:
    found = {str(row["id"]) for row in releases
             if isinstance(row, dict) and _UUID.fullmatch(str(row.get("id") or ""))
             and season_key(row.get("year")) == card.season
             and line_key(row.get("name"), card.season) == card.line}
    if not found:
        return None, "NO_RELEASE"
    if len(found) > 1:
        return None, "AMBIGUOUS_RELEASE"
    return found.pop(), ""


def match_card(card: OurCard, release_id: str, cards: list[dict]) -> tuple[Resolution | None, str]:
    """Exactly one CardSight card (and parallel) for our card, or None and why."""
    same = [row for row in cards if isinstance(row, dict)
            and _UUID.fullmatch(str(row.get("id") or ""))
            and str(row.get("releaseId") or release_id) == release_id
            and season_key(row.get("releaseYear") or card.season) == card.season
            and number_key(row.get("number")) == card.number]
    if not same:
        return None, "NO_NUMBER_MATCH"
    ours = subset_core(card.subset, card.line)
    same = [row for row in same if subset_core(set_key(row.get("setName")), card.line) == ours]
    if not same:
        return None, "SUBSET_MISMATCH"
    same = [row for row in same if name_key(row.get("name")) == card.player]
    if not same:
        return None, "NAME_MISMATCH"
    if len({str(row["id"]) for row in same}) > 1:
        return None, "AMBIGUOUS_CARD"
    chosen = same[0]
    if card.parallel is None:
        return Resolution(str(chosen["id"]), None), ""
    parallels = [p for p in chosen.get("parallels") or [] if isinstance(p, dict)
                 and _UUID.fullmatch(str(p.get("id") or ""))
                 and parallel_key(p.get("name")) == card.parallel
                 and _print_run(p.get("numberedTo")) == card.print_run]
    if not parallels:
        return None, "NO_PARALLEL_MATCH"
    if len({str(p["id"]) for p in parallels}) > 1:
        return None, "AMBIGUOUS_PARALLEL"
    return Resolution(str(chosen["id"]), str(parallels[0]["id"])), ""


# ---------------------------------------------------------------- prices (pure)
def _record_date(value: object) -> date | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (TypeError, ValueError):
        return None


def price_from_records(records: Any, resolution: Resolution, *, rate: Decimal | None,
                       today: date, window_days: int) -> dict[str, Any]:
    """Our deterministic figure from CardSight's raw records for exactly this printing.

    One record per listing; base records only for a base row and only the exact parallel id for a
    parallel row; inside the window; graded and multi-card titles dropped; completed auctions
    (sales) preferred, Buy It Now asks only when there are not three sales; then the shared
    outlier, minimum-count and spread rule (reference_asking_estimator.aggregate_comparables).
    The answer carries none of CardSight's records, titles or links.
    """
    from .reference_asking_estimator import _GRADE_RE, _MULTI_RE, aggregate_comparables
    out: dict[str, Any] = {"status": "NO_PRICE", "price_gbp_minor": None, "listing_type": None, "count": 0}
    if rate is None or rate <= 0:
        return {**out, "status": "CURRENCY_UNKNOWN"}
    earliest = today - timedelta(days=window_days)
    kinds: dict[str, dict[str, list[dict[str, Any]]]] = {"auction": defaultdict(list), "fixed": defaultdict(list)}
    for row in records if isinstance(records, list) else []:
        if not isinstance(row, dict):
            continue
        if str(row.get("currency") or "USD").upper() != "USD":
            continue  # documented as USD; anything else is not converted
        if (row.get("parallel_id") or None) != resolution.parallel_id:
            continue  # never the base card's price for a parallel, nor the reverse
        kind, price, title = row.get("listing_type"), row.get("price"), str(row.get("title") or "")
        when = _record_date(row.get("date"))
        if (kind not in kinds or isinstance(price, bool) or not isinstance(price, (int, float))
                or not 0 < price < 1_000_000 or when is None or not earliest <= when <= today
                or _GRADE_RE.search(title) or _MULTI_RE.search(title)):
            continue
        minor = int((Decimal(str(price)) * rate * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if minor <= 0:
            continue
        listing = str(row.get("url") or "") or f"{title}|{price}|{when.isoformat()}"
        item = hashlib.sha256(listing.encode()).hexdigest()[:24]
        kinds[kind][item].append({"item_id": item, "seller_hash": item, "price_gbp_minor": minor,
                                  "shipping_gbp_minor": 0, "delivered_gbp_minor": minor,
                                  "finish": "Normal", "title": ""})
    observed = datetime.now(timezone.utc)
    for kind in ("auction", "fixed"):   # completed sales first
        result = aggregate_comparables({}, kinds[kind], Counter(), observed)
        if result.get("status") == "READY":
            return {"status": "READY", "price_gbp_minor": int(result["price_gbp_minor"]), "listing_type": kind,
                    "count": int(result["sample_count"])}
        out["count"] = max(out["count"], int(result.get("sample_count") or 0))
        if result.get("status") == "EXCESSIVE_DISPERSION":
            out["status"] = "SPREAD_TOO_WIDE"
    return out


# ---------------------------------------------------------------- memory cache
class TTLCache:
    """In-process only. Entries expire; the oldest go first past ``max_entries``."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()

    def get(self, key: Any) -> tuple[bool, Any]:
        entry = self._data.get(key)
        if entry is None:
            return False, None
        if entry[0] <= self._clock():
            self._data.pop(key, None)
            return False, None
        return True, entry[1]

    def put(self, key: Any, value: Any, ttl: float, max_entries: int) -> None:
        self._data[key] = (self._clock() + min(ttl, MEMORY_TTL_SECONDS), value)
        self._data.move_to_end(key)
        while len(self._data) > max_entries:
            self._data.popitem(last=False)

    def purge(self) -> int:
        now = self._clock()
        expired = [key for key, (expires, _) in self._data.items() if expires <= now]
        for key in expired:
            self._data.pop(key, None)
        return len(expired)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


# ---------------------------------------------------------------- stored cache
class CacheStore(Protocol):
    async def get(self, kind: str, key: str) -> dict | None: ...
    async def put(self, kind: str, key: str, card: OurCard, *, payload: dict | None, picture: bytes | None,
                  content_type: str | None, ttl_seconds: float, config: LiveConfig) -> str: ...


class PgCacheStore:
    """tcg_private.football_cardsight_cache through its SECURITY DEFINER functions (migration
    20261220120000). A missing migration or any database fault means "not cached": the live
    path still works from memory, and nothing fails a screen."""

    def __init__(self, connection):
        self._connection = connection

    async def get(self, kind: str, key: str) -> dict | None:
        try:
            row = await self._connection.fetchrow(
                "select payload, picture, content_type from tcg_private.football_cardsight_cache_get($1,$2)",
                kind, key)
        except Exception as exc:  # noqa: BLE001
            log.warning("FOOTBALL_CARDSIGHT_CACHE_READ_FAILED type=%s", type(exc).__name__)
            return None
        if row is None:
            return None
        payload = row["payload"]
        payload = json.loads(payload) if isinstance(payload, str) else payload
        return {"payload": payload, "picture": bytes(row["picture"]) if row["picture"] is not None else None,
                "content_type": row["content_type"]}

    async def put(self, kind, key, card, *, payload, picture, content_type, ttl_seconds, config) -> str:
        max_entries = config.max_stored_pictures if kind == "PICTURE" else config.max_stored_rows
        try:
            return str(await self._connection.fetchval(
                "select tcg_private.football_cardsight_cache_put($1,$2,$3,$4,$5::jsonb,$6,$7,$8,$9,$10)",
                kind, key, card.set_id, card.checklist_id,
                json.dumps(payload) if payload is not None else None, picture, content_type,
                int(ttl_seconds), max_entries, config.max_stored_picture_bytes))
        except Exception as exc:  # noqa: BLE001
            log.warning("FOOTBALL_CARDSIGHT_CACHE_WRITE_FAILED type=%s", type(exc).__name__)
            return "FAILED"


class _Unavailable(Exception):
    def __init__(self, reason: str, *, missing: bool = False, retry_after: int = 60):
        super().__init__(reason)
        self.reason, self.missing, self.retry_after = reason, missing, retry_after


_PASSING = frozenset({"RATE_LIMITED", "TIMEOUT", "NETWORK", "BREAKER_OPEN"})


# ---------------------------------------------------------------- the live layer
class FootballCardSight:
    """One per process (``shared``). Tests build their own with a fake transport and store."""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 main_client: cardsight.CardSightClient | None = None,
                 fx_rate: Callable[[str], Awaitable[Decimal | None]] | None = None):
        self._transport = transport
        self._clock, self._wall = clock, wall
        self.cache = TTLCache(clock)
        self.pacer = cardsight.Pacer(clock, sleep)
        self.breaker = cardsight.CircuitBreaker(clock)
        self._main = main_client
        self._inflight: dict[Any, asyncio.Task] = {}
        self._fx_rate = fx_rate
        self.period = ""
        self.used = 0
        self.pictures_used = 0
        self.counts: Counter = Counter()   # our own outcome words only, never CardSight text

    # -- allowance --------------------------------------------------------
    def main(self) -> cardsight.CardSightClient:
        return self._main or cardsight.shared_client()

    def _roll(self) -> None:
        period = time.strftime("%Y-%m", time.gmtime(self._wall()))
        if period != self.period:
            self.period, self.used, self.pictures_used = period, 0, 0

    async def _reserve(self, config: LiveConfig, *, billed: bool = True) -> str | None:
        """Count one call before it is made. None: go.

        Billed calls (catalogue, pricing) count against football's share and the plan's allowance
        shared with the scanner; picture calls (not billed on 20 Dec 2026) against their own cap.
        """
        self._roll()
        if not billed:
            if self.pictures_used >= config.monthly_pictures:
                return "FOOTBALL_PICTURE_ALLOWANCE_USED"
            self.pictures_used += 1
            return None
        if self.used >= config.monthly_calls:
            return "FOOTBALL_ALLOWANCE_USED"
        main, scanner = self.main(), config.scanner_config()
        await main._roll_period(scanner)  # noqa: SLF001 - the shared in-process allowance ledger
        if not config.allow_overage and main.allowance.used is None:
            if main.allowance.checked_at == 0.0 or self._clock() - main.allowance.checked_at >= 60.0:
                await main.check_usage(scanner)
            if main.allowance.used is None:
                return "USAGE_UNKNOWN"
        if main.allowance.exhausted and self._clock() - main.allowance.exhausted_at < scanner.usage_check_seconds:
            return "ALLOWANCE_EXHAUSTED"
        if not await main._reserve_call(scanner):  # noqa: SLF001
            return "PLAN_ALLOWANCE_USED"
        self.used += 1
        return None

    # -- transport ----------------------------------------------------------
    async def _get(self, config: LiveConfig, path: str, params: dict[str, Any] | None = None,
                   *, accept: str = "application/json", billed: bool = True) -> httpx.Response:
        if not self.breaker.allow(_breaker_config(config)):
            raise _Unavailable("BREAKER_OPEN", retry_after=60)
        if not await self.pacer.acquire(config.requests_per_second, config.max_pacing_wait_seconds):
            self.breaker._probing = False  # noqa: SLF001
            raise _Unavailable("PACING", retry_after=2)
        refused = await self._reserve(config, billed=billed)
        if refused:
            self.breaker._probing = False  # noqa: SLF001
            self.counts["refused:" + refused] += 1
            raise _Unavailable(refused, retry_after=3600)
        try:
            async with httpx.AsyncClient(base_url=config.base_url, transport=self._transport,
                                         timeout=httpx.Timeout(config.timeout_seconds), follow_redirects=False,
                                         headers={"X-API-Key": config.api_key or "", "Accept": accept,
                                                  "User-Agent": "drop-rate-football/1"}) as client:
                response = await asyncio.wait_for(client.get(path, params=params), config.timeout_seconds)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            self._failed(config, "TIMEOUT")
            raise _Unavailable("TIMEOUT", retry_after=30)
        except httpx.RequestError:
            self._failed(config, "NETWORK")
            raise _Unavailable("NETWORK", retry_after=30)
        status = response.status_code
        if status in {200, 404}:
            self.breaker.success()
            return response
        body: dict[str, Any] = {}
        try:
            parsed = response.json()
            body = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            pass
        if status == 402 or (status in {403, 429} and cardsight._quota_words(body)):  # noqa: SLF001
            await self.main()._set_exhausted(True, config.scanner_config())  # noqa: SLF001
            raise _Unavailable("ALLOWANCE_REFUSED", retry_after=3600)
        if status == 429:
            after = cardsight._retry_after(response.headers.get("Retry-After"))  # noqa: SLF001
            raise _Unavailable("RATE_LIMITED", retry_after=int(min(max(after or 60, 1), 300)))
        self._failed(config, f"HTTP_{status}")
        raise _Unavailable(f"HTTP_{status}", retry_after=30)

    def _failed(self, config: LiveConfig, reason: str) -> None:
        self.counts["failed:" + reason] += 1
        self.breaker.failure(_breaker_config(config), reason)

    async def _single(self, key: Any, make: Callable[[], Awaitable[Any]]) -> Any:
        """One provider fetch per key at a time; every waiter shares its answer."""
        task = self._inflight.get(key)
        if task is None:
            async def run():
                try:
                    return await make()
                finally:
                    self._inflight.pop(key, None)
            task = asyncio.get_running_loop().create_task(run())
            self._inflight[key] = task
        return await asyncio.shield(task)

    def _remember_failure(self, config: LiveConfig, key: Any, exc: _Unavailable) -> None:
        if exc.reason in _PASSING or exc.reason.startswith("HTTP_5"):
            self.cache.put(key, exc, min(config.failure_ttl_seconds, exc.retry_after or 60),
                           config.max_memory_entries)

    # -- catalogue look-ups: one release list per season, one number per card (never a set) ----
    async def _releases(self, config: LiveConfig, season: str) -> list[dict]:
        key = ("releases", season)
        hit, value = self.cache.get(key)
        if hit:
            if isinstance(value, _Unavailable):
                raise value

            return value

        async def make():
            try:
                response = await self._get(config, "/v1/catalog/releases",
                                           {"segment": SOCCER_SEGMENT, "year": season, "take": 100})
                rows = response.json().get("releases") if response.status_code == 200 else None
                if not isinstance(rows, list):
                    raise _Unavailable("INVALID_RESPONSE")
            except _Unavailable as exc:
                self._remember_failure(config, key, exc)
                raise
            # Only what matching needs, in memory for a few hours.
            value = [{"id": r.get("id"), "name": r.get("name"), "year": r.get("year")}
                     for r in rows if isinstance(r, dict)]
            self.cache.put(key, value, MEMORY_TTL_SECONDS, config.max_memory_entries)
            return value
        return await self._single(key, make)

    async def _cards(self, config: LiveConfig, release_id: str, number: str) -> list[dict]:
        response = await self._get(config, "/v1/catalog/cards",
                                   {"releaseId": release_id, "number": number, "take": 100})
        rows = response.json().get("cards") if response.status_code == 200 else None
        if not isinstance(rows, list):
            raise _Unavailable("INVALID_RESPONSE")
        return [r for r in rows if isinstance(r, dict)]

    async def resolve(self, config: LiveConfig, card: OurCard,
                      store: CacheStore | None = None) -> tuple[Resolution | None, str]:
        key = card.cache_key("RESOLUTION")
        hit, value = self.cache.get(("resolution", key))
        if hit:
            if isinstance(value, _Unavailable):
                return None, value.reason
            return value
        stored = await store.get("RESOLUTION", key) if store else None
        if stored and isinstance(stored.get("payload"), dict):
            outcome = _resolution_from_payload(stored["payload"])
            if outcome is not None:
                self.cache.put(("resolution", key), outcome, MEMORY_TTL_SECONDS, config.max_memory_entries)
                return outcome

        async def make():
            try:
                release_id, reason = match_release(card, await self._releases(config, card.season))
                outcome = ((None, reason) if release_id is None else
                           match_card(card, release_id, await self._cards(config, release_id, card.number)))
            except _Unavailable as exc:
                self._remember_failure(config, ("resolution", key), exc)
                return None, exc.reason   # a passing fault: never stored as "no match"
            ttl = config.picture_ttl_seconds if outcome[0] else NEGATIVE_TTL_SECONDS
            self.cache.put(("resolution", key), outcome, ttl, config.max_memory_entries)
            if store:
                await store.put("RESOLUTION", key, card, payload=_resolution_payload(outcome), picture=None,
                                content_type=None, ttl_seconds=ttl, config=config)
            self.counts["resolve:" + (outcome[1] or "MATCHED")] += 1
            return outcome
        return await self._single(("resolution", key), make)

    # -- picture ----------------------------------------------------------------
    async def picture(self, config: LiveConfig, card: OurCard,
                      store: CacheStore | None = None) -> tuple[bytes | None, str, int]:
        """(bytes, content type, 0) or (None, reason, retry_after). Only a card's own picture."""
        if not (config.pictures and config.api_key):
            return None, "SWITCHED_OFF", 0
        if card.parallel is not None:
            # CardSight's picture endpoint takes a card id only: it shows the base card. A
            # parallel never gets the base card's picture (CLAUDE.md section 9).
            return None, "PARALLEL_HAS_NO_OWN_PICTURE", 0
        key = card.cache_key("PICTURE")
        hit, value = self.cache.get(("picture", key))
        if hit:
            return _picture_answer(value)
        stored = await store.get("PICTURE", key) if store else None
        if stored is not None:
            value = ((stored["content_type"], stored["picture"]) if stored.get("picture")
                     else _Unavailable("MISSING", missing=True))
            self.cache.put(("picture", key), value, MEMORY_TTL_SECONDS, config.max_memory_entries)
            return _picture_answer(value)

        async def make():
            resolution, reason = await self.resolve(config, card, store)
            if resolution is None:
                return _Unavailable(reason, missing=reason not in _PASSING and reason not in _REFUSALS
                                    and not reason.startswith("HTTP_"))
            try:
                response = await self._get(config, "/v1/images/cards/" + resolution.card_id, {"format": "raw"},
                                           accept="image/jpeg,image/png", billed=False)
                if response.status_code == 404:
                    raise _Unavailable("MISSING", missing=True)
                data = response.content
                kind = _image_type(data) if len(data) <= MAX_IMAGE_BYTES else None
                if kind is None:
                    raise _Unavailable("INVALID_IMAGE", missing=True)
                value: Any = (kind, data)
            except _Unavailable as exc:
                if not exc.missing:
                    self._remember_failure(config, ("picture", key), exc)
                    return exc
                value = exc
            if isinstance(value, tuple):
                self.cache.put(("picture", key), value, config.picture_ttl_seconds, config.max_memory_entries)
                if store:
                    await store.put("PICTURE", key, card, payload={"card": "MATCHED"}, picture=value[1],
                                    content_type=value[0], ttl_seconds=config.picture_ttl_seconds, config=config)
            else:
                self.cache.put(("picture", key), value, NEGATIVE_TTL_SECONDS, config.max_memory_entries)
                if store:
                    await store.put("PICTURE", key, card, payload={"missing": True}, picture=None,
                                    content_type=None, ttl_seconds=NEGATIVE_TTL_SECONDS, config=config)
            return value
        return _picture_answer(await self._single(("picture", key), make))

    # -- price ----------------------------------------------------------------------
    async def price(self, config: LiveConfig, card: OurCard, store: CacheStore | None = None) -> dict[str, Any]:
        if not (config.prices and config.api_key):
            return {"status": "SWITCHED_OFF"}
        key = card.cache_key("PRICE")
        hit, value = self.cache.get(("price", key))
        if hit:
            return dict(value) if isinstance(value, dict) else {"status": "UNAVAILABLE", "reason": value.reason}
        stored = await store.get("PRICE", key) if store else None
        if stored and isinstance(stored.get("payload"), dict) and _valid_price_payload(stored["payload"]):
            self.cache.put(("price", key), stored["payload"], MEMORY_TTL_SECONDS, config.max_memory_entries)
            return dict(stored["payload"])

        async def make():
            resolution, reason = await self.resolve(config, card, store)
            if resolution is None:
                return {"status": "NO_MATCH", "reason": reason}
            rate = await self._rate(config)
            if rate is None:
                log.warning("FOOTBALL_CARDSIGHT_PRICE_CURRENCY_UNKNOWN")
                return {"status": "CURRENCY_UNKNOWN"}
            try:
                response = await self._get(config, "/v1/pricing/" + resolution.card_id, {
                    "parallel_id": resolution.parallel_id or "null", "grade_id": "null",
                    "period": f"{config.price_window_days}d", "limit": 200})
                if response.status_code == 404:
                    result = {"status": "NO_PRICE", "price_gbp_minor": None, "listing_type": None, "count": 0}
                else:
                    body = response.json()
                    raw = body.get("raw") if isinstance(body, dict) else None
                    records = raw.get("records") if isinstance(raw, dict) else None
                    if not isinstance(records, list):
                        raise _Unavailable("INVALID_RESPONSE")
                    # Our figure only; CardSight's records are dropped here.
                    result = price_from_records(
                        records, resolution, rate=rate,
                        today=datetime.fromtimestamp(self._wall(), timezone.utc).date(),
                        window_days=config.price_window_days)
            except _Unavailable as exc:
                self._remember_failure(config, ("price", key), exc)
                return {"status": "UNAVAILABLE", "reason": exc.reason}
            self.cache.put(("price", key), result, config.price_ttl_seconds, config.max_memory_entries)
            if store:
                await store.put("PRICE", key, card, payload=result, picture=None, content_type=None,
                                ttl_seconds=config.price_ttl_seconds, config=config)
            self.counts["price:" + str(result.get("status"))] += 1
            return result
        return dict(await self._single(("price", key), make))

    async def _rate(self, config: LiveConfig) -> Decimal | None:
        currency = config.price_currency
        if not currency:
            return None
        if currency == "GBP":
            return Decimal(1)
        try:
            rate = await (self._fx_rate or ecb_rate_to_gbp)(currency)
        except Exception as exc:  # noqa: BLE001 - no rate: no price
            log.warning("FOOTBALL_CARDSIGHT_FX_UNAVAILABLE type=%s", type(exc).__name__)
            return None
        return rate if isinstance(rate, Decimal) and rate > 0 else None

    def purge(self) -> int:
        return self.cache.purge()

    def clear(self) -> None:
        self.cache.clear()

    def status(self) -> dict[str, Any]:
        config = LiveConfig.from_env()
        self._roll()
        return {"pictures": config.pictures, "grid_pictures": config.grid_pictures, "prices": config.prices,
                "key_set": bool(config.api_key), "football_calls_this_month": self.used,
                "football_monthly_calls": config.monthly_calls, "pictures_this_month": self.pictures_used,
                "football_monthly_pictures": config.monthly_pictures, "period": self.period,
                "memory_entries": len(self.cache), "breaker": self.breaker.state,
                "price_display": config.price_display, "counts": dict(sorted(self.counts.items())),
                "note": "Counts since the last restart; our own outcome words only."}


_REFUSALS = frozenset({"FOOTBALL_ALLOWANCE_USED", "FOOTBALL_PICTURE_ALLOWANCE_USED", "PLAN_ALLOWANCE_USED", "USAGE_UNKNOWN",
                       "ALLOWANCE_EXHAUSTED", "ALLOWANCE_REFUSED", "PACING", "INVALID_RESPONSE"})


def _picture_answer(value: Any) -> tuple[bytes | None, str, int]:
    if isinstance(value, tuple):
        return value[1], value[0], 0
    if isinstance(value, _Unavailable):
        return None, value.reason, 0 if value.missing else value.retry_after
    return None, "UNAVAILABLE", 30


def _resolution_payload(outcome: tuple[Resolution | None, str]) -> dict:
    resolution, reason = outcome
    if resolution is None:
        return {"match": False, "reason": reason}
    return {"match": True, "card_id": resolution.card_id, "parallel_id": resolution.parallel_id}


def _resolution_from_payload(payload: dict) -> tuple[Resolution | None, str] | None:
    if payload.get("match") is False and re.fullmatch(r"[A-Z_]{1,40}", str(payload.get("reason") or "")):
        return None, str(payload["reason"])
    card_id, parallel_id = str(payload.get("card_id") or ""), payload.get("parallel_id")
    if payload.get("match") is True and _UUID.fullmatch(card_id) and (
            parallel_id is None or _UUID.fullmatch(str(parallel_id))):
        return Resolution(card_id, parallel_id), ""
    return None


def _valid_price_payload(payload: dict) -> bool:
    status = payload.get("status")
    if status == "READY":
        value = payload.get("price_gbp_minor")
        return isinstance(value, int) and not isinstance(value, bool) and value > 0
    return status in {"NO_PRICE", "SPREAD_TOO_WIDE", "NO_MATCH", "CURRENCY_UNKNOWN"}


def _breaker_config(config: LiveConfig) -> cardsight.CardSightConfig:
    return cardsight.CardSightConfig(enabled=True, api_key=config.api_key, breaker_failures=5,
                                     breaker_cooldown_seconds=300.0)


def _image_type(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        kind = "image/jpeg"
    elif data[:8] == b"\x89PNG\r\n\x1a\n":
        kind = "image/png"
    else:
        return None
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
    except Exception:  # noqa: BLE001 - not a usable picture
        return None
    return kind


_FX: Any = None
_FX_RATES = TTLCache()


async def ecb_rate_to_gbp(currency: str) -> Decimal | None:
    """The latest ECB reference rate to GBP, kept in memory for 6 hours."""
    global _FX
    hit, value = _FX_RATES.get(currency)
    if hit:
        return value
    from .fx import EcbHistoricalFxProvider
    _FX = _FX or EcbHistoricalFxProvider(timeout_seconds=10.0)
    quote = await _FX.quote(base_currency=currency, quote_currency="GBP", at=datetime.now(timezone.utc))
    rate = quote.validate().rate
    _FX_RATES.put(currency, rate, MEMORY_TTL_SECONDS, 8)
    return rate


_shared: FootballCardSight | None = None


def shared() -> FootballCardSight:
    global _shared
    if _shared is None:
        _shared = FootballCardSight()
    return _shared


def reset_shared(instance: FootballCardSight | None = None) -> None:
    """Tests only."""
    global _shared
    _shared = instance


def purge_memory() -> int:
    return _shared.purge() if _shared is not None else 0


# ---------------------------------------------------------------- API rows (no I/O)
def decorate_view(result: dict) -> None:
    """Add the live paths to a football checklist row when a switch is on. Makes no call.

    The picture path is offered where the checklist has no picture of its own; tiles use it only
    with the grid switch (``reference_image_detail_only`` otherwise). The app requests a tile's
    picture only when that tile scrolls into view (lazy loading).
    """
    if result.get("provider") != PROVIDER or result.get("system_code") != SYSTEM_CODE:
        return
    key = result.get("key")
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        return
    config = LiveConfig.from_env()
    if not config.api_key or our_card(result)[0] is None:
        return
    if config.pictures and not result.get("reference_image_path"):
        result["reference_image_path"] = PICTURE_ROUTE + "?key=" + key
        if not config.grid_pictures:
            result["reference_image_detail_only"] = True
    if config.prices:
        result["football_live_price_path"] = PRICE_ROUTE + "?key=" + key


STORED_PRICE_FIELDS = ("market_value_minor", "reference_value_minor", "football_price_minor",
                       "shown_price_minor")


def has_stored_price(row: dict) -> bool:
    """A Drop Rate price on file for this row always wins over the live figure."""
    for field in STORED_PRICE_FIELDS:
        value = row.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return True
    return any(isinstance(row.get(field), dict) and row.get(field)
               for field in ("shared_price", "football_price", "asking_estimate"))
