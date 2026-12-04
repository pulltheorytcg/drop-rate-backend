"""Drop Rate's packaging standards: one postage profile per kind of item.

A postage profile is one row of ``tcg.shopify_shipping_profiles`` per seller
and profile key (``shopify_completeness.shipping_profile_key``). It holds the
packed weight, the parcel size, the empty packaging weight, the carrier and
the service. The Shopify publisher writes the weight to the product and
refuses an item whose seller has no active row for its key.

The standards below are copied to a seller the first time they list an item
of that kind; a row the seller already has is never changed.

* Cards (``RAW_CARD``, ``GRADED_CARD``) are the founder-approved standard of
  25 Sep 2026 and are always offered. Sports cards are cards: same keys.
* Comics, graded comics, manga and standard Funko Pop boxes (4 Dec 2026,
  ``docs/POSTAGE_PROFILES_20261204.md``) are offered only once a founder has
  confirmed that Shopify's checkout delivery charge covers that parcel, by
  naming the key in ``TCG_POSTAGE_SHOPIFY_READY_KEYS``. Until then listing is
  refused with a plain reason (``listing_shipping``).

Sizes are millimetres, weights grams, as the table stores them.
"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping
from uuid import UUID

CARD_KEYS = ("RAW_CARD", "GRADED_CARD")
SHOPIFY_READY_ENV = "TCG_POSTAGE_SHOPIFY_READY_KEYS"

PACKAGING_STANDARDS: dict[str, dict[str, str]] = {
    "RAW_CARD": {
        "label": "Raw card - Royal Mail Tracked 48 Large Letter",
        "weight": "40.000", "length": "110.00", "width": "145.00", "height": "21.00", "empty": "27.000",
        "service": "Tracked 48", "format": "Large Letter", "kind": "cards",
        "packaging": "Sleeve the card, put it in a toploader, and post it in a card mailer or padded envelope.",
    },
    "GRADED_CARD": {
        "label": "Graded slab - Royal Mail Tracked 48 Large Letter",
        "weight": "120.000", "length": "116.00", "width": "164.00", "height": "25.00", "empty": "33.000",
        "service": "Tracked 48", "format": "Large Letter", "kind": "graded cards",
        "packaging": "Wrap the slab in bubble wrap and post it in a padded envelope no thicker than 2.5 cm.",
    },
    "COMIC_BOOK": {
        "label": "Comic - Royal Mail Tracked 48 Large Letter",
        "weight": "200.000", "length": "285.00", "width": "195.00", "height": "10.00", "empty": "105.000",
        "service": "Tracked 48", "format": "Large Letter", "kind": "comics",
        "packaging": ("Keep the comic in its bag with a backing board and post it flat in a rigid "
                      "cardboard comic mailer. The packed mailer must be no thicker than 2.5 cm."),
    },
    "GRADED_COMIC": {
        "label": "Graded comic slab - Royal Mail Tracked 48 Small Parcel",
        "weight": "700.000", "length": "350.00", "width": "250.00", "height": "50.00", "empty": "180.000",
        "service": "Tracked 48", "format": "Small Parcel", "kind": "graded comics",
        "packaging": ("Wrap the slab in bubble wrap, protect the corners with cardboard, and post it in "
                      "a flat cardboard box so it cannot move."),
    },
    "MANGA_BOOK": {
        "label": "Manga volume - Royal Mail Tracked 48 Small Parcel",
        "weight": "300.000", "length": "216.00", "width": "154.00", "height": "30.00", "empty": "70.000",
        "service": "Tracked 48", "format": "Small Parcel", "kind": "manga",
        "packaging": "Post the book in a cardboard book wrap, or wrapped in bubble wrap inside a padded bag.",
    },
    "FUNKO_POP_BOX": {
        "label": "Funko Pop box - Royal Mail Tracked 48 Small Parcel",
        "weight": "400.000", "length": "209.00", "width": "158.00", "height": "158.00", "empty": "200.000",
        "service": "Tracked 48", "format": "Small Parcel", "kind": "Funko Pops",
        "packaging": ("Put the boxed Pop in a pop protector if you have one, then in a strong cardboard "
                      "box about 20 x 15 x 15 cm with padding on every side so it cannot move."),
    },
}

DEFAULT_SHIPPING_PROFILES = {key: PACKAGING_STANDARDS[key] for key in CARD_KEYS}
# Kinds whose standard waits for a founder's Shopify confirmation.
GATED_KEYS = frozenset(PACKAGING_STANDARDS) - frozenset(CARD_KEYS)


def shopify_ready_keys() -> frozenset[str]:
    """Gated keys a founder has confirmed on Shopify. Unknown names are ignored."""

    named = {part.strip().upper() for part in os.getenv(SHOPIFY_READY_ENV, "").split(",")}
    return frozenset(named & GATED_KEYS)


def standard_offered(key: str) -> bool:
    return key in CARD_KEYS or key in shopify_ready_keys()


def seller_postage(key: str) -> dict[str, Any] | None:
    """What a seller is told about posting this kind of item."""

    spec = PACKAGING_STANDARDS.get(key)
    if spec is None:
        return None
    return {
        "profile_key": key,
        "label": spec["label"],
        "service": f"Royal Mail {spec['service']}",
        "format": spec["format"],
        "packaging": spec["packaging"],
        "ready": standard_offered(key),
    }


# A standard Funko Pop is the 4-inch figure in its window box. Everything
# else Funko sells under the Pop name is a different parcel.
_NOT_STANDARD_POP = (
    "jumbo", "super", "mega", "deluxe", "ride", "moment", "town", "pack", "album", "cover",
    "bitty", "pocket", "keychain", "pez", "soda", "tee", "plush", "die-cast", "diecast",
    "6\"", "10\"", "18\"", "6 inch", "10 inch", "18 inch", "6-inch", "10-inch", "18-inch",
)


def is_standard_funko_pop(figure_details: Any) -> bool:
    """True only for a figure whose own recorded details say standard Funko Pop."""

    if isinstance(figure_details, str):
        try:
            figure_details = json.loads(figure_details)
        except ValueError:
            return False
    if not isinstance(figure_details, Mapping):
        return False

    def text(name: str) -> str:
        return " ".join(str(figure_details.get(name) or "").casefold().split())

    if text("manufacturer") != "funko" or "pop" not in text("product_line"):
        return False
    described = " ".join(text(name) for name in ("product_line", "edition", "scale", "character"))
    return not any(word in described for word in _NOT_STANDARD_POP)


async def ensure_standard_profile(connection: Any, owner_id: UUID, user_id: UUID, key: str) -> bool:
    """Copy the standard for ``key`` to this seller if they have no row for it.

    Returns False, writing nothing, when the standard is not offered. A row
    the seller already has (active or not) is never touched.
    """

    if not standard_offered(key):
        return False
    if await connection.fetchval(
            "select exists(select 1 from tcg.shopify_shipping_profiles where owner_id=$1 and profile_key=$2)",
            owner_id, key):
        return True
    spec = PACKAGING_STANDARDS[key]
    await connection.execute(
        """insert into tcg.shopify_shipping_profiles(
             owner_id,profile_key,label,weight_value,weight_unit,active,notes,created_by_user_id,
             package_length_mm,package_width_mm,package_height_mm,empty_package_weight_grams,carrier,service_name)
           values($1,$2,$3,$4::numeric,'GRAMS',true,$10,
                  $5,$6::numeric,$7::numeric,$8::numeric,$9::numeric,'Royal Mail',$11)
           on conflict do nothing""",
        owner_id, key, spec["label"], spec["weight"], user_id,
        spec["length"], spec["width"], spec["height"], spec["empty"],
        "Default copied from Drop Rate's approved packaging standard"
        + (" by one-tap selling." if key in CARD_KEYS else " when the item was listed."),
        spec["service"])
    return True
