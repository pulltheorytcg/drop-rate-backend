from __future__ import annotations

from uuid import uuid4

import pytest

from app.quick_sell import (
    SELLER_CONFIRMATION_LIMIT_MINOR,
    _publication_reasons,
    identity_decision,
    sell_blockers,
)

CAT = str(uuid4())


def _item(**overrides):
    item = {
        "product_type": "CARD",
        "catalogue_id": CAT,
        "language": "English",
        "condition": "Near Mint",
        "grading_company": None,
        "grade": None,
        "identity_ready": False,
        "market_value_minor": 120,
        "recommended_retail_minor": 150,
    }
    item.update(overrides)
    return item


RUN = {"decision": "EXACT_CANDIDATE", "top_catalogue_id": CAT, "risk_flags": []}
FEEDBACK = {"outcome": "CONFIRMED_TOP", "selected_catalogue_id": CAT}


# --- what can be listed at all ---------------------------------------------

def test_near_mint_raw_card_with_price_and_language_has_no_blockers():
    assert sell_blockers(_item(), condition="Near Mint", price_minor=150) == []


@pytest.mark.parametrize("overrides, condition, price, reason", [
    ({}, "Lightly Played", 150, "Only Near Mint raw cards"),
    ({}, None, 150, "Choose the card's condition"),
    ({}, "Mint-ish", 150, "valid card condition"),
    ({}, "Near Mint", 99, "at least £1"),
    ({"language": ""}, "Near Mint", 150, "language"),
    ({"language": "Unknown"}, "Near Mint", 150, "language"),
    ({"product_type": "SEALED"}, None, 150, "single cards"),
])
def test_blockers_are_plain_language(overrides, condition, price, reason):
    reasons = sell_blockers(_item(**overrides), condition=condition, price_minor=price)
    assert any(reason in r for r in reasons), reasons


def test_graded_card_does_not_need_a_raw_condition():
    assert sell_blockers(_item(grading_company="PSA", grade="10", condition=None),
                         condition=None, price_minor=150) == []


# --- who may skip the human check -------------------------------------------

def test_already_confirmed_identity_goes_live():
    assert identity_decision(_item(identity_ready=True), founder=False, run=None,
                             feedback=None, price_minor=99999) == ("ALREADY_CONFIRMED", None)


def test_founder_confirmation_counts_as_the_human_check():
    assert identity_decision(_item(), founder=True, run=None, feedback=None,
                             price_minor=99999) == ("FOUNDER_CONFIRMED", None)


def test_seller_exact_match_under_limit_goes_live():
    basis, reason = identity_decision(_item(), founder=False, run=RUN, feedback=FEEDBACK, price_minor=150)
    assert basis == "SELLER_CONFIRMED_UNDER_LIMIT" and reason is None


@pytest.mark.parametrize("run, feedback", [
    ({**RUN, "decision": "NEEDS_REVIEW"}, FEEDBACK),
    ({**RUN, "decision": "NO_MATCH", "top_catalogue_id": None}, {**FEEDBACK, "outcome": "CORRECTED_BY_SEARCH"}),
    ({**RUN, "top_catalogue_id": str(uuid4())}, {**FEEDBACK, "outcome": "CORRECTED_TO_CANDIDATE"}),
    ({**RUN, "risk_flags": ["UNMAPPED_PROVIDER_CANDIDATE", "POOR_IMAGE_QUALITY"]}, FEEDBACK),
])
def test_seller_confirmation_counts_under_50_whatever_the_scanner_said(run, feedback):
    basis, reason = identity_decision(_item(), founder=False, run=run, feedback=feedback, price_minor=150)
    assert basis == "SELLER_CONFIRMED_UNDER_LIMIT" and reason is None


@pytest.mark.parametrize("item, run, feedback, price, expected", [
    (_item(), RUN, FEEDBACK, SELLER_CONFIRMATION_LIMIT_MINOR, "£50 or more"),
    (_item(market_value_minor=6_000), RUN, FEEDBACK, 150, "£50 or more"),
    (_item(recommended_retail_minor=5_000), RUN, FEEDBACK, 150, "£50 or more"),
    (_item(), {**RUN, "risk_flags": ["ART_TREATMENT_CONFLICT"]}, FEEDBACK, 150, "alternate art"),
    (_item(), {**RUN, "risk_flags": '["PROVIDER_PRINTING_AMBIGUITY"]'}, FEEDBACK, 150, "alternate art"),
    (_item(), {**RUN, "risk_flags": ["UNMAPPED_PROVIDER_CHALLENGER"]}, FEEDBACK, 150, "alternate art"),
    (_item(), RUN, {**FEEDBACK, "outcome": "REJECTED_ALL"}, 150, "confirm the exact version"),
    (_item(), RUN, {**FEEDBACK, "selected_catalogue_id": str(uuid4())}, 150, "confirm the exact version"),
    (_item(), RUN, None, 150, "confirm the exact version"),
    (_item(), None, None, 150, "confirm the exact version"),
    (_item(grading_company="PSA", grade="9"), RUN, FEEDBACK, 150, "graded"),
])
def test_unclear_or_valuable_cards_wait_for_a_person(item, run, feedback, price, expected):
    basis, reason = identity_decision(item, founder=False, run=run, feedback=feedback, price_minor=price)
    assert basis == "" and expected in reason


# --- publisher errors become short reasons ----------------------------------

def test_photo_blockers_become_a_photo_reason():
    reasons = _publication_reasons({"message": "x", "missing": ["first-party FRONT/BACK photos"]})
    assert any("front and back photos" in r for r in reasons)


def test_unknown_publisher_detail_is_passed_through_safely():
    assert _publication_reasons({"message": "Shopify product is not launch-complete."}) == [
        "Shopify product is not launch-complete."]
    assert _publication_reasons(None) == ["Shopify could not list the card yet."]
