"""Refresh the Google/SEO title and description of live Shopify listings.

Dry run by default: reads the database (read-only session) and Shopify, and
prints how many listings would change, writing nothing anywhere.

    PYTHONPATH=backend python backend/scripts/resync_shopify_seo_text.py
    PYTHONPATH=backend python backend/scripts/resync_shopify_seo_text.py --apply --limit 1
    PYTHONPATH=backend python backend/scripts/resync_shopify_seo_text.py --apply

``--apply`` changes only each product's SEO title and SEO description and
reads every product back. See docs/SHOPIFY_GOOGLE_SEO_TEXT.md.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

import asyncpg

from app.db import retry_database_connection
from app.shopify_client import ShopifyAdminClient
from app.shopify_seo_resync import (
    CANDIDATES_SQL,
    DEFAULT_PAUSE_SECONDS,
    MAX_RETRIES,
    group_products,
    resync_seo_text,
)


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def _args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true",
                        help="write the new SEO text (default: dry run, no writes)")
    parser.add_argument("--limit", type=int, default=None,
                        help="stop after this many products would change / were changed")
    parser.add_argument("--product", default=None,
                        help="only this Shopify product GID (gid://shopify/Product/...)")
    parser.add_argument("--pause", type=float, default=DEFAULT_PAUSE_SECONDS,
                        help=f"seconds to wait between products (default {DEFAULT_PAUSE_SECONDS})")
    parser.add_argument("--max-retries", type=int, default=MAX_RETRIES,
                        help=f"retries per Shopify call on throttle/5xx/timeout (default {MAX_RETRIES})")
    parser.add_argument("--show", type=int, default=5,
                        help="how many before/after examples to print (default 5)")
    return parser.parse_args(argv)


async def _load_rows() -> list[dict]:
    connection = await retry_database_connection(
        lambda: asyncpg.connect(
            dsn=_required("TCG_DATABASE_URL"),
            timeout=15,
            command_timeout=60,
            server_settings={
                "application_name": "drop-rate-shopify-seo-resync",
                "search_path": "pg_catalog,tcg",
                "statement_timeout": "60000",
                "idle_in_transaction_session_timeout": "10000",
                # This tool never writes to the database.
                "default_transaction_read_only": "on",
            },
        ),
        context="shopify_seo_resync",
    )
    try:
        return [dict(row) for row in await connection.fetch(CANDIDATES_SQL)]
    finally:
        await connection.close()


def _summary(report: dict, show: int) -> dict:
    changes = [
        row for row in report["results"]
        if row["status"] in {"WOULD_UPDATE", "UPDATED", "MISMATCH"}
    ]
    problems = [
        {key: row.get(key) for key in ("product_gid", "inventory_codes", "status", "reason", "fields", "read_back")}
        for row in report["results"]
        if row["status"] in {"SKIPPED", "ERROR", "MISMATCH"}
    ]
    return {
        "event": "SHOPIFY_SEO_RESYNC_COMPLETE",
        "mode": report["mode"],
        "products_considered": report["products_considered"],
        "counts": report["counts"],
        "stopped": report["stopped"],
        "examples": changes[:max(0, show)],
        "problems": problems,
    }


async def _run(args: argparse.Namespace) -> int:
    rows = await _load_rows()
    products = group_products(rows)
    client = ShopifyAdminClient(
        shop_domain=_required("TCG_SHOPIFY_SHOP_DOMAIN"),
        client_id=_required("TCG_SHOPIFY_CLIENT_ID"),
        client_secret=_required("TCG_SHOPIFY_CLIENT_SECRET"),
        api_version=os.getenv("TCG_SHOPIFY_API_VERSION", "2026-07").strip() or "2026-07",
    )
    async with client.session():
        report = await resync_seo_text(
            products,
            client=client,
            apply=args.apply,
            limit=args.limit,
            only_product_gid=args.product,
            pause_seconds=args.pause,
            max_retries=args.max_retries,
        )
    print(json.dumps(_summary(report, args.show), ensure_ascii=False, indent=2, sort_keys=True), flush=True)
    failed = report["stopped"] or report["counts"].get("ERROR") or report["counts"].get("MISMATCH")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
