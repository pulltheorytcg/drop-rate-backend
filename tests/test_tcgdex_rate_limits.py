"""TCGdex 429/5xx handling: bounded retries that honour Retry-After (2 Dec 2026)."""
import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from app import reference_market as market

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
REFERENCE = {"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "Japanese",
             "provider_id": "SV9-001", "set_id": "SV9", "name": "Fixture"}


@pytest.fixture
def harness(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    async def quotes(payload, reference, fx, **kwargs):
        return [{"payload_id": payload.get("id")}]

    monkeypatch.setattr(market, "_sleep", sleep)
    monkeypatch.setattr(market, "tcgdex_quotes", quotes)
    return waits


def client_for(responses, seen):
    def handler(request):
        seen.append(str(request.url))
        return responses.pop(0)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


def ok():
    return httpx.Response(200, json={"id": "SV9-001"})


@pytest.mark.asyncio
async def test_429_with_retry_after_seconds_waits_then_succeeds(harness):
    seen = []
    async with client_for([httpx.Response(429, headers={"Retry-After": "3"}), ok()], seen) as client:
        quotes = await market.fetch_quotes(client, dict(REFERENCE), None, now=NOW)
    assert quotes == [{"payload_id": "SV9-001"}] and harness == [3.0] and len(seen) == 2
    assert seen[0] == "https://api.tcgdex.net/v2/ja/cards/SV9-001"


@pytest.mark.asyncio
async def test_5xx_retries_with_bounded_backoff(harness):
    seen = []
    async with client_for([httpx.Response(503), httpx.Response(502), ok()], seen) as client:
        quotes = await market.fetch_quotes(client, dict(REFERENCE), None, now=NOW)
    assert quotes and harness == [1.0, 2.0] and len(seen) == 3


@pytest.mark.asyncio
async def test_gives_up_after_three_attempts(harness):
    seen = []
    async with client_for([httpx.Response(500) for _ in range(3)], seen) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await market.fetch_quotes(client, dict(REFERENCE), None, now=NOW)
    assert len(seen) == market.TCGDEX_ATTEMPTS == 3 and harness == [1.0, 2.0]


@pytest.mark.asyncio
async def test_retry_after_beyond_the_cap_is_respected_by_not_retrying(harness):
    seen = []
    async with client_for([httpx.Response(429, headers={"Retry-After": "120"}), ok()], seen) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await market.fetch_quotes(client, dict(REFERENCE), None, now=NOW)
    assert len(seen) == 1 and harness == []


@pytest.mark.asyncio
async def test_client_errors_are_not_retried(harness):
    seen = []
    async with client_for([httpx.Response(404), ok()], seen) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await market.fetch_quotes(client, dict(REFERENCE), None, now=NOW)
    assert len(seen) == 1 and harness == []


def test_retry_after_parsing():
    real_now = datetime.now(timezone.utc)
    wait = market.retry_wait(format_datetime(real_now + timedelta(seconds=5), usegmt=True), 1, now=real_now)
    assert wait is not None and 3 <= wait <= 6
    assert market.retry_wait("0", 1, now=NOW) == 0.0
    assert market.retry_wait("not a date", 2, now=NOW) == 2.0  # falls back to the backoff
    assert market.retry_wait(None, 1, now=NOW) == 1.0
    assert market.retry_wait("9", 1, now=NOW) is None  # above the 8 s cap
    assert market.retry_wait(format_datetime(NOW - timedelta(minutes=1), usegmt=True), 1, now=NOW) == 0.0


@pytest.mark.asyncio
async def test_concurrency_stays_at_six_during_retries(harness):
    active = peak = 0
    calls = {}

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        url = str(request.url)
        calls[url] = calls.get(url, 0) + 1
        return httpx.Response(429 if calls[url] == 1 else 200, json={"id": "x"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        refs = [dict(REFERENCE, provider_id=f"SV9-{n:03}") for n in range(20)]
        await asyncio.gather(*(market.fetch_quotes(client, r, None, now=NOW) for r in refs))
    assert peak <= 6 and peak > 1 and market._requests._value == 6 and len(harness) == 20


def test_per_card_timeout_fits_three_attempts_and_two_waits():
    assert market.TCGDEX_CARD_TIMEOUT_SECONDS >= 3 * 6 + 2 * market.TCGDEX_RETRY_MAX_WAIT_SECONDS
