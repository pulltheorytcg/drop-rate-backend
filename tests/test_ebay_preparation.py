from copy import deepcopy

import pytest

from app.seller_inventory_policy import ebay_preparation


def prepared():
    return dict(owner_type='FOUNDER', product_type='CARD', identity_ready=True,
                language='English', condition='Near Mint', store_price_minor=100,
                status='APPROVED', sale_intent='FOR_SALE', ebay_photos_ready=True,
                condition_review_status='VERIFIED_NEAR_MINT', intake_ready=True,
                ebay_shipping_ready=True)


def graded():
    return {**prepared(), 'condition': None, 'grading_company': 'PSA', 'grade': '10',
            'condition_review_status': 'VERIFIED_GRADED'}


def test_readiness_is_read_only_and_keeps_scope_separate_from_preparation():
    item = prepared(); before = deepcopy(item)
    result = ebay_preparation(item)
    assert result['completed'] == len(result['checks']) == 7
    assert result['scope_blocker'] is None and item == before
    item['owner_type'] = 'CONSIGNOR'
    result = ebay_preparation(item)
    assert result['completed'] == 7 and result['scope_blocker'] is None


@pytest.mark.parametrize('change,missing', [
    ({'identity_ready': False}, 'identity'), ({'language': None}, 'language'),
    ({'condition': 'Lightly Played'}, 'condition'), ({'store_price_minor': None}, 'price'),
    ({'sale_intent': 'PERSONAL_COLLECTION'}, 'approval'), ({'status': 'RESERVED'}, 'approval'),
    ({'intake_ready': False}, 'intake'), ({'ebay_shipping_ready': False}, 'shipping'),
])
def test_each_missing_requirement_is_an_actionable_step(change, missing):
    result = ebay_preparation({**prepared(), **change})
    step = next(s for s in result['checks'] if s['code'] == missing)
    assert not step['complete'] and step['next_step']
    assert result['completed'] == 6


def test_raw_card_needs_no_own_photos_or_photo_review_owner_decision_29_nov():
    item = {**prepared(), 'ebay_photos_ready': False, 'condition_review_status': 'NOT_REVIEWED'}
    result = ebay_preparation(item)
    assert {check['code'] for check in result['checks']}.isdisjoint({'photos', 'condition_review'})
    assert result['completed'] == len(result['checks'])


@pytest.mark.parametrize('change,missing', [
    ({'ebay_photos_ready': False}, 'photos'),
    ({'condition_review_status': 'NOT_REVIEWED'}, 'condition_review'),
])
def test_graded_copy_still_requires_its_own_photos_and_review(change, missing):
    assert ebay_preparation(graded())['completed'] == 9
    result = ebay_preparation({**graded(), **change})
    step = next(s for s in result['checks'] if s['code'] == missing)
    assert not step['complete'] and result['completed'] == 8
