"""Founder approval routes: the switch, sign-in, the request body and what reaches storage (no database).

Actor isolation and the real store behind these routes run in tests/social_posts_postgres.py.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from app import social_posts_api as api
from app.auth import require_user
from app.social_posts import SocialPostError

USER = UUID('00000000-0000-4000-8000-000000000001')
POST = UUID('00000000-0000-4000-8000-0000000000aa')
H = 'a' * 64


def build(monkeypatch, *, enabled=True, signed_in=True, calls=None):
    calls = [] if calls is None else calls
    monkeypatch.setenv(api.SWITCH, 'true' if enabled else 'false')

    @asynccontextmanager
    async def connection(pool, user_id, request_id, *, readonly_snapshot=False):
        calls.append(('connection', user_id, readonly_snapshot))
        yield SimpleNamespace()

    async def list_posts(conn, *, limit=30):
        calls.append(('list', limit))
        return [{'id': POST, 'post_date': date(2026, 12, 25), 'revision': 1, 'state': 'WAITING', 'targets': ['instagram_feed']}]

    async def read_post(conn, *, post_id):
        calls.append(('read', post_id))
        if post_id != POST:
            return None
        return {'id': POST, 'content_sha256': H, 'content': {'topic': 'x'}, 'decision': None, 'state': 'WAITING',
                'created_at': datetime(2026, 12, 25, tzinfo=timezone.utc)}

    async def decide(conn, **kwargs):
        calls.append(('decide', kwargs))
        if kwargs['content_sha256'] == 'b' * 64:
            raise SocialPostError(409, 'STALE_HASH', 'This post has changed since it was opened. Reload it before deciding.')
        return {'id': uuid4(), 'post_id': kwargs['post_id'], 'decision': kwargs['decision'], 'note': kwargs['note'],
                'content_sha256': kwargs['content_sha256'], 'decided_by': kwargs['decided_by']}

    monkeypatch.setattr(api, 'user_connection', connection)
    monkeypatch.setattr(api, 'list_posts', list_posts)
    monkeypatch.setattr(api, 'read_post', read_post)
    monkeypatch.setattr(api, 'decide', decide)
    app = FastAPI()
    app.state.db_pool = object()
    app.include_router(api.router)
    if signed_in:
        app.dependency_overrides[require_user] = lambda: SimpleNamespace(user_id=USER)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test'), calls


ROUTES = [('GET', '/api/v1/social/posts', None), ('GET', f'/api/v1/social/posts/{POST}', None),
          ('POST', f'/api/v1/social/posts/{POST}/decision', {'content_sha256': H, 'decision': 'APPROVED'})]


@pytest.mark.asyncio
@pytest.mark.parametrize('value', [None, '', 'false', '0', 'no', 'maybe'])
@pytest.mark.parametrize('method, path, body', ROUTES)
async def test_switch_off_answers_404_everywhere_even_signed_out(monkeypatch, value, method, path, body):
    client, calls = build(monkeypatch, signed_in=False)
    if value is None:
        monkeypatch.delenv(api.SWITCH, raising=False)
    else:
        monkeypatch.setenv(api.SWITCH, value)
    async with client:
        response = await client.request(method, path, json=body)
    assert response.status_code == 404
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('method, path, body', ROUTES)
async def test_switch_on_still_needs_sign_in(monkeypatch, method, path, body):
    client, calls = build(monkeypatch, signed_in=False)
    async with client:
        response = await client.request(method, path, json=body)
    assert response.status_code == 401 and calls == []


@pytest.mark.asyncio
async def test_list_and_read_use_a_read_only_actor_connection(monkeypatch):
    client, calls = build(monkeypatch)
    async with client:
        listed = await client.get('/api/v1/social/posts')
        read = await client.get(f'/api/v1/social/posts/{POST}')
        missing = await client.get(f'/api/v1/social/posts/{uuid4()}')
        bad = await client.get('/api/v1/social/posts/not-a-uuid')
    assert listed.status_code == 200 and listed.json()['posts'][0]['state'] == 'WAITING'
    assert listed.json()['published'] is False
    assert read.status_code == 200 and read.json()['post']['content_sha256'] == H
    assert missing.status_code == 404 and bad.status_code == 422
    assert ('connection', USER, True) in calls and ('list', 60) in calls


@pytest.mark.asyncio
async def test_decision_is_recorded_as_the_signed_in_founder(monkeypatch):
    client, calls = build(monkeypatch)
    async with client:
        response = await client.post(f'/api/v1/social/posts/{POST}/decision',
                                     json={'content_sha256': H, 'decision': 'REJECTED', 'note': 'Wrong card'})
    assert response.status_code == 200 and response.json()['state'] == 'REJECTED'
    decided = [c[1] for c in calls if c[0] == 'decide'][0]
    assert decided == {'post_id': POST, 'content_sha256': H, 'decision': 'REJECTED', 'decided_by': USER,
                       'note': 'Wrong card'}
    assert ('connection', USER, False) in calls


@pytest.mark.asyncio
async def test_stale_hash_answers_409_with_its_code(monkeypatch):
    client, _ = build(monkeypatch)
    async with client:
        response = await client.post(f'/api/v1/social/posts/{POST}/decision',
                                     json={'content_sha256': 'b' * 64, 'decision': 'APPROVED'})
    assert response.status_code == 409
    assert response.json()['detail']['code'] == 'STALE_HASH'


@pytest.mark.asyncio
@pytest.mark.parametrize('body', [
    {'content_sha256': H},
    {'content_sha256': H, 'decision': 'approved'},
    {'content_sha256': 'A' * 64, 'decision': 'APPROVED'},
    {'content_sha256': H, 'decision': 'APPROVED', 'note': 'x' * 1001},
    {'content_sha256': H, 'decision': 'APPROVED', 'decided_by': str(uuid4())},
    {'content_sha256': H, 'decision': 'APPROVED', 'publish': True},
])
async def test_decision_body_is_strict(monkeypatch, body):
    client, calls = build(monkeypatch)
    async with client:
        response = await client.post(f'/api/v1/social/posts/{POST}/decision', json=body)
    assert response.status_code == 422
    assert not [c for c in calls if c[0] == 'decide']


def test_owner_page_loads_the_screen_only_with_the_switch_on():
    page = '<html><head><title>x</title></head><body class="a"><main></main></body></html>'
    assert api.stamp_social_posts(page, enabled=False) == page
    stamped = api.stamp_social_posts(page, enabled=True)
    assert stamped.count('founder-social-posts.js') == 1 and stamped.count('founder-social-posts.css') == 1
    assert stamped.index('founder-social-posts.css') < stamped.index('</head>')
    odd = page.replace('</body>', '</body></body>')
    assert api.stamp_social_posts(odd, enabled=True) == odd


def test_switch_reads_the_environment_and_fails_closed(monkeypatch):
    monkeypatch.delenv(api.SWITCH, raising=False)
    assert api.social_posts_enabled() is False
    monkeypatch.setenv(api.SWITCH, 'true')
    assert api.social_posts_enabled() is True
    monkeypatch.setenv(api.SWITCH, 'not-a-boolean')
    assert api.social_posts_enabled() is False


def test_the_real_owner_page_and_app_wire_it_in():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    main = (root / 'backend/app/main.py').read_text()
    assert 'app.include_router(social_posts_router)' in main
    assert 'enabled=social_posts_enabled()' in main
    page = (root / 'backend/app/static/owner.html').read_text()
    assert 'founder-social-posts' not in page, 'the screen is added only by stamp_social_posts'
    assert api.stamp_social_posts(page, enabled=True) != page
