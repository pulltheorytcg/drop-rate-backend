"""Plan 18 finding F1: a listing shows the stock picture, never the scan.

Owner rule 29 Nov 2026: stock images are approved automatically for the
purpose of selling; the scanned photo is never uploaded to the shop.
"""
from __future__ import annotations

from uuid import uuid4

import pytest

from app import stock_listing_image as stock
from app.media_resolver import physical_photo_policy

OWNER, OTHER_OWNER, USER, ITEM, CAT = (uuid4() for _ in range(5))
URL = "https://www.onepiece-cardgame.com/images/cardlist/card/EB01-003_p2.png"


class Shopify:
    def __init__(self, states=("READY",), fail=None):
        self.states, self.fail, self.created, self.polled = list(states), fail, [], 0

    def _row(self):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {"id": "gid://shopify/MediaImage/1", "fileStatus": state,
                "image": {"url": "https://cdn.shopify.com/stock.png"} if state == "READY" else None}

    async def create_file_from_url(self, *, source_url, alt_text):
        if self.fail:
            raise self.fail
        self.created.append((source_url, alt_text))
        return self._row()

    async def get_file(self, file_id):
        self.polled += 1
        return self._row()


@pytest.fixture
def db(monkeypatch):
    state = {"item": {"id": ITEM, "catalogue_id": CAT, "language": "English", "grading_company": None, "grade": None,
                      "product_type": "CARD", "name": "Kid & Killer", "set_name": "Promotion card",
                      "card_number": "EB01-003", "variant": "EB01-003_p2", "catalogue_language": "English"},
             "assets": [], "url": URL, "inserts": [], "approvals": [], "files": [], "conflict": False,
             "source_bytes": None, "enlarged": [], "uploads": []}

    class Connection:
        async def fetchrow(self, sql, *args):
            if sql == stock.ITEM_SQL:
                assert args == (ITEM, OWNER)
                return state["item"]
            if sql == stock.INSERT_SQL:
                if state["conflict"]:
                    return None
                row = {"id": uuid4(), "owner_id": args[0], "catalogue_id": args[1], "source_type": args[2],
                       "source_provider": args[3], "public_source_url": args[6], "permission_evidence_url": args[7],
                       "media_language": args[8], "media_variant": args[9], "rights_basis": args[10],
                       "approved_by_user_id": args[11], "alt_text": args[12], "source_status_note": args[13],
                       "approval_status": "APPROVED", "rights_status": "VERIFIED",
                       "shopify_file_status": "NOT_UPLOADED", "shopify_file_gid": None}
                state["inserts"].append(row); state["assets"].append(row)
                return row
            if sql == stock.APPROVE_SQL:
                asset = next(a for a in state["assets"] if a["id"] == args[0])
                assert args[1] == OWNER and asset["approval_status"] == "PENDING"
                asset.update(approval_status="APPROVED", approved_by_user_id=args[2])
                state["approvals"].append(args[0])
                return asset
            if sql == stock.FILE_SQL:
                asset = next(a for a in state["assets"] if a["id"] == args[0])
                assert args[1] == asset["owner_id"]
                asset.update(shopify_file_status=args[2], shopify_file_gid=args[3], shopify_cdn_url=args[4])
                state["files"].append(args[2:5])
                return asset
            if sql == stock.ENLARGED_SQL:
                asset = next(a for a in state["assets"] if a["id"] == args[0])
                asset.update(content_sha256=args[2], source_status_note=(asset.get("source_status_note") or "")
                             + " · " + args[3])
                state["enlarged"].append(args[2:4])
                return asset
            raise AssertionError(sql)

        async def fetch(self, sql, *args):
            assert sql == stock.EXISTING_SQL and args == (CAT, "English", "EB01-003_p2", OWNER)
            return list(state["assets"])

    async def reference(connection, item):
        return state["url"]

    async def no_wait(seconds):
        return None

    async def fetch_source(url):
        return state["source_bytes"]

    async def upload_picture(client, picture, *, filename, alt_text):
        state["uploads"].append((picture.width, picture.height, alt_text))
        return {"id": "gid://shopify/MediaImage/2", "fileStatus": "READY",
                "image": {"url": "https://cdn.shopify.com/enlarged.jpg"}}

    monkeypatch.setattr(stock, "_reference_url", reference)
    monkeypatch.setattr(stock.sizing, "fetch_source", fetch_source)
    monkeypatch.setattr(stock.sizing, "upload_picture", upload_picture)
    monkeypatch.setattr(stock.asyncio, "sleep", no_wait)
    state["connection"] = Connection()
    return state


def _asset(**overrides):
    return {"id": uuid4(), "owner_id": OWNER, "approval_status": "APPROVED", "rights_status": "VERIFIED",
            "shopify_file_status": "READY", "shopify_file_gid": "gid://shopify/MediaImage/9",
            "public_source_url": URL, "alt_text": "Kid & Killer", **overrides}


async def _ensure(db, client=None):
    return await stock.ensure_stock_image(db["connection"], inventory_id=ITEM, owner_id=OWNER, user_id=USER,
                                          client=client or Shopify())


@pytest.mark.asyncio
async def test_new_card_gets_the_catalogue_picture_approved_and_staged(db):
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    row = db["inserts"][0]
    assert row["owner_id"] == OWNER and row["public_source_url"] == URL
    assert row["media_language"] == "English" and row["media_variant"] == "EB01-003_p2"
    assert row["approved_by_user_id"] == USER and row["source_type"] == "OFFICIAL_PROVIDER"
    # Provenance is recorded truthfully: where it came from, why it may be used, who decided.
    assert "www.onepiece-cardgame.com" in row["source_provider"]
    assert "CDPA 1988 s63" in row["rights_basis"] and "29 Nov 2026" in row["rights_basis"]
    assert row["permission_evidence_url"] == stock.LEGAL_BASIS_URL
    assert client.created == [(URL, row["alt_text"])]
    assert db["files"] == [("READY", "gid://shopify/MediaImage/1", "https://cdn.shopify.com/stock.png")]


@pytest.mark.asyncio
async def test_unofficial_host_is_not_labelled_official(db):
    db["url"] = "https://assets.tcgdex.net/en/sv/sv1/1/high.png"
    await _ensure(db)
    assert db["inserts"][0]["source_type"] == "LICENSED_PROVIDER"
    assert "assets.tcgdex.net" in db["inserts"][0]["source_provider"]


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [OWNER, OTHER_OWNER])
async def test_a_ready_picture_from_any_owner_is_reused_without_new_work(db, owner):
    db["assets"] = [_asset(owner_id=owner)]
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert not db["inserts"] and not client.created and not db["files"]


@pytest.mark.asyncio
async def test_a_picture_waiting_for_approval_is_approved_and_staged(db):
    db["assets"] = [_asset(approval_status="PENDING", shopify_file_status="NOT_UPLOADED", shopify_file_gid=None)]
    assert (await _ensure(db))["state"] == "READY"
    assert db["approvals"] == [db["assets"][0]["id"]] and not db["inserts"]


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [OWNER, OTHER_OWNER])
async def test_a_picture_a_person_rejected_is_never_overridden(db, owner):
    db["assets"] = [_asset(owner_id=owner, approval_status="REJECTED")]
    client = Shopify()
    answer = await _ensure(db, client)
    assert answer["state"] == "REJECTED" and "rejected" in answer["reason"]
    assert not db["inserts"] and not db["approvals"] and not client.created


@pytest.mark.asyncio
async def test_unverified_rights_are_not_approved(db):
    db["assets"] = [_asset(approval_status="PENDING", rights_status="PENDING")]
    assert (await _ensure(db))["state"] == "NONE" and not db["approvals"]


@pytest.mark.asyncio
async def test_no_trusted_catalogue_picture_means_no_listing_picture(db):
    db["url"] = None
    answer = await _ensure(db)
    assert answer["state"] == "NONE" and "no stock picture" in answer["reason"] and not db["inserts"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"grading_company": "PSA", "grade": "10"}, {"grade": "9"}, {"product_type": "COMIC"}, {"product_type": "SEALED"},
])
async def test_slabs_and_other_item_types_are_left_alone(db, change):
    db["item"].update(change)
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "SKIPPED"
    assert not db["inserts"] and not client.created


@pytest.mark.asyncio
async def test_copy_in_a_different_language_than_the_catalogue_entry_gets_no_picture(db):
    db["item"]["language"] = "Japanese"
    assert (await _ensure(db))["state"] == "NONE" and not db["inserts"]


@pytest.mark.asyncio
async def test_slow_shopify_processing_is_reported_as_preparing_and_resumes_later(db):
    client = Shopify(states=("PROCESSING",))
    answer = await _ensure(db, client)
    assert answer["state"] == "PREPARING" and "listed automatically" in answer["reason"]
    assert db["files"][-1][0] == "PROCESSING" and client.polled == stock.POLL_ATTEMPTS
    # The next attempt polls the same file instead of uploading a second one.
    client.states = ["READY"]
    assert (await _ensure(db, client))["state"] == "READY"
    assert len(client.created) == 1 and len(db["inserts"]) == 1


@pytest.mark.asyncio
async def test_shopify_failure_never_fails_the_sale(db):
    answer = await _ensure(db, Shopify(fail=RuntimeError("shopify down")))
    assert answer["state"] == "FAILED" and answer["reason"]


@pytest.mark.asyncio
async def test_two_sales_of_the_same_printing_at_once_do_not_make_two_pictures(db):
    db["conflict"] = True
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "PREPARING" and not client.created


@pytest.mark.asyncio
async def test_unknown_item_or_wrong_owner_is_skipped(db):
    db["item"] = None
    assert (await _ensure(db))["state"] == "SKIPPED"


# --- which listings may use the stock picture --------------------------------

CARD = {"product_type": "CARD", "condition": "Near Mint", "identity_confirmed": True, "store_price_minor": 30_000}


def test_raw_card_uses_the_stock_picture_whatever_it_is_worth(monkeypatch):
    monkeypatch.delenv("TCG_LISTING_STOCK_IMAGES_ONLY", raising=False)
    assert physical_photo_policy(CARD)["physicalPhotosRequired"] is False
    monkeypatch.setenv("TCG_LISTING_STOCK_IMAGES_ONLY", "false")
    assert physical_photo_policy(CARD)["physicalPhotosRequired"] is True


@pytest.mark.parametrize("change, reason", [
    ({"grading_company": "PSA", "grade": "10"}, "graded card"),
    ({"condition": "Lightly Played"}, "condition-specific raw card"),
    ({"identity_confirmed": False}, "identity not confirmed"),
])
def test_slabs_worn_and_unconfirmed_cards_still_need_their_own_photos(monkeypatch, change, reason):
    monkeypatch.delenv("TCG_LISTING_STOCK_IMAGES_ONLY", raising=False)
    policy = physical_photo_policy({**CARD, **change})
    assert policy["physicalPhotosRequired"] is True and reason in policy["reasons"]


def _jpeg(width, height):
    import io

    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (width, height), (9, 9, 9)).save(out, format="JPEG")
    return out.getvalue()


@pytest.mark.asyncio
async def test_new_listing_with_a_small_picture_gets_it_enlarged_to_500(db):
    """Owner decision 2 Dec 2026: new listings meet Google's 500px minimum automatically."""
    db["url"] = "https://cardtrader.com/uploads/blueprints/image/184828/android-20.jpg"
    db["source_bytes"] = _jpeg(251, 350)
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert client.created == []  # the small original is not uploaded
    assert db["uploads"] == [(500, 698, db["inserts"][0]["alt_text"])]
    assert db["files"] == [("READY", "gid://shopify/MediaImage/2", "https://cdn.shopify.com/enlarged.jpg")]
    sha, note = db["enlarged"][0]
    assert len(sha) == 64 and "251x350" in note and "500x698" in note
    assert db["inserts"][0]["public_source_url"] == db["url"]  # provenance: the real source stays recorded


@pytest.mark.asyncio
async def test_big_enough_picture_is_uploaded_from_its_source_unchanged(db):
    db["source_bytes"] = _jpeg(600, 838)
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert client.created == [(URL, db["inserts"][0]["alt_text"])] and db["uploads"] == [] and not db["enlarged"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [None, b"broken", "tiny"])
async def test_unreadable_unavailable_or_tiny_source_still_lists_with_the_original(db, source):
    # The sale never waits on the size fix; the #1162 rule keeps such a product off Google.
    db["source_bytes"] = _jpeg(180, 251) if source == "tiny" else source
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert client.created == [(URL, db["inserts"][0]["alt_text"])] and db["uploads"] == []


@pytest.mark.asyncio
async def test_failed_enlarged_upload_is_reported_and_retried_later(db, monkeypatch):
    db["source_bytes"] = _jpeg(251, 350)

    async def broken(*args, **kwargs):
        from app.shopify_client import ShopifyApiError
        raise ShopifyApiError("upload refused")

    monkeypatch.setattr(stock.sizing, "upload_picture", broken)
    assert (await _ensure(db))["state"] == "FAILED"
    assert db["inserts"][0]["shopify_file_status"] == "NOT_UPLOADED"  # next Sell tries again
