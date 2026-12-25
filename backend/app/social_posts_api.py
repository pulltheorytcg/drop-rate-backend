"""Founder-only approval of daily social posts (docs/SOCIAL_POST_RECORD.md).

Behind TCG_SOCIAL_POSTS_ENABLED (default off). Off, every route answers 404 before sign-in is
even checked, and the owner app does not load the approval screen.

The founder signs in to the owner app as usual (Supabase bearer token, the same pattern as the
other founder pages); these are not the HMAC automation commands. Every database read and write
runs on an actor-scoped connection, so RLS limits rows to the signed-in active platform admin:
another founder, or a seller, sees nothing.

    GET  /api/v1/social/posts                  newest first, summaries with their state
    GET  /api/v1/social/posts/{id}             the exact snapshot and its decision
    POST /api/v1/social/posts/{id}/decision    {content_sha256, decision, note}

A decision names the hash of the snapshot the screen was showing. A different hash is refused
(409 STALE_HASH) and nothing is recorded. Nothing here publishes anything.
"""
from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import Field

from .auth import AuthenticatedUser, require_user
from .db import user_connection
from .settings import _failsafe_boolean
from .social_posts import NOTE_LIMIT, Strict, decide, list_posts, read_post

SWITCH = 'TCG_SOCIAL_POSTS_ENABLED'


def social_posts_enabled() -> bool:
    return _failsafe_boolean(SWITCH, False)


def require_social_posts_enabled() -> None:
    if not social_posts_enabled():
        raise HTTPException(status_code=404, detail='Not Found')


router = APIRouter(prefix='/api/v1/social/posts', tags=['social-posts'],
                   dependencies=[Depends(require_social_posts_enabled)])


class DecisionBody(Strict):
    content_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    decision: Literal['APPROVED', 'REJECTED']
    note: str = Field(default='', max_length=NOTE_LIMIT)


def _request_id(request: Request, what: str) -> str:
    return getattr(request.state, 'request_id', None) or f'social-posts:{what}:{uuid4()}'


@router.get('')
async def get_posts(request: Request, user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, 'list'),
                               readonly_snapshot=True) as connection:
        posts = await list_posts(connection, limit=60)
    return jsonable_encoder({'posts': posts, 'published': False})


@router.get('/{post_id}')
async def get_post(post_id: UUID, request: Request,
                   user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, 'read'),
                               readonly_snapshot=True) as connection:
        post = await read_post(connection, post_id=post_id)
    if post is None:
        raise HTTPException(status_code=404, detail='Post not found')
    return jsonable_encoder({'post': post, 'published': False})


@router.post('/{post_id}/decision')
async def post_decision(post_id: UUID, body: DecisionBody, request: Request,
                        user: Annotated[AuthenticatedUser, Depends(require_user)]) -> dict:
    async with user_connection(request.app.state.db_pool, user.user_id, _request_id(request, 'decide')) as connection:
        decision = await decide(connection, post_id=post_id, content_sha256=body.content_sha256,
                                decision=body.decision, decided_by=user.user_id, note=body.note)
    return jsonable_encoder({'decision': decision, 'state': decision['decision'], 'published': False})


# The owner page loads the approval screen only while the switch is on.
_STYLE = '<link rel="stylesheet" href="/assets/founder-social-posts.css?v=1">'
_SCRIPT = '<script src="/assets/founder-social-posts.js?v=1" defer></script>'


def stamp_social_posts(html: str, *, enabled: bool) -> str:
    """Add the approval screen's stylesheet and script to the owner page, or return it unchanged.

    A page without exactly one </head> and one </body> is returned unchanged."""
    if not enabled or html.count('</head>') != 1 or html.count('</body>') != 1:
        return html
    return html.replace('</head>', _STYLE + '</head>').replace('</body>', _SCRIPT + '</body>')
