from __future__ import annotations

import pytest

from app.shopify_completeness import (
    CARD_CATEGORY_GID,
    COMIC_CATEGORY_GID,
    build_shopify_product_plan,
    media_completeness,
    product_completeness,
    product_create_input,
    shipping_profile_key,
    verify_remote_product,
)


def _card(**overrides):
    item = {
        "inventory_code": "INV-PKM-TEST-001",
        "product_type": "CARD",
        "game": "Pokemon",
        "name": "Seel",
        "set_name": "Phantasmal Flames",
        "card_number": "021/094",
        "variant": "Normal",
        "rarity": "Common",
        "language": "English",
        "catalogue_language": "English",
        "condition": "Near Mint",
        "grading_company": None,
        "grade": None,
    }
    item.update(overrides)
    return item


def test_card_product_plan_fills_customer_and_merchant_fields() -> None:
    plan = build_shopify_product_plan(_card())
    assert plan["title"] == "Seel 021/094 – Phantasmal Flames – English – Near Mint"
    assert plan["category"] == CARD_CATEGORY_GID
    assert plan["categoryName"] == "Non-Sports Trading Cards"
    assert plan["vendor"] == "Pokémon"
    assert plan["productType"] == "Trading Card"
    assert plan["seo"]["title"]
    assert plan["seo"]["description"]
    assert plan["seo"]["title"] == (
        "Seel 021/094 Common | Phantasmal Flames | Pokémon TCG | English"
    )
    assert len(plan["seo"]["title"]) <= 70
    assert len(plan["seo"]["description"]) <= 320
    assert plan["template"] == "default"
    assert plan["requiresShipping"] is True
    assert plan["inventoryTracked"] is True
    assert plan["inventoryPolicy"] == "DENY"
    assert plan["shippingProfileKey"] == "RAW_CARD"
    assert plan["requiredCollections"] == ["Trading Cards", "Pokémon"]
    assert "Language:English" in plan["tags"]
    assert "Condition:Near Mint" in plan["tags"]


def test_sealed_product_plan_uses_sealed_storefront_contract() -> None:
    sealed = _card(
        inventory_code="INV-SEALED-1",
        catalogue_id="60d5b80e-39b9-4311-aa28-599a1d0de9b2",
        product_type="COLLECTION",
        game="One Piece",
        name="Premium Card Collection -6 assort vol.1-",
        set_name="One Piece Promotion Cards",
        card_number=None,
        language="Japanese",
        catalogue_language=None,
        condition=None,
        grading_company=None,
        grade=None,
        rarity=None,
        seal_status="SEALED",
    )

    plan = build_shopify_product_plan(sealed)

    assert plan["category"] == CARD_CATEGORY_GID
    assert plan["categoryName"] == "Non-Sports Trading Cards"
    assert plan["vendor"] == "One Piece"
    assert plan["productType"] == "Sealed TCG Product"
    assert plan["shippingProfileKey"] == "SEALED_60D5B80E39B94311AA28599A1D0DE9B2"
    assert plan["requiredCollections"] == ["Sealed", "One Piece"]
    assert plan["title"] == (
        "Premium Card Collection -6 assort vol.1- – One Piece Promotion Cards – Japanese – Sealed"
    )
    assert "Sealed Product" in plan["tags"]
    assert "Variant:Normal" not in plan["tags"]
    sealed_fields = {row["key"]: row["value"] for row in plan["metafields"]}
    assert sealed_fields["language"] == "Japanese"
    assert sealed_fields["set_name"] == "One Piece Promotion Cards"
    assert sealed_fields["seal_status"] == "SEALED"
    assert "variant" not in sealed_fields
    assert "Raw Card" not in plan["tags"]
    assert "Graded Card" not in plan["tags"]
    assert "Trading Card" not in plan["tags"]
    assert "sealed One Piece Card Game product" in plan["descriptionHtml"]
    assert "one factory-sealed product" in plan["descriptionHtml"]
    assert "physical trading card" not in plan["descriptionHtml"]
    assert "<strong>Seal status:</strong> Sealed" in plan["descriptionHtml"]
    assert "<strong>Variant:</strong>" not in plan["descriptionHtml"]
    assert "<strong>Condition:</strong>" not in plan["descriptionHtml"]
    assert "sealed TCG product" in plan["seo"]["description"]
    assert shipping_profile_key(sealed) == "SEALED_60D5B80E39B94311AA28599A1D0DE9B2"


def test_exact_second_print_comic_uses_comic_taxonomy_not_trading_card_copy() -> None:
    comic = _card(
        inventory_code="INV-COMIC-1", product_type="COMIC", game="Marvel Comics",
        name="Deadpool / Batman #1", set_name="Deadpool / Batman",
        card_number="1", variant="Single Issue · Ryan Stegman 2nd Printing Variant · Printing 2",
        language="English", condition="Mint", rarity=None,
    )
    plan = build_shopify_product_plan(comic)
    assert plan["category"] == COMIC_CATEGORY_GID
    assert plan["categoryName"] == "Comic Books"
    assert plan["productType"] == "Comic Book"
    assert plan["shippingProfileKey"] == "COMIC_BOOK"
    assert plan["requiredCollections"] == ["Comics", "Marvel Comics"]
    assert "Printing 2" in plan["title"]
    assert "Printing 2" in plan["descriptionHtml"]
    assert "physical comic book" in plan["descriptionHtml"]
    assert "physical trading card" not in plan["descriptionHtml"]
    assert "TCG" not in plan["tags"]
    assert "Raw Card" not in plan["tags"]
    assert "Comic Books" in plan["tags"]
    fields = {field["key"]: field["value"] for field in plan["metafields"]}
    assert fields["edition"].endswith("Printing 2")
    assert fields["issue_number"] == "1"

    # A supported mapping is not a fabricated package weight. Founder HQ
    # must configure a real active COMIC_BOOK profile before publication.
    launch = product_completeness(
        plan, store_price_minor=1000, inventory_code="INV-COMIC-1",
        approved_media_count=1, existing_collection_titles={"Comics", "Marvel Comics"},
        publication_configured=True, location_configured=True, shipping_profile=None,
    )
    assert launch["complete"] is False
    assert "shipping profile: COMIC_BOOK" in launch["blockers"]


def test_manga_volume_has_manga_storefront_copy_and_shipping() -> None:
    plan = build_shopify_product_plan(_card(
        product_type="COMIC", game="Manga", name="One Piece Volume 1",
        set_name="One Piece", card_number="1", variant="Paperback · Printing 2",
    ))
    assert plan["productType"] == "Manga"
    assert plan["category"] == COMIC_CATEGORY_GID
    assert plan["requiredCollections"] == ["Manga"]
    assert plan["shippingProfileKey"] == "MANGA_BOOK"
    assert "manga volume" in plan["descriptionHtml"]


def test_sealed_shipping_profile_is_canonical_product_specific() -> None:
    premium = _card(
        catalogue_id="60d5b80e-39b9-4311-aa28-599a1d0de9b2",
        product_type="COLLECTION",
    )
    tin = _card(
        catalogue_id="ae2e4ec7-1cd4-42ec-9f36-5a65cad04bef",
        product_type="COLLECTION",
    )

    assert (
        shipping_profile_key(premium)
        == "SEALED_60D5B80E39B94311AA28599A1D0DE9B2"
    )
    assert (
        shipping_profile_key(tin)
        == "SEALED_AE2E4EC71CD442EC9F365A65CAD04BEF"
    )
    assert shipping_profile_key(premium) != shipping_profile_key(tin)


def test_sealed_shipping_profile_fails_closed_without_canonical_id() -> None:
    sealed = _card(product_type="COLLECTION", catalogue_id=None)
    assert shipping_profile_key(sealed) == "UNSUPPORTED_SEALED_PRODUCT_ID"


def test_sealed_product_fails_closed_without_real_shipping_profile() -> None:
    sealed = _card(
        inventory_code="INV-SEALED-1",
        catalogue_id="60d5b80e-39b9-4311-aa28-599a1d0de9b2",
        product_type="COLLECTION",
        game="One Piece",
        name="Premium Card Collection -6 assort vol.1-",
        set_name="One Piece Promotion Cards",
        card_number=None,
        language="Japanese",
        catalogue_language=None,
        condition=None,
        rarity=None,
    )
    plan = build_shopify_product_plan(sealed)

    result = product_completeness(
        plan,
        store_price_minor=11108,
        inventory_code="INV-SEALED-1",
        approved_media_count=1,
        existing_collection_titles={"Sealed", "One Piece"},
        publication_configured=True,
        location_configured=True,
        shipping_profile=None,
    )

    assert result["complete"] is False
    assert (
        "shipping profile: SEALED_60D5B80E39B94311AA28599A1D0DE9B2"
        in result["blockers"]
    )
    assert result["shippingProfileKey"] == "SEALED_60D5B80E39B94311AA28599A1D0DE9B2"
    assert result["shippingSpec"] is None


def test_product_metafields_are_listing_facts_not_private_finance_or_owner_data() -> None:
    plan = build_shopify_product_plan(_card())
    fields = {row["key"]: row["value"] for row in plan["metafields"]}
    assert fields["inventory_id"] == "INV-PKM-TEST-001"
    assert fields["language"] == "English"
    assert fields["condition"] == "Near Mint"
    assert fields["set_name"] == "Phantasmal Flames"
    assert "owner" not in fields
    assert "owner_id" not in fields
    assert "acquisition_cost" not in fields
    assert "cost" not in fields


def test_description_has_no_internal_text_and_keeps_the_id_in_a_metafield() -> None:
    # Plan 30 (12 Dec 2026): Merchant Center "Misrepresentation"; buyers see
    # facts in plain words, never our inventory id or internal policy wording.
    plan = build_shopify_product_plan(_card())
    html = plan["descriptionHtml"]
    for internal in ("Inventory ID", "INV-", "media policy", "publication checks",
                     "inventory system", "individually tracked"):
        assert internal.casefold() not in html.casefold()
    assert "Images may be representative" not in html
    assert "<strong>Game:</strong> Pokémon Trading Card Game" in html
    assert "<strong>Series:</strong> Mega Evolution" in html
    assert "<strong>Condition:</strong> Near Mint: " in html
    assert "<strong>Finish:</strong>" not in html  # "Normal" says nothing
    assert "one physical card in the condition stated, posted from the UK" in html
    fields = {row["key"]: row["value"] for row in plan["metafields"]}
    assert fields["inventory_id"] == _card()["inventory_code"]


RAW_CLOSING = (
    "<p>Picture: this may be the official reference picture of the card, not a photo of the copy "
    "you will receive. The copy you receive is in the condition stated above.</p>"
    "<p>You are buying one physical card in the condition stated, posted from the UK.</p>"
)
GRADED_CLOSING = "<p>You are buying one physical card: this exact copy, posted from the UK.</p>"


@pytest.mark.parametrize("overrides", [
    {},
    {"grading_company": "PSA"},  # a company without a grade is not a graded card
    {"grading_company": "PSA", "grade": "Unknown"},
    {"grading_company": "n/a", "grade": "10"},
])
def test_ungraded_single_does_not_promise_the_pictured_copy(overrides) -> None:
    html = build_shopify_product_plan(_card(**overrides))["descriptionHtml"]
    assert html.endswith("</ul>" + RAW_CLOSING)
    assert "this exact copy" not in html


def test_graded_card_keeps_the_exact_copy_sentence() -> None:
    html = build_shopify_product_plan(
        _card(grading_company="PSA", grade="10", condition=None))["descriptionHtml"]
    assert html.endswith("</ul>" + GRADED_CLOSING)
    assert "Picture:" not in html
    assert "in the condition stated" not in html


def test_sealed_and_comic_closing_text_is_unchanged() -> None:
    sealed = build_shopify_product_plan(
        _card(product_type="SEALED", seal_status="SEALED", condition=None))["descriptionHtml"]
    assert sealed.endswith(
        "<p>You are buying one factory-sealed product: this exact item, posted from the UK.</p>")
    comic = build_shopify_product_plan(_card(product_type="COMIC", game="Comics"))["descriptionHtml"]
    assert "one physical comic book, the exact copy listed, posted from the UK.</p>" in comic
    assert comic.endswith("</ul>")
    for html in (sealed, comic):
        assert "Picture:" not in html
        assert "in the condition stated" not in html


@pytest.mark.parametrize("overrides", [
    {"game": "Dragon Ball Super", "set_name": "Dawn of the Z-Legends Pre-Release Cards"},
    {"game": "One Piece", "set_name": "One Piece Promotion Cards"},
])
def test_image_note_stays_before_the_new_paragraphs(overrides) -> None:
    html = build_shopify_product_plan(_card(**overrides))["descriptionHtml"]
    assert html.count("<strong>Image note:</strong>") == 1
    assert html.endswith("reference image.</p>" + RAW_CLOSING)


def test_ungraded_description_is_escaped() -> None:
    html = build_shopify_product_plan(
        _card(name="Seel <b>&</b>", condition="Near Mint <i>"))["descriptionHtml"]
    assert "<b>" not in html and "<i>" not in html
    assert "Seel &lt;b&gt;&amp;&lt;/b&gt;" in html
    assert "Near Mint &lt;i&gt;." in html
    assert html.endswith(RAW_CLOSING)


def test_pre_release_description_discloses_reference_image_difference() -> None:
    plan = build_shopify_product_plan(
        _card(
            game="Dragon Ball Super",
            set_name="Dawn of the Z-Legends Pre-Release Cards",
            card_number="BT18-004",
            name="Omega Shenron, Merciless Negativity",
        )
    )
    assert "physical item is the Pre-Release printing" in plan["descriptionHtml"]
    assert "markings may differ from the reference image" in plan["descriptionHtml"]


def test_one_piece_promo_description_discloses_reference_image_difference() -> None:
    plan = build_shopify_product_plan(
        _card(
            game="One Piece",
            set_name="One Piece Promotion Cards",
            card_number="P-003",
            name='Eustass"Captain"Kid (Online Regional 2024 Vol. 2) [Participant]',
        )
    )
    assert "promotional/event printing" in plan["descriptionHtml"]
    assert "event markings may differ from the reference image" in plan["descriptionHtml"]


def _ready_asset(
    *,
    scope="CANONICAL_CARD",
    side="FRONT",
    file_id="gid://shopify/MediaImage/1",
    capture_context=None,
):
    if capture_context is None and scope == "INVENTORY_ITEM":
        capture_context = "GRADED_SLAB"
    return {
        "scope": scope,
        "side": side,
        "capture_context": capture_context,
        "media_kind": "IMAGE",
        "approval_status": "APPROVED",
        "rights_status": "VERIFIED",
        "rights_tier": (
            "FIRST_PARTY_CAPTURE"
            if scope == "INVENTORY_ITEM"
            else "STOREFRONT_ALLOWED"
        ),
        "source_status": "ACTIVE",
        "revoked_at": None,
        "shopify_file_status": "READY",
        "shopify_file_gid": file_id,
    }


def test_raw_card_media_can_use_approved_canonical_front() -> None:
    result = media_completeness(
        "CANONICAL_STOREFRONT_ALLOWED",
        [_ready_asset()],
    )
    assert result["complete"] is True
    assert result["blockers"] == []
    assert result["shopifyFileIds"] == ["gid://shopify/MediaImage/1"]


def test_graded_card_media_requires_item_specific_front_and_back() -> None:
    canonical_front = _ready_asset()
    missing_back = media_completeness(
        "PHYSICAL_ITEM_REQUIRED",
        [
            canonical_front,
            _ready_asset(
                scope="INVENTORY_ITEM",
                side="FRONT",
                file_id="gid://shopify/MediaImage/2",
            ),
        ],
    )
    assert missing_back["complete"] is False
    assert missing_back["blockers"] == ["approved first-party physical back image"]

    complete = media_completeness(
        "PHYSICAL_ITEM_REQUIRED",
        [
            _ready_asset(
                scope="INVENTORY_ITEM",
                side="FRONT",
                file_id="gid://shopify/MediaImage/2",
            ),
            _ready_asset(
                scope="INVENTORY_ITEM",
                side="BACK",
                file_id="gid://shopify/MediaImage/3",
            ),
        ],
    )
    assert complete["complete"] is True
    assert complete["shopifyFileIds"] == [
        "gid://shopify/MediaImage/2",
        "gid://shopify/MediaImage/3",
    ]


def test_graded_cards_require_item_specific_physical_media() -> None:
    plan = build_shopify_product_plan(
        _card(condition=None, grading_company="PSA", grade="10")
    )
    assert plan["mediaPolicy"] == "PHYSICAL_ITEM_REQUIRED"
    assert plan["shippingProfileKey"] == "GRADED_CARD"
    assert shipping_profile_key(
        _card(condition=None, grading_company="PSA", grade="10")
    ) == "GRADED_CARD"
    assert "PSA 10" in plan["title"]


def test_launch_completeness_fails_closed_for_media_and_collections() -> None:
    plan = build_shopify_product_plan(_card())
    result = product_completeness(
        plan,
        store_price_minor=499,
        inventory_code="INV-PKM-TEST-001",
        approved_media_count=0,
        existing_collection_titles={"Home page"},
        publication_configured=True,
        location_configured=True,
        shipping_profile={
            "profile_key": "RAW_CARD",
            "label": "Raw trading card",
            "weight_value": 25,
            "weight_unit": "GRAMS",
            "shipping_package_gid": None,
            "active": True,
        },
    )
    assert result["complete"] is False
    assert "approved media" in result["blockers"]
    assert "collection: Trading Cards" in result["blockers"]
    assert "collection: Pokémon" in result["blockers"]


def test_launch_completeness_fails_closed_without_shipping_profile() -> None:
    plan = build_shopify_product_plan(_card())
    result = product_completeness(
        plan,
        store_price_minor=499,
        inventory_code="INV-PKM-TEST-001",
        approved_media_count=1,
        existing_collection_titles={"Trading Cards", "Pokémon"},
        publication_configured=True,
        location_configured=True,
        shipping_profile=None,
    )
    assert result["complete"] is False
    assert "shipping profile: RAW_CARD" in result["blockers"]
    assert result["shippingProfileKey"] == "RAW_CARD"
    assert result["shippingSpec"] is None


def test_launch_completeness_passes_when_every_required_surface_is_ready() -> None:
    plan = build_shopify_product_plan(_card())
    result = product_completeness(
        plan,
        store_price_minor=499,
        inventory_code="INV-PKM-TEST-001",
        approved_media_count=1,
        existing_collection_titles={"Home page", "Trading Cards", "Pokémon"},
        publication_configured=True,
        location_configured=True,
        shipping_profile={
            "profile_key": "RAW_CARD",
            "label": "Raw trading card",
            "weight_value": 25,
            "weight_unit": "GRAMS",
            "shipping_package_gid": None,
            "active": True,
        },
    )
    assert result["complete"] is True
    assert result["blockers"] == []


@pytest.mark.parametrize(
    ("path", "replacement", "blocker"),
    [
        (("variants", "nodes", 0, "inventoryQuantity"), 0, "remote inventory quantity"),
        (("title",), "Amazing card!!!", "remote title"),
        (("descriptionHtml",), "<p>Guaranteed rare pulls!</p>", "remote description"),
        (
            ("descriptionHtml",),
            lambda html: html.replace("<strong>", "<em>").replace("</strong>", "</em>"),
            "remote description",
        ),
        (
            ("descriptionHtml",),
            lambda html: html.replace("<p>", '<p style="color:red">', 1),
            "remote description",
        ),
        (
            ("descriptionHtml",),
            lambda html: html.replace("&lt;set&gt;", "<set>"),
            "remote description",
        ),
        (("seo", "title"), "Best investment", "remote SEO title"),
        (("seo", "description"), "Guaranteed returns", "remote SEO description"),
        (("media", "nodes"), [], "remote media"),
        (
            ("media", "nodes"),
            [
                {"id": "gid://shopify/MediaImage/1"},
                {"id": "gid://shopify/MediaImage/unapproved"},
            ],
            "remote media",
        ),
    ],
)
def test_remote_product_verification_checks_every_launch_surface(
    path, replacement, blocker
) -> None:
    plan = build_shopify_product_plan(_card(name="Collector's <set> & card"))
    expected_metafields = {
        row["key"]: row["value"]
        for row in plan["metafields"]
    }
    snapshot = {
        "title": plan["title"],
        # Shopify rewrites these entities and inserts block indentation in the
        # live OP-17 draft; the copy and markup are otherwise unchanged.
        "descriptionHtml": plan["descriptionHtml"]
            .replace("&#x27;", "'")
            .replace("&amp;", "&#38;")
            .replace("><", ">\n<"),
        "status": "ACTIVE",
        "vendor": plan["vendor"],
        "productType": plan["productType"],
        "tags": plan["tags"],
        "templateSuffix": None,
        "seo": dict(plan["seo"]),
        "category": {"id": plan["category"]},
        "metafields": {
            "nodes": [
                {
                    "key": key,
                    "value": value,
                    "type": "single_line_text_field",
                }
                for key, value in expected_metafields.items()
            ]
        },
        "collections": {
            "nodes": [
                {"id": "gid://shopify/Collection/1", "title": "Trading Cards"},
                {"id": "gid://shopify/Collection/2", "title": "Pokémon"},
            ]
        },
        "media": {
            "nodes": [{"id": "gid://shopify/MediaImage/1"}]
        },
        "variants": {
            "nodes": [{
                "id": "gid://shopify/ProductVariant/1",
                "price": "4.99",
                "inventoryPolicy": "DENY",
                "inventoryQuantity": 1,
                "inventoryItem": {
                    "id": "gid://shopify/InventoryItem/1",
                    "sku": "INV-PKM-TEST-001",
                    "tracked": True,
                    "requiresShipping": True,
                    "measurement": {
                        "weight": {"value": 25.0, "unit": "GRAMS"}
                    },
                },
            }]
        },
    }
    result = verify_remote_product(
        plan,
        snapshot,
        expected_price="4.99",
        expected_sku="INV-PKM-TEST-001",
        expected_collection_titles={"Trading Cards", "Pokémon"},
        expected_media_file_ids={"gid://shopify/MediaImage/1"},
        expected_quantity=1,
        expected_status="ACTIVE",
        expected_shipping_spec={
            "weight": {"value": 25.0, "unit": "GRAMS"},
        },
    )
    assert result == {"complete": True, "blockers": []}

    target = snapshot
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = (
        replacement(target[path[-1]]) if callable(replacement) else replacement
    )
    broken = verify_remote_product(
        plan,
        snapshot,
        expected_price="4.99",
        expected_sku="INV-PKM-TEST-001",
        expected_collection_titles={"Trading Cards", "Pokémon"},
        expected_media_file_ids={"gid://shopify/MediaImage/1"},
        expected_quantity=1,
        expected_status="ACTIVE",
        expected_shipping_spec={
            "weight": {"value": 25.0, "unit": "GRAMS"},
        },
    )
    assert broken["complete"] is False
    assert blocker in broken["blockers"]


def test_product_create_input_contains_complete_deterministic_shopify_fields() -> None:
    plan = build_shopify_product_plan(_card())
    payload = product_create_input(plan, handle="drop-rate-inv-pkm-test-001")
    assert payload["title"] == plan["title"]
    assert payload["descriptionHtml"] == plan["descriptionHtml"]
    assert payload["category"] == CARD_CATEGORY_GID
    assert payload["seo"] == plan["seo"]
    assert payload["vendor"] == "Pokémon"
    assert payload["productType"] == "Trading Card"
    assert payload["tags"] == plan["tags"]
    assert payload["metafields"] == [*plan["metafields"], {
        "namespace": "mm-google-shopping", "key": "condition",
        "type": "single_line_text_field", "value": "used",
    }]
    assert payload["status"] == "DRAFT"
    # Shopify's default template is represented by omitting templateSuffix.
    assert "templateSuffix" not in payload
