"""Plan 18 WP-C: slabs added from their label and sealed products added by name.

They hold one person's typed facts, unreviewed, so they must stay out of the
shared catalogue and must not go on sale until Drop Rate links them.
"""
from __future__ import annotations

from datetime import date
from uuid import uuid4

import pytest

from app import catalogue_browser, catalogue_r2_live
from app.catalogue_r2_browse import build_browse_index
from app.owner_collectibles import CollectibleIntakeRequest
from app.quick_sell import identity_decision
from app.unlinked_items import (CHECK_REASON, LABEL_VARIANT, SEALED_VARIANT, UNLINKED_VARIANTS,
                                UNLINKED_VARIANTS_SQL, is_unlinked)


def test_markers_are_fixed_plain_text_and_safe_in_sql():
    assert UNLINKED_VARIANTS == (LABEL_VARIANT, SEALED_VARIANT)
    assert UNLINKED_VARIANTS_SQL == "('" + LABEL_VARIANT + "','" + SEALED_VARIANT + "')"
    assert all(len(value) <= 160 and "'" not in value for value in UNLINKED_VARIANTS)


@pytest.mark.parametrize("payload, variant", [
    ({"category": "GRADED_CARD", "grading_company": "PSA", "grade": "10", "certificate_number": "113437109",
      "new_catalogue": {"product_type": "CARD", "game": "Pokemon", "name": "Eevee", "set_name": "SV5a",
                        "card_number": "078", "language": "Japanese", "variant": "Alt art", "rarity": "AR"}},
     LABEL_VARIANT),
    ({"category": "SEALED", "seal_status": "SEALED",
      "new_catalogue": {"product_type": "SEALED", "game": "One Piece", "name": "Tin", "set_name": "Tins",
                        "language": "English", "variant": "Anything"}}, SEALED_VARIANT),
])
def test_the_server_sets_the_marker_whatever_the_screen_sends(payload, variant):
    request = CollectibleIntakeRequest.model_validate(payload)
    assert request.new_catalogue.variant == variant and request.new_catalogue.rarity == ""


def test_sports_and_figures_keep_their_own_variants():
    request = CollectibleIntakeRequest.model_validate({"category": "FIGURES", "new_catalogue": {
        "product_type": "FIGURE", "game": "x", "name": "x", "set_name": "x",
        "figure_details": {"system_code": "FIGURES", "manufacturer": "M", "franchise": "F", "character": "C",
                           "product_line": "L", "edition": "E", "release_year": 2024}}})
    assert request.new_catalogue.variant not in UNLINKED_VARIANTS


def test_shared_catalogue_queries_exclude_hand_entered_records():
    assert "p.variant not in " + UNLINKED_VARIANTS_SQL in catalogue_browser.SOURCE_CTE
    assert "p.variant not in " + UNLINKED_VARIANTS_SQL in catalogue_browser.SLAB_CATALOGUE_SQL
    assert "catalogue_products.variant not in " + UNLINKED_VARIANTS_SQL in catalogue_r2_live.chunk_sql("catalogue_products")
    assert UNLINKED_VARIANTS_SQL not in catalogue_r2_live.chunk_sql("catalogue_product_profiles")


def test_r2_browse_index_drops_them_too():
    def product(variant):
        return {"id": str(uuid4()), "product_type": "CARD", "game": "Pokemon", "name": "Eevee", "set_name": "SV5a",
                "card_number": "078", "variant": variant, "rarity": "", "language": "Japanese"}
    kept, label, sealed = product("Normal"), product(LABEL_VARIANT), {**product(SEALED_VARIANT), "product_type": "SEALED"}
    shared = {"reference_sets": [], "reference_cards": [], "reference_sealed_products": [],
              "catalogue_product_profiles": [], "catalogue_products": [kept, label, sealed]}
    keys = {row["key"] for row in build_browse_index(shared, today=date(2026, 11, 30)).entries}
    assert keys == {"c:" + kept["id"]}


def _item(**changes):
    return {"product_type": "CARD", "catalogue_id": str(uuid4()), "language": "Japanese", "condition": None,
            "grading_company": "PSA", "grade": "10", "identity_ready": False, "variant": LABEL_VARIANT,
            "market_value_minor": None, "recommended_retail_minor": None, **changes}


@pytest.mark.parametrize("checks", ["true", "false"])
def test_a_sellers_unlinked_slab_waits_for_drop_rate(monkeypatch, checks):
    monkeypatch.setenv("TCG_SELLER_LISTING_CHECK_ENABLED", checks)
    assert identity_decision(_item(), founder=False, run=None, feedback=None, price_minor=1000) == ("", CHECK_REASON)


def test_a_founders_own_unlinked_slab_is_their_own_check():
    assert identity_decision(_item(), founder=True, run=None, feedback=None, price_minor=1000)[0] == "FOUNDER_CONFIRMED"


def test_a_linked_card_is_unaffected(monkeypatch):
    monkeypatch.delenv("TCG_SELLER_LISTING_CHECK_ENABLED", raising=False)
    assert identity_decision(_item(variant="Normal"), founder=False, run=None, feedback=None, price_minor=1000)[1] is None
    assert not is_unlinked({"variant": "Normal"}) and not is_unlinked(None) and is_unlinked({"variant": f" {SEALED_VARIANT} "})
