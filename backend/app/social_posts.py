"""Daily social posts: the shared contract (step 2-6 of docs/DAILY_SOCIAL_POSTING.md).

A social post is an immutable snapshot of exactly what would be published: captions, the
hosted pictures and videos with their hashes, and the evidence behind every claim. A person
approves or rejects that exact snapshot (by its hash); only an approved snapshot can be
published, and only as it was approved.

This file fixes the names every part builds against. The storage functions are implemented
by the post-record work; the other parts import the models and call the functions.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError

PostType = Literal[
    'new_in_stock', 'weekly_movers', 'chase_card_spotlight', 'release_radar',
    'collector_know_how', 'community_question', 'behind_the_scenes',
]
POST_TYPES: tuple[str, ...] = PostType.__args__  # type: ignore[attr-defined]

# Where one piece of content goes. instagram_feed is the 4:5 image; the other three are the
# 9:16 video. tiktok_draft is sent to the account's TikTok drafts for a person to post in the app.
Target = Literal['instagram_feed', 'instagram_reel', 'youtube_short', 'tiktok_draft']
TARGETS: tuple[str, ...] = Target.__args__  # type: ignore[attr-defined]
# social_media_specs.FORMATS key each target must match exactly.
TARGET_FORMAT: dict[str, str] = {
    'instagram_feed': 'instagram_feed_image', 'instagram_reel': 'instagram_reel',
    'youtube_short': 'youtube_short', 'tiktok_draft': 'tiktok_video',
}
Decision = Literal['APPROVED', 'REJECTED']


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class MediaRef(Strict):
    """One hosted file, exactly as it will be published."""
    kind: Literal['image', 'video']
    format_key: str = Field(max_length=64)          # a social_media_specs.FORMATS key
    url: HttpUrl                                     # public https address of our own stored copy
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    byte_count: int = Field(gt=0)
    content_type: Literal['image/jpeg', 'video/mp4']
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    duration_ms: int | None = Field(default=None, gt=0)   # videos only


class ChannelPost(Strict):
    target: Target
    title: str = Field(max_length=100)               # used by youtube_short; may be '' elsewhere
    caption: str = Field(min_length=1, max_length=2200)
    alt_text: str = Field(max_length=1500)
    media: MediaRef


class EvidenceRef(Strict):
    id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')
    url: HttpUrl
    observed_at: datetime
    excerpt: str = Field(min_length=1, max_length=6000)
    rights: Literal['reference_only', 'owned', 'licensed', 'unknown']
    origin: Literal['own_data', 'web_research', 'supplied']


class PostContent(Strict):
    post_type: PostType
    topic: str = Field(min_length=1, max_length=500)
    channels: list[ChannelPost] = Field(min_length=1, max_length=4)
    evidence: list[EvidenceRef] = Field(max_length=12)
    review_reasons: list[str] = Field(max_length=24)   # things a person should check before approving
    marketing_job_id: UUID | None = None


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def content_sha256(content: PostContent) -> str:
    return hashlib.sha256(canonical(content.model_dump(mode='json'))).hexdigest()




# --- storage, implemented by the post-record work -------------------------------------------
# Every function takes an authenticated, actor-scoped connection (see social_pilot.Journal for
# the existing pattern) and is limited to an active platform admin's own rows.
# Tables: tcg.social_posts and tcg.social_post_decisions (migration
# 20261225120000_social_posts_v1.sql): forced RLS to the acting platform admin, insert-only
# column grants, an immutability trigger. Notes: docs/SOCIAL_POST_RECORD.md.

_snapshot_sha256 = content_sha256          # the parameters below shadow the module function's name
_HASH = re.compile(r'^[0-9a-f]{64}$')
NOTE_LIMIT = 1000
LIST_LIMIT = 100


class SocialPostError(HTTPException):
    """A refused storage call. An HTTPException, so the API answers it as is; ``code`` is stable."""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(status_code=status_code, detail={'code': code, 'message': message})
        self.code = code


async def _actor(connection, expected: UUID | None = None) -> UUID:
    """The acting user from the connection, who must be an active platform admin (and ``expected``)."""
    from .access_control import require_platform_admin   # delayed: access_control imports the auth stack

    await require_platform_admin(connection)
    actor = await connection.fetchval('select tcg.current_user_id()')
    if actor is None or (expected is not None and str(actor) != str(expected)):
        raise SocialPostError(403, 'ACTOR_MISMATCH', 'This connection belongs to another user.')
    return UUID(str(actor))


def _validated(content: PostContent | dict) -> PostContent:
    """Re-validate from plain data (a model built with model_construct is not trusted) and apply
    the channel rules the models cannot express."""
    from .social_media_specs import FORMATS

    try:
        raw = content.model_dump(mode='json') if isinstance(content, BaseModel) else content
        value = PostContent.model_validate(raw)
    except ValidationError as error:
        fields = sorted({'.'.join(str(part) for part in item['loc']) for item in error.errors()})[:12]
        raise SocialPostError(422, 'INVALID_CONTENT', 'The post content is not valid: ' + ', '.join(fields)) from None
    targets = [channel.target for channel in value.channels]
    if len(set(targets)) != len(targets):
        raise SocialPostError(422, 'DUPLICATE_TARGET', 'Each target may appear only once in a post.')
    for channel in value.channels:
        media, key = channel.media, TARGET_FORMAT[channel.target]
        spec = FORMATS.get(key)
        if spec is None or media.format_key != key:
            raise SocialPostError(422, 'WRONG_FORMAT', f'{channel.target} needs the {key} format.')
        if (media.width, media.height) != (spec.width, spec.height):
            raise SocialPostError(422, 'WRONG_DIMENSIONS',
                                  f'{channel.target} needs {spec.width}x{spec.height}, not {media.width}x{media.height}.')
        kind = spec.media_kind if spec.media_kind in ('image', 'video') else media.kind
        expected_type = 'image/jpeg' if kind == 'image' else 'video/mp4'
        if media.kind != kind or media.content_type != expected_type or (kind == 'image' and media.duration_ms is not None):
            raise SocialPostError(422, 'WRONG_MEDIA_KIND', f'{channel.target} needs a {kind} ({expected_type}).')
        if media.url.scheme != 'https':
            raise SocialPostError(422, 'MEDIA_NOT_HTTPS', f'{channel.target} media must be an https address.')
    dumped = value.model_dump(mode='json')
    if '\\u0000' in canonical(dumped).decode('utf-8'):
        raise SocialPostError(422, 'INVALID_CONTENT', 'The post content contains a NUL character.')
    # The stored form must read back to exactly the same snapshot and hash.
    if _snapshot_sha256(PostContent.model_validate(dumped)) != _snapshot_sha256(value):
        raise SocialPostError(422, 'INVALID_CONTENT', 'The post content does not round-trip exactly.')
    return value


def _row(record) -> dict:
    return dict(record) if record is not None else None


def _state(decision: dict | None) -> str:
    return 'WAITING' if decision is None else decision['decision']


_POST_COLUMNS = 'id, created_by, post_date, revision, post_type, content, content_sha256, created_at'
_DECISION_COLUMNS = 'id, post_id, content_sha256, decision, decided_by, note, decided_at'


async def create_draft(connection, *, actor_user_id: UUID, post_date: date, content: PostContent) -> dict:
    """Save a new immutable draft for that date (next revision). Returns the stored row,
    including id, revision and content_sha256. Saving the same content twice returns the first row."""
    value = _validated(content)
    if not isinstance(post_date, date) or isinstance(post_date, datetime):
        raise SocialPostError(422, 'INVALID_DATE', 'post_date must be a date.')
    actor = await _actor(connection, actor_user_id)
    dumped, digest = value.model_dump(mode='json'), _snapshot_sha256(value)
    # One writer per founder at a time: revision numbers and the idempotency check cannot race.
    await connection.execute("select pg_advisory_xact_lock(hashtextextended('social_posts:' || $1, 0))", str(actor))
    existing = await connection.fetchrow(
        f'select {_POST_COLUMNS} from tcg.social_posts where created_by=$1 and content_sha256=$2', actor, digest)
    if existing is not None:
        if existing['post_date'] != post_date:
            raise SocialPostError(409, 'CONTENT_SAVED_FOR_ANOTHER_DATE',
                                  'This exact post is already saved for another date.')
        return dict(existing)
    revision = await connection.fetchval(
        'select coalesce(max(revision), 0) + 1 from tcg.social_posts where created_by=$1 and post_date=$2',
        actor, post_date)
    row = await connection.fetchrow(
        'insert into tcg.social_posts(created_by,post_date,revision,post_type,content,content_sha256) '
        f'values($1,$2,$3,$4,$5::jsonb,$6) returning {_POST_COLUMNS}',
        actor, post_date, revision, value.post_type, dumped, digest)
    return dict(row)


async def read_post(connection, *, post_id: UUID) -> dict | None:
    """The stored row with its decision, if any."""
    await _actor(connection)
    row = await connection.fetchrow(f'select {_POST_COLUMNS} from tcg.social_posts where id=$1', post_id)
    if row is None:
        return None
    decision = _row(await connection.fetchrow(
        f'select {_DECISION_COLUMNS} from tcg.social_post_decisions where post_id=$1', post_id))
    return {**dict(row), 'decision': decision, 'state': _state(decision)}


async def list_posts(connection, *, limit: int = 30) -> list[dict]:
    """The acting founder's posts, newest date and revision first, as summaries without the full
    content: the row's other columns plus topic, targets, state (WAITING, APPROVED, REJECTED) and
    decided_at. ``limit`` is kept between 1 and 100. read_post gives the full snapshot."""
    await _actor(connection)
    limit = max(1, min(int(limit), LIST_LIMIT))
    rows = await connection.fetch(
        """select p.id, p.created_by, p.post_date, p.revision, p.post_type, p.content_sha256, p.created_at,
                  p.content->>'topic' as topic,
                  coalesce((select array_agg(c->>'target' order by o)
                            from jsonb_array_elements(p.content->'channels') with ordinality as t(c, o)), '{}') as targets,
                  d.decision, d.decided_at
             from tcg.social_posts p
             left join tcg.social_post_decisions d on d.post_id = p.id
            order by p.post_date desc, p.revision desc, p.created_at desc
            limit $1""", limit)
    return [{**{k: v for k, v in dict(row).items() if k != 'decision'}, 'targets': list(row['targets']),
             'state': row['decision'] or 'WAITING'} for row in rows]


async def decide(connection, *, post_id: UUID, content_sha256: str, decision: Decision,
                 decided_by: UUID, note: str = '') -> dict:
    """Record the one decision for a post. The hash must equal the stored snapshot's hash.
    A second, different decision is refused; repeating the same decision returns the first."""
    if decision not in ('APPROVED', 'REJECTED'):
        raise SocialPostError(422, 'INVALID_DECISION', 'The decision must be APPROVED or REJECTED.')
    if not isinstance(content_sha256, str) or not _HASH.match(content_sha256):
        raise SocialPostError(422, 'INVALID_HASH', 'content_sha256 must be 64 lowercase hex characters.')
    note = (note or '').strip()
    if len(note) > NOTE_LIMIT or '\x00' in note:
        raise SocialPostError(422, 'INVALID_NOTE', f'The note must be at most {NOTE_LIMIT} characters.')
    actor = await _actor(connection, decided_by)
    # One decision per post: concurrent callers queue here; the unique post_id is the backstop.
    await connection.execute("select pg_advisory_xact_lock(hashtextextended('social_post_decision:' || $1, 0))",
                             str(post_id))
    post = await connection.fetchrow('select id, content_sha256 from tcg.social_posts where id=$1', post_id)
    if post is None:
        raise SocialPostError(404, 'POST_NOT_FOUND', 'Post not found.')
    if post['content_sha256'] != content_sha256:
        raise SocialPostError(409, 'STALE_HASH', 'This post has changed since it was opened. Reload it before deciding.')
    existing = await connection.fetchrow(
        f'select {_DECISION_COLUMNS} from tcg.social_post_decisions where post_id=$1', post_id)
    if existing is None:
        existing = await connection.fetchrow(
            'insert into tcg.social_post_decisions(post_id,content_sha256,decision,decided_by,note) '
            f'values($1,$2,$3,$4,$5) on conflict (post_id) do nothing returning {_DECISION_COLUMNS}',
            post_id, content_sha256, decision, actor, note)
        if existing is None:
            existing = await connection.fetchrow(
                f'select {_DECISION_COLUMNS} from tcg.social_post_decisions where post_id=$1', post_id)
    if existing is None:
        raise SocialPostError(409, 'DECISION_UNAVAILABLE', 'The decision could not be recorded. Try again.')
    if existing['decision'] != decision or existing['content_sha256'] != content_sha256:
        raise SocialPostError(409, 'ALREADY_DECIDED',
                              f'This post was already {existing["decision"].lower()}; a decision cannot be changed.')
    return dict(existing)


async def approved_post(connection, *, post_id: UUID, content_sha256: str) -> PostContent | None:
    """The content, only when an APPROVED decision exists for exactly this hash. Otherwise None.
    This is the only way the publisher obtains content."""
    if not isinstance(content_sha256, str) or not _HASH.match(content_sha256):
        return None
    await _actor(connection)
    row = await connection.fetchrow(
        """select p.content, p.content_sha256 as post_sha256, d.content_sha256 as decision_sha256, d.decision
             from tcg.social_posts p join tcg.social_post_decisions d on d.post_id = p.id
            where p.id=$1""", post_id)
    if (row is None or row['decision'] != 'APPROVED' or row['post_sha256'] != content_sha256
            or row['decision_sha256'] != content_sha256):
        return None
    stored = row['content']
    try:
        value = PostContent.model_validate(json.loads(stored) if isinstance(stored, str) else stored)
    except ValidationError:
        return None
    # Fail closed if what is stored no longer hashes to what was approved.
    return value if _snapshot_sha256(value) == content_sha256 else None
