# Postage check when an item is listed (3 Dec 2026)

> Updated 4 Dec 2026: comics, graded comics, manga and standard Funko Pops now have Drop Rate
> packaging standards, offered once a founder confirms each kind. See
> [POSTAGE_PROFILES_20261204.md](POSTAGE_PROFILES_20261204.md). The rest of this note describes 3 Dec.

## Problem

The Shopify publisher (`publish_inventory_to_shopify`) refuses an item unless its owner has an
active shipping profile for the item's key (`shopify_completeness.shipping_profile_key`):

| Item | Profile key | Drop Rate default? |
| --- | --- | --- |
| Raw card | `RAW_CARD` | Yes (`quick_sell.DEFAULT_SHIPPING_PROFILES`) |
| Graded card | `GRADED_CARD` | Yes |
| Comic | `COMIC_BOOK` | No |
| Manga | `MANGA_BOOK` | No |
| Sealed product / collection | `SEALED_<catalogue id>` | No (one per exact product) |
| Figure, anything else | `UNSUPPORTED_<type>` | Cannot exist |

Card defaults are copied to the seller when a card is approved (one-tap selling and the founder
check queue). The check queue (`seller_checks.confirm`) did that for every item, so a seller's comic
was approved with only a `RAW_CARD` profile and then failed to publish every six hours.

## Decision

Comics, manga and sealed items are **refused when they are listed**, with a plain reason, instead
of being given a made-up profile. Their weight and parcel size vary too much for one default (a
single issue, a graphic novel and a slabbed comic post very differently, and a bagged-and-boarded
comic does not fit the card Large Letter), and the repo rule for books is "never a guessed profile
or parcel weight". A wrong weight means wrong postage charged to the buyer and paid by the seller.
Figures are refused because no postage profile can exist for them yet.

## Where it is checked (`backend/app/listing_shipping.py`)

* `missing_shipping_profile(connection, owner_id, item)` returns `(key, seller message)` or `None`.
  Cards always pass (their default is supplied on approval). `UNSUPPORTED_*` keys always fail.
  Otherwise it needs an **active** profile with the exact key for that owner.
* Seller listing request (`owner_inventory.save_selling_price`, non-card items, item not already
  APPROVED): refused with HTTP 422 and the seller message. Nothing is written; the item stays
  saved where it was. This also covers the seller-held sealed path, which approves directly.
* Founder check queue (`seller_checks.confirm`): refused with HTTP 409 naming the missing key, so a
  reviewer cannot approve an item that could never go on sale. The card default is now created
  only for cards.

Price changes on items that are already APPROVED are not blocked.

## Setting up a book or sealed profile for a seller

`POST /api/v1/shopify/shipping-profiles` creates profiles for the founder's own owner account only.
There is no screen yet to create one for a seller's account; until there is, a seller profile needs
a measured parcel (weight and size) and a reviewed insert into `tcg.shopify_shipping_profiles`.
