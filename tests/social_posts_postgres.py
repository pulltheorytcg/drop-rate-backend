"""Explicit CI-only PostgreSQL integration test for the social post record; refuses nonlocal databases.

Applies database/migrations/20261225120000_social_posts_v1.sql to a disposable, empty database
(fixture auth/owner tables only, as tests/marketing_postgres_smoke.py does) and runs the real
storage functions in backend/app/social_posts.py as role tcg_api with exactly the migration's grants:
forced RLS, no public grants, actor isolation, non-admin refusal, revisions, idempotent create,
eight-way create and decide races, stale hash, one decision, approved_post, immutability.
Never a production runner.
"""
from __future__ import annotations

import asyncio
import os
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
import httpx
from fastapi import FastAPI, HTTPException

from app.db import _init_connection, user_connection
from app import social_posts as sp
from app import social_posts_api
from app.auth import require_user

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / 'database/migrations/20261225120000_social_posts_v1.sql'
F1 = UUID('00000000-0000-4000-8000-000000000001')
F2 = UUID('00000000-0000-4000-8000-000000000002')
OWNER = UUID('00000000-0000-4000-8000-000000000003')
DAY = date(2026, 12, 25)
H = '0' * 64


def content(topic: str = 'Charizard ex SAR is back in stock', caption: str = 'Back in stock today.') -> sp.PostContent:
    def media(kind, key, width, height):
        video = kind == 'video'
        return {'kind': kind, 'format_key': key, 'url': f'https://media.example.test/{key}.{"mp4" if video else "jpg"}',
                'sha256': 'a' * 64, 'byte_count': 1000, 'content_type': 'video/mp4' if video else 'image/jpeg',
                'width': width, 'height': height, 'duration_ms': 15000 if video else None}
    return sp.PostContent.model_validate({
        'post_type': 'new_in_stock', 'topic': topic,
        'channels': [
            {'target': 'instagram_feed', 'title': '', 'caption': caption, 'alt_text': 'A card',
             'media': media('image', 'instagram_feed_image', 1080, 1350)},
            {'target': 'youtube_short', 'title': 'Back in stock', 'caption': caption, 'alt_text': 'A card',
             'media': media('video', 'youtube_short', 1080, 1920)},
        ],
        'evidence': [{'id': 'stock-1', 'url': 'https://droprate.co.uk/products/x', 'observed_at': '2026-12-25T09:00:00Z',
                      'excerpt': 'Two copies in stock', 'rights': 'owned', 'origin': 'own_data'}],
        'review_reasons': ['Check the price shown'],
    })


async def expect(status: int, awaitable, code: str | None = None):
    try:
        await awaitable
    except HTTPException as error:
        assert error.status_code == status, (error.status_code, error.detail)
        if code:
            assert error.detail['code'] == code, error.detail
        return error
    raise AssertionError(f'expected {status}')


async def main():
    dsn = os.environ['SOCIAL_POSTS_TEST_DSN']
    parsed = urlsplit(dsn)
    assert parsed.hostname in {'127.0.0.1', 'localhost'}
    assert parsed.path == '/social_posts_test'
    admin = await asyncpg.connect(dsn)
    assert await admin.fetchval('select current_database()') == 'social_posts_test'
    assert not await admin.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
    await admin.execute('''
        create role tcg_api nologin nobypassrls;
        create role anon nologin;
        create role authenticated nologin;
        create schema auth;
        create table auth.users(id uuid primary key);
        create schema tcg;
        create table tcg.owners(id uuid primary key, display_name text, owner_type text, founder_slot int, active boolean);
        create table tcg.owner_memberships(id uuid primary key, user_id uuid, owner_id uuid, role text, active boolean, created_at timestamptz default now());
        create function tcg.current_user_id() returns uuid language sql stable as
          $$ select nullif(current_setting('tcg.user_id',true),'')::uuid $$;
        create function tcg.is_platform_admin() returns boolean language sql stable as
          $$ select exists(select 1 from tcg.owner_memberships m join tcg.owners o on o.id=m.owner_id
               where m.user_id=tcg.current_user_id() and m.active and o.active and m.role='PLATFORM_ADMIN' and o.owner_type='FOUNDER') $$;
        grant usage on schema tcg to tcg_api,anon,authenticated;
        grant select on tcg.owners,tcg.owner_memberships to tcg_api;
    ''')
    for index, actor in enumerate((F1, F2, OWNER), 1):
        await admin.execute('insert into auth.users values($1)', actor)
        await admin.execute('insert into tcg.owners values($1,$2,$3,$4,true)', actor, 'Fixture',
                            'FOUNDER' if index < 3 else 'CONSIGNOR', index if index < 3 else None)
        await admin.execute('insert into tcg.owner_memberships(id,user_id,owner_id,role,active) values($1,$1,$1,$2,true)',
                            actor, 'PLATFORM_ADMIN' if index < 3 else 'OWNER')
    await admin.execute(MIGRATION.read_text())

    # Forced RLS, nothing for anon/authenticated, insert-only column grants, SECURITY INVOKER trigger.
    assert await admin.fetchval(
        "select count(*) from pg_class c join pg_namespace n on n.oid=c.relnamespace where n.nspname='tcg' "
        "and c.relname in ('social_posts','social_post_decisions') and c.relrowsecurity and c.relforcerowsecurity") == 2
    for table in ('tcg.social_posts', 'tcg.social_post_decisions'):
        for role in ('anon', 'authenticated', 'public'):
            for privilege in ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE'):
                assert not await admin.fetchval('select has_table_privilege($1,$2,$3)', role, table, privilege), (role, table)
        assert await admin.fetchval("select has_table_privilege('tcg_api',$1,'SELECT')", table)
        for privilege in ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE'):
            assert not await admin.fetchval("select has_table_privilege('tcg_api',$1,$2)", table, privilege), privilege
        assert not await admin.fetchval("select has_any_column_privilege('tcg_api',$1,'UPDATE')", table)
    inserts = await admin.fetch(
        "select table_name, column_name from information_schema.column_privileges "
        "where grantee='tcg_api' and privilege_type='INSERT' and table_schema='tcg' order by 1,2")
    assert {(r['table_name'], r['column_name']) for r in inserts} == {
        *{('social_posts', c) for c in ('created_by', 'post_date', 'revision', 'post_type', 'content', 'content_sha256')},
        *{('social_post_decisions', c) for c in ('post_id', 'content_sha256', 'decision', 'decided_by', 'note')}}
    assert not await admin.fetchval("select prosecdef from pg_proc where oid='tcg.social_post_history_guard()'::regprocedure")

    async def setup(connection):
        await connection.execute('set role tcg_api')

    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10, init=_init_connection, setup=setup)

    def conn(actor):
        return user_connection(pool, actor, str(uuid4()))

    try:
        # Happy path: revision 1, then 2 for a changed draft on the same date; identical content returns the first.
        first = content()
        async with conn(F1) as c:
            row = await sp.create_draft(c, actor_user_id=F1, post_date=DAY, content=first)
        assert row['revision'] == 1 and row['content_sha256'] == sp.content_sha256(first)
        assert row['post_type'] == 'new_in_stock' and row['created_by'] == F1
        async with conn(F1) as c:
            again = await sp.create_draft(c, actor_user_id=F1, post_date=DAY, content=first)
        assert again['id'] == row['id'] and again['revision'] == 1
        async with conn(F1) as c:
            await expect(409, sp.create_draft(c, actor_user_id=F1, post_date=date(2026, 12, 26), content=first),
                         'CONTENT_SAVED_FOR_ANOTHER_DATE')
        second = content(caption='Back in stock today, two copies.')
        async with conn(F1) as c:
            row2 = await sp.create_draft(c, actor_user_id=F1, post_date=DAY, content=second)
        assert row2['revision'] == 2

        # Wrong actor on the connection, non-admin.
        async with conn(F2) as c:
            await expect(403, sp.create_draft(c, actor_user_id=F1, post_date=DAY, content=first), 'ACTOR_MISMATCH')
        async with conn(OWNER) as c:
            await expect(403, sp.create_draft(c, actor_user_id=OWNER, post_date=DAY, content=first))
        async with conn(OWNER) as c:
            await expect(403, sp.list_posts(c))

        # Eight-way create race, identical content: one row. Distinct content: eight consecutive revisions.
        race = content(topic='Race day')
        async def create(value, actor=F1):
            async with conn(actor) as c:
                return await sp.create_draft(c, actor_user_id=actor, post_date=date(2026, 12, 27), content=value)
        rows = await asyncio.gather(*(create(race) for _ in range(8)))
        assert len({r['id'] for r in rows}) == 1 and rows[0]['revision'] == 1
        rows = await asyncio.gather(*(create(content(topic=f'Distinct {n}')) for n in range(8)))
        assert sorted(r['revision'] for r in rows) == list(range(2, 10))

        # Another founder: their own revision numbering, and they see none of F1's rows.
        async with conn(F2) as c:
            other = await sp.create_draft(c, actor_user_id=F2, post_date=DAY, content=content(topic='F2 only'))
            assert other['revision'] == 1
            assert [p['id'] for p in await sp.list_posts(c)] == [other['id']]
            assert await sp.read_post(c, post_id=row['id']) is None
            await expect(404, sp.decide(c, post_id=row['id'], content_sha256=row['content_sha256'],
                                        decision='APPROVED', decided_by=F2), 'POST_NOT_FOUND')
            assert await sp.approved_post(c, post_id=row['id'], content_sha256=row['content_sha256']) is None

        # Listing and reading.
        async with conn(F1) as c:
            listed = await sp.list_posts(c)
            assert [p['post_date'] for p in listed][:1] == [date(2026, 12, 27)]
            assert {p['state'] for p in listed} == {'WAITING'} and 'content' not in listed[0]
            assert len(await sp.list_posts(c, limit=3)) == 3
            got = await sp.read_post(c, post_id=row['id'])
            assert got['state'] == 'WAITING' and got['decision'] is None
            assert sp.content_sha256(sp.PostContent.model_validate(got['content'])) == row['content_sha256']
            assert await sp.approved_post(c, post_id=row['id'], content_sha256=row['content_sha256']) is None

        # Stale hash refused, nothing recorded.
        async with conn(F1) as c:
            await expect(409, sp.decide(c, post_id=row['id'], content_sha256=row2['content_sha256'],
                                        decision='APPROVED', decided_by=F1), 'STALE_HASH')
        async with conn(F1) as c:
            assert (await sp.read_post(c, post_id=row['id']))['decision'] is None
        # decided_by must be the connection's actor.
        async with conn(F1) as c:
            await expect(403, sp.decide(c, post_id=row['id'], content_sha256=row['content_sha256'],
                                        decision='APPROVED', decided_by=F2), 'ACTOR_MISMATCH')

        # Eight competing callers, four approving and four rejecting: one decision; the winners' repeats
        # return it, the others are refused.
        async def decision(value):
            try:
                async with conn(F1) as c:
                    return await sp.decide(c, post_id=row['id'], content_sha256=row['content_sha256'],
                                           decision=value, decided_by=F1, note='looks right')
            except HTTPException as error:
                return error
        results = await asyncio.gather(*(decision('APPROVED' if n % 2 else 'REJECTED') for n in range(8)))
        recorded = [r for r in results if isinstance(r, dict)]
        refused = [r for r in results if isinstance(r, HTTPException)]
        assert len(recorded) == 4 and len(refused) == 4, results
        assert len({r['id'] for r in recorded}) == 1
        assert all(e.status_code == 409 and e.detail['code'] == 'ALREADY_DECIDED' for e in refused)
        winner = recorded[0]['decision']
        assert await admin.fetchval('select count(*) from tcg.social_post_decisions where post_id=$1', row['id']) == 1
        async with conn(F1) as c:
            assert (await sp.decide(c, post_id=row['id'], content_sha256=row['content_sha256'], decision=winner,
                                    decided_by=F1, note='a retry'))['note'] == 'looks right'
            got = await sp.read_post(c, post_id=row['id'])
            assert got['state'] == winner and got['decision']['decision'] == winner
            approved = await sp.approved_post(c, post_id=row['id'], content_sha256=row['content_sha256'])
            if winner == 'APPROVED':
                assert approved == first
            else:
                assert approved is None
            assert await sp.approved_post(c, post_id=row['id'], content_sha256=row2['content_sha256']) is None

        # An approved post: content back only for exactly that hash.
        async with conn(F1) as c:
            await sp.decide(c, post_id=row2['id'], content_sha256=row2['content_sha256'], decision='APPROVED', decided_by=F1)
        async with conn(F1) as c:
            assert await sp.approved_post(c, post_id=row2['id'], content_sha256=row2['content_sha256']) == second
            assert await sp.approved_post(c, post_id=row2['id'], content_sha256=H) is None
            assert await sp.approved_post(c, post_id=uuid4(), content_sha256=row2['content_sha256']) is None
            await expect(409, sp.decide(c, post_id=row2['id'], content_sha256=row2['content_sha256'],
                                        decision='REJECTED', decided_by=F1), 'ALREADY_DECIDED')

        # Immutability and direct-SQL refusals as tcg_api, each in its own transaction.
        for statement, params in [
            ("update tcg.social_posts set content='{}'::jsonb where id=$1", (row['id'],)),
            ('update tcg.social_posts set revision=revision where id=$1', (row['id'],)),
            ('delete from tcg.social_posts where id=$1', (row['id'],)),
            ("update tcg.social_post_decisions set decision='REJECTED' where post_id=$1", (row2['id'],)),
            ('delete from tcg.social_post_decisions where post_id=$1', (row2['id'],)),
            ('truncate tcg.social_post_decisions', ()),
            ('truncate tcg.social_posts', ()),
        ]:
            try:
                async with conn(F1) as c:
                    await c.execute(statement, *params)
                raise AssertionError(f'history mutation accepted: {statement}')
            except asyncpg.InsufficientPrivilegeError:
                pass
        # Even the table owner is stopped by the trigger.
        for statement in ("update tcg.social_posts set post_date=post_date",
                          'delete from tcg.social_post_decisions', 'truncate tcg.social_posts cascade'):
            try:
                await admin.execute(statement)
                raise AssertionError(f'owner mutation accepted: {statement}')
            except asyncpg.ObjectNotInPrerequisiteStateError:
                pass
        # Forged rows: another actor, a decision with the wrong hash, a decision on another founder's post.
        forged = [
            ('insert into tcg.social_posts(created_by,post_date,revision,post_type,content,content_sha256) '
             "values($1,$2,99,'new_in_stock','{\"post_type\":\"new_in_stock\"}'::jsonb,$3)", (F1, DAY, 'c' * 64), F2),
            ('insert into tcg.social_post_decisions(post_id,content_sha256,decision,decided_by) values($1,$2,$3,$4)',
             (row['id'], H, 'APPROVED', F1), F1),
            ('insert into tcg.social_post_decisions(post_id,content_sha256,decision,decided_by) values($1,$2,$3,$4)',
             (other['id'], other['content_sha256'], 'APPROVED', F1), F1),
            ('insert into tcg.social_posts(id,created_by,post_date,revision,post_type,content,content_sha256) '
             "values($1,$2,$3,99,'new_in_stock','{\"post_type\":\"new_in_stock\"}'::jsonb,$4)", (uuid4(), F1, DAY, 'c' * 64), F1),
        ]
        for statement, params, actor in forged:
            try:
                async with conn(actor) as c:
                    await c.execute(statement, *params)
                raise AssertionError(f'forged insert accepted: {statement}')
            except (asyncpg.InsufficientPrivilegeError, asyncpg.ForeignKeyViolationError):
                pass
        # The founder routes over the real store: each signed-in user sees only what RLS gives them.
        os.environ[social_posts_api.SWITCH] = 'true'
        app = FastAPI()
        app.state.db_pool = pool
        app.include_router(social_posts_api.router)
        signed_in = {'user': F1}
        app.dependency_overrides[require_user] = lambda: type('User', (), {'user_id': signed_in['user']})()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            async with conn(F1) as c:
                waiting = await sp.create_draft(c, actor_user_id=F1, post_date=date(2026, 12, 28),
                                                content=content(topic='Over HTTP'))
            listed = (await client.get('/api/v1/social/posts')).json()['posts']
            assert listed[0]['id'] == str(waiting['id']) and listed[0]['state'] == 'WAITING'
            assert listed[0]['targets'] == ['instagram_feed', 'youtube_short'] and 'content' not in listed[0]
            shown = (await client.get(f"/api/v1/social/posts/{waiting['id']}")).json()['post']
            assert shown['content_sha256'] == waiting['content_sha256'] and shown['content']['topic'] == 'Over HTTP'
            stale = await client.post(f"/api/v1/social/posts/{waiting['id']}/decision",
                                      json={'content_sha256': row['content_sha256'], 'decision': 'APPROVED'})
            assert stale.status_code == 409 and stale.json()['detail']['code'] == 'STALE_HASH'
            signed_in['user'] = F2
            assert (await client.get(f"/api/v1/social/posts/{waiting['id']}")).status_code == 404
            assert [p['id'] for p in (await client.get('/api/v1/social/posts')).json()['posts']] == [str(other['id'])]
            refused = await client.post(f"/api/v1/social/posts/{waiting['id']}/decision",
                                        json={'content_sha256': waiting['content_sha256'], 'decision': 'APPROVED'})
            assert refused.status_code == 404
            signed_in['user'] = OWNER
            assert (await client.get('/api/v1/social/posts')).status_code == 403
            assert (await client.get(f"/api/v1/social/posts/{waiting['id']}")).status_code == 403
            signed_in['user'] = F1
            done = await client.post(f"/api/v1/social/posts/{waiting['id']}/decision",
                                     json={'content_sha256': waiting['content_sha256'], 'decision': 'REJECTED',
                                           'note': 'Wrong picture'})
            assert done.status_code == 200 and done.json()['state'] == 'REJECTED'
            again = await client.post(f"/api/v1/social/posts/{waiting['id']}/decision",
                                      json={'content_sha256': waiting['content_sha256'], 'decision': 'APPROVED'})
            assert again.status_code == 409 and again.json()['detail']['code'] == 'ALREADY_DECIDED'
            os.environ[social_posts_api.SWITCH] = 'false'
            assert (await client.get('/api/v1/social/posts')).status_code == 404
        assert await admin.fetchval('select count(*) from tcg.social_posts') == 13
        assert await admin.fetchval('select count(*) from tcg.social_post_decisions') == 3
        print('PASS: social posts migration, forced RLS, denied public grants, insert-only column grants, actor isolation, '
              'non-admin refusal, revisions, idempotent create, eight-way create and decide races, stale hash, '
              'one decision, approved_post by exact hash, immutable history, founder routes over the real store')
    finally:
        await pool.close()
        await admin.close()


if __name__ == '__main__':
    asyncio.run(main())
