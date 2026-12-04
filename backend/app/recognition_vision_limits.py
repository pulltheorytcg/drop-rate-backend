"""What an HTTP 429 from the AI reader means, and what the scan does about it
(package 24-D part 3).

The provider answers 429 for two different things:

* ``rate_limit_exceeded``: too many requests just now. Waiting helps. The
  request is sent again after the provider's ``Retry-After`` (or a short
  back-off) while that still fits the retry budget, and fewer requests are
  allowed in flight at once until readings succeed again.
* ``insufficient_quota``: the account's credit or monthly limit is used up.
  Waiting does not help. The request is not sent again, later requests are not
  sent at all for a minute (one is then let through as a probe), a founder
  Action Required alert is raised once, and it closes itself when a reading
  next succeeds.

Only the ``error.type`` and ``error.code`` words of the reply are read. The
reply body, the request, the photo and the API key are never logged or stored.

One gate a process, shared by every reader built on
``OpenAIRecognitionVisionClient`` (card scans, graded slabs, books). It does
not replace or change the scan capacity limits (``recognition_capacity.py``):
it can only make this process send fewer provider requests than they allow.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Any, Awaitable, Callable
from uuid import UUID

log = logging.getLogger(__name__)

# Internal codes: stored as the scan row's error_code and read by the scanner.
QUOTA_EXHAUSTED = "VISION_QUOTA_EXHAUSTED"
RATE_LIMITED = "VISION_RATE_LIMITED"
ALERT_CODE = "RECOGNITION_VISION_QUOTA_EXHAUSTED"
ALERT_DEDUPE_KEY = "recognition_vision_quota_exhausted:ai-reader"

SELLER_PAUSED = ("Scanning is paused: our recognition service has reached its limit. "
                 "Your photo is saved; try again shortly.")
SELLER_BUSY = "Scanning is busy right now. Your photo is saved; try again in a moment."

QUOTA_WORDS = frozenset({"insufficient_quota"})
QUOTA_PAUSE_SECONDS = 60.0
MAX_RETRIES = 2
BACKOFF_SECONDS = (0.5, 1.0, 2.0)
MAX_RETRY_AFTER_SECONDS = 60.0
DEFAULT_RETRY_SECONDS = 6.0


class VisionLimit(Exception):
    """The provider refused for a limit; ``kind`` is one of the two codes."""

    def __init__(self, kind: str, retry_after: float | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.retry_after = retry_after


def classify_429(response: Any) -> str:
    """QUOTA_EXHAUSTED only when the provider says so by name; anything else
    (no body, another word, not JSON) is a rate limit, as it has always been."""
    try:
        error = response.json().get("error")
    except Exception:  # noqa: BLE001 - any unreadable body is "rate limit"
        return RATE_LIMITED
    if not isinstance(error, dict):
        return RATE_LIMITED
    words = {str(error.get(name) or "").strip().casefold() for name in ("type", "code")}
    return QUOTA_EXHAUSTED if words & QUOTA_WORDS else RATE_LIMITED


def retry_after_seconds(response: Any) -> float | None:
    """The provider's own wait, in seconds, when it gives a usable one."""
    headers = getattr(response, "headers", None) or {}
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        try:
            value = float(str(headers.get(name) or "").strip()) * scale
        except ValueError:
            continue
        if 0 <= value <= MAX_RETRY_AFTER_SECONDS:
            return value
    return None


class VisionGate:
    """Process-wide state for the AI reader's limits. The clock and the sleep
    are replaceable, so tests never wait."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.clock = clock
        self.sleep = sleep
        # 0: a rate limit is reported at once and concurrency is not lowered
        # (the behaviour before this package). Set by configure().
        self.retry_seconds = 0.0
        self.on_alert: Callable[[bool], bool] | None = None
        self.reset()

    def reset(self) -> None:
        self.limit: int | None = None          # None: only the scan capacity limits apply
        self.ceiling = 1
        self.in_flight = 0
        self.peak = 0
        self.successes = 0
        self.paused_until = 0.0
        # None: not known since this process started (an alert may be open
        # from before a restart); the first success then closes it.
        self.alert_open: bool | None = None
        self.retries = 0
        self.waiters: deque[asyncio.Future] = deque()

    # -- the one entry point ----------------------------------------------------

    async def send(self, post: Callable[[], Awaitable[Any]], *, timeout_seconds: float) -> Any:
        """Send one provider request through the gate. Returns the response
        (any status but 429) or raises ``VisionLimit``."""
        started = self.clock()
        if started < self.paused_until:
            raise VisionLimit(QUOTA_EXHAUSTED)
        retrying = self.retry_seconds > 0
        if not retrying and self.limit is not None:
            # The budget was switched off while a lower limit was in force:
            # with nothing allowed to wait, the limit would only refuse.
            self.limit = None
            self._wake()
        deadline = started + min(self.retry_seconds, max(0.0, float(timeout_seconds)))
        attempt = 0
        while True:
            await self._enter(deadline if retrying else None)
            try:
                response = await post()
            finally:
                self._leave()
            if response.status_code != 429:
                if response.status_code < 400:
                    self._succeeded()
                return response
            if classify_429(response) == QUOTA_EXHAUSTED:
                self._quota_exhausted()
                raise VisionLimit(QUOTA_EXHAUSTED)
            hint = retry_after_seconds(response)
            if retrying:
                self._lower()
            wait = hint if hint is not None else BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)]
            attempt += 1
            if not retrying or attempt > MAX_RETRIES or self.clock() + wait > deadline:
                log.warning("RECOGNITION_VISION_RATE_LIMITED attempts=%s retry_after=%s in_flight_limit=%s",
                            attempt, hint, self.limit)
                raise VisionLimit(RATE_LIMITED, hint)
            self.retries += 1
            await self.sleep(wait)

    # -- fewer requests in flight after a rate limit ----------------------------

    async def _enter(self, deadline: float | None) -> None:
        while self.limit is not None and self.in_flight >= self.limit:
            remaining = (deadline - self.clock()) if deadline is not None else 0.0
            if remaining <= 0:
                raise VisionLimit(RATE_LIMITED)
            waiter = asyncio.get_running_loop().create_future()
            self.waiters.append(waiter)
            try:
                await asyncio.wait_for(waiter, remaining)
            except asyncio.TimeoutError:
                raise VisionLimit(RATE_LIMITED) from None
            finally:
                if waiter in self.waiters:
                    self.waiters.remove(waiter)
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)

    def _leave(self) -> None:
        self.in_flight -= 1
        self._wake()

    def _wake(self) -> None:
        free = len(self.waiters) if self.limit is None else max(0, self.limit - self.in_flight)
        for waiter in list(self.waiters)[:free]:
            if not waiter.done():
                waiter.set_result(None)

    def _lower(self) -> None:
        # Half of what was in flight when the provider said "too many" (the
        # refused request has already left, so count it back in).
        busy = self.in_flight + 1
        if self.limit is None:
            self.ceiling = max(self.peak, busy)
        self.limit = max(1, min(self.limit or busy, busy) // 2)
        self.successes = 0

    def _succeeded(self) -> None:
        self.paused_until = 0.0
        if self.limit is not None:
            # One more at a time after as many successes as the limit allows;
            # back to no limit once the earlier level is reached.
            self.successes += 1
            if self.successes >= self.limit:
                self.limit, self.successes = self.limit + 1, 0
                if self.limit >= self.ceiling:
                    self.limit = None
                self._wake()
        if self.alert_open is not False and self._alert(False):
            self.alert_open = False

    # -- exhausted quota --------------------------------------------------------

    def _quota_exhausted(self) -> None:
        self.paused_until = self.clock() + QUOTA_PAUSE_SECONDS
        if self.alert_open is not True:
            log.error("RECOGNITION_VISION_QUOTA_EXHAUSTED pause_seconds=%s", int(QUOTA_PAUSE_SECONDS))
            if self._alert(True):
                self.alert_open = True

    def _alert(self, active: bool) -> bool:
        if self.on_alert is None:
            return False
        try:
            return bool(self.on_alert(active))
        except Exception as exc:  # noqa: BLE001 - alerting never breaks a scan
            log.error("RECOGNITION_VISION_ALERT_FAILED type=%s", type(exc).__name__)
            return False

    def state(self) -> dict[str, Any]:
        """For the scan's evidence: numbers only."""
        return {"in_flight_limit": self.limit, "retries": self.retries,
                "quota_paused": self.clock() < self.paused_until}


GATE = VisionGate()


def configure(settings: Any, pool: Any = None) -> None:
    """Called by each scan path: the retry budget from settings, and where the
    founder alert is written. Older settings objects keep "no retry"."""
    try:
        GATE.retry_seconds = max(0.0, float(getattr(settings, "recognition_rate_limit_retry_seconds", 0) or 0))
    except (TypeError, ValueError):
        GATE.retry_seconds = 0.0
    if pool is not None and GATE.on_alert is None:
        GATE.on_alert = alert_sink(pool)


def error_code(exc: Any) -> str | None:
    code = getattr(exc, "code", None)
    return code if code in {QUOTA_EXHAUSTED, RATE_LIMITED} else None


def seller_message(exc: Any) -> str | None:
    """The sentence a seller reads for a limit failure; None for any other failure."""
    return {QUOTA_EXHAUSTED: SELLER_PAUSED, RATE_LIMITED: SELLER_BUSY}.get(error_code(exc) or "")


ALERT_TEXT = (
    "HIGH",
    "Scanning is paused: the AI reader's quota is used up",
    "The AI provider that reads scan photos answered that the account's credit or monthly limit is "
    "exhausted. Card scans, graded slab readings and book scans fail until it is topped up. Sellers "
    "are told that scanning is paused and that they can retry; no photo or queued item is lost.",
    "Add credit or raise the monthly limit on the AI provider account. This alert closes itself when "
    "the next reading succeeds.",
)


def alert_sink(pool: Any, actor_user_id: Any = None) -> Callable[[bool], bool]:
    """Raise (True) or resolve (False) the founder alert. Fire and forget."""

    def callback(active: bool) -> bool:
        try:
            asyncio.get_running_loop().create_task(write_alert(pool, active, actor_user_id))
        except RuntimeError:
            return False
        return True

    return callback


async def write_alert(pool: Any, active: bool, actor_user_id: Any = None) -> None:
    from .action_required import resolve_action_required, upsert_action_required
    from .channel_alerts import _admin_owner
    from .db import user_connection
    from .settings import get_settings

    try:
        actor = actor_user_id or getattr(get_settings(), "catalogue_maintenance_actor_user_id", None)
        if not actor:
            log.error("RECOGNITION_VISION_ALERT_NOT_WRITTEN reason=no_system_admin")
            return
        actor = UUID(str(actor))
        async with user_connection(pool, actor, f"vision-limit-alert:{int(active)}") as connection:
            owner_id = await _admin_owner(connection)
            if owner_id is None:
                log.error("RECOGNITION_VISION_ALERT_NOT_WRITTEN reason=actor_not_admin")
                return
            if active:
                severity, title, detail, action = ALERT_TEXT
                await upsert_action_required(
                    connection, owner_id=owner_id, category="AUTOMATION", code=ALERT_CODE, entity_type="OWNER",
                    entity_id=owner_id, dedupe_key=ALERT_DEDUPE_KEY, title=title, detail=detail,
                    recommended_action=action, severity=severity, metadata={"provider": "AI reader"})
            else:
                await resolve_action_required(connection, owner_id=owner_id, dedupe_key=ALERT_DEDUPE_KEY,
                                              actor_user_id=actor)
        log.warning("RECOGNITION_VISION_ALERT state=%s", "OPEN" if active else "RESOLVED")
    except Exception as exc:  # noqa: BLE001 - alerting must never break a scan
        log.error("RECOGNITION_VISION_ALERT_FAILED type=%s", type(exc).__name__)
