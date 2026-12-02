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


@pytest.fixture(autouse=True)
def _seller_check_switched_on(monkeypatch):
    # These tests describe the optional Drop Rate check (plan 16 WP-B). Since
    # plan 18 WP-A it is off by default ("Auto approve all"); the default is
    # covered in tests/test_seller_auto_approve.py.
    monkeypatch.setenv("TCG_SELLER_LISTING_CHECK_ENABLED", "true")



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
    # Plan 23 WP-S: two storage-catalogue printings share the collector number.
    (_item(), {**RUN, "risk_flags": ["STORAGE_REFERENCE_CANDIDATE", "STORAGE_REFERENCE_AMBIGUOUS_PRINTING"]},
     {**FEEDBACK, "outcome": "CORRECTED_BY_SEARCH"}, 150, "alternate art"),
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


# --- a seller-only confirmation never covers a £50+ listing ------------------

def test_seller_confirmed_card_relisted_at_50_or_more_waits_for_a_person():
    item = _item(identity_ready=True)
    basis, reason = identity_decision(item, founder=False, run=None, feedback=None,
                                      price_minor=SELLER_CONFIRMATION_LIMIT_MINOR,
                                      prior_basis="SELLER_CONFIRMED_UNDER_LIMIT")
    assert basis == "" and "£50 or more" in reason


def test_seller_confirmed_card_relisted_under_50_stays_confirmed():
    assert identity_decision(_item(identity_ready=True), founder=False, run=None, feedback=None,
                             price_minor=4_999, prior_basis="SELLER_CONFIRMED_UNDER_LIMIT"
                             ) == ("ALREADY_CONFIRMED", None)


def test_seller_confirmed_card_whose_value_rose_past_50_waits_for_a_person():
    item = _item(identity_ready=True, market_value_minor=7_500)
    basis, reason = identity_decision(item, founder=False, run=None, feedback=None, price_minor=150,
                                      prior_basis="SELLER_CONFIRMED_UNDER_LIMIT")
    assert basis == "" and "£50 or more" in reason


def test_drop_rate_confirmed_card_can_be_listed_at_any_price():
    assert identity_decision(_item(identity_ready=True), founder=False, run=None, feedback=None,
                             price_minor=99_999, prior_basis=None) == ("ALREADY_CONFIRMED", None)


def test_founder_is_not_held_by_a_seller_only_marker():
    assert identity_decision(_item(identity_ready=True), founder=True, run=None, feedback=None,
                             price_minor=99_999, prior_basis="SELLER_CONFIRMED_UNDER_LIMIT"
                             ) == ("ALREADY_CONFIRMED", None)


@pytest.mark.parametrize("source, expected", [
    ({"quick_sell": {"identity_basis": "SELLER_CONFIRMED_UNDER_LIMIT"}}, True),
    ('{"quick_sell": {"identity_basis": "SELLER_CONFIRMED_UNDER_LIMIT"}}', True),
    ({"quick_sell": {"identity_basis": "FOUNDER_CONFIRMED"}}, False),
    ({"quick_sell": {"identity_basis": None}}, False),
    ({}, False), (None, False), ("not json", False),
])
def test_seller_only_identity_reads_the_last_quick_sell_basis(source, expected):
    from app.quick_sell import seller_only_identity
    assert seller_only_identity(source) is expected


# --- re-pricing a live seller-confirmed card ---------------------------------

SELLER_ACCESS = {"owner_type": "CONSIGNOR", "access_role": "OWNER"}
FOUNDER_ACCESS = {"owner_type": "FOUNDER", "access_role": "PLATFORM_ADMIN", "business_allowed": True}
SELLER_ONLY = {"quick_sell": {"identity_basis": "SELLER_CONFIRMED_UNDER_LIMIT"}}


@pytest.mark.parametrize("item, access, price, expected", [
    ({"status": "APPROVED", "source_record": SELLER_ONLY}, SELLER_ACCESS, 5_000, True),
    ({"status": "APPROVED", "source_record": '{"quick_sell": {"identity_basis": "SELLER_CONFIRMED_UNDER_LIMIT"}}'},
     SELLER_ACCESS, 30_000, True),
    ({"status": "APPROVED", "source_record": SELLER_ONLY}, SELLER_ACCESS, 4_999, False),
    ({"status": "APPROVED", "source_record": SELLER_ONLY}, FOUNDER_ACCESS, 30_000, False),
    ({"status": "APPROVED", "source_record": {"quick_sell": {"identity_basis": None}}}, SELLER_ACCESS, 30_000, False),
    ({"status": "APPROVED", "source_record": None}, SELLER_ACCESS, 30_000, False),
    ({"status": "DRAFT", "source_record": SELLER_ONLY}, SELLER_ACCESS, 30_000, False),
    ({"status": "APPROVED", "source_record": SELLER_ONLY}, SELLER_ACCESS, None, False),
])
def test_live_seller_confirmed_card_cannot_be_repriced_to_50_or_more(item, access, price, expected):
    from app.owner_inventory import seller_confirmed_price_over_limit
    assert seller_confirmed_price_over_limit(item, access, price) is expected


def test_price_limit_constants_stay_in_step():
    from app import owner_inventory, quick_sell
    assert owner_inventory.SELLER_CONFIRMATION_LIMIT_MINOR == quick_sell.SELLER_CONFIRMATION_LIMIT_MINOR
    assert owner_inventory.SELLER_BASIS_UNDER_LIMIT == quick_sell.SELLER_BASIS_UNDER_LIMIT
