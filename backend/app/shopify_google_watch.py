"""Keep live listings the standing rule withholds off the Google & YouTube channel.

Owner request 29 Dec 2026: "I need this process automated". The rule itself is
``shopify_google_channel.google_withhold_reason`` (owner decisions 13 Dec 2026):
a listing whose picture is Bandai's "SAMPLE" card-list image, or a Pre-Release
printing shown with the standard print's picture, is not offered to Google. New
listings get that check when they are published. This loop applies the same
check to listings that are already live, so one that slips past (a picture
record added or changed later, a product ticked back onto the channel by hand)
is taken off again without anyone running the founder route.

What a pass does, and does not:

* Reads every live Shopify listing and asks the rule about its copies.
* For those the rule withholds that are on Google now: removes them from the
  Google & YouTube publication only, reads the result back, and writes one
  ``SHOPIFY_GOOGLE_CHANNEL_WITHHELD`` audit row per linked copy.
* Never offers a product to Google, and never touches the Online Store, Shop,
  eBay or Whatnot, price, stock or picture.
* A check that fails (``WITHHOLD_CHECK_FAILED``) changes nothing here: a
  database fault must not empty the channel. The next pass asks again.
* At most ``MAX_PER_PASS`` removals per pass; the rest wait for the next one.
* A listing already off Google is not written to or audited again.

Runs every six hours behind ``TCG_GOOGLE_WITHHOLD_WATCH_ENABLED`` (default on;
set it to ``false`` to stop). Quiet when the Google publication is not set.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any
from uuid import UUID, uuid4

from .db import user_connection
from .shopify_google_channel import (
    PRE_RELEASE_STANDARD_PICTURE,
    SAMPLE_WATERMARK_PICTURE,
    google_withhold_reason,
)

log = logging.getLogger(__name__)

SWITCH = "TCG_GOOGLE_WITHHOLD_WATCH_ENABLED"
MAX_PER_PASS = 50
LOOP_FIRST_DELAY_SECONDS = 10 * 60
LOOP_SECONDS = 6 * 60 * 60
WITHHOLD_REASONS = (SAMPLE_WATERMARK_PICTURE, PRE_RELEASE_STANDARD_PICTURE)
AUDIT_NOTE = ("Google & YouTube channel only; scheduled check of the standing rule "
              "(owner decisions 13 Dec 2026; automated 29 Dec 2026).")


def enabled() -> bool:
    return os.getenv(SWITCH, "true").strip().lower() in {"1", "true", "yes", "on"}


async def withheld_products(pool: Any, actor: UUID) -> list[dict[str, Any]]:
    """Live listings the rule withholds: [{shopify_product_gid, links, reason}]."""
    from .shopify_one_off_jobs import GOOGLE_SAMPLE_CANDIDATES_SQL

    out: list[dict[str, Any]] = []
    async with user_connection(pool, actor, f"google-watch:{uuid4()}", readonly_snapshot=True) as connection:
        for row in await connection.fetch(GOOGLE_SAMPLE_CANDIDATES_SQL):
            links = row["links"]
            links = json.loads(links) if isinstance(links, (str, bytes)) else list(links or [])
            reason = await google_withhold_reason(connection, [link["inventory_id"] for link in links])
            if reason in WITHHOLD_REASONS:
                out.append({"shopify_product_gid": str(row["shopify_product_gid"]), "links": links,
                            "reason": reason})
    return out


async def _audit(pool: Any, actor: UUID, product: dict[str, Any], status: str) -> bool:
    from .shopify_one_off_jobs import _insert_audit

    gid = product["shopify_product_gid"]
    try:
        async with user_connection(pool, actor, f"google-watch-audit:{uuid4()}") as connection:
            for link in product["links"]:
                await _insert_audit(
                    connection, owner_id=link["owner_id"], actor=actor,
                    action="SHOPIFY_GOOGLE_CHANNEL_WITHHELD", link_id=link["link_id"],
                    old={"shopify_product_gid": gid, "inventory_id": link["inventory_id"], "google": True},
                    new={"google": status != "WITHHELD", "status": status, "reason": product["reason"],
                         "source": "SCHEDULED_WATCH"},
                    notes=AUDIT_NOTE)
        return True
    except Exception as exc:  # noqa: BLE001 - Shopify already changed; report it, never hide it
        log.error("GOOGLE_WATCH_AUDIT_FAILED product=%s type=%s", gid, type(exc).__name__)
        return False


async def run_pass(pool: Any, client: Any, settings: Any, actor: UUID, *, apply: bool = True,
                   sleep=asyncio.sleep) -> dict[str, Any]:
    from .shopify_one_off_jobs import _on_google

    publication = getattr(settings, "shopify_google_publication_gid", None)
    if not publication:
        return {"status": "NOT_CONFIGURED"}
    products = await withheld_products(pool, actor)
    states = await _on_google(client, [row["shopify_product_gid"] for row in products], publication)
    on_google = [row for row in products if states.get(row["shopify_product_gid"])]
    counts = {"withheld_by_rule": len(products), "on_google": len(on_google), "removed": 0,
              "still_on_google": 0, "errors": 0, "audit_missing": 0,
              "left_for_next_pass": max(0, len(on_google) - MAX_PER_PASS)}
    if apply:
        for product in on_google[:MAX_PER_PASS]:
            gid = product["shopify_product_gid"]
            try:
                await client.unpublish_product(product_id=gid, publication_id=publication)
                still = await client.product_published_on_publication(product_id=gid, publication_id=publication)
                status = "STILL_ON_GOOGLE" if still else "WITHHELD"
            except Exception as exc:  # noqa: BLE001 - one product never stops the rest
                log.warning("GOOGLE_WATCH_SHOPIFY_ERROR product=%s type=%s", gid, type(exc).__name__)
                status = "ERROR"
            counts[{"WITHHELD": "removed", "STILL_ON_GOOGLE": "still_on_google", "ERROR": "errors"}[status]] += 1
            if not await _audit(pool, actor, product, status):
                counts["audit_missing"] += 1
            await sleep(0.3)
    log.info("GOOGLE_WATCH_PASS apply=%s %s", apply, counts)
    return {"status": "DONE" if apply else "DRY_RUN", "counts": counts,
            "product_ids": [row["shopify_product_gid"] for row in on_google]}


async def run_loop(pool: Any, settings: Any, actor_user_id: str) -> None:
    from .shopify_one_off_jobs import shopify_client_for

    await asyncio.sleep(LOOP_FIRST_DELAY_SECONDS)
    while True:
        if enabled():
            try:
                client = shopify_client_for(settings)
                async with client.session():
                    await run_pass(pool, client, settings, UUID(str(actor_user_id)))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - background loop must keep running
                log.error("GOOGLE_WATCH_PASS_FAILED type=%s", type(exc).__name__)
        await asyncio.sleep(LOOP_SECONDS)
