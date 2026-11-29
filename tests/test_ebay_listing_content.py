"""eBay listing content built by the backend (owner decision 29 Nov 2026)."""
from __future__ import annotations

import pytest

from app.ebay_sales import (
    EBAY_TITLE_MAX,
    _ebay_aspects,
    _ebay_description,
    _ebay_title,
    _inventory_payload,
)


def card(**changes):
    item = {
        "name": "Absol", "card_number": "063/094", "set_name": "Phantasmal Flames",
        "game": "Pokemon", "language": "English", "rarity": "Common",
        "variant": "Normal", "condition": "Near Mint", "grading_company": None,
        "grade": None, "inventory_code": "INV-ABC",
    }
    item.update(changes)
    return item


def test_title_reads_like_a_card_search_and_fits():
    title = _ebay_title(card())
    assert title == "Absol 063/094 Phantasmal Flames Pokemon English Near Mint"
    assert len(title) <= EBAY_TITLE_MAX


def test_title_keeps_variant_and_grade():
    assert "Reverse Holofoil Near Mint" in _ebay_title(card(variant="Reverse Holofoil"))
    graded = _ebay_title(card(grading_company="PSA", grade="10", condition=None))
    assert graded.endswith("PSA 10")


@pytest.mark.parametrize("name", [
    "And No One Else Can Have It! It's Our Memento of Adventure on Kami's Island",
    "Monkey.D.Luffy (3rd Anniversary Treasure Campaign Pack) Special Edition Foil",
    "A" * 120,
])
def test_long_titles_drop_least_useful_parts_and_never_cut_number_or_grade(name):
    title = _ebay_title(card(name=name, set_name="Adventure on Kami's Island",
                             game="One Piece", grading_company="PSA", grade="9",
                             condition=None))
    assert len(title) <= EBAY_TITLE_MAX
    assert "063/094" in title and title.endswith("PSA 9")
    assert "English" in title


def test_aspects_use_ebay_game_and_language_values():
    aspects = _ebay_aspects(card(game="One Piece", language="Japanese"))
    assert aspects["Game"] == ["One Piece Card Game"]
    assert aspects["Language"] == ["Japanese"]
    assert aspects["Graded"] == ["No"]
    assert "Features" not in aspects
    assert _ebay_aspects(card(language="EN"))["Language"] == ["English"]
    assert _ebay_aspects(card(variant="Foil"))["Features"] == ["Foil"]
    assert _ebay_aspects(card(game="Dragon Ball Super"))["Game"] == ["Dragon Ball Super Card Game"]
    assert _ebay_aspects(card(game="Unknown Game X"))["Game"] == ["Unknown Game X"]


def test_graded_aspects_leave_grader_and_grade_to_condition_descriptors():
    payload = _inventory_payload(
        card(grading_company="PSA", grade="10", condition=None, certificate_number="1"),
        image_urls=["https://cdn.shopify.com/a.jpg"],
    )
    assert payload["product"]["aspects"]["Graded"] == ["Yes"]
    assert "Professional Grader" not in payload["product"]["aspects"]
    assert {"name": "27501", "values": ["275010"]} in payload["conditionDescriptors"]


def test_description_is_branded_escaped_and_hides_internal_ids():
    html = _ebay_description(card(name='Evil <script>alert("x")</script>'))
    assert "Drop Rate" in html and "drop-rate-ebay-logo.png" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "INV-ABC" not in html
    assert "Ungraded, Near Mint or better" in html
    assert "DROP RATE LTD" in html
    assert len(html) < 4000  # eBay inventory item description limit


def test_stock_image_note_only_when_the_photo_is_stock():
    assert "stock image" in _ebay_description(card(stock_image=True))
    assert "stock image" not in _ebay_description(card(stock_image=False))
    assert "stock image" not in _ebay_description(card())


def test_raw_condition_payload_is_ungraded_near_mint():
    payload = _inventory_payload(card(), image_urls=["https://cdn.shopify.com/a.jpg"])
    assert payload["condition"] == "USED_VERY_GOOD"
    assert payload["conditionDescriptors"] == [{"name": "40001", "values": ["400010"]}]
