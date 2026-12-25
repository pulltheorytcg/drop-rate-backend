"""The social post record: content rules and fail-closed storage (no database).

The real PostgreSQL behaviour (RLS, races, immutability) is tests/social_posts_postgres.py.
"""
from __future__ import annotations

import json
from datetime import date
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import social_posts as sp

DAY = date(2026, 12, 25)


def media(kind='image', key='instagram_feed_image', width=1080, height=1350, **changes):
    video = kind == 'video'
    value = {'kind': kind, 'format_key': key, 'url': f'https://media.example.test/{key}',
             'sha256': 'a' * 64, 'byte_count': 1000, 'content_type': 'video/mp4' if video else 'image/jpeg',
             'width': width, 'height': height, 'duration_ms': 15000 if video else None}
    return {**value, **changes}


def channel(target='instagram_feed', **media_changes):
    formats = {'instagram_feed': ('image', 'instagram_feed_image', 1080, 1350),
               'instagram_reel': ('video', 'instagram_reel', 1080, 1920),
               'youtube_short': ('video', 'youtube_short', 1080, 1920),
               'tiktok_video': ('video', 'tiktok_video', 1080, 1920)}
    kind, key, width, height = formats[target]
    return {'target': target, 'title': 'Title' if target == 'youtube_short' else '', 'caption': 'Back in stock.',
            'alt_text': 'A card', 'media': {**media(kind, key, width, height), **media_changes}}


def raw(**changes):
    value = {'post_type': 'new_in_stock', 'topic': 'Back in stock',
             'channels': [channel(t) for t in sp.TARGETS],
             'evidence': [{'id': 'e1', 'url': 'https://droprate.co.uk/p', 'observed_at': '2026-12-25T09:00:00Z',
                           'excerpt': 'In stock', 'rights': 'owned', 'origin': 'own_data'}],
             'review_reasons': ['Check the price']}
    return {**value, **changes}


class NoDatabase:
    """Fails the test if a refused call reaches the database."""

    def __getattr__(self, name):
        raise AssertionError(f'database touched: {name}')


def code_of(call):
    with pytest.raises(HTTPException) as error:
        call()
    return error.value.status_code, error.value.detail['code']


def test_all_four_targets_validate_and_hash_round_trips():
    value = sp._validated(raw())
    again = sp.PostContent.model_validate(json.loads(json.dumps(value.model_dump(mode='json'))))
    assert sp.content_sha256(again) == sp.content_sha256(value)
    assert sp._validated(value) == value


@pytest.mark.parametrize('changes, code', [
    ({'channels': [channel('instagram_feed', width=1080, height=1080)]}, 'WRONG_DIMENSIONS'),
    ({'channels': [channel('youtube_short', width=1920, height=1080)]}, 'WRONG_DIMENSIONS'),
    ({'channels': [channel('instagram_feed', format_key='instagram_carousel_slide')]}, 'WRONG_FORMAT'),
    ({'channels': [channel('tiktok_video', format_key='youtube_short')]}, 'WRONG_FORMAT'),
    ({'channels': [channel('youtube_short'), channel('youtube_short')]}, 'DUPLICATE_TARGET'),
    ({'channels': [channel('instagram_feed', kind='video', content_type='video/mp4')]}, 'WRONG_MEDIA_KIND'),
    ({'channels': [channel('instagram_reel', content_type='image/jpeg')]}, 'WRONG_MEDIA_KIND'),
    ({'channels': [channel('instagram_feed', duration_ms=1000)]}, 'WRONG_MEDIA_KIND'),
    ({'channels': [channel('instagram_feed', url='http://media.example.test/x.jpg')]}, 'MEDIA_NOT_HTTPS'),
    ({'surprise': True}, 'INVALID_CONTENT'),
    ({'channels': [{**channel(), 'extra': 1}]}, 'INVALID_CONTENT'),
    ({'channels': [channel('instagram_feed', extra=1)]}, 'INVALID_CONTENT'),
    ({'channels': []}, 'INVALID_CONTENT'),
    ({'post_type': 'giveaway'}, 'INVALID_CONTENT'),
    ({'topic': 'Nul \x00 byte'}, 'INVALID_CONTENT'),
])
def test_invalid_content_is_refused_before_the_database(changes, code):
    assert code_of(lambda: sp._validated(raw(**changes))) == (422, code)


@pytest.mark.asyncio
async def test_create_draft_refuses_invalid_content_without_touching_the_database():
    with pytest.raises(HTTPException) as error:
        await sp.create_draft(NoDatabase(), actor_user_id=uuid4(), post_date=DAY,
                              content=raw(channels=[channel(width=1, height=1)]))
    assert error.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.filterwarnings('ignore::UserWarning')
async def test_a_model_built_without_validation_is_validated_again():
    unchecked = sp.PostContent.model_construct(**{**raw(), 'channels': [channel(), channel()]})
    with pytest.raises(HTTPException) as error:
        await sp.create_draft(NoDatabase(), actor_user_id=uuid4(), post_date=DAY, content=unchecked)
    assert error.value.detail['code'] in {'INVALID_CONTENT', 'DUPLICATE_TARGET'}


@pytest.mark.asyncio
@pytest.mark.parametrize('kwargs, code', [
    ({'decision': 'MAYBE'}, 'INVALID_DECISION'),
    ({'content_sha256': 'A' * 64}, 'INVALID_HASH'),
    ({'content_sha256': 'a' * 63}, 'INVALID_HASH'),
    ({'note': 'x' * 1001}, 'INVALID_NOTE'),
])
async def test_decide_refuses_bad_input_without_touching_the_database(kwargs, code):
    args = {'post_id': uuid4(), 'content_sha256': 'a' * 64, 'decision': 'APPROVED', 'decided_by': uuid4(), **kwargs}
    with pytest.raises(HTTPException) as error:
        await sp.decide(NoDatabase(), **args)
    assert (error.value.status_code, error.value.detail['code']) == (422, code)


@pytest.mark.asyncio
async def test_approved_post_with_a_malformed_hash_is_none_without_the_database():
    assert await sp.approved_post(NoDatabase(), post_id=uuid4(), content_sha256='nope') is None


class Stored:
    """Just enough connection for approved_post: an admin actor and one joined row."""

    def __init__(self, row):
        self.row, self.actor = row, uuid4()

    async def fetch(self, sql, *args):
        assert 'from tcg.owner_memberships m' in sql
        return [{'user_id': self.actor, 'owner_id': self.actor, 'role': 'PLATFORM_ADMIN', 'founder_authorized': True,
                 'founder_slot': 1, 'owner_type': 'FOUNDER', 'display_name': 'Founder'}]

    async def fetchval(self, sql, *args):
        assert 'current_user_id' in sql
        return self.actor

    async def fetchrow(self, sql, *args):
        return self.row


@pytest.mark.asyncio
async def test_approved_post_returns_content_only_for_an_approval_of_exactly_that_hash():
    value = sp._validated(raw())
    digest = sp.content_sha256(value)
    stored = value.model_dump(mode='json')
    row = {'content': stored, 'post_sha256': digest, 'decision_sha256': digest, 'decision': 'APPROVED'}
    assert await sp.approved_post(Stored(row), post_id=uuid4(), content_sha256=digest) == value
    assert await sp.approved_post(Stored({**row, 'content': json.dumps(stored)}), post_id=uuid4(),
                                  content_sha256=digest) == value
    assert await sp.approved_post(Stored({**row, 'decision': 'REJECTED'}), post_id=uuid4(), content_sha256=digest) is None
    assert await sp.approved_post(Stored(row), post_id=uuid4(), content_sha256='b' * 64) is None
    assert await sp.approved_post(Stored({**row, 'decision_sha256': 'b' * 64}), post_id=uuid4(),
                                  content_sha256=digest) is None
    assert await sp.approved_post(Stored(None), post_id=uuid4(), content_sha256=digest) is None
    # Stored content that no longer hashes to the approved hash, or no longer validates: fail closed.
    tampered = {**stored, 'topic': 'Changed after approval'}
    assert await sp.approved_post(Stored({**row, 'content': tampered}), post_id=uuid4(), content_sha256=digest) is None
    invalid = {**stored, 'extra': 1}
    assert await sp.approved_post(Stored({**row, 'content': invalid}), post_id=uuid4(), content_sha256=digest) is None


def test_the_contract_names_are_unchanged():
    assert sp.POST_TYPES == ('new_in_stock', 'weekly_movers', 'chase_card_spotlight', 'release_radar',
                             'collector_know_how', 'community_question', 'behind_the_scenes')
    assert sp.TARGETS == ('instagram_feed', 'instagram_reel', 'youtube_short', 'tiktok_video')
    import inspect
    assert list(inspect.signature(sp.create_draft).parameters) == ['connection', 'actor_user_id', 'post_date', 'content']
    assert list(inspect.signature(sp.decide).parameters) == ['connection', 'post_id', 'content_sha256', 'decision',
                                                              'decided_by', 'note']
    assert list(inspect.signature(sp.approved_post).parameters) == ['connection', 'post_id', 'content_sha256']
    assert list(inspect.signature(sp.read_post).parameters) == ['connection', 'post_id']
    assert list(inspect.signature(sp.list_posts).parameters) == ['connection', 'limit']


def test_the_migration_matches_the_post_types_and_keeps_history_immutable():
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[1] / 'database/migrations/20261225120000_social_posts_v1.sql').read_text()
    for post_type in sp.POST_TYPES:
        assert f"'{post_type}'" in sql
    lowered = sql.lower()
    assert lowered.count('force row level security') == 2
    assert 'security invoker' in lowered and 'security definer' not in lowered
    assert 'grant update' not in lowered and 'grant delete' not in lowered and 'grant all' not in lowered
    assert 'to anon' not in lowered and 'to authenticated' not in lowered
    assert 'before truncate on tcg.social_posts' in lowered and 'before truncate on tcg.social_post_decisions' in lowered
