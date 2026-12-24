"""Uploaded eBay postage labels (owner decision 2 Dec 2026): pure rules and wiring.

The database, access and end-to-end behaviour is in tests/order_labels_postgres.py;
the screens are in tests/ui/order-labels.cjs.
"""
from __future__ import annotations

import io
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from PIL import Image

from app import order_labels as labels
from app import order_posting as op
from app.object_storage import ObjectStorageConfig, ObjectStorageError, S3ObjectStorage
from app.order_status import ADMIN_ORDERS_SQL
from app.owner_fulfillment import evaluate_dispatch_review, posting_state

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def _image(kind: str) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(out, format=kind)
    return out.getvalue()


def test_label_type_is_decided_by_content_only():
    assert labels.detect_label_type(PDF) == "pdf"
    assert labels.detect_label_type(_image("PNG")) == "png"
    assert labels.detect_label_type(_image("JPEG")) == "jpg"


@pytest.mark.parametrize("data", [
    b"", b"plain text", b"MZ\x90\x00", b"<html><script>x</script></html>", b"%PDF-1.4 no end marker",
    b"\x89PNG\r\n\x1a\n" + b"not really a png", b"\xff\xd8\xff" + b"not really a jpeg",
    _image("PNG")[:40], _image("GIF"), _image("WEBP"), _image("BMP"), b"GIF89a%PDF-",
])
def test_other_or_broken_files_are_refused(data):
    with pytest.raises(ValueError):
        labels.detect_label_type(data)


@pytest.mark.parametrize("service, sale_minor, warns", [
    ("ROYAL_MAIL_TRACKED_48", 7_500, False),          # the rule is "more than £75"
    ("ROYAL_MAIL_TRACKED_48", 7_501, True),
    ("ROYAL_MAIL_TRACKED_24", 20_000, True),
    ("OTHER_TRACKED", 20_000, True),
    ("ROYAL_MAIL_SPECIAL_DELIVERY", 20_000, False),
    ("ROYAL_MAIL_SPECIAL_DELIVERY", 500, False),      # better than required is fine
    ("OTHER_TRACKED", 500, False),
    ("ROYAL_MAIL_TRACKED_48", None, False),
])
def test_service_warning_follows_the_posting_rule_and_never_blocks(service, sale_minor, warns):
    warning = labels.service_warning(service, sale_minor)
    assert bool(warning) is warns
    if warns:
        assert "Royal Mail Special Delivery" in warning and "saved" in warning


def test_every_service_maps_to_a_posting_rule_service():
    from app.posting_rules import SERVICE_LABELS
    assert {s["meets"] for s in labels.SERVICES.values()} <= set(SERVICE_LABELS)
    assert labels.LABEL_SOURCE_CHANNELS == {"EBAY_SELLER_HUB_UPLOAD": "EBAY"}


LABEL = {"tracking_number": "AB123456789GB", "carrier": "Royal Mail", "service": "ROYAL_MAIL_TRACKED_48",
         "content_type": "application/pdf", "created_at": NOW}
EBAY = {"source": "EBAY", "order_status": "PAID", "physical_status": "SOLD", "source_reference": "12-1",
        "ebay_order_id": "12-1", "who_posts": "SELF", "posted_at": None, "tracking_number": None,
        "placed_at": NOW, "net_sale_minor": 692}
SHOPIFY = {"source": "SHOPIFY", "order_status": "PAID", "physical_status": "SOLD", "shopify_line_item_id": "46",
           "shopify_variant_gid": "gid://shopify/ProductVariant/1", "shopify_order_id": "8200",
           "source_reference": "8200", "who_posts": "SELF", "posted_at": None, "tracking_number": None}


def test_seller_sees_label_ready_or_label_on_its_way():
    base = posting_state(EBAY)
    assert base["can_mark_posted"] is True and base["post_by"] is not None
    waiting = labels.label_view(EBAY, None, labels_ready=True, founder=False, base=base)
    assert waiting["label"] == {"state": "WAITING", "text": "Label on its way", "can_print": False}
    assert waiting["can_mark_posted"] is False            # tracked always: no label, nothing to post yet
    ready = labels.label_view(EBAY, LABEL, labels_ready=True, founder=False, base=base)
    assert ready["label"]["text"] == "Label ready" and ready["label"]["can_print"] is True
    assert ready["label"]["service_label"] == "Royal Mail Tracked 48"
    assert ready["label"]["service_warning"] is None      # the warning is the founder's, not the seller's
    assert ready["can_mark_posted"] is True
    assert "object_key" not in ready["label"] and "sha256" not in ready["label"]
    delivered = labels.label_view({**EBAY, "delivered_at": NOW}, LABEL, labels_ready=True, founder=False, base=base)
    assert delivered["label"]["can_print"] is False


def test_founder_controls_follow_the_order_state():
    view = labels.label_view({**EBAY, "net_sale_minor": 9_000}, LABEL, labels_ready=True, founder=True)
    assert view["can_add_label"] and view["can_remove_label"] and "Special Delivery" in view["label"]["service_warning"]
    assert "can_mark_posted" not in view                 # the founder row keeps its own posting controls
    empty = labels.label_view(EBAY, None, labels_ready=True, founder=True)
    assert empty["can_add_label"] and not empty["can_remove_label"]
    for row in ({**EBAY, "order_status": "REFUNDED"}, {**EBAY, "delivered_at": NOW}):
        assert labels.label_view(row, None, labels_ready=True, founder=True)["can_add_label"] is False
    assert labels.label_view(EBAY, None, labels_ready=False, founder=True)["can_add_label"] is False


def test_shopify_lines_are_left_exactly_as_they_were():
    for founder in (True, False):
        assert labels.label_view(SHOPIFY, LABEL, labels_ready=True, founder=founder,
                                 base={"can_mark_posted": True}) == {"channel": "SHOPIFY", "label": None}
    without_source = {k: v for k, v in SHOPIFY.items() if k != "source"}
    assert posting_state(SHOPIFY) == posting_state(without_source)
    assert evaluate_dispatch_review(SHOPIFY) == evaluate_dispatch_review(without_source)
    assert posting_state(SHOPIFY)["can_mark_posted"] is True
    # A Shopify line is never rescued by an eBay link, and the other way round.
    assert posting_state({**SHOPIFY, "shopify_line_item_id": None, "ebay_order_id": "8200"})["can_mark_posted"] is False
    assert posting_state({**EBAY, "ebay_order_id": None, "shopify_line_item_id": "46",
                          "shopify_order_id": "12-1"})["can_mark_posted"] is False


@pytest.mark.parametrize("overrides, can_post", [
    ({}, True),
    ({"order_status": "REFUNDED"}, False),
    ({"order_status": "PARTIALLY_REFUNDED"}, False),
    ({"physical_status": "APPROVED"}, False),
    ({"ebay_order_id": None}, False),
    ({"ebay_order_id": "another-order"}, False),
    ({"who_posts": "DROP_RATE"}, False),
    ({"posted_at": NOW}, False),
])
def test_ebay_line_posting_state(overrides, can_post):
    assert posting_state({**EBAY, **overrides})["can_mark_posted"] is can_post


def test_ebay_line_review_uses_the_ebay_link_not_shopify():
    assert "SHOPIFY_ALLOCATION_INCOMPLETE" not in evaluate_dispatch_review(EBAY)["blockers"]
    assert "EBAY_ALLOCATION_INCOMPLETE" not in evaluate_dispatch_review(EBAY)["blockers"]
    for bad in ({"ebay_order_id": None}, {"ebay_order_id": "other"}):
        assert "EBAY_ALLOCATION_INCOMPLETE" in evaluate_dispatch_review({**EBAY, **bad})["blockers"]


def _sold_line(**overrides):
    row = {"source": "EBAY", "order_status": "PAID", "physical_status": "SOLD", "source_reference": "12-1",
           "ebay_order_id": "12-1", "shopify_order_id": None, "shopify_line_item_id": None}
    row.update(overrides)
    return row


def test_sold_line_check_accepts_a_linked_paid_ebay_sale_only():
    op._check_sold_line(_sold_line())
    for bad, text in (({"order_status": "REFUNDED"}, "cancelled, refunded"), ({"physical_status": "APPROVED"}, "not recorded as sold"),
                      ({"ebay_order_id": None}, "eBay order"), ({"ebay_order_id": "x"}, "eBay order")):
        with pytest.raises(HTTPException) as caught:
            op._check_sold_line(_sold_line(**bad))
        assert caught.value.status_code == 409 and text in caught.value.detail


def test_sold_line_check_is_unchanged_for_shopify_and_other_sources():
    good = {"source": "SHOPIFY", "order_status": "PAID", "physical_status": "SOLD", "source_reference": "8200",
            "shopify_order_id": "8200", "shopify_line_item_id": "46", "ebay_order_id": None}
    op._check_sold_line(good)
    for bad in ({"shopify_line_item_id": None}, {"shopify_order_id": "1"}, {"order_status": "REFUNDED"},
                {"source": "MANUAL"}, {"ebay_order_id": "8200", "shopify_line_item_id": None}):
        with pytest.raises(HTTPException) as caught:
            op._check_sold_line({**good, **bad})
        assert caught.value.status_code == 409
    with pytest.raises(HTTPException) as missing:
        op._check_sold_line(None)
    assert missing.value.status_code == 404


class _S3:
    def __init__(self):
        self.objects, self.puts = {}, []

    def get_object(self, Bucket, Key):  # noqa: N803
        if Key not in self.objects:
            error = Exception("missing")
            error.response = {"Error": {"Code": "NoSuchKey"}}
            raise error
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, **extra):  # noqa: N803
        self.objects[Key] = Body.read()
        self.puts.append({"Key": Key, **extra})


def _storage():
    client = _S3()
    return S3ObjectStorage(ObjectStorageConfig("https://example.storage.supabase.co/storage/v1/s3", "bucket",
                                               "eu-west-2", "k", "s"), client=client), client


def test_labels_are_stored_privately_by_content_hash_and_read_back_verified():
    storage, client = _storage()
    stored = storage.put_order_label(PDF, extension="pdf")
    assert stored["key"] == f"drop-rate/order-labels/{stored['sha256']}.pdf" and stored["size_bytes"] == len(PDF)
    assert client.puts == [{"Key": stored["key"], "ContentType": "application/pdf", "CacheControl": "no-store",
                            "Metadata": {"sha256": stored["sha256"]}}]
    assert storage.put_order_label(PDF, extension="pdf") == stored and len(client.puts) == 1   # same file, one object
    assert storage.read_order_label(stored["key"], expected_sha256=stored["sha256"], expected_size=len(PDF)) == PDF
    client.objects[stored["key"]] = PDF + b"x"
    with pytest.raises(ObjectStorageError):
        storage.read_order_label(stored["key"], expected_sha256=stored["sha256"], expected_size=len(PDF))


def test_label_storage_refuses_other_keys_types_sizes_and_never_signs():
    storage, _client = _storage()
    stored = storage.put_order_label(PDF, extension="pdf")
    with pytest.raises(ObjectStorageError):
        storage.signed_media_url(stored["key"])               # no bearer link for a label, ever
    for data, extension in ((b"", "pdf"), (b"x" * 5_000_001, "pdf"), (PDF, "exe"), (PDF, "webp")):
        with pytest.raises(ObjectStorageError):
            storage.put_order_label(data, extension=extension)
    for key in (f"drop-rate/private-media/{stored['sha256']}.pdf", f"drop-rate/order-labels/../{stored['sha256']}.pdf",
                f"drop-rate/order-labels/{'0' * 64}.pdf", stored["key"].replace(".pdf", ".png")):
        with pytest.raises(ObjectStorageError):
            storage.read_order_label(key, expected_sha256=stored["sha256"], expected_size=len(PDF))


def test_routes_are_wired_founder_only_for_writes_and_no_buyer_fields_are_read():
    main = (APP / "main.py").read_text(encoding="utf-8")
    assert "app.include_router(order_labels_router)" in main
    assert ("app.include_router(order_labels_admin_router, "
            "dependencies=[Depends(require_platform_admin_request)])") in main
    assert '<script src="/assets/order-labels.js?v=2" defer></script>' in main
    assert '<script src="/assets/order-labels.js?v=2" defer></script>' in (APP / "static" / "owner.html").read_text()
    source = (APP / "order_labels.py").read_text(encoding="utf-8")
    assert source.count("await require_platform_admin(connection)") >= 5
    assert '@admin_router.put("/{order_item_id}/label")' in source
    assert '@admin_router.delete("/{order_item_id}/label")' in source
    assert '@router.get("/to-ship/{order_item_id}/uploaded-label")' in source
    for forbidden in ("filename=payload", "signed_media_url", "generate_presigned_url", "buyer_name", "shipping_address"):
        assert forbidden not in source
    # Log lines carry the event and the order item only.
    for line in source.splitlines():
        if "log." in line:
            assert "tracking" not in line and "payload" not in line and "data" not in line, line
    for name in ("order-labels.js", "owner-fulfillment.js", "founder-orders.js"):
        subprocess.run(["node", "--check", str(APP / "static" / name)], check=True)


def test_founder_list_and_seller_list_include_ebay_sales_without_buyer_details():
    assert "o.source in ('SHOPIFY','EBAY','WHATNOT')" in ADMIN_ORDERS_SQL
    seller = (APP / "owner_fulfillment.py").read_text(encoding="utf-8")
    assert seller.count("o.source in ('SHOPIFY','EBAY','WHATNOT')") == 3      # both counts and the page agree
    for sql in (ADMIN_ORDERS_SQL.lower(), labels.LABEL_LINE_SQL.lower(), labels.EBAY_AWAITING_DELIVERY_SQL.lower()):
        for forbidden in ("email", "address", "customer", "phone", "buyer"):
            assert forbidden not in sql


def test_migration_is_additive_private_and_founder_written():
    sql = (ROOT / "database" / "migrations" / "20261202180000_order_item_labels.sql").read_text(encoding="utf-8").lower()
    assert "create table tcg.order_item_labels" in sql and "enable row level security" in sql
    assert "with check (tcg.is_platform_admin())" in sql and "using (owner_id in (select id from tcg.owners))" in sql
    assert "revoke delete on tcg.order_item_labels from tcg_api" in sql
    assert "revoke all on tcg.order_item_labels from anon, authenticated" in sql
    for forbidden in ("drop table", "alter table tcg.order_item_fulfilments", "truncate", "delete from", "disable row"):
        assert forbidden not in sql.split("begin;", 1)[1]


def test_assumed_delivery_window_for_ebay_matches_the_shared_rule():
    from app.posting_rules import may_assume_delivered
    posted = NOW - timedelta(days=5)
    assert may_assume_delivered(posted, NOW, None) and not may_assume_delivered(posted + timedelta(minutes=1), NOW, None)
