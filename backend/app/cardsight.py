"""CardSight (cardsight.ai) card-recognition REST client: the live stopgap's transport.

Server side only; the API key never reaches the phone. Plain REST (no SDK).
Read with docs/CARDSIGHT_STOPGAP_20261203.md and recognition_cardsight.py.

API (read 3 Dec 2026 from the OpenAPI document at
https://api.cardsight.ai/documentation/json and cardsight.ai/documentation):

* ``POST https://api.cardsight.ai/v1/identify/card``, header ``X-API-Key``,
  multipart field ``image`` (JPEG, PNG or WebP, at most 20 MB).
* Response ``{success, requestId, detections: [{confidence: High|Medium|Low,
  card: {id, name, number, setName, releaseName, fields: [{key:
  "CARD_LANGUAGE", value: "ja"}], parallelSuggestions: [{name, confidence}]}}],
  detectedCount, identifiedCount}``.
* Errors ``{error, code}``; 401 bad key; 429 with ``Retry-After``; optional
  ``X-RateLimit-Limit/Remaining/Reset`` headers. Usage: ``GET /v1/subscription/``.
* NOT documented (assumed, see the doc): how an exhausted monthly allowance is
  answered (treated: 402, or 403/429 whose code or message says quota/limit/
  credit), and the allowance field of the subscription answer.

Never fails a scan. Every call has a strict timeout and at most one quick
retry (429, 5xx, timeout); then the scan uses our own scanner. A circuit
breaker skips CardSight for a cool-down after repeated failures and probes
again on its own; a pacer keeps under the plan's requests per second (a call
that would have to wait too long is skipped, never queued); an exhausted
allowance stops calls until the next usage check. All state is in-process.
State changes are logged with ``CARDSIGHT_*`` codes and reported to an
``on_event`` callback (founder Action Required alerts, recognition_cardsight.py).

Nothing here logs the key, the image or CardSight's answer.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import Counter
from urllib.parse import quote
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

log = logging.getLogger(__name__)

PROVIDER = "CARDSIGHT"
DEFAULT_BASE_URL = "https://api.cardsight.ai"
IDENTIFY_PATH = "/v1/identify/card"
SUBSCRIPTION_PATH = "/v1/subscription/"
HEALTH_AUTH_PATH = "/health/auth"
MAX_IMAGE_BYTES = 20 * 1024 * 1024
CONFIDENCE_ORDER = {"Low": 1, "Medium": 2, "High": 3}

# Event codes (also the Action Required codes).
EVENT_BREAKER_OPEN = "CARDSIGHT_UNAVAILABLE"
EVENT_ALLOWANCE_EXHAUSTED = "CARDSIGHT_ALLOWANCE_EXHAUSTED"      # CardSight refused (or included calls used, overage off)
EVENT_OVERAGE_STARTED = "CARDSIGHT_OVERAGE_STARTED"              # paid calls beyond the plan have begun
EVENT_USAGE_UNKNOWN = "CARDSIGHT_USAGE_UNKNOWN"                  # cannot read usage; paused (overage off)


def threshold_event(fraction: float) -> str:
    """CARDSIGHT_ALLOWANCE_80, CARDSIGHT_ALLOWANCE_95, ... (share of the monthly allowance used)."""
    return f"CARDSIGHT_ALLOWANCE_{int(round(fraction * 100))}"

GAME_ALIASES = {
    "pokemon": "Pokemon", "pokémon": "Pokemon",
    "one piece": "One Piece", "onepiece": "One Piece", "one-piece": "One Piece",
    "magic": "Magic: The Gathering", "mtg": "Magic: The Gathering",
    "magic: the gathering": "Magic: The Gathering",
    "yu-gi-oh!": "Yu-Gi-Oh!", "yugioh": "Yu-Gi-Oh!", "yu-gi-oh": "Yu-Gi-Oh!",
}
DEFAULT_GAMES = ("Pokemon", "One Piece", "Magic: The Gathering")


# ------------------------------------------------------------ diagnostics
# Plan 24-E (4 Dec 2026): why CardSight suggests nothing. Counts only, kept in
# memory and shown on the founder health route; reset on restart. Never per
# scan, never a card's name, number, set or any CardSight text: each answer is
# reduced to fixed category words before anything is counted.
_ONE_PIECE_CODE = re.compile(r"(?<![A-Z0-9])(OP|EB|ST|PRB)\s*-?\s*(\d{1,2})(?![0-9])")
_MESSAGE_BUCKETS = (("IMAGE_QUALITY", ("blur", "quality", "dark", "glare", "focus", "resolution", "lighting")),
                    ("NO_CARD", ("no card", "not detect", "could not find", "no detection")),
                    ("NOT_SUPPORTED", ("support", "segment", "not identifiable", "unsupported")),
                    ("MULTIPLE", ("multiple", "more than one")))


def number_shape(value: Any) -> str:
    text = str(value or "").strip().upper()
    if not text:
        return "NONE"
    if re.fullmatch(r"\d{1,4}", text):
        return "DIGITS_ONLY"
    if re.fullmatch(r"[A-Z]{1,5}\d{0,3}[A-Z]?-\d{1,4}[A-Z]?", text):
        return "SET_PREFIXED"
    if re.fullmatch(r"[A-Z]{0,4}\d{1,4}[A-Z]?\s*/\s*[A-Z]{0,4}\d{1,4}", text):
        return "WITH_TOTAL"
    return "OTHER"


def message_bucket(text: Any) -> str:
    lowered = str(text or "").casefold()
    for bucket, words in _MESSAGE_BUCKETS:
        if any(word in lowered for word in words):
            return bucket
    return "OTHER"


class Diagnostics:
    """Aggregate counters per game. Fixed words only; see the comment above."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.since = time.time()
        self.counts: dict[str, Counter] = {}
        self.timings: dict[str, dict[str, float]] = {}

    def _count(self, game: str, name: str, value: str) -> None:
        self.counts.setdefault(game or "UNKNOWN", Counter())[f"{name}:{value}"] += 1

    def _time(self, game: str, name: str, ms: float) -> None:
        entry = self.timings.setdefault(game or "UNKNOWN", {}).setdefault(
            name, {"count": 0, "total_ms": 0.0, "max_ms": 0.0})
        entry["count"] += 1
        entry["total_ms"] += ms
        entry["max_ms"] = max(entry["max_ms"], ms)

    def record(self, game: str, body: Any, call_ms: float, endpoint: str) -> None:
        self._count(game, "endpoint", endpoint)
        self._time(game, "our_call", call_ms)
        if not isinstance(body, dict):
            self._count(game, "answer", "NOT_JSON_OBJECT")
            return
        processing = body.get("processingTime")
        if isinstance(processing, (int, float)) and 0 <= processing < 600_000:
            self._time(game, "their_processing", float(processing))
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        for message in messages[:10]:
            if isinstance(message, dict):
                self._count(game, "message", f"{str(message.get('type') or 'none')[:10]}/"
                                             f"{message_bucket(message.get('message'))}")
        if body.get("success") is False:
            self._count(game, "answer", "DECLINED")
            code = str(body.get("code") or "")
            self._count(game, "decline_code", code if re.fullmatch(r"[A-Z0-9_]{1,40}", code) else
                        ("NONE" if not code else "OTHER"))
            if not messages:
                self._count(game, "decline_messages", "NONE")
            return
        detections = body.get("detections") if isinstance(body.get("detections"), list) else []
        self._count(game, "detections", str(min(len(detections), 3)) + ("+" if len(detections) > 3 else ""))
        best, best_rank = None, -1
        for detection in detections:
            if isinstance(detection, dict) and isinstance(detection.get("card"), dict):
                rank = CONFIDENCE_ORDER.get(str(detection.get("confidence") or ""), 0)
                if rank > best_rank:
                    best, best_rank = detection, rank
        if best is None:
            self._count(game, "answer", "NO_CARD")
            return
        card = best["card"]
        self._count(game, "answer", "CARD" if card.get("id") else "SET_ONLY")
        self._count(game, "tier", str(best.get("confidence") or "NONE")
                    if best.get("confidence") in CONFIDENCE_ORDER else "NONE")
        self._count(game, "number_shape", number_shape(card.get("number")))
        set_text = f"{card.get('setName') or ''} {card.get('releaseName') or ''}".upper()
        codes = {(a, int(b)) for a, b in _ONE_PIECE_CODE.findall(set_text)}
        self._count(game, "set_text_code", "ONE" if len(codes) == 1 else ("NONE" if not codes else "SEVERAL"))
        suggestions = card.get("suggestions") if isinstance(card.get("suggestions"), list) else []
        self._count(game, "alternatives", "0" if not suggestions else ("1-2" if len(suggestions) <= 2 else "3+"))
        language = ""
        for item in card.get("fields") or []:
            if isinstance(item, dict) and str(item.get("key") or "").upper() == "CARD_LANGUAGE":
                language = str(item.get("value") or "").strip().casefold()[:2]
        self._count(game, "language", language if re.fullmatch(r"[a-z]{2}", language) else "NONE")

    def record_failure(self, game: str, reason: str, call_ms: float | None, endpoint: str) -> None:
        self._count(game, "endpoint", endpoint)
        self._count(game, "answer", "FAILED_" + (reason if re.fullmatch(r"[A-Z0-9_]{1,40}", reason) else "OTHER"))
        if call_ms is not None:
            self._time(game, "our_call", call_ms)

    def snapshot(self) -> dict[str, Any]:
        def summary(entry):
            return {"count": entry["count"], "max_ms": round(entry["max_ms"]),
                    "average_ms": round(entry["total_ms"] / entry["count"]) if entry["count"] else None}
        return {"since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.since)),
                "note": "Counts only, since the last restart. No card, number or CardSight text is kept.",
                "games": {game: {"counts": dict(sorted(counts.items())),
                                 "timings": {name: summary(entry) for name, entry in
                                             self.timings.get(game, {}).items()}}
                          for game, counts in self.counts.items()}}


DIAGNOSTICS = Diagnostics()

# CardSight's names for our games: checked once against /v1/catalog/segments.
SEGMENT_NAMES = {"Pokemon": ("pokemon", "pokémon"), "One Piece": ("one piece", "onepiece", "one-piece"),
                 "Magic: The Gathering": ("magic", "magic: the gathering", "magic the gathering", "mtg")}


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(_env(name) or default)
    except ValueError:
        log.warning("CARDSIGHT_CONFIG_INVALID name=%s", name)
        value = default
    return min(max(value, low), high)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    return int(_env_float(name, default, low, high))


@dataclass(frozen=True)
class CardSightConfig:
    enabled: bool
    api_key: str | None
    base_url: str = DEFAULT_BASE_URL
    games: tuple[str, ...] = DEFAULT_GAMES
    timeout_seconds: float = 3.5
    max_retries: int = 1
    retry_backoff_seconds: float = 0.25
    requests_per_second: float = 5.0
    max_pacing_wait_seconds: float = 1.0
    breaker_failures: int = 5
    breaker_cooldown_seconds: float = 300.0
    min_confidence: str = "Medium"
    monthly_allowance: int | None = 5000
    allow_overage: bool = False
    alert_thresholds: tuple[float, ...] = (0.80, 0.95)
    usage_check_seconds: float = 900.0
    suggestion_ttl_seconds: float = 2 * 3600.0
    scan_wait_seconds: float = 1.5

    @property
    def active(self) -> bool:
        return bool(self.enabled and self.api_key)

    @classmethod
    def from_env(cls) -> "CardSightConfig":
        enabled = _env("TCG_CARDSIGHT_ENABLED", "false").lower() in {"1", "true", "yes", "on"}
        games: list[str] = []
        for raw in (_env("TCG_CARDSIGHT_GAMES") or ",".join(DEFAULT_GAMES)).split(","):
            game = GAME_ALIASES.get(raw.strip().casefold(), raw.strip())
            if game and game not in games:
                games.append(game)
        allowance = _env("TCG_CARDSIGHT_MONTHLY_ALLOWANCE", "5000")
        thresholds: list[float] = []
        for raw in (_env("TCG_CARDSIGHT_ALERT_THRESHOLDS") or "0.80,0.95").split(","):
            try:
                value = float(raw.strip())
            except ValueError:
                continue
            if 0.0 < value < 1.0:
                thresholds.append(round(value, 2))
        min_conf = _env("TCG_CARDSIGHT_MIN_CONFIDENCE", "Medium").capitalize()
        base_url = _env("TCG_CARDSIGHT_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
        if not base_url.startswith("https://"):
            log.warning("CARDSIGHT_CONFIG_INVALID name=TCG_CARDSIGHT_BASE_URL")
            base_url = DEFAULT_BASE_URL
        return cls(
            enabled=enabled,
            api_key=_env("TCG_CARDSIGHT_API_KEY") or None,
            base_url=base_url,
            games=tuple(games),
            timeout_seconds=_env_float("TCG_CARDSIGHT_TIMEOUT_SECONDS", 3.5, 0.5, 15.0),
            max_retries=_env_int("TCG_CARDSIGHT_MAX_RETRIES", 1, 0, 1),
            # 5 leaves headroom under the plan's per-second limit.
            requests_per_second=_env_float("TCG_CARDSIGHT_REQUESTS_PER_SECOND", 5.0, 0.1, 50.0),
            max_pacing_wait_seconds=_env_float("TCG_CARDSIGHT_MAX_PACING_WAIT_SECONDS", 1.0, 0.0, 5.0),
            breaker_failures=_env_int("TCG_CARDSIGHT_BREAKER_FAILURES", 5, 1, 100),
            breaker_cooldown_seconds=_env_float("TCG_CARDSIGHT_BREAKER_COOLDOWN_SECONDS", 300.0, 5.0, 3600.0),
            min_confidence=min_conf if min_conf in CONFIDENCE_ORDER else "Medium",
            monthly_allowance=int(allowance) if allowance.isdigit() and int(allowance) > 0 else None,
            # Off: once the plan's included calls are used, stop (no paid overage).
            allow_overage=_env("TCG_CARDSIGHT_ALLOW_OVERAGE", "false").lower() in {"1", "true", "yes", "on"},
            alert_thresholds=tuple(sorted(set(thresholds))) or (0.80, 0.95),
            usage_check_seconds=_env_float("TCG_CARDSIGHT_USAGE_CHECK_SECONDS", 900.0, 60.0, 86400.0),
            # Never longer than 24 h (CardSight: short-term caching only).
            suggestion_ttl_seconds=_env_float("TCG_CARDSIGHT_SUGGESTION_TTL_SECONDS", 7200.0, 60.0, 86400.0),
            # How long a scan, once our own result is ready, waits for CardSight.
            scan_wait_seconds=_env_float("TCG_CARDSIGHT_SCAN_WAIT_SECONDS", 1.5, 0.0, 10.0),
        )


@dataclass(frozen=True)
class CardSightCard:
    """The few fields of CardSight's best detection that the mapping needs.

    Held in memory only for the length of one scan; never stored or logged.
    """
    card_id: str
    name: str
    number: str
    set_name: str
    release_name: str
    language_iso: str
    confidence: str
    parallel_name: str = ""
    parallel_confidence: str = ""


@dataclass
class CardSightOutcome:
    status: str                      # OK | NO_CARD | LOW_CONFIDENCE | FAILED | SKIPPED
    reason: str = ""
    card: CardSightCard | None = None
    attempts: int = 0


class _Failure(Exception):
    def __init__(self, reason: str, *, retryable: bool, retry_after: float | None = None,
                 quota: bool = False, auth: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.retry_after = retry_after
        self.quota = quota
        self.auth = auth


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _quota_words(body: dict[str, Any]) -> bool:
    text = f"{body.get('code', '')} {body.get('error', '')}".casefold()
    return any(word in text for word in ("quota", "credit", "allowance", "monthly", "plan limit", "usage limit"))


def parse_identify(body: Any, *, min_confidence: str = "Medium") -> CardSightOutcome:
    """Best detection of an identify answer, or why there is none. Never raises."""
    if not isinstance(body, dict):
        return CardSightOutcome("FAILED", "INVALID_RESPONSE")
    if body.get("success") is False:
        # CardSight answered but declined (e.g. it could not read the photo).
        return CardSightOutcome("FAILED", "PROVIDER_DECLINED")
    detections = body.get("detections")
    if not isinstance(detections, list):
        return CardSightOutcome("FAILED", "INVALID_RESPONSE")
    if not detections:
        return CardSightOutcome("NO_CARD", "NO_DETECTIONS")
    best: tuple[int, int, dict[str, Any]] | None = None
    for index, detection in enumerate(detections):
        if not isinstance(detection, dict):
            continue
        card = detection.get("card")
        if not isinstance(card, dict) or not card.get("id"):
            continue  # unmatched detection, or only a set-level match
        rank = CONFIDENCE_ORDER.get(str(detection.get("confidence") or ""), 0)
        z = detection.get("zIndex")
        closeness = -abs(int(z)) if isinstance(z, int) else -index
        if best is None or (rank, closeness) > best[:2]:
            best = (rank, closeness, detection)
    if best is None:
        return CardSightOutcome("NO_CARD", "NO_IDENTIFIED_CARD")
    rank, _, detection = best
    if rank < CONFIDENCE_ORDER.get(min_confidence, 2):
        return CardSightOutcome("LOW_CONFIDENCE", "BELOW_MIN_CONFIDENCE")
    card = detection["card"]
    language = ""
    for item in card.get("fields") or []:
        if isinstance(item, dict) and str(item.get("key") or "").upper() == "CARD_LANGUAGE":
            language = str(item.get("value") or "").strip().casefold()
    parallel_name = parallel_conf = ""
    parallels = card.get("parallelSuggestions")
    if isinstance(parallels, list) and parallels and isinstance(parallels[0], dict):
        parallel_name = str(parallels[0].get("name") or "").strip()[:120]
        parallel_conf = str(parallels[0].get("confidence") or "")
    number = str(card.get("number") or "").strip()[:60]
    name = str(card.get("name") or "").strip()[:200]
    if not number or not name:
        return CardSightOutcome("NO_CARD", "INCOMPLETE_CARD")
    return CardSightOutcome("OK", card=CardSightCard(
        card_id=str(card["id"])[:80], name=name, number=number,
        set_name=str(card.get("setName") or "").strip()[:200],
        release_name=str(card.get("releaseName") or "").strip()[:200],
        language_iso=language[:8], confidence=str(detection.get("confidence")),
        parallel_name=parallel_name, parallel_confidence=parallel_conf))


class CircuitBreaker:
    """CLOSED -> OPEN after N consecutive failures -> one probe after the cool-down."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self.state = "CLOSED"
        self.failures = 0
        self.opened_at = 0.0
        self._probing = False

    def allow(self, config: CardSightConfig) -> bool:
        if self.state == "CLOSED":
            return True
        if self.state == "OPEN" and self._clock() - self.opened_at >= config.breaker_cooldown_seconds:
            self.state = "HALF_OPEN"
            self._probing = False
            log.warning("CARDSIGHT_BREAKER state=HALF_OPEN")
        if self.state == "HALF_OPEN" and not self._probing:
            self._probing = True
            return True
        return False

    def success(self) -> bool:
        """Record a success. True when this closed an open breaker."""
        was_open = self.state != "CLOSED"
        self.state, self.failures, self._probing = "CLOSED", 0, False
        if was_open:
            log.warning("CARDSIGHT_BREAKER state=CLOSED")
        return was_open

    def failure(self, config: CardSightConfig, reason: str) -> bool:
        """Record a failure. True when this opened the breaker."""
        self.failures += 1
        if self.state == "HALF_OPEN" or (self.state == "CLOSED" and self.failures >= config.breaker_failures):
            first_open = self.state == "CLOSED"
            self.state, self.opened_at, self._probing = "OPEN", self._clock(), False
            log.warning("CARDSIGHT_BREAKER state=OPEN failures=%s reason=%s", self.failures, reason)
            return first_open
        return False


class Pacer:
    """Spaces calls at least 1/rps apart. A call that would wait too long is refused."""

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self._clock, self._sleep = clock, sleep
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def acquire(self, rps: float, max_wait: float) -> bool:
        async with self._lock:
            now = self._clock()
            start = max(now, self._next)
            wait = start - now
            if wait > max_wait:
                return False
            self._next = start + 1.0 / rps
        if wait > 0:
            await self._sleep(wait)
        return True


@dataclass
class Allowance:
    used: int | None = None          # calls used this month: CardSight's count, raised by our own count
    limit: int | None = None         # included calls this month
    period: str = ""                 # UTC "YYYY-MM"; the plan resets on the 1st
    exhausted: bool = False          # CardSight refused (allowance used up)
    included_used_up: bool = False   # our count reached the limit and overage is off
    overage: bool = False            # paid overage calls have started (overage on)
    usage_unknown: bool = False
    levels: set[str] = field(default_factory=set)
    checked_at: float = 0.0
    exhausted_at: float = 0.0

    @property
    def remaining(self) -> int | None:
        if self.used is None or self.limit is None:
            return None
        return max(self.limit - self.used, 0)


def _first_int(data: Any, keys: tuple[str, ...]) -> int | None:
    if not isinstance(data, dict):
        return None
    for key in keys:
        value = data.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str) and value.isdigit():
            return int(value)
        if isinstance(value, dict):
            nested = _first_int(value, ("used", "count", "total", "value", "limit", "monthly"))
            if nested is not None:
                return nested
    return None


def parse_subscription(body: Any) -> tuple[int | None, int | None]:
    """(calls used this period, monthly allowance) from GET /v1/subscription/.

    The OpenAPI document names ``calls`` (and ``api_keys[].calls``); the
    allowance field is not documented, so a few likely names are read and
    ``TCG_CARDSIGHT_MONTHLY_ALLOWANCE`` is the fallback.
    """
    if not isinstance(body, dict):
        return None, None
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    used = _first_int(data, ("calls", "calls_used", "usage", "used"))
    limit = _first_int(data, ("limit", "monthly_limit", "calls_limit", "call_limit", "included_calls",
                              "quota", "monthly_calls"))
    for nested_key in ("plan", "subscription", "tier"):
        if limit is None and isinstance(data.get(nested_key), dict):
            limit = _first_int(data[nested_key], ("limit", "monthly_limit", "calls_limit", "call_limit",
                                                  "included_calls", "quota", "calls", "monthly_calls"))
    return used, limit


EventCallback = Callable[[str, bool, dict[str, Any]], Awaitable[None] | None]


class CardSightClient:
    """One per process (``shared_client``). Tests build their own with a fake transport."""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 on_event: EventCallback | None = None,
                 wall: Callable[[], float] = time.time):
        self._transport = transport
        self._wall = wall
        self._clock = clock
        self._sleep = sleep
        self.breaker = CircuitBreaker(clock)
        self.pacer = Pacer(clock, sleep)
        self.allowance = Allowance()
        self.on_event = on_event
        self._usage_task: asyncio.Task | None = None
        self._segments: dict[str, str] | None = None
        self.segment_ids: dict[str, str] = {}
        self._segments_checked_at = float("-inf")

    async def segments(self, config: CardSightConfig) -> dict[str, str]:
        """CardSight's segment key for each of our games, read once per process (free catalog call).

        Only names in ``SEGMENT_NAMES`` that CardSight lists as identifiable are
        used; anything else falls back to automatic detection. Retried at most
        every 15 minutes while it cannot be read.
        """
        if self._segments is not None:
            return self._segments
        if self._clock() - self._segments_checked_at < 900:
            return {}
        self._segments_checked_at = self._clock()
        try:
            async with self._http(config, config.timeout_seconds) as client:
                response = await client.get("/v1/catalog/segments", params={"take": 100, "is_identifiable": "true"})
            rows = response.json().get("segments") if response.status_code == 200 else None
        except Exception as exc:  # noqa: BLE001 - never fails a scan
            log.warning("CARDSIGHT_SEGMENTS_UNREADABLE type=%s", type(exc).__name__)
            return {}
        if not isinstance(rows, list):
            log.warning("CARDSIGHT_SEGMENTS_UNREADABLE status=%s", response.status_code)
            return {}
        found: dict[str, str] = {}
        for game, names in SEGMENT_NAMES.items():
            for row in rows:
                if not isinstance(row, dict) or row.get("is_identifiable") is False:
                    continue
                if {str(row.get("name") or "").casefold(), str(row.get("shortname") or "").casefold()} & set(names):
                    key = str(row.get("shortname") or "")
                    key = key if re.fullmatch(r"[A-Za-z0-9-]{1,64}", key) else str(row.get("id") or "")
                    if re.fullmatch(r"[A-Za-z0-9-]{1,64}", key):
                        found[game] = key
                    if re.fullmatch(r"[0-9a-fA-F-]{36}", str(row.get("id") or "")):
                        self.segment_ids[game] = str(row["id"])
                    break
        self._segments = found
        log.warning("CARDSIGHT_SEGMENTS_RESOLVED games=%s", ",".join(sorted(found)) or "NONE")
        return found

    # -- events -----------------------------------------------------------
    async def _emit(self, code: str, active: bool, metadata: dict[str, Any]) -> None:
        log.warning("CARDSIGHT_EVENT code=%s active=%s", code, active)
        if self.on_event is None:
            return
        try:
            result = self.on_event(code, active, metadata)
            if asyncio.iscoroutine(result):
                await result
        except Exception as exc:  # noqa: BLE001 - an alert must never break a scan
            log.error("CARDSIGHT_EVENT_FAILED code=%s type=%s", code, type(exc).__name__)

    def _http(self, config: CardSightConfig, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=config.base_url, transport=self._transport,
                                 timeout=httpx.Timeout(timeout), follow_redirects=False,
                                 headers={"X-API-Key": config.api_key or "", "Accept": "application/json",
                                          "User-Agent": "drop-rate-scanner/1"})

    # -- allowance ----------------------------------------------------------
    def _period(self) -> str:
        return time.strftime("%Y-%m", time.gmtime(self._wall()))

    async def _roll_period(self, config: CardSightConfig) -> None:
        """A new month: the plan's calls are back. Our count restarts; CardSight's is re-read."""
        period = self._period()
        if period == self.allowance.period:
            return
        first = not self.allowance.period
        self.allowance.period = period
        if not first:
            self.allowance.used = 0
            self.allowance.checked_at = 0.0  # re-read usage at the next call
            await self._set_exhausted(False, config)
            await self._evaluate(config)

    async def _set_exhausted(self, exhausted: bool, config: CardSightConfig) -> None:
        if exhausted == self.allowance.exhausted:
            if exhausted:
                self.allowance.exhausted_at = self._clock()
            return
        self.allowance.exhausted = exhausted
        self.allowance.exhausted_at = self._clock() if exhausted else 0.0
        log.warning("CARDSIGHT_ALLOWANCE state=%s", "REFUSED" if exhausted else "AVAILABLE")
        await self._sync_exhausted_event()

    async def _sync_exhausted_event(self) -> None:
        active = self.allowance.exhausted or self.allowance.included_used_up
        if active == ("EXHAUSTED" in self.allowance.levels):
            return
        (self.allowance.levels.add if active else self.allowance.levels.discard)("EXHAUSTED")
        await self._emit(EVENT_ALLOWANCE_EXHAUSTED, active, self._allowance_meta())

    def _allowance_meta(self) -> dict[str, Any]:
        return {"calls_used": self.allowance.used, "monthly_allowance": self.allowance.limit,
                "remaining": self.allowance.remaining, "period": self.allowance.period}

    async def _evaluate(self, config: CardSightConfig) -> None:
        """Raise or resolve the 80 % / 95 % / used-up / overage alerts from the current count."""
        used, limit = self.allowance.used, self.allowance.limit
        if used is None or not limit:
            return
        for fraction in config.alert_thresholds:
            code = threshold_event(fraction)
            active = used >= fraction * limit
            if active != (code in self.allowance.levels):
                (self.allowance.levels.add if active else self.allowance.levels.discard)(code)
                log.warning("CARDSIGHT_ALLOWANCE level=%s active=%s", code, active)
                await self._emit(code, active, self._allowance_meta())
        used_up = used >= limit and not config.allow_overage
        if used_up != self.allowance.included_used_up:
            self.allowance.included_used_up = used_up
            log.warning("CARDSIGHT_ALLOWANCE state=%s", "INCLUDED_USED_UP" if used_up else "INCLUDED_AVAILABLE")
            await self._sync_exhausted_event()
        overage = config.allow_overage and used > limit
        if overage != self.allowance.overage:
            self.allowance.overage = overage
            log.warning("CARDSIGHT_ALLOWANCE state=%s", "OVERAGE" if overage else "NO_OVERAGE")
            await self._emit(EVENT_OVERAGE_STARTED, overage, self._allowance_meta())

    async def _set_usage_unknown(self, unknown: bool) -> None:
        if unknown != self.allowance.usage_unknown:
            self.allowance.usage_unknown = unknown
            await self._emit(EVENT_USAGE_UNKNOWN, unknown, self._allowance_meta())

    async def _apply_allowance(self, config: CardSightConfig, used: int | None, limit: int | None) -> None:
        await self._roll_period(config)
        # The configured allowance is what the plan includes; CardSight's own
        # figure is used only when none is configured.
        limit = config.monthly_allowance if config.monthly_allowance is not None else limit
        if limit is not None:
            self.allowance.limit = limit
        if used is not None:
            # Never below our own count this month (CardSight's may lag).
            self.allowance.used = max(used, self.allowance.used or 0)
            await self._set_usage_unknown(False)
        await self._evaluate(config)

    async def _reserve_call(self, config: CardSightConfig) -> bool:
        """Count one billed call before it is made. False: the included calls are used (overage off)."""
        if not config.allow_overage:
            if self.allowance.used is None or self.allowance.limit is None:
                return False
            if self.allowance.used >= self.allowance.limit:
                await self._evaluate(config)
                return False
        self.allowance.used = (self.allowance.used or 0) + 1
        await self._evaluate(config)
        return True

    async def check_usage(self, config: CardSightConfig | None = None) -> bool:
        """Read GET /v1/subscription/ (not counted as an identify call). True if usage was read. Never raises."""
        config = config or CardSightConfig.from_env()
        if not config.active:
            return False
        self.allowance.checked_at = self._clock()
        used = limit = None
        try:
            async with self._http(config, config.timeout_seconds) as client:
                response = await client.get(SUBSCRIPTION_PATH)
            if response.status_code == 200:
                used, limit = parse_subscription(response.json())
            else:
                log.warning("CARDSIGHT_USAGE_CHECK_FAILED status=%s", response.status_code)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("CARDSIGHT_USAGE_CHECK_FAILED type=%s", type(exc).__name__)
        await self._apply_allowance(config, used, limit)
        if used is None and self.allowance.used is None and not config.allow_overage:
            # Without knowing how many calls are used we cannot promise no
            # surprise charges: CardSight stays paused until usage can be read.
            log.warning("CARDSIGHT_USAGE_UNKNOWN")
            await self._set_usage_unknown(True)
        return used is not None

    def _maybe_check_usage(self, config: CardSightConfig) -> None:
        due = self._clock() - self.allowance.checked_at >= config.usage_check_seconds
        if not due or (self._usage_task is not None and not self._usage_task.done()):
            return
        self.allowance.checked_at = self._clock()
        try:
            self._usage_task = asyncio.get_running_loop().create_task(self.check_usage(config))
        except RuntimeError:
            pass

    async def _read_rate_headers(self, config: CardSightConfig, headers: httpx.Headers) -> None:
        # Optional per-window headers. A window with nothing left and a reset
        # far away (more than a day) is read as the monthly allowance running out.
        remaining = headers.get("X-RateLimit-Remaining")
        reset = headers.get("X-RateLimit-Reset")
        if remaining is None or not remaining.strip().isdigit():
            return
        if int(remaining) == 0 and reset and reset.strip().isdigit() and int(reset) - time.time() > 86400:
            await self._set_exhausted(True, config)

    # -- identify -----------------------------------------------------------
    def skip_reason(self, config: CardSightConfig) -> str | None:
        if not config.enabled:
            return "SWITCHED_OFF"
        if not config.api_key:
            return "NO_API_KEY"
        if (self.allowance.included_used_up and not config.allow_overage
                and self.allowance.period == self._period()):
            return "INCLUDED_CALLS_USED"
        if self.allowance.exhausted:
            # Probe again after one usage-check period (a new month, a top-up).
            if self._clock() - self.allowance.exhausted_at < config.usage_check_seconds:
                return "ALLOWANCE_EXHAUSTED"
        return None

    async def identify(self, image: bytes, mime_type: str, config: CardSightConfig | None = None,
                       game: str = "") -> CardSightOutcome:
        """Identify one cropped card image. Never raises (except cancellation).

        With ``game``, the call names CardSight's segment for it (24-E) when
        CardSight lists one; otherwise CardSight detects the game itself.
        """
        config = config or CardSightConfig.from_env()
        reason = self.skip_reason(config)
        if reason:
            return CardSightOutcome("SKIPPED", reason)
        if not image or len(image) > MAX_IMAGE_BYTES or mime_type not in {"image/jpeg", "image/png", "image/webp"}:
            return CardSightOutcome("SKIPPED", "IMAGE_NOT_SENDABLE")
        await self._roll_period(config)
        if not config.allow_overage and self.allowance.used is None:
            # First call of this process (or month) with overage off: read
            # usage first, at most once per minute while it cannot be read.
            if self._clock() - self.allowance.checked_at >= min(60.0, config.usage_check_seconds) \
                    or self.allowance.checked_at == 0.0:
                await self.check_usage(config)
            if self.allowance.used is None:
                return CardSightOutcome("SKIPPED", "USAGE_UNKNOWN")
        if not self.breaker.allow(config):
            return CardSightOutcome("SKIPPED", "BREAKER_OPEN")
        self._maybe_check_usage(config)
        segment = (await self.segments(config)).get(game) if game else None
        endpoint = "SEGMENT" if segment else "AUTO"
        attempts = 0
        failure: _Failure | None = None
        for attempt in range(config.max_retries + 1):
            if not await self.pacer.acquire(config.requests_per_second, config.max_pacing_wait_seconds):
                if attempt == 0:
                    # Not a CardSight failure: we chose not to wait.
                    self.breaker._probing = False
                    return CardSightOutcome("SKIPPED", "PACING")
                break
            if not await self._reserve_call(config):
                self.breaker._probing = False
                if attempts == 0:
                    return CardSightOutcome("SKIPPED", "INCLUDED_CALLS_USED")
                break
            attempts += 1
            started = self._clock()
            try:
                body = await self._identify_once(config, image, mime_type, segment)
                DIAGNOSTICS.record(game, body, (self._clock() - started) * 1000, endpoint)
                if self.breaker.success():
                    await self._emit(EVENT_BREAKER_OPEN, False, {"state": "CLOSED"})
                if self.allowance.exhausted:
                    await self._set_exhausted(False, config)
                outcome = parse_identify(body, min_confidence=config.min_confidence)
                outcome.attempts = attempts
                if outcome.status != "OK":
                    # Our own classification only (fixed words); never what CardSight said.
                    log.warning("CARDSIGHT_IDENTIFY_RESULT status=%s reason=%s", outcome.status, outcome.reason)
                return outcome
            except asyncio.CancelledError:
                self.breaker._probing = False
                raise
            except _Failure as exc:
                failure = exc
                DIAGNOSTICS.record_failure(game, exc.reason, (self._clock() - started) * 1000, endpoint)
                if exc.quota:
                    await self._set_exhausted(True, config)
                    self.breaker._probing = False
                    return CardSightOutcome("FAILED", exc.reason, attempts=attempts)
                if not exc.retryable or attempt >= config.max_retries:
                    break
                wait = config.retry_backoff_seconds if exc.retry_after is None else exc.retry_after
                if wait > config.max_pacing_wait_seconds:
                    break  # a long Retry-After is respected by not retrying
                await self._sleep(wait)
        reason = failure.reason if failure else "PACING"
        if failure is not None and self.breaker.failure(config, reason):
            await self._emit(EVENT_BREAKER_OPEN, True, {"state": "OPEN", "reason": reason,
                                                       "consecutive_failures": self.breaker.failures})
        log.warning("CARDSIGHT_IDENTIFY_FAILED reason=%s attempts=%s", reason, attempts)
        return CardSightOutcome("FAILED", reason, attempts=attempts)

    async def _identify_once(self, config: CardSightConfig, image: bytes, mime_type: str,
                             segment: str | None = None) -> Any:
        extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[mime_type]
        path = IDENTIFY_PATH + ("/" + quote(segment, safe="") if segment else "")
        try:
            async with self._http(config, config.timeout_seconds) as client:
                response = await asyncio.wait_for(
                    client.post(path, files={"image": (f"card.{extension}", image, mime_type)}),
                    config.timeout_seconds)
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise _Failure("TIMEOUT", retryable=True) from exc
        except httpx.RequestError as exc:
            raise _Failure("NETWORK", retryable=True) from exc
        await self._read_rate_headers(config, response.headers)
        status = response.status_code
        if status == 200:
            try:
                return response.json()
            except ValueError as exc:
                raise _Failure("INVALID_JSON", retryable=False) from exc
        try:
            body = response.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        if status == 402 or (status in {403, 429} and _quota_words(body)):
            raise _Failure(f"ALLOWANCE_{status}", retryable=False, quota=True)
        if status == 401:
            raise _Failure("UNAUTHORIZED", retryable=False, auth=True)
        if status == 429:
            raise _Failure("RATE_LIMITED", retryable=True, retry_after=_retry_after(response.headers.get("Retry-After")))
        if status >= 500 or status == 408:
            raise _Failure(f"HTTP_{status}", retryable=True, retry_after=_retry_after(response.headers.get("Retry-After")))
        raise _Failure(f"HTTP_{status}", retryable=False)

    async def probe(self, config: CardSightConfig | None = None) -> dict[str, Any]:
        """One light authenticated call (GET /health/auth; not an identification). Never raises."""
        config = config or CardSightConfig.from_env()
        if not config.api_key:
            return {"reachable": False, "authenticated": None, "http_status": None, "reason": "NO_API_KEY"}
        try:
            async with self._http(config, config.timeout_seconds) as client:
                response = await client.get(HEALTH_AUTH_PATH)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            return {"reachable": False, "authenticated": None, "http_status": None, "reason": "TIMEOUT"}
        except httpx.RequestError:
            return {"reachable": False, "authenticated": None, "http_status": None, "reason": "NETWORK"}
        status = response.status_code
        return {"reachable": True, "authenticated": status == 200 if status in {200, 401, 403} else None,
                "http_status": status, "reason": "" if status == 200 else f"HTTP_{status}"}

    def status(self) -> dict[str, Any]:
        config = CardSightConfig.from_env()
        return {"enabled": config.enabled, "key_set": bool(config.api_key), "games": list(config.games),
                "breaker": self.breaker.state, "consecutive_failures": self.breaker.failures,
                "allowance": {"refused": self.allowance.exhausted,
                              "included_used_up": self.allowance.included_used_up,
                              "overage": self.allowance.overage, "alerts": sorted(self.allowance.levels),
                              "calls_used": self.allowance.used, "monthly_allowance": self.allowance.limit,
                              "remaining": self.allowance.remaining, "period": self.allowance.period}}


_shared: CardSightClient | None = None


def shared_client() -> CardSightClient:
    global _shared
    if _shared is None:
        _shared = CardSightClient()
    return _shared


def reset_shared_client(client: CardSightClient | None = None) -> None:
    """Tests only."""
    global _shared
    _shared = client
