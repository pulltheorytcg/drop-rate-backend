"""Browse picture route when the picture provider fails (20 Dec 2026).

Production, 19 Dec 21:05 UTC: seven 502s on /catalogue-browser/reference-image for three TCGdex
printings (30th Celebration Mew B, G, R) whose files TCGdex does not have (high and low both 404).
These tests run the real route, browse layer, thumbnailer and fetcher; only HTTP is mocked.
"""
import asyncio
import io
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from app import catalogue_artwork as artwork
from app import catalogue_browser as browser
from app import recognition_images as images
from app.auth import require_user
from app.catalogue_artwork import reference_version

MISSING = 'https://assets.tcgdex.net/en/me/30th/B/high.webp'
PRESENT = 'https://assets.tcgdex.net/en/me/30th/001/high.webp'


def webp(width=300, height=420):
    output = io.BytesIO()
    Image.new('RGB', (width, height), 'navy').save(output, format='WEBP')
    return output.getvalue()


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    images._clear_reference_image_hash_cache()
    artwork._cache.clear()
    artwork.clear_browse_failures()
    monkeypatch.setattr(artwork, 'RETRY_DELAY', 0)
    yield
    images._clear_reference_image_hash_cache()
    artwork._cache.clear()
    artwork.clear_browse_failures()


class Upstream:
    """Scripted provider: each request takes the next answer (the last one repeats)."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, request):
        self.requests.append(str(request.url))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


@asynccontextmanager
async def route(monkeypatch, upstream, image_url):
    user_id = uuid4()

    class Connection:
        async def fetch(self, sql, *args):
            return [{'owner_id': uuid4(), 'user_id': user_id, 'role': 'OWNER', 'founder_authorized': False,
                     'display_name': 'Test', 'owner_type': 'CONSIGNOR', 'founder_slot': None}]

        async def fetchval(self, sql, *args):
            return image_url

    @asynccontextmanager
    async def connection(*args):
        yield Connection()

    monkeypatch.setattr(browser, 'user_connection', connection)
    app = FastAPI(); app.state.db_pool = object(); app.include_router(browser.router)
    app.dependency_overrides[require_user] = lambda: SimpleNamespace(user_id=user_id)

    @app.middleware('http')
    async def request_id(request, call_next):
        request.state.request_id = 'test'
        return await call_next(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        monkeypatch.setattr(images, '_reference_http_client', lambda: provider)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            async def get(size='grid'):
                params = dict(provider='TCGdex', system_code='POKEMON_TCG', language='English',
                              provider_id='30th-B', v=reference_version(image_url))
                if size:
                    params['size'] = size
                return await client.get('/api/v1/catalogue-browser/reference-image', params=params)
            yield get


@pytest.mark.asyncio
async def test_happy_path_serves_bounded_thumbnail_once(monkeypatch):
    upstream = Upstream(httpx.Response(200, content=webp(), headers={'content-type': 'image/webp'}))
    async with route(monkeypatch, upstream, PRESENT) as get:
        first, second = await get(), await get()
    assert first.status_code == second.status_code == 200
    assert first.headers['content-type'] == 'image/webp'
    assert first.headers['cache-control'] == 'private, max-age=604800'
    assert upstream.requests == [PRESENT]  # the second view is served from the thumbnail cache


@pytest.mark.asyncio
async def test_provider_without_the_picture_answers_404_once_and_is_remembered(monkeypatch, caplog):
    upstream = Upstream(httpx.Response(404, content=b'not found', headers={'content-type': 'image/webp'}))
    caplog.set_level(logging.WARNING, logger='app.catalogue_browser')
    async with route(monkeypatch, upstream, MISSING) as get:
        answers = [await get() for _ in range(4)] + [await get(size='detail')]
    assert [a.status_code for a in answers] == [404] * 5
    assert answers[0].json() == {'detail': 'Reference artwork not available'}
    # A burst of tiles reaches TCGdex once per size, not once per view, and nothing is retried.
    assert upstream.requests == [MISSING, MISSING]
    lines = [r.getMessage() for r in caplog.records if 'CATALOGUE_REFERENCE_IMAGE_UNAVAILABLE' in r.getMessage()]
    assert len(lines) == 2
    assert 'kind=MISSING status=404 host=assets.tcgdex.net' in lines[0] and 'provider_id=30th-B' in lines[0]
    assert '/30th/B/' not in ' '.join(lines)  # the provider path is never logged


@pytest.mark.asyncio
async def test_a_passing_upstream_5xx_is_retried_once_and_then_served(monkeypatch):
    upstream = Upstream(httpx.Response(503), httpx.Response(200, content=webp(), headers={'content-type': 'image/webp'}))
    async with route(monkeypatch, upstream, PRESENT) as get:
        response = await get()
    assert response.status_code == 200
    assert upstream.requests == [PRESENT, PRESENT]


@pytest.mark.asyncio
async def test_a_lasting_upstream_5xx_gives_502_with_retry_after_then_retries_later(monkeypatch):
    upstream = Upstream(httpx.Response(500), httpx.Response(502),
                        httpx.Response(200, content=webp(), headers={'content-type': 'image/webp'}))
    async with route(monkeypatch, upstream, PRESENT) as get:
        first = await get()
        burst = [await get() for _ in range(3)]
        assert first.status_code == 502 and first.json() == {'detail': 'Reference artwork could not load'}
        assert first.headers['retry-after'] == str(artwork.TRANSIENT_TTL)
        assert all(b.status_code == 502 for b in burst)
        assert len(upstream.requests) == 2  # one try plus one retry; the burst is answered from memory
        for key, (_, failure) in list(artwork._unavailable.items()):
            artwork._unavailable[key] = (0, failure)  # the short memory has expired
        later = await get()
    assert later.status_code == 200
    assert len(upstream.requests) == 3


@pytest.mark.asyncio
async def test_timeout_is_not_retried_at_once(monkeypatch):
    upstream = Upstream(httpx.ReadTimeout('slow'))
    async with route(monkeypatch, upstream, PRESENT) as get:
        first, second = await get(), await get()
    assert first.status_code == second.status_code == 502
    assert len(upstream.requests) == 1


@pytest.mark.asyncio
async def test_connection_error_is_retried_once(monkeypatch):
    upstream = Upstream(httpx.ConnectError('reset'),
                        httpx.Response(200, content=webp(), headers={'content-type': 'image/webp'}))
    async with route(monkeypatch, upstream, PRESENT) as get:
        response = await get()
    assert response.status_code == 200 and len(upstream.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('status,headers,retry_after', [
    (403, {}, str(artwork.REFUSED_TTL)),
    (429, {'retry-after': '120'}, '120'),
    (429, {'retry-after': '99999'}, str(artwork.RATE_LIMIT_MAX_TTL)),
    (429, {'retry-after': 'Fri, 31 Dec 2027 23:59:59 GMT'}, '60'),
])
async def test_refusal_and_rate_limit_are_never_hammered(monkeypatch, status, headers, retry_after):
    upstream = Upstream(httpx.Response(status, headers=headers))
    async with route(monkeypatch, upstream, PRESENT) as get:
        answers = [await get() for _ in range(3)]
    assert [a.status_code for a in answers] == [502] * 3
    assert answers[0].headers['retry-after'] == retry_after
    assert len(upstream.requests) == 1  # no immediate retry, no evasion, the burst is remembered


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [
    httpx.Response(200, content=b'<html>blocked</html>', headers={'content-type': 'text/html'}),
    httpx.Response(200, content=b'<svg/>', headers={'content-type': 'image/svg+xml'}),
    httpx.Response(200, content=b'x' * 10, headers={'content-type': 'image/webp', 'content-length': '9999999'}),
    httpx.Response(200, content=b'not really a webp', headers={'content-type': 'image/webp'}),
    httpx.Response(200, content=webp(60, 80), headers={'content-type': 'image/webp'}),  # too small
])
async def test_unusable_provider_file_is_no_picture_not_a_crash(monkeypatch, response):
    upstream = Upstream(response)
    async with route(monkeypatch, upstream, PRESENT) as get:
        first, second = await get(), await get()
    assert first.status_code == second.status_code == 404
    assert len(upstream.requests) == 1


@pytest.mark.asyncio
async def test_oversize_body_without_length_is_cut_off(monkeypatch):
    monkeypatch.setattr(images, 'REFERENCE_IMAGE_BYTES_CACHE_MAX_ITEM_BYTES', 1000)
    monkeypatch.setattr(images.reference_image_bytes, '__kwdefaults__',
                        {**images.reference_image_bytes.__kwdefaults__, 'max_bytes': 1000})
    upstream = Upstream(httpx.Response(200, content=webp(900, 1200) + b'\0' * 5000,
                                       headers={'content-type': 'image/webp'}))
    async with route(monkeypatch, upstream, PRESENT) as get:
        response = await get()
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_redirect_off_the_allowlist_is_refused_without_fetching_it(monkeypatch):
    upstream = Upstream(httpx.Response(302, headers={'location': 'https://evil.test/card.webp'}))
    async with route(monkeypatch, upstream, PRESENT) as get:
        response = await get()
    assert response.status_code == 404
    assert upstream.requests == [PRESENT]


@pytest.mark.asyncio
async def test_disallowed_stored_host_is_refused_before_any_fetch(monkeypatch):
    upstream = Upstream(httpx.Response(200, content=webp(), headers={'content-type': 'image/webp'}))
    async with route(monkeypatch, upstream, 'https://evil.test/en/me/30th/B/high.webp') as get:
        response = await get()
    assert response.status_code == 404
    assert upstream.requests == []


@pytest.mark.asyncio
async def test_concurrent_tiles_share_one_fetch_and_one_answer(monkeypatch):
    gate = asyncio.Event()
    calls = []

    async def slow_missing(request):
        calls.append(str(request.url))
        await gate.wait()
        return httpx.Response(404)

    async with route(monkeypatch, slow_missing, MISSING) as get:
        tasks = [asyncio.create_task(get()) for _ in range(5)]
        await asyncio.sleep(0.05)
        gate.set()
        answers = await asyncio.gather(*tasks)
    assert [a.status_code for a in answers] == [404] * 5
    assert calls == [MISSING]


@pytest.mark.asyncio
async def test_failure_record_never_short_circuits_other_callers(monkeypatch):
    """Mirror and batch jobs call reference_image_bytes directly and must keep fetching."""
    upstream = Upstream(httpx.Response(404), httpx.Response(200, content=webp(), headers={'content-type': 'image/webp'}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        monkeypatch.setattr(images, '_reference_http_client', lambda: provider)
        assert await images.reference_image_bytes(PRESENT) is None
        assert images.reference_fetch_failure(PRESENT).kind == 'MISSING'
        assert (await images.reference_image_bytes(PRESENT)) is not None
    assert images.reference_fetch_failure(PRESENT) is None
    assert len(upstream.requests) == 2


@pytest.mark.asyncio
async def test_busy_proxy_is_a_short_retryable_502_not_remembered():
    async def busy(url):
        return None  # the in-flight cap: nothing reached the provider and nothing was recorded

    payload, failure = await artwork.browse_reference_image(PRESENT, size='grid', thumbnail_fetch=busy)
    assert payload is None and failure.kind == 'BUSY' and not failure.missing and failure.retry_after == 2
    assert artwork._unavailable == {}


@pytest.mark.asyncio
async def test_unresizable_file_is_no_picture_not_a_500(monkeypatch):
    upstream = Upstream(httpx.Response(200, content=webp(), headers={'content-type': 'image/webp'}))

    def broken(payload):
        raise OSError('truncated')

    monkeypatch.setattr(artwork, 'thumbnail', broken)
    async with route(monkeypatch, upstream, PRESENT) as get:
        response = await get()
    assert response.status_code == 404
