"""Postage check for an item going on sale (3 Dec 2026; standards 4 Dec 2026).

The Shopify publisher (``shopify_pipeline.publish_inventory_to_shopify``)
refuses any item whose owner has no active shipping profile for the item's
key (``shopify_completeness.shipping_profile_key``):

* raw card -> ``RAW_CARD``, graded card -> ``GRADED_CARD`` (sports cards too)
* comic -> ``COMIC_BOOK``, manga -> ``MANGA_BOOK``, slabbed book -> ``GRADED_COMIC``
* standard Funko Pop box -> ``FUNKO_POP_BOX``
* sealed product / collection -> ``SEALED_<catalogue id>``
* any other figure and anything else -> ``UNSUPPORTED_<type>`` (no profile can exist)

Drop Rate's packaging standards are in ``postage_profiles``. The card ones
are always copied to the seller when the card is approved. The book and
Funko ones are copied when the item is listed, but only once a founder has
confirmed that kind on Shopify (``TCG_POSTAGE_SHOPIFY_READY_KEYS``); until
then, and for sealed products, which have no standard, the listing is
refused at the moment it is asked for, with a plain reason, instead of being
approved and then failing to publish every six hours.
"""

from __future__ import annotations

from typing import Any, Mapping

from .postage_profiles import CARD_KEYS, GATED_KEYS, PACKAGING_STANDARDS, ensure_standard_profile, standard_offered
from .shopify_completeness import shipping_profile_key

# Keys Drop Rate always fills in itself from its approved packaging standard.
DEFAULT_PROFILE_KEYS = frozenset(CARD_KEYS)


def _seller_message(item: Mapping[str, Any], key: str) -> str:
    kind = str(item.get("product_type") or "").strip().upper()
    if key in GATED_KEYS:
        name = PACKAGING_STANDARDS[key]["kind"]
        return (f"Drop Rate hasn't set up postage for {name} on Shopify yet, so this item "
                "can't go on sale. It is still saved. Try again once Drop Rate has set it up.")
    if key.startswith("SEALED_"):
        return ("Drop Rate hasn't set the postage weight for this sealed product yet, so it "
                "can't go on sale. It is still saved. Ask Drop Rate to add it, then try again.")
    if kind == "FIGURE":
        return ("Only standard Funko Pop figures in their box can go on sale so far. There is no "
                "postage set up for other figures yet. Your figure is still saved.")
    return ("This kind of item can't go on sale in the Drop Rate shop yet because there is no "
            "postage set up for it. It is still saved.")


def _switched_off_message(key: str) -> str:
    name = PACKAGING_STANDARDS[key]["kind"]
    return (f"Postage for {name} is switched off on your account, so this item can't go on sale. "
            "It is still saved. Ask Drop Rate to switch it back on.")


async def missing_shipping_profile(connection: Any, owner_id: Any,
                                   item: Mapping[str, Any]) -> tuple[str, str] | None:
    """Return ``(profile_key, seller_message)`` when the item cannot be posted, else None.

    ``item`` needs product_type, game, grading_company, grade, catalogue_id
    and, for a figure, figure_details. Cards always pass: their profile is
    created from Drop Rate's default when they are approved. A book or Funko
    Pop passes when the seller has an active profile, or when Drop Rate's
    standard for it is offered and the seller has no profile switched off.
    """

    if str(item.get("product_type") or "").strip().upper() == "CARD":
        return None
    key = shipping_profile_key(item)
    if key in DEFAULT_PROFILE_KEYS:
        return None
    if key.startswith("UNSUPPORTED_"):
        return key, _seller_message(item, key)
    if await connection.fetchval(
            """select exists(select 1 from tcg.shopify_shipping_profiles
                 where owner_id=$1 and profile_key=$2 and active)""",
            owner_id, key):
        return None
    if key in GATED_KEYS and standard_offered(key):
        # A profile someone switched off is a decision, not a gap to fill.
        if await connection.fetchval(
                """select exists(select 1 from tcg.shopify_shipping_profiles
                     where owner_id=$1 and profile_key=$2 and not active)""",
                owner_id, key):
            return key, _switched_off_message(key)
        return None
    return key, _seller_message(item, key)


async def ensure_listing_profile(connection: Any, owner_id: Any, user_id: Any,
                                 item: Mapping[str, Any]) -> None:
    """Give the seller Drop Rate's standard for this book or Funko Pop, if offered.

    Call only after ``missing_shipping_profile`` returned None. Cards keep
    their own path (``quick_sell.ensure_default_shipping_profile``).
    """

    key = shipping_profile_key(item)
    if key in GATED_KEYS:
        await ensure_standard_profile(connection, owner_id, user_id, key)
