"""Fix live listings whose main picture is under Google's 500x500 minimum.

Dry run (default, changes nothing anywhere):
    PYTHONPATH=backend python backend/scripts/fix_small_listing_images.py --actor-user-id <founder uuid>

Apply (only after reading the dry run):
    PYTHONPATH=backend python backend/scripts/fix_small_listing_images.py --actor-user-id <founder uuid> --apply

Add --include-held only after a person has checked the pre-release pictures.
See docs/SMALL_LISTING_IMAGES_20261202.md.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

from app.access_control import require_platform_admin
from app.db import create_pool, user_connection
from app.listing_image_backfill import run_backfill
from app.settings import get_settings
from app.shopify_client import ShopifyAdminClient


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--actor-user-id", required=True, help="Founder user id (recorded on every change)")
    parser.add_argument("--apply", action="store_true", help="Make the changes (default: dry run)")
    parser.add_argument("--include-held", action="store_true",
                        help="Also fix pictures held for a person's check (pre-release cards)")
    parser.add_argument("--limit", type=int, default=None,
                        help="Check at most this many products (default: every live product)")
    return parser


async def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        actor = UUID(args.actor_user_id)
    except ValueError:
        raise SystemExit("--actor-user-id must be a UUID") from None
    settings = get_settings()
    if not (settings.shopify_shop_domain and settings.shopify_client_id and settings.shopify_client_secret):
        raise SystemExit("Shopify is not configured in this environment")
    pool = await create_pool(settings, min_size=1, max_size=2, application_name="fix_small_listing_images",
                             context="script")
    request_id = f"fix-small-listing-images-{uuid4()}"

    @asynccontextmanager
    async def connect():
        async with user_connection(pool, actor, request_id) as connection:
            await require_platform_admin(connection)
            yield connection

    shopify = ShopifyAdminClient(shop_domain=settings.shopify_shop_domain, client_id=settings.shopify_client_id,
                                 client_secret=settings.shopify_client_secret,
                                 api_version=settings.shopify_api_version)
    try:
        async with shopify.session():
            report = await run_backfill(connect, shopify, settings=settings, user_id=actor, apply=args.apply,
                                        include_held=args.include_held, limit=args.limit)
    finally:
        await pool.close()
    print(json.dumps(report, indent=2, default=str))
    return 1 if report["counts"].get("FAILED") else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
