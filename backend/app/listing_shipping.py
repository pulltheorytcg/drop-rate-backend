"""Postage check for an item going on sale (3 Dec 2026).

The Shopify publisher (``shopify_pipeline.publish_inventory_to_shopify``)
refuses any item whose owner has no active shipping profile for the item's
key (``shopify_completeness.shipping_profile_key``):

* raw card -> ``RAW_CARD``, graded card -> ``GRADED_CARD``
* comic -> ``COMIC_BOOK``, manga -> ``MANGA_BOOK``
* sealed product / collection -> ``SEALED_<catalogue id>``
* figure and anything else -> ``UNSUPPORTED_<type>`` (no profile can exist)

Cards have Drop Rate's approved packaging standard
(``quick_sell.DEFAULT_SHIPPING_PROFILES``), copied to the seller when the card
is approved. Nothing else has one: book and sealed weights and parcel sizes
vary too much, and the repo rule is "never a guessed profile or parcel
weight". So for those the listing is refused at the moment it is asked for,
with a plain reason, instead of being approved and then failing to publish
every six hours.
"""

from __future__ import annotations

from typing import Any, Mapping

from .shopify_completeness import shipping_profile_key

# Keys Drop Rate fills in itself from its approved packaging standard.
DEFAULT_PROFILE_KEYS = frozenset({"RAW_CARD", "GRADED_CARD"})


def _seller_message(item: Mapping[str, Any], key: str) -> str:
    kind = str(item.get("product_type") or "").strip().upper()
    if key == "MANGA_BOOK":
        return ("Drop Rate hasn't set up postage for manga on your account yet, so this book "
                "can't go on sale. It is still saved. Ask Drop Rate to set up manga postage, "
                "then try again.")
    if key == "COMIC_BOOK":
        return ("Drop Rate hasn't set up postage for comics on your account yet, so this comic "
                "can't go on sale. It is still saved. Ask Drop Rate to set up comic postage, "
                "then try again.")
    if key.startswith("SEALED_"):
        return ("Drop Rate hasn't set the postage weight for this sealed product yet, so it "
                "can't go on sale. It is still saved. Ask Drop Rate to add it, then try again.")
    if kind == "FIGURE":
        return ("Figures can't go on sale in the Drop Rate shop yet because there is no "
                "postage set up for them. Your figure is still saved.")
    return ("This kind of item can't go on sale in the Drop Rate shop yet because there is no "
            "postage set up for it. It is still saved.")


async def missing_shipping_profile(connection: Any, owner_id: Any,
                                   item: Mapping[str, Any]) -> tuple[str, str] | None:
    """Return ``(profile_key, seller_message)`` when the item cannot be posted, else None.

    ``item`` needs product_type, game, grading_company, grade and catalogue_id.
    Cards always pass: their profile is created from Drop Rate's default
    when they are approved (``quick_sell.ensure_default_shipping_profile``).
    """

    if str(item.get("product_type") or "").strip().upper() == "CARD":
        return None
    key = shipping_profile_key(item)
    if key in DEFAULT_PROFILE_KEYS:
        return None
    if not key.startswith("UNSUPPORTED_") and await connection.fetchval(
            """select exists(select 1 from tcg.shopify_shipping_profiles
                 where owner_id=$1 and profile_key=$2 and active)""",
            owner_id, key):
        return None
    return key, _seller_message(item, key)
