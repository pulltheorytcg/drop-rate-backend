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
from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, HttpUrl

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

async def create_draft(connection, *, actor_user_id: UUID, post_date: date, content: PostContent) -> dict:
    """Save a new immutable draft for that date (next revision). Returns the stored row,
    including id, revision and content_sha256. Saving the same content twice returns the first row."""
    raise NotImplementedError


async def read_post(connection, *, post_id: UUID) -> dict | None:
    """The stored row with its decision, if any."""
    raise NotImplementedError


async def list_posts(connection, *, limit: int = 30) -> list[dict]:
    raise NotImplementedError


async def decide(connection, *, post_id: UUID, content_sha256: str, decision: Decision,
                 decided_by: UUID, note: str = '') -> dict:
    """Record the one decision for a post. The hash must equal the stored snapshot's hash.
    A second, different decision is refused; repeating the same decision returns the first."""
    raise NotImplementedError


async def approved_post(connection, *, post_id: UUID, content_sha256: str) -> PostContent | None:
    """The content, only when an APPROVED decision exists for exactly this hash. Otherwise None.
    This is the only way the publisher obtains content."""
    raise NotImplementedError
