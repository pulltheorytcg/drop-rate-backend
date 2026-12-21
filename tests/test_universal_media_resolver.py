"""DR106 universal media decisions never widen image permissions by channel."""
from copy import deepcopy

import pytest

from app.media_resolver import (
    FIRST_PARTY_CAPTURE,
    INTERNAL_REFERENCE_ONLY,
    MEDIA_CHANNELS,
    STOREFRONT_ALLOWED,
    resolve_media,
)
from test_media_resolver import _asset, _item

# A seller's own photo that did not come from the scanner (scan_photo_rule.py).
SELLER_PHOTO = '{"filename": "own-photo.jpg"}'


def physical(*, side="FRONT", owner="owner-a", inventory="inventory-1",
             asset_id="photo", context="RAW_UNSLEEVED"):
    value = _asset(
        asset_id=asset_id, scope="INVENTORY_ITEM", side=side,
        inventory_id=inventory, catalogue_id=None,
        rights_tier=FIRST_PARTY_CAPTURE, capture_context=context,
    )
    value.update(
        owner_id=owner, source_type="FOUNDER_UPLOAD", source_reference=SELLER_PHOTO,
        shopify_cdn_url=f"https://cdn.shopify.com/s/files/1/{asset_id}.jpg",
    )
    return value


def owned_item(**changes):
    return _item(owner_id="owner-a", **changes)


def test_all_channels_resolve_from_one_inventory_without_mutating_source():
    card = owned_item()
    official = _asset()
    front = physical()
    back = physical(side="BACK", asset_id="back")
    sources = [official, front, back]
    frozen = deepcopy((card, sources))

    drop_rate = resolve_media(card, sources, channel="DROP_RATE", purpose="DISPLAY")
    shopify = resolve_media(card, sources, channel="SHOPIFY")
    ebay = resolve_media(card, sources, channel="EBAY")
    whatnot = resolve_media(card, sources, channel="WHATNOT")

    assert MEDIA_CHANNELS == {"DROP_RATE", "SHOPIFY", "EBAY", "WHATNOT"}
    for result in (drop_rate, shopify):
        assert result["complete"]
        assert result["resolutionSource"] == FIRST_PARTY_CAPTURE
        assert result["selectedMedia"][0]["id"] == "photo"
    assert drop_rate["publishReady"] is False
    assert shopify["publishReady"] is True
    assert shopify["shopifyFileIds"] == ["gid://shopify/MediaImage/photo", "gid://shopify/MediaImage/back"]

    assert ebay["complete"] and ebay["publishReady"]
    assert ebay["resolutionSource"] == FIRST_PARTY_CAPTURE
    assert ebay["imageUrls"] == [
        "https://cdn.shopify.com/s/files/1/photo.jpg",
        "https://cdn.shopify.com/s/files/1/back.jpg",
    ]
    assert all(asset["scope"] == "INVENTORY_ITEM" for asset in ebay["selectedMedia"])
    assert whatnot["complete"] is False and whatnot["publishReady"] is False
    assert whatnot["channelConnected"] is False
    assert whatnot["imageUrls"] == [] and whatnot["shopifyFileIds"] == []
    assert "WHATNOT_CHANNEL_NOT_CONNECTED" in whatnot["blockers"]
    assert (card, sources) == frozen


@pytest.mark.parametrize("bad", [
    {"owner_id": "owner-b"},
    {"inventory_id": "copy-other"},
    {"scope": "CANONICAL_CARD"},
    {"source_type": "OFFICIAL_PROVIDER"},
    {"rights_tier": INTERNAL_REFERENCE_ONLY},
    {"rights_status": "PENDING"},
    {"approval_status": "PENDING"},
    {"source_status": "INACTIVE"},
    {"revoked_at": "2026-11-07T10:00:00Z"},
    {"shopify_file_status": "PROCESSING"},
    {"shopify_cdn_url": "http://cdn.shopify.com/front.jpg"},
    {"shopify_cdn_url": "https://cdn.shopify.com.evil.example/photo.jpg"},
    {"shopify_cdn_url": "https://cdn.shopify.com@evil.example/photo.jpg"},
    {"shopify_cdn_url": "https://cdn.shopify.com/ok#frag"},
])
def test_ebay_never_promotes_wrong_owner_unapproved_or_untrusted_photo(bad):
    # Graded slabs: the physical-only rule still blocks the listing.
    slab = owned_item(grading_company="PSA", grade="10",
                      certificate_number="123456789", condition=None)
    front = physical(context="GRADED_SLAB")
    front.update(bad)
    decision = resolve_media(
        slab, [_asset(), front, physical(side="BACK", asset_id="back", context="GRADED_SLAB")],
        channel="EBAY",
    )
    assert not decision["complete"]
    assert not decision["publishReady"]
    assert decision["imageUrls"] == []
    assert decision["blockers"] == ["approved FRONT + BACK physical photos are required"]

    # Raw cards: the bad copy photo is never selected for eBay.
    raw = resolve_media(
        owned_item(), [front, physical(side="BACK", asset_id="back")], channel="EBAY",
    )
    assert all(asset["id"] != "photo" for asset in raw["selectedMedia"])
    assert "https://cdn.shopify.com/s/files/1/photo.jpg" not in raw["imageUrls"]


def test_ebay_requires_approved_photograph_of_the_exact_slab_not_raw_art():
    slab = owned_item(grading_company="PSA", grade="10",
                      certificate_number="123456789", condition=None)
    front = physical(context="RAW_UNSLEEVED")
    back = physical(side="BACK", asset_id="back", context="GRADED_SLAB")
    wrong = resolve_media(slab, [_asset(), front, back], channel="EBAY")
    assert not wrong["complete"]
    front["capture_context"] = "GRADED_SLAB"
    exact = resolve_media(slab, [front, back], channel="EBAY")
    assert exact["complete"] and len(exact["imageUrls"]) == 2
    assert exact["selectedMedia"][0]["captureContext"] == "GRADED_SLAB"


def _shopify_art(**changes):
    art = _asset(**changes)
    art["shopify_cdn_url"] = f"https://cdn.shopify.com/s/files/1/{art['id']}.png"
    return art


def test_raw_card_ebay_uses_same_catalogue_art_as_shopify_and_flags_stock_image():
    # Owner decision 29 Nov 2026: raw cards may use storefront-allowed art.
    result = resolve_media(owned_item(), [_shopify_art()], channel="EBAY")
    assert result["complete"] and result["publishReady"]
    assert result["resolutionSource"] == "CANONICAL_STOREFRONT"
    assert result["stockImage"] is True
    assert result["imageUrls"] == ["https://cdn.shopify.com/s/files/1/asset-1.png"]


def test_raw_card_ebay_prefers_own_photo_and_then_is_not_a_stock_image():
    result = resolve_media(
        owned_item(), [_shopify_art(), physical(), physical(side="BACK", asset_id="back")],
        channel="EBAY",
    )
    assert result["resolutionSource"] == FIRST_PARTY_CAPTURE
    assert result["stockImage"] is False
    assert result["imageUrls"][0] == "https://cdn.shopify.com/s/files/1/photo.jpg"


def test_raw_card_ebay_art_must_be_shopify_hosted_exact_and_rights_cleared():
    off_cdn = resolve_media(owned_item(), [_asset()], channel="EBAY")
    assert not off_cdn["complete"] and off_cdn["imageUrls"] == []
    for wrong in (
        _shopify_art(variant="Reverse Holofoil"),
        _shopify_art(language="Japanese"),
        _shopify_art(rights_tier=INTERNAL_REFERENCE_ONLY),
    ):
        blocked = resolve_media(owned_item(), [wrong], channel="EBAY")
        assert not blocked["complete"] and blocked["imageUrls"] == []


def test_valuable_raw_card_still_needs_real_photos_on_ebay(monkeypatch):
    # The optional value rule: since the owner rule of 29 Nov 2026 a raw card lists
    # with the stock picture whatever it is worth (tests/test_stock_listing_image.py).
    monkeypatch.setenv("TCG_LISTING_STOCK_IMAGES_ONLY", "false")
    blocked = resolve_media(owned_item(store_price_minor=8000), [_shopify_art()], channel="EBAY")
    assert not blocked["complete"] and blocked["imageUrls"] == []


def test_graded_slab_never_uses_stock_images_on_ebay():
    slab = owned_item(grading_company="PSA", grade="10",
                      certificate_number="123456789", condition=None)
    blocked = resolve_media(slab, [_shopify_art()], channel="EBAY")
    assert not blocked["complete"]
    assert blocked["imageUrls"] == []
    assert blocked["resolutionSource"] == "NONE"


def test_official_image_wrong_printing_remains_blocked_across_drop_rate_and_shopify():
    wrong = _asset(variant="Wrong Artwork", language="Japanese")
    for channel in ("SHOPIFY", "DROP_RATE", "WHATNOT"):
        result = resolve_media(
            owned_item(), [wrong], channel=channel,
            purpose="DISPLAY" if channel == "DROP_RATE" else "LISTING",
        )
        assert not result["complete"]
        assert result["imageUrls"] == []
        assert all(asset["id"] != wrong["id"] for asset in result["selectedMedia"])


def test_graded_shopify_and_drop_rate_do_not_use_raw_official_card_art():
    item = owned_item(grading_company="PSA", grade="10",
                      certificate_number="123456789", condition=None)
    for channel in ("DROP_RATE", "SHOPIFY"):
        result = resolve_media(item, [_asset()], channel=channel)
        assert not result["complete"]
        assert result["selectedMedia"] == []


def test_unknown_channels_purposes_and_missing_ownership_fail_closed():
    for kwargs in (
        {"channel": "UNREGISTERED"},
        {"channel": "EBAY", "purpose": "AUTO_APPROVE"},
    ):
        with pytest.raises(ValueError, match="Unsupported"):
            resolve_media(owned_item(), [], **kwargs)
    no_owner = resolve_media(_item(), [physical(), physical(side="BACK")],
                             channel="EBAY")
    assert not no_owner["complete"]
    assert no_owner["imageUrls"] == []


def test_unconnected_whatnot_does_not_reuse_a_valid_shopify_publish_decision():
    result = resolve_media(owned_item(), [_asset()], channel="WHATNOT")
    assert not result["complete"]
    assert not result["publishReady"]
    assert not result["channelConnected"]
    assert result["selectedMedia"][0]["rightsTier"] == STOREFRONT_ALLOWED
    assert result["imageUrls"] == []


@pytest.mark.parametrize('kind', ['CARD', 'COMIC', 'BOOK', 'FIGURE', 'LEGO', 'SEALED'])
def test_own_product_photo_needs_no_separate_publisher_licence(kind):
    item = owned_item(product_type=kind, seal_status='SEALED')
    photo = physical(context='SEALED_PRODUCT' if kind == 'SEALED' else 'RAW_UNSLEEVED')
    photo.update(permission_evidence_url=None,
                 rights_basis='Photographed by consignor; authorised for sale of this Inventory ID.')
    for channel in ('DROP_RATE', 'SHOPIFY'):
        result = resolve_media(item, [photo], channel=channel)
        assert result['complete']
        assert result['resolutionSource'] == FIRST_PARTY_CAPTURE
        assert result['selectedMedia'][0]['id'] == photo['id']


@pytest.mark.parametrize('change,reason', [
    ({'rights_status': 'PENDING'}, 'photographer/source permission'),
    ({'approval_status': 'PENDING'}, 'internal media approval'),
    ({'revoked_at': '2026-11-07T00:00:00Z'}, 'inactive or revoked'),
    ({'shopify_file_status': 'PROCESSING'}, 'Shopify file processing'),
    ({'rights_tier': INTERNAL_REFERENCE_ONLY}, 'not a first-party product photograph'),
])
def test_photo_blocker_reports_specific_reason(change, reason):
    photo = physical()
    photo.update(change)
    result = resolve_media(owned_item(store_price_minor=8000), [photo], channel='SHOPIFY')
    assert not result['publishReady']
    assert any(reason in blocker for blocker in result['blockers'])
    assert not any('publisher' in blocker or 'copyright' in blocker for blocker in result['blockers'])


def test_first_party_photograph_cannot_become_reusable_catalogue_media():
    photo = physical()
    photo.update(scope='CANONICAL_CARD', inventory_id=None, catalogue_id='catalogue-1')
    assert not resolve_media(owned_item(), [photo], channel='SHOPIFY')['complete']
