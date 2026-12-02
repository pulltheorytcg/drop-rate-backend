"""Google/SEO title and description text, set -> series mapping and the
SEO-only re-sync of live Shopify listings."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest

from app.shopify_client import ShopifyApiError
from app.shopify_completeness import (
    SEO_DESCRIPTION_MAX,
    SEO_TITLE_MAX,
    build_shopify_product_plan,
    product_completeness,
    seo_description,
    seo_title,
    verify_remote_product,
)
from app.shopify_seo_resync import (
    CANDIDATES_SQL,
    group_products,
    resync_seo_text,
)
from app.tcg_series import card_series, game_full_name, game_short_name, rarity_long_name


def _card(**overrides):
    item = {
        "inventory_code": "INV-1",
        "product_type": "CARD",
        "game": "Pokemon",
        "name": "Tyranitar ex",
        "set_name": "Obsidian Flames",
        "card_number": "211/197",
        "variant": "Holofoil",
        "rarity": "Ultra Rare",
        "language": "English",
        "catalogue_language": "English",
        "condition": "Near Mint",
        "grading_company": None,
        "grade": None,
        "seal_status": None,
    }
    item.update(overrides)
    return item


# --- Happy path: the five examples used in the PR -------------------------

def test_pokemon_english_title_and_description() -> None:
    item = _card()
    assert seo_title(item) == (
        "Tyranitar ex 211/197 Ultra Rare Holofoil | Obsidian Flames | "
        "Pokémon TCG | English | Near Mint"
    )
    assert seo_description(item) == (
        "Tyranitar ex 211/197 is an Ultra Rare Holofoil card from the Obsidian "
        "Flames set in the Scarlet & Violet series of the Pokémon Trading Card "
        "Game. English language, Near Mint condition. Individually tracked "
        "single card from Drop Rate."
    )
    assert "Drop Rate" not in seo_title(item)


def test_pokemon_japanese_set_maps_to_series() -> None:
    item = _card(name="Eiscue ex", set_name="Ruler of the Black Flame",
                 card_number="020/108", rarity="Double Rare", language="Japanese")
    assert seo_title(item) == (
        "Eiscue ex 020/108 Double Rare Holofoil | Ruler of the Black Flame | "
        "Pokémon TCG | Japanese | Near Mint"
    )
    assert "in the Scarlet & Violet series of the Pokémon Trading Card Game" in seo_description(item)


def test_one_piece_japanese_rarity_code_and_booster_code() -> None:
    item = _card(game="One Piece", name="Aramaki", set_name="Wings of the Captain",
                 card_number="OP06-043", variant="Foil", rarity="SR", language="Japanese")
    assert seo_title(item) == (
        "Aramaki OP06-043 SR Foil | Wings of the Captain | One Piece Card Game | "
        "Japanese | Near Mint"
    )
    description = seo_description(item)
    assert description.startswith(
        "Aramaki OP06-043 is a Super Rare (SR) Foil card from the Wings of the "
        "Captain set in the OP-06 series of the One Piece Card Game."
    )
    assert "Japanese language" in description


def test_dragon_ball_masters_and_fusion_world() -> None:
    masters = _card(game="Dragon Ball Super", name="Dark King Mechikabura, Power Restored",
                    set_name="Supreme Rivalry", card_number="BT13-142",
                    variant="Normal", rarity="Super Rare")
    assert seo_title(masters) == (
        "Dark King Mechikabura, Power Restored BT13-142 Super Rare | Supreme Rivalry | "
        "Dragon Ball Super Card Game | English | Near Mint"
    )
    assert "in the Masters series of the Dragon Ball Super Card Game" in seo_description(masters)
    fusion = _card(game="Dragon Ball Super Fusion World", set_name="Wish For Shenron",
                   name="Son Goku", card_number="FB07-001")
    assert "in the Fusion World series" in seo_description(fusion)
    assert "Dragon Ball Super Card Game Fusion World" in seo_title(fusion)


def test_psa_graded_card_states_grade_not_raw_condition() -> None:
    item = _card(name="Charizard V", set_name="Darkness Ablaze", card_number="019/189",
                 condition=None, grading_company="PSA", grade="10")
    assert seo_title(item).endswith("| Pokémon TCG | English | PSA 10")
    description = seo_description(item)
    assert "English language, graded PSA 10." in description
    assert "Sword & Shield series" in description


def test_sealed_product_is_sensible() -> None:
    item = _card(product_type="COLLECTION", game="One Piece",
                 name="One Piece Tin Pack Set Vol. 2 -Portgas.D.Ace-",
                 set_name="Tin Pack Set Vol.2 [TS-02]", card_number=None,
                 variant="Normal", rarity="", language="Japanese",
                 condition=None, seal_status="SEALED")
    assert seo_title(item) == (
        "One Piece Tin Pack Set Vol. 2 -Portgas.D.Ace- | Tin Pack Set Vol.2 [TS-02] | "
        "One Piece Card Game | Japanese | Sealed"
    )
    description = seo_description(item)
    assert description.startswith(
        "One Piece Tin Pack Set Vol. 2 -Portgas.D.Ace- is a sealed One Piece Card Game product"
    )
    assert "Seal status: Sealed." in description
    assert "sealed TCG product" in description
    assert "series" not in description  # TS-02 tins are not mapped: no guess
    assert " card " not in description


def test_comic_and_manga_text_is_unchanged_in_kind() -> None:
    comic = _card(product_type="COMIC", game="Marvel", name="Amazing Spider-Man #300",
                  variant="First printing", condition="Very Fine", set_name="Amazing Spider-Man")
    assert seo_title(comic) == "Amazing Spider-Man #300 | First printing | English | Very Fine"
    assert "comic book from Drop Rate" in seo_description(comic)
    manga = dict(comic, game="Manga", name="One Piece Vol. 1")
    assert "manga volume from Drop Rate" in seo_description(manga)


# --- Unknown and placeholder values ---------------------------------------

@pytest.mark.parametrize("placeholder", ["Unknown", "n/a", "-", "?", "", None])
def test_placeholders_are_omitted(placeholder) -> None:
    item = _card(rarity=placeholder, variant=placeholder, condition=placeholder,
                 card_number=placeholder)
    title, description = seo_title(item), seo_description(item)
    assert title == "Tyranitar ex | Obsidian Flames | Pokémon TCG | English"
    for text in (title, description):
        assert "Unknown" not in text and "n/a" not in text and "None" not in text
        assert " ? " not in text and " - " not in text
    assert description.startswith("Tyranitar ex is a trading card from the Obsidian Flames set")


def test_normal_finish_is_not_shown() -> None:
    item = _card(variant="Normal", rarity="Common")
    assert "Normal" not in seo_title(item)
    assert "Normal" not in seo_description(item)


def test_unknown_set_and_unmapped_game_never_invent_series() -> None:
    item = _card(game="Naruto Kayou", set_name=None, rarity="SSR")
    assert "series" not in seo_description(item)
    assert "| Naruto Kayou |" in seo_title(item)
    unmapped = _card(set_name="Some Future Set")
    assert "series" not in seo_description(unmapped)
    assert "from the Some Future Set set of the Pokémon Trading Card Game" in seo_description(unmapped)


def test_number_already_in_name_is_not_repeated() -> None:
    item = _card(game="One Piece", name="Marshall.D.Teach - OP09-093 (Reprint)",
                 card_number="OP09-093", set_name="Premium Booster -The Best- Vol. 2",
                 rarity="SR", variant="Foil")
    assert seo_title(item).count("OP09-093") == 1
    assert "PRB-02 series" in seo_description(item)


# --- Length limits --------------------------------------------------------

def test_long_titles_drop_whole_parts_before_cutting_words() -> None:
    item = _card(name="A" * 40 + " Very Long Card Name", set_name="An Extremely Long Set Name " * 2,
                 game="Dragon Ball Super Fusion World")
    title = seo_title(item)
    assert len(title) <= SEO_TITLE_MAX
    assert "…" not in title
    assert title.endswith("| English | Near Mint")


def test_extreme_lengths_stay_within_limits() -> None:
    item = _card(name="Z" * 400, set_name="S" * 400)
    assert len(seo_title(item)) <= SEO_TITLE_MAX
    assert len(seo_description(item)) <= SEO_DESCRIPTION_MAX


def test_description_drops_boilerplate_before_facts() -> None:
    item = _card(name="N" * 150, set_name="Obsidian Flames")
    description = seo_description(item)
    assert len(description) <= SEO_DESCRIPTION_MAX
    assert "Drop Rate" not in description
    assert "Scarlet & Violet series" in description


def test_limits_match_shopify_and_google() -> None:
    assert SEO_TITLE_MAX == 150  # Google Shopping title length
    assert SEO_DESCRIPTION_MAX == 320  # Shopify meta description field


# --- Series mapping -------------------------------------------------------

@pytest.mark.parametrize(("game", "language", "set_name", "series"), [
    ("Pokemon", "English", "Phantasmal Flames", "Mega Evolution"),
    ("Pokemon", "English", "Mega Evolution—Phantasmal Flames", "Mega Evolution"),
    ("Pokemon", "English", "Darkness Ablaze", "Sword & Shield"),
    ("Pokemon", "English", "Destined Rivals", "Scarlet & Violet"),
    ("Pokemon", None, "Obsidian Flames", "Scarlet & Violet"),
    ("Pokémon", "Japanese", "Terastal Festival ex", "Scarlet & Violet"),
    ("Pokemon", "Japanese", "MEGA Dream ex", "Mega Evolution"),
    ("Pokemon", "Japanese", "Ninja Spinner", "Mega Evolution"),
    ("Pokemon", "Japanese", "Nihil Zero", "Mega Evolution"),
    ("One Piece", "Japanese", "Egghead Crisis", "EB-04"),
    ("One Piece", "English", "Royal Blood", "OP-10"),
    ("One Piece", "Japanese", "Adventure on KAMI's Island", "OP-15"),
    ("One Piece", "English", "The Azure Sea’s Seven", "OP-14"),
    ("One Piece", "English", "Extra Booster: One Piece Heroine's Edition", "EB-03"),
    ("One Piece", "Japanese", "PRB02 - One Piece Card the Best Vol. 2", "PRB-02"),
    ("One Piece", "English", "Premium Booster", "PRB-01"),
    ("One Piece", "English", "Starter Deck 1: Straw Hat Crew", "ST-01"),
    ("One Piece", "English", "Starter Deck 26: PURPLE/BLACK Monkey.D.Luffy", "ST-26"),
    ("One Piece", "English", "Starter Deck EX: Luffy & Ace", "ST-30"),
    ("Dragon Ball Super", "English", "Supreme Rivalry Pre-Release Cards", "Masters"),
    ("Dragon Ball Super Fusion World", "English", "Wish For Shenron", "Fusion World"),
])
def test_known_sets_map_to_series(game, language, set_name, series) -> None:
    assert card_series(game, language, set_name) == series


@pytest.mark.parametrize(("game", "language", "set_name"), [
    ("Pokemon", "English", "Scarlet & Violet—Phantasmal Flames"),  # wrong prefix
    ("Pokemon", "English", "Ruler of the Black Flame"),  # Japanese-only name
    ("Pokemon", "Japanese", "Start Deck 100 Battle Collection"),  # not verified
    ("Pokemon", "English", "Base Set (Unlimited)"),
    ("Pokemon", "English", "Phantasmal Flame"),  # near miss is not a match
    ("One Piece", "English", "One Piece Promotion Cards"),
    ("One Piece", "English", "The World's Strongest Warriors Release Event Cards"),
    ("One Piece", "English", "Carrying On His Will: 3rd Anniversary Tournament Cards"),
    ("One Piece", "English", "Learn Together Deck Set"),
    ("One Piece", "English", "Starter Deck 99: Imaginary"),
    ("Magic: The Gathering", "English", "Foundations"),
    ("Pokemon", "English", None),
])
def test_unmapped_sets_return_no_series(game, language, set_name) -> None:
    assert card_series(game, language, set_name) == ""


def test_game_labels_and_rarity_codes() -> None:
    assert game_short_name("Pokemon") == "Pokémon TCG"
    assert game_full_name("Pokemon") == "Pokémon Trading Card Game"
    assert game_full_name("One Piece") == "One Piece Card Game"
    assert game_short_name("Lorcana") == "Lorcana"
    assert rarity_long_name("One Piece", "SEC") == "Secret Rare (SEC)"
    assert rarity_long_name("One Piece", "SER") == "SER"  # no fixed meaning: as stored
    assert rarity_long_name("Pokemon", "SR") == "SR"


# --- Publication contract still holds -------------------------------------

def _snapshot_for(plan, *, status="ACTIVE", seo=None, sku="INV-1"):
    return {
        "id": "gid://shopify/Product/1",
        "handle": "inv-1",
        "title": plan["title"],
        "descriptionHtml": plan["descriptionHtml"],
        "vendor": plan["vendor"],
        "productType": plan["productType"],
        "templateSuffix": None,
        "category": {"id": plan["category"]},
        "tags": list(plan["tags"]),
        "seo": dict(plan["seo"] if seo is None else seo),
        "metafields": {"nodes": [{"key": row["key"], "value": row["value"]} for row in plan["metafields"]]},
        "collections": {"nodes": [
            {"id": f"gid://c/{title}", "title": title} for title in plan["requiredCollections"]
        ]},
        "media": {"nodes": [{"id": "gid://shopify/MediaImage/1"}]},
        "status": status,
        "variants": {"nodes": [{
            "id": "gid://shopify/ProductVariant/1",
            "price": "4.99",
            "inventoryPolicy": "DENY",
            "inventoryQuantity": 1,
            "inventoryItem": {
                "id": "gid://shopify/InventoryItem/1", "sku": sku, "tracked": True,
                "requiresShipping": True,
                "measurement": {"weight": {"value": 20.0, "unit": "GRAMS"}},
            },
        }]},
    }


def _verify(plan, snapshot):
    return verify_remote_product(
        plan, snapshot,
        expected_price="4.99", expected_sku="INV-1",
        expected_collection_titles=set(plan["requiredCollections"]),
        expected_media_file_ids={"gid://shopify/MediaImage/1"},
        expected_quantity=1, expected_status="ACTIVE",
        expected_shipping_spec={"weight": {"value": 20.0, "unit": "GRAMS"}},
    )


@pytest.mark.parametrize("item", [
    _card(),
    _card(condition=None, grading_company="PSA", grade="10"),
    _card(game="One Piece", name="Aramaki", set_name="Wings of the Captain",
          card_number="OP06-043", variant="Foil", rarity="SR", language="Japanese"),
    _card(product_type="SEALED", name="Booster Box", seal_status="SEALED",
          catalogue_id="0123456789abcdef0123456789abcdef"),
])
def test_verify_accepts_the_new_text_and_flags_the_old(item) -> None:
    plan = build_shopify_product_plan(item)
    assert _verify(plan, _snapshot_for(plan))["complete"] is True
    old = {"title": "Tyranitar ex | 211/197 | Obsidian Flames | EN | Drop Rate",
           "description": "Old text."}
    blockers = _verify(plan, _snapshot_for(plan, seo=old))["blockers"]
    assert blockers == ["remote SEO title", "remote SEO description"]


def test_completeness_still_requires_seo_text() -> None:
    plan = build_shopify_product_plan(_card())
    plan["seo"] = {"title": "", "description": ""}
    result = product_completeness(
        plan, store_price_minor=499, inventory_code="INV-1", approved_media_count=1,
        existing_collection_titles=set(plan["requiredCollections"]),
        publication_configured=True, location_configured=True,
        shipping_profile={"active": True, "profile_key": "RAW_CARD",
                          "weight_value": 20, "weight_unit": "GRAMS"},
    )
    assert "SEO title" in result["blockers"] and "SEO description" in result["blockers"]


# --- SEO-only re-sync of live listings ------------------------------------

OLD_SEO = {"title": "Tyranitar ex | 211/197 | Obsidian Flames | EN | Drop Rate",
           "description": "Tyranitar ex, 211/197, from Obsidian Flames, Near Mint, English."}


class FakeShopify:
    """In-memory Shopify that records every write."""

    def __init__(self, products, *, truncate_title_to=None, fail_reads=0,
                 side_effect=None):
        self.products = products
        self.updates: list[tuple[str, dict]] = []
        self.truncate_title_to = truncate_title_to
        self.fail_reads = fail_reads
        self.side_effect = side_effect

    async def get_product_snapshot(self, product_id):
        if self.fail_reads:
            self.fail_reads -= 1
            raise ShopifyApiError("Shopify is unavailable", retryable=True)
        return copy.deepcopy(self.products[product_id])

    async def update_product(self, *, product_id, product):
        self.updates.append((product_id, copy.deepcopy(product)))
        seo = dict(product["seo"])
        if self.truncate_title_to:
            seo["title"] = seo["title"][: self.truncate_title_to]
        self.products[product_id]["seo"] = seo
        if self.side_effect:
            self.side_effect(self.products[product_id])
        return {"id": product_id}


def _row(gid, item, *, sku=None, pooled=False):
    return {
        "shopify_product_gid": gid,
        "link_sku": sku or item["inventory_code"],
        "listing_key": "shopify-pool:abc" if pooled else f"inventory:{item['inventory_code']}",
        "item": json.dumps(item),
    }


def _live(gid, item, *, seo=None, sku=None, status="ACTIVE"):
    plan = build_shopify_product_plan(item)
    snapshot = _snapshot_for(plan, status=status, seo=seo or OLD_SEO,
                             sku=sku or item["inventory_code"])
    snapshot["id"] = gid
    return snapshot


def _shop(n=3):
    rows, products = [], {}
    for index in range(n):
        item = _card(inventory_code=f"INV-{index}", card_number=f"{index:03d}/197")
        gid = f"gid://shopify/Product/{index}"
        rows.append(_row(gid, item))
        products[gid] = _live(gid, item)
    return rows, products


def _run(products, client, **kwargs):
    return asyncio.run(resync_seo_text(products, client=client, **kwargs))


def test_dry_run_counts_changes_and_writes_nothing() -> None:
    rows, products = _shop(3)
    client = FakeShopify(products)
    report = _run(group_products(rows), client, apply=False)
    assert report["mode"] == "DRY_RUN"
    assert report["counts"] == {"WOULD_UPDATE": 3}
    assert client.updates == []
    example = report["results"][0]
    assert example["before"]["title"] == OLD_SEO["title"]
    assert example["after"]["title"].startswith("Tyranitar ex 000/197 Ultra Rare Holofoil |")


def test_apply_sends_seo_only_and_running_twice_changes_nothing() -> None:
    rows, products = _shop(3)
    client = FakeShopify(products)
    first = _run(group_products(rows), client, apply=True)
    assert first["counts"] == {"UPDATED": 3}
    assert first["stopped"] is None
    assert all(set(payload) == {"seo"} for _, payload in client.updates)
    assert all(set(payload["seo"]) == {"title", "description"} for _, payload in client.updates)
    second = _run(group_products(rows), client, apply=True)
    assert second["counts"] == {"UNCHANGED": 3}
    assert len(client.updates) == 3


def test_limit_stops_after_n_changes_and_product_filter_targets_one() -> None:
    rows, products = _shop(3)
    client = FakeShopify(products)
    report = _run(group_products(rows), client, apply=True, limit=1)
    assert report["counts"] == {"UPDATED": 1, "NOT_REACHED": 2}
    gid = "gid://shopify/Product/2"
    only = _run(group_products(rows), client, apply=False, only_product_gid=gid)
    assert [row["product_gid"] for row in only["results"]] == [gid]
    with pytest.raises(ValueError):
        _run(group_products(rows), client, apply=False, only_product_gid="gid://shopify/Product/x")
    with pytest.raises(ValueError):
        _run(group_products(rows), client, apply=False, limit=0)


def test_pooled_copies_share_one_product_and_one_write() -> None:
    first = _card(inventory_code="INV-A")
    second = _card(inventory_code="INV-B")
    gid = "gid://shopify/Product/pool"
    rows = [_row(gid, first, sku="DRP-POOL", pooled=True), _row(gid, second, sku="DRP-POOL", pooled=True)]
    client = FakeShopify({gid: _live(gid, first, sku="DRP-POOL")})
    report = _run(group_products(rows), client, apply=True)
    assert report["counts"] == {"UPDATED": 1}
    assert report["results"][0]["pooled"] is True
    assert len(client.updates) == 1


def test_pooled_copies_that_disagree_are_never_written() -> None:
    gid = "gid://shopify/Product/pool"
    rows = [
        _row(gid, _card(inventory_code="INV-A"), sku="DRP-POOL", pooled=True),
        _row(gid, _card(inventory_code="INV-B", condition="Lightly Played"), sku="DRP-POOL", pooled=True),
    ]
    client = FakeShopify({gid: _live(gid, _card(), sku="DRP-POOL")})
    report = _run(group_products(rows), client, apply=True)
    assert report["results"][0] == {**report["results"][0], "status": "SKIPPED",
                                    "reason": "COPIES_DISAGREE_ON_TEXT"}
    assert client.updates == []


@pytest.mark.parametrize(("change", "reason"), [
    ({"status": "DRAFT"}, "REMOTE_NOT_ACTIVE"),
    ({"status": "ARCHIVED"}, "REMOTE_NOT_ACTIVE"),
    ({"sku": "INV-SOMEONE-ELSE"}, "REMOTE_SKU_DIFFERS"),
    ({"id": "gid://shopify/Product/other"}, "REMOTE_PRODUCT_ID_DIFFERS"),
    ({"variants": {"nodes": []}}, "REMOTE_NOT_ONE_VARIANT"),
    ({"variants": None}, "REMOTE_NOT_ONE_VARIANT"),
])
def test_wrong_or_stale_remote_product_is_skipped(change, reason) -> None:
    rows, products = _shop(1)
    gid = "gid://shopify/Product/0"
    if "sku" in change:
        products[gid]["variants"]["nodes"][0]["inventoryItem"]["sku"] = change["sku"]
    else:
        products[gid].update(change)
    client = FakeShopify(products)
    report = _run(group_products(rows), client, apply=True)
    assert report["results"][0]["status"] == "SKIPPED"
    assert report["results"][0]["reason"] == reason
    assert client.updates == []


def test_missing_remote_seo_is_treated_as_empty_and_filled() -> None:
    rows, products = _shop(1)
    products["gid://shopify/Product/0"]["seo"] = None
    client = FakeShopify(products)
    assert _run(group_products(rows), client, apply=True)["counts"] == {"UPDATED": 1}


def test_shopify_shortening_the_title_stops_the_run() -> None:
    rows, products = _shop(3)
    client = FakeShopify(products, truncate_title_to=70)
    report = _run(group_products(rows), client, apply=True)
    assert report["stopped"] == "READ_BACK_MISMATCH"
    assert report["counts"] == {"MISMATCH": 1}
    assert report["results"][0]["fields"] == ["seo"]
    assert len(client.updates) == 1  # the canary only


def test_any_other_field_changing_counts_as_mismatch() -> None:
    rows, products = _shop(2)

    def reprice(product):
        product["variants"]["nodes"][0]["price"] = "9.99"
        product["status"] = "DRAFT"

    client = FakeShopify(products, side_effect=reprice)
    report = _run(group_products(rows), client, apply=True)
    assert report["stopped"] == "READ_BACK_MISMATCH"
    assert report["results"][0]["fields"] == ["status", "price"]


def test_provider_errors_are_reported_and_three_in_a_row_stop() -> None:
    rows, products = _shop(5)
    client = FakeShopify(products, fail_reads=1)
    report = _run(group_products(rows), client, apply=True)
    assert report["counts"] == {"ERROR": 1, "UPDATED": 4}
    assert report["results"][0]["retryable"] is True
    rows, products = _shop(5)
    client = FakeShopify(products, fail_reads=5)
    report = _run(group_products(rows), client, apply=True)
    assert report["stopped"] == "SHOPIFY_ERRORS_IN_A_ROW"
    assert report["counts"] == {"ERROR": 3}
    assert client.updates == []


def test_invalid_item_json_fails_loudly() -> None:
    with pytest.raises(ValueError):
        group_products([{"shopify_product_gid": "g", "link_sku": "s", "listing_key": "k", "item": "[]"}])


def test_candidates_are_published_non_test_links_only() -> None:
    sql = " ".join(CANDIDATES_SQL.split())
    assert "sil.sync_state = 'PUBLISHED'" in sql
    assert "not sil.test_mode" in sql
    for verb in ("insert ", "update ", "delete ", "for update"):
        assert verb not in sql.casefold()


def test_script_defaults_to_dry_run_with_read_only_database() -> None:
    source = Path(__file__).resolve().parents[1] / "backend/scripts/resync_shopify_seo_text.py"
    text = source.read_text(encoding="utf-8")
    assert '"default_transaction_read_only": "on"' in text
    assert 'add_argument("--apply", action="store_true"' in text
    module = Path(__file__).resolve().parents[1] / "backend/app/shopify_seo_resync.py"
    body = module.read_text(encoding="utf-8")
    for call in ("set_product_status", "publish_product", "unpublish_product",
                 "update_variant", "set_inventory_quantity", "attach_file_to_product",
                 "add_product_to_collection", "create_product", "delete_product"):
        assert call not in body
