"""Owner rule, 21 Dec 2026: a scan photo is never shown outside the scanner."""
from __future__ import annotations

import asyncio
import inspect
import re
from pathlib import Path

import pytest

from app import api, comic_photo_review, inventory_reference_media, media_resolver, scan_photo_rule
from app.scan_photo_rule import is_scan_photo, scan_photo_sql

APP = Path(__file__).resolve().parents[1] / "backend" / "app"
SCAN = '{"filename": "scan-front.jpg", "identity_sha256": "abc", "identity_version": 2}'
OWN = '{"filename": "image.jpg", "identity_sha256": "abc"}'
ITEM, OWNER = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"


@pytest.mark.parametrize("reference,expected", [
    (SCAN, True), ('{"filename": "SCAN-BACK.PNG"}', True), ({"filename": "scan-front.webp"}, True),
    (OWN, False), ({"filename": "own.jpg"}, False),
    # Origin unreadable: treated as a scan photo, so the rule fails closed.
    (None, True), ("", True), ("not json", True), ('{"filename": ""}', True), ('{"filename": 7}', True),
    ("[]", True), ('{"name": "image.jpg"}', True),
])
@pytest.mark.parametrize("source", ["FOUNDER_UPLOAD", "CONSIGNOR_UPLOAD"])
def test_upload_is_a_scan_photo_unless_its_recorded_name_says_otherwise(reference, expected, source):
    assert is_scan_photo({"source_type": source, "source_reference": reference}) is expected


@pytest.mark.parametrize("source", ["OFFICIAL_PROVIDER", "LICENSED_PROVIDER", "", None])
def test_stock_and_grader_pictures_are_never_scan_photos(source):
    assert is_scan_photo({"source_type": source, "source_reference": SCAN}) is False


def test_sql_condition_agrees_with_the_python_rule():
    sql = scan_photo_sql("ma")
    known, scan = re.findall(r"~\*? '([^']+)'", sql)
    for reference in (SCAN, OWN, "", "not json", '{"filename": ""}', '{"filename":"scan-back.jpg"}',
                      '{"filename": "Scan-front.jpg"}', '{"name": "image.jpg"}'):
        blocked = not (re.search(known, reference) and not re.search(scan, reference, re.I))
        assert blocked is is_scan_photo({"source_type": "FOUNDER_UPLOAD", "source_reference": reference}), reference
    assert "ma.source_type in ('FOUNDER_UPLOAD','CONSIGNOR_UPLOAD')" in sql
    with pytest.raises(ValueError):
        scan_photo_sql("ma; drop")


def test_every_reader_that_can_show_a_copy_photo_applies_the_rule():
    assert f"and not {scan_photo_sql('ma')}" in inventory_reference_media.MEDIA_SQL
    assert "{SCAN}" not in inventory_reference_media.MEDIA_SQL
    # Founder HQ's grid also reads photos that are not approved yet.
    assert 'and not {scan_photo_sql("ma")}' in (APP / "api.py").read_text()
    assert api.scan_photo_sql is scan_photo_sql
    review = (APP / "comic_photo_review.py").read_text()
    assert review.count('and not """ + scan_photo_sql("m") + """') == 2


def test_a_scan_photo_cannot_be_approved():
    source = inspect.getsource(comic_photo_review._decide_photo)
    refusal = source.index("if is_scan_photo(asset):")
    assert source.index('payload.decision == "APPROVE"') < refusal < source.index("approval_status='APPROVED'")
    assert "raise HTTPException(409, SCAN_PHOTO_REFUSAL)" in source


class Connection:
    def __init__(self, rows):
        self.rows = rows

    async def fetch(self, sql, *args):
        return self.rows

    async def execute(self, *args):
        raise AssertionError("the selector never writes")


def _asset(**extra):
    return {"inventory_id": ITEM, "id": "a", "scope": "INVENTORY_ITEM", "capture_context": "RAW_UNSLEEVED",
            "approval_status": "APPROVED", "source_provider": "Drop Rate", "source_type": "CONSIGNOR_UPLOAD",
            "rights_tier": "FIRST_PARTY_CAPTURE", "shopify_cdn_url": "https://cdn.shopify.com/scan.jpg",
            "public_source_url": None, **extra}


def test_collection_never_shows_an_approved_scan_photo_and_keeps_the_stock_picture():
    item = {"id": ITEM, "product_type": "CARD", "reference_image_url": "https://assets.tcgdex.net/x/high.webp"}
    stock = _asset(id="b", scope="CANONICAL_CARD", capture_context=None, source_type="LICENSED_PROVIDER",
                   rights_tier="STOREFRONT_ALLOWED", shopify_cdn_url="https://cdn.shopify.com/stock.jpg")
    rows = [_asset(source_reference=SCAN), _asset(source_reference=None), stock]
    asyncio.run(inventory_reference_media.add_shared_inventory_media(Connection(rows), [item]))
    assert item["image_url"] == "https://cdn.shopify.com/stock.jpg"
    assert item["card_image_scope"] == "CANONICAL_CARD"
    assert "scan.jpg" not in repr(item)


def test_slab_falls_back_to_the_grader_photo_not_the_scan_photo():
    item = {"id": ITEM, "product_type": "CARD", "grading_company": "PSA", "grade": "10",
            "certificate_number": "12345678"}
    grader = _asset(id="g", capture_context="GRADED_SLAB", source_type="OFFICIAL_PROVIDER", source_provider="PSA",
                    rights_tier="INTERNAL_REFERENCE_ONLY", shopify_cdn_url="https://cdn.shopify.com/psa.jpg")
    rows = [_asset(capture_context="GRADED_SLAB", source_reference=SCAN), grader]
    asyncio.run(inventory_reference_media.add_shared_inventory_media(Connection(rows), [item]))
    assert item["image_url"] == "https://cdn.shopify.com/psa.jpg"
    assert item["reference_image_status"] == "GRADER_CERTIFICATE_REFERENCE"


def _listing_photo(reference):
    return {"id": "p", "scope": "INVENTORY_ITEM", "inventory_id": ITEM, "owner_id": OWNER, "side": "FRONT",
            "source_type": "FOUNDER_UPLOAD", "source_reference": reference, "rights_tier": "FIRST_PARTY_CAPTURE",
            "media_kind": "IMAGE", "approval_status": "APPROVED", "rights_status": "VERIFIED",
            "source_status": "ACTIVE", "revoked_at": None, "shopify_file_status": "READY",
            "capture_context": "RAW_UNSLEEVED", "shopify_cdn_url": "https://cdn.shopify.com/s/files/p.jpg"}


def test_a_scan_photo_is_never_a_listing_picture():
    item = {"id": ITEM, "owner_id": OWNER, "product_type": "CARD"}
    assert media_resolver._ebay_physical_candidates(item, [_listing_photo(SCAN)]) == {}
    assert media_resolver._ebay_physical_candidates(item, [_listing_photo(None)]) == {}
    assert "FRONT" in media_resolver._ebay_physical_candidates(item, [_listing_photo(OWN)])
    source = inspect.getsource(media_resolver._inventory_capture_candidates)
    assert "and not is_scan_photo(asset)" in source


def test_the_rule_reads_only_and_stored_scan_photos_are_left_alone():
    source = inspect.getsource(scan_photo_rule).lower()
    for word in ("update ", "delete ", "insert ", "execute(", "revoked"):
        assert word not in source.split('"""', 2)[2]
