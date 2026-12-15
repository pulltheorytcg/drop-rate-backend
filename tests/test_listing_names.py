"""English card and set names in listing text (owner decision 15 Dec 2026: "Yes, English titles")."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import listing_names as n
from app import listing_names_report as report
from app.shopify_completeness import (
    build_shopify_product_plan,
    product_description_html,
    product_handle,
    product_tags,
    product_title,
    seo_title,
)

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database/migrations/20261215150000_listing_english_names.sql"

EEVEE_LIB = {"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "Japanese", "provider_id": "SV5a-078",
             "name": "イーブイ", "card_number": "078/66", "set_id": "SV5a", "set_name": "クリムゾンヘイズ"}


def card(**extra):
    base = {"id": "1", "inventory_code": "INV-352AFEE4C5DC44D891D6644FACF3F8FD", "catalogue_id": "c",
            "product_type": "CARD", "game": "Pokemon", "name": "イーブイ", "set_name": "クリムゾンヘイズ",
            "card_number": "078/66", "variant": "Holofoil", "rarity": "Art Rare", "language": "Japanese",
            "catalogue_language": "Japanese", "condition": None, "grading_company": "PSA", "grade": "10",
            "seal_status": None, "store_price_minor": 6150, "library": EEVEE_LIB}
    base.update(extra)
    return base


def op_card(**extra):
    return card(game="One Piece", name="モンキー・D・ルフィ", set_name="ブースターパック 王族の血統【OP-10】",
                card_number="OP10-111", variant="Foil", rarity="R", condition="Near Mint", grading_company=None,
                grade=None, **extra)


def op_library(provider_id="OP10-111", **extra):
    return {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "Japanese",
            "provider_id": provider_id, "name": "モンキー・D・ルフィ", "card_number": "OP10-111", "set_id": "x",
            "set_name": "ブースターパック 王族の血統【OP-10】", **extra}


# --- names -----------------------------------------------------------------------------------------

def test_a_japanese_pokemon_card_reads_in_english_and_still_says_japanese():
    item = card()
    assert product_title(item) == "Eevee 078/066 Holofoil – Crimson Haze – Japanese – PSA 10"
    assert "japanese" in product_handle(item) and "eevee" in product_handle(item)
    assert "Eevee" in seo_title(item) and "Japanese" in seo_title(item)
    assert "Crimson Haze" in product_tags(item) and "Language:Japanese" in product_tags(item)
    assert "Eevee" in product_description_html(item) and "イーブイ" not in product_description_html(item)
    names = n.english_names(item)
    assert (names["name_basis"], names["set_basis"], names["number_basis"]) == (
        "POKEMON_SPECIES_TABLE", "JP_POKEMON_SET_TABLE", "PRINTED_JAPANESE_NUMBER")


def test_mega_and_ex_forms_come_from_the_species_table():
    lib = {**EEVEE_LIB, "provider_id": "M3-046", "name": "メガジガルデex", "card_number": "046/80", "set_id": "M3"}
    names = n.english_names(card(name="メガジガルデex", set_name="ムニキスゼロ", card_number="046/80", library=lib))
    assert (names["name"], names["set_name"], names["card_number"]) == ("Mega Zygarde ex", "Nihil Zero", "046/080")


def test_one_piece_takes_the_same_printing_id_english_name_then_the_twin():
    same_id = n.english_names(op_card(library=op_library(english_same_id=["Monkey.D.Luffy"])))
    assert same_id["name"] == "Monkey.D.Luffy" and same_id["name_basis"] == "LIBRARY_SAME_PRINTING_ID"
    twin = n.english_names(op_card(library=op_library(english_twins=[
        {"name": "Monkey.D.Luffy", "set_name": "BOOSTER PACK -ROYAL BLOOD- [OP-10]"}])))
    assert twin["name"] == "Monkey.D.Luffy" and twin["name_basis"] == "LIBRARY_ENGLISH_TWIN_BY_NUMBER"
    assert twin["set_name"] == "Royal Blood" and twin["set_basis"] == "LIBRARY_ENGLISH_TWIN_RELEASE"
    assert "Japanese" in product_title(op_card(library=op_library(english_same_id=["Monkey.D.Luffy"])))


def test_two_english_names_are_not_a_name():
    names = n.english_names(op_card(library=op_library(english_same_id=["Monkey.D.Luffy", "Luffy"],
                                                       english_twins=[{"name": "A"}, {"name": "B"}])))
    assert names["name"] == "モンキー・D・ルフィ" and names["name_basis"] == "KEPT_NO_EXACT_ENGLISH"


def test_no_exact_english_name_keeps_todays_text():
    item = card(library=None)
    names = n.english_names(item)
    assert names["name"] == "イーブイ" and names["name_basis"] == "KEPT_NO_EXACT_ENGLISH"
    assert names["set_name"] == "クリムゾンヘイズ" and names["set_basis"] == "KEPT_NO_EXACT_ENGLISH"
    assert product_title(item) == product_title(n.legacy(item))
    unknown_species = n.english_names(card(library={**EEVEE_LIB, "name": "ふしぎなアメ"}))
    assert unknown_species["name"] == "イーブイ"


def test_bandai_japanese_product_words_when_no_twin_release():
    names = n.english_names(op_card(library=op_library(english_same_id=["Monkey.D.Luffy"])))
    assert names["set_name"] == "Booster Pack [OP-10]" and names["set_basis"] == "BANDAI_JAPANESE_PRODUCT_WORDS"


# --- printing and set wording --------------------------------------------------------------------

@pytest.mark.parametrize("provider_id, name, expected", [
    ("OP10-111_p1", "Monkey.D.Luffy", "Monkey.D.Luffy (Parallel)"),
    ("OP10-111_p2", "Monkey.D.Luffy", "Monkey.D.Luffy (Parallel 2)"),
    ("OP10-111_p1", "Monkey.D.Luffy (111) (Parallel)", "Monkey.D.Luffy (111) (Parallel)"),
    ("OP10-111_p1", "Monkey.D.Luffy (Alternate Art)", "Monkey.D.Luffy (Alternate Art)"),
    ("OP10-111_r1", "Monkey.D.Luffy", "Monkey.D.Luffy (Reprint)"),
    ("OP10-111", "Monkey.D.Luffy", "Monkey.D.Luffy"),
])
def test_a_parallel_printing_says_so_once(provider_id, name, expected):
    lib = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
           "provider_id": provider_id}
    item = card(game="One Piece", name=name, set_name="Royal Blood", card_number="OP10-111", language="English",
                catalogue_language="English", library=lib)
    assert n.english_names(item)["name"] == expected
    assert product_title(item).startswith(expected)


@pytest.mark.parametrize("name, expected", [
    ("BOOSTER PACK -WISH FOR SHENRON- [FB07]", "Wish for Shenron"),
    ("BOOSTER PACK -ROYAL BLOOD- [OP-10]", "Royal Blood"),
    ("EXTRA BOOSTER -MEMORIAL COLLECTION- [EB-01]", "Memorial Collection"),
    ("Wish For Shenron", "Wish For Shenron"),
    ("Royal Blood", "Royal Blood"),
    ("Crimson Haze", "Crimson Haze"),
    ("Scarlet & Violet 151", "Scarlet & Violet 151"),
])
def test_official_set_titles_read_in_words_by_rule_only(name, expected):
    assert n.readable_set_name(name) == expected


def test_legacy_items_and_non_cards_are_unchanged():
    item = card()
    assert n.listing_view(n.legacy(item))["name"] == "イーブイ"
    sealed = card(product_type="SEALED", set_name="BOOSTER PACK -ROYAL BLOOD- [OP-10]")
    assert n.listing_view(sealed) is sealed
    view = n.listing_view(item)
    assert n.listing_view(view) is view and view["catalogue_name"] == "イーブイ"


def test_the_plan_uses_the_view_everywhere():
    plan = build_shopify_product_plan(card())
    assert plan["title"].startswith("Eevee 078/066")
    values = {m["key"]: m["value"] for m in plan["metafields"]}
    assert values["set_name"] == "Crimson Haze" and values["card_number"] == "078/066"
    assert values["language"] == "Japanese"


# --- eBay and Whatnot ------------------------------------------------------------------------------

def test_ebay_and_whatnot_use_the_english_names():
    from app.ebay_sales import _inventory_payload
    from app.whatnot_sales import _product_payload
    ebay = _inventory_payload(card(), image_urls=[])["product"]
    assert ebay["title"].startswith("Eevee 078/066") and "Japanese" in ebay["title"]
    whatnot = _product_payload(card(), image_urls=[], settings=SimpleNamespace(whatnot_dimension_profile_id="1"))
    assert whatnot["title"].startswith("Eevee 078/066 Crimson Haze") and "Japanese" in whatnot["title"]


# --- the database expression and the publish path -------------------------------------------------

def test_the_publication_context_migration_carries_the_same_library_sql():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert n.LIBRARY_SQL in sql and "'library', (select jsonb_build_object(" in sql
    assert "grant execute on function tcg.shopify_publication_context(uuid,uuid) to tcg_api" in sql
    assert "security definer" in sql and "set search_path to 'pg_catalog'" in sql
    for kept in ("'media_assets'", "'existing_link'", "'pooled_membership'", "'shipping_profiles'", "'owner_type'"):
        assert kept in sql


def test_relist_still_finds_a_product_under_its_old_rule_address():
    from app.shopify_pipeline import find_remote_listing
    item = card()
    old = product_handle(n.legacy(item))
    assert old != product_handle(item)
    asked = []

    class Shop:
        async def find_product_by_handle(self, handle):
            asked.append(handle)
            return {"id": "gid://shopify/Product/1", "handle": handle} if handle == old else None

    remote, handle = asyncio.run(find_remote_listing(Shop(), item=item))
    assert remote["handle"] == old and handle == product_handle(item) and asked[:2] == [handle, old]


# --- founder report ---------------------------------------------------------------------------------

def test_report_counts_listings_and_rows_that_would_read_differently():
    rows = [{"item": json.dumps(card()), "shopify_product_gid": "gid://1"},
            {"item": json.dumps(card(name="Eevee", set_name="Crimson Haze", card_number="078/066", library=None)),
             "shopify_product_gid": "gid://2"}]
    summary = report.summarise_listings(rows)
    assert summary["published_listings"] == 2 and summary["would_change"] == 1
    first = summary["first"][0]
    assert first["shopify_product_gid"] == "gid://1" and "title" in first["changed"]
    assert first["title_now"].startswith("イーブイ") and first["title_under_rule"].startswith("Eevee")
    catalogue = report.summarise_rows([
        {"id": "a", "product_type": "CARD", "name": "イーブイ", "set_name": "クリムゾンヘイズ", "card_number": "078/66",
         "library": EEVEE_LIB},
        {"id": "b", "product_type": "CARD", "name": "イーブイ", "set_name": "クリムゾンヘイズ", "card_number": "078/66",
         "library": None},
        {"id": "c", "product_type": "CARD", "name": "Eevee", "set_name": "Crimson Haze", "card_number": "078/066",
         "library": None}])
    assert catalogue["catalogue_rows_with_stock"] == 3 and catalogue["would_read_differently"] == 1
    assert catalogue["japanese_text_kept_no_exact_english"] == 1


def test_the_report_route_is_founder_only_and_read_only():
    from app.access_control import require_platform_admin_request
    assert any(dep.dependency is require_platform_admin_request for dep in report.router.dependencies)
    source = Path(report.__file__).read_text(encoding="utf-8")
    assert "readonly_snapshot=True" in source and "shopify_client" not in source
