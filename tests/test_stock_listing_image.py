"""Plan 18 finding F1: a listing shows the stock picture, never the scan.

Owner rule 29 Nov 2026: stock images are approved automatically for the
purpose of selling; the scanned photo is never uploaded to the shop.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app import stock_listing_image as stock
from app.shopify_client import ShopifyApiError, ShopifyFileNotFound
from app.media_resolver import physical_photo_policy

OWNER, OTHER_OWNER, USER, ITEM, CAT = (uuid4() for _ in range(5))
URL = "https://www.onepiece-cardgame.com/images/cardlist/card/EB01-003_p2.png"


STAGED = "https://shopify-staged-uploads.storage.googleapis.com/tmp/"


class Shopify:
    """Fake Shopify. Files made from a staged upload keep their name in the URL (as Shopify does)."""

    def __init__(self, states=("READY",), fail=None, staged_state="READY", staged_fail=None):
        self.states, self.fail, self.created, self.polled = list(states), fail, [], 0
        self.staged_state, self.staged_fail, self.named = staged_state, staged_fail, {}

    def _row(self):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return {"id": "gid://shopify/MediaImage/1", "fileStatus": state,
                "image": {"url": "https://cdn.shopify.com/stock.png"} if state == "READY" else None}

    async def create_file_from_url(self, *, source_url, alt_text):
        if source_url.startswith(STAGED):
            if self.staged_fail:
                raise self.staged_fail
            name = source_url[len(STAGED):]
            width, height = (int(v) for v in name.rsplit("-", 1)[1].split(".")[0].split("x"))
            row = {"id": f"gid://shopify/MediaImage/{2 + len(self.named)}", "fileStatus": self.staged_state,
                   "image": {"url": f"https://cdn.shopify.com/s/files/1/{name}?v=1", "width": width,
                             "height": height}}
            self.named[name] = row
            self.created.append(("STAGED", name))
            return row
        if self.fail:
            raise self.fail
        self.created.append((source_url, alt_text))
        return self._row()

    async def find_image_files(self, *, filename):
        return [dict(self.named[filename], fileStatus="READY")] if filename in self.named else []

    async def get_file(self, file_id):
        self.polled += 1
        return self._row()


@pytest.fixture
def db(monkeypatch):
    state = {"item": {"id": ITEM, "catalogue_id": CAT, "language": "English", "grading_company": None, "grade": None,
                      "product_type": "CARD", "name": "Kid & Killer", "set_name": "Promotion card",
                      "card_number": "EB01-003", "variant": "EB01-003_p2", "catalogue_language": "English"},
             "assets": [], "url": URL, "inserts": [], "approvals": [], "files": [], "conflict": False,
             "source_bytes": None, "enlarged": [], "staged": [], "pending": [], "fetches": [], "probes": [],
             "probe": (600, 838), "known": None, "file_sql_fail": 0, "errors": [],
             "member": True, "fn_creates": [], "fn_records": [], "marked": set()}

    class Connection:
        async def fetchval(self, sql, *args):
            if sql == stock.MEMBER_SQL:
                assert args == (OWNER,)
                return state["member"]
            if sql == stock.CREATE_FN_SQL:
                # The database function's own guards are tested against PostgreSQL.
                inventory_id, owner_id, url, language, variant, alt = args
                if state["conflict"]:
                    return None
                row = {"id": uuid4(), "owner_id": owner_id, "catalogue_id": CAT, "source_type": "OFFICIAL_PROVIDER",
                       "public_source_url": url, "media_language": language, "media_variant": variant,
                       "alt_text": alt, "approval_status": "APPROVED", "rights_status": "VERIFIED",
                       "source_status_note": "Catalogue reference picture; created by the listing sync",
                       "shopify_file_status": "NOT_UPLOADED", "shopify_file_gid": None}
                state["fn_creates"].append(args); state["assets"].append(row); state["marked"].add(row["id"])
                return row["id"]
            if sql == stock.RECORD_FN_SQL:
                media_id, status, gid, cdn, error, sha, clear, note = args
                if media_id not in state["marked"]:
                    raise PermissionError("Not a stock picture created by the listing sync")
                asset = next(a for a in state["assets"] if a["id"] == media_id)
                asset.update(shopify_file_status=status, shopify_file_gid=gid, shopify_error=error)
                if cdn:
                    asset["shopify_cdn_url"] = cdn
                state["fn_records"].append(args)
                return media_id
            raise AssertionError(sql)

        async def fetchrow(self, sql, *args):
            if sql == "select * from tcg.media_assets where id=$1":
                return next((a for a in state["assets"] if a["id"] == args[0]), None)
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
                if state["file_sql_fail"]:
                    state["file_sql_fail"] -= 1
                    raise RuntimeError("database went away")
                asset = next(a for a in state["assets"] if a["id"] == args[0])
                assert args[1] == asset["owner_id"]
                asset.update(shopify_file_status=args[2], shopify_file_gid=args[3], shopify_cdn_url=args[4])
                state["files"].append(args[2:5])
                state["errors"].append(args[5])
                asset["shopify_error"] = args[5]
                return asset
            if sql == stock.ENLARGED_SQL:
                asset = next(a for a in state["assets"] if a["id"] == args[0])
                asset.update(content_sha256=args[2], source_status_note=(asset.get("source_status_note") or "")
                             + " · " + args[3])
                state["enlarged"].append(args[2:4])
                return asset
            if sql == stock.PENDING_SQL:
                asset = next(a for a in state["assets"] if a["id"] == args[0])
                asset.update(source_status_note=(asset.get("source_status_note") or "") + " · " + args[2])
                if args[3]:
                    asset["content_sha256"] = None
                state["pending"].append(args[2])
                return asset
            raise AssertionError(sql)

        async def fetch(self, sql, *args):
            assert sql == stock.EXISTING_SQL and args == (CAT, "English", "EB01-003_p2", OWNER)
            return list(state["assets"])

    async def reference(connection, item):
        return state["url"]

    async def no_wait(seconds):
        return None

    async def fetch_source(url, *, timeout_seconds):
        state["fetches"].append((url, timeout_seconds))
        source = state["source_bytes"]
        return await source() if callable(source) else source

    async def probe_size(url, *, timeout_seconds):
        state["probes"].append((url, timeout_seconds))
        return state["probe"]

    async def stage_picture(client, picture, filename, *, transfer_seconds):
        if state.get("stage_fail"):
            raise state["stage_fail"]
        state["staged"].append((picture.width, picture.height, filename, transfer_seconds))
        return STAGED + filename

    monkeypatch.setattr(stock, "_reference_url", reference)
    monkeypatch.setattr(stock.sizing, "fetch_source", fetch_source)
    monkeypatch.setattr(stock.sizing, "probe_size", probe_size)
    monkeypatch.setattr(stock.sizing, "known_size", lambda url: state["known"])
    monkeypatch.setattr(stock.sizing, "stage_picture", stage_picture)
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
@pytest.mark.parametrize("change", [{"product_type": "COMIC"}, {"product_type": "SEALED"}])
async def test_other_item_types_are_left_alone(db, change):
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


def _small(db):
    db["url"] = "https://cardtrader.com/uploads/blueprints/image/184828/android-20.jpg"
    db["probe"] = (251, 350)
    db["source_bytes"] = _jpeg(251, 350)


@pytest.mark.asyncio
async def test_new_listing_with_a_small_picture_gets_it_enlarged_to_500(db):
    """Owner decision 2 Dec 2026: new listings meet Google's 500px minimum automatically."""
    _small(db)
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    (width, height, name, transfer_seconds), = db["staged"]
    assert (width, height) == (500, 698) and transfer_seconds == stock.SELL_TRANSFER_SECONDS
    assert client.created == [("STAGED", name)]  # the small original is not uploaded
    assert db["fetches"] == [(db["url"], stock.SELL_SOURCE_SECONDS)]
    assert db["files"][0][:2] == ("READY", "gid://shopify/MediaImage/2") and name in db["files"][0][2]
    sha, note = db["enlarged"][0]
    assert len(sha) == 64 and "251x350" in note and "500x698" in note
    assert db["pending"] == []
    assert db["inserts"][0]["public_source_url"] == db["url"]  # provenance: the real source stays recorded


@pytest.mark.asyncio
@pytest.mark.parametrize("known,probe", [((600, 838), None), (None, (600, 838))])
async def test_picture_already_known_to_be_500px_is_never_downloaded(db, known, probe):
    # Review of #1203: Sell must not download a picture that is already big enough.
    db["known"], db["probe"], db["source_bytes"] = known, probe, _jpeg(600, 838)
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert db["fetches"] == [] and db["staged"] == [] and not db["enlarged"] and db["pending"] == []
    assert db["probes"] == ([] if known else [(URL, stock.SELL_PROBE_SECONDS)])
    assert client.created == [(URL, db["inserts"][0]["alt_text"])]


@pytest.mark.asyncio
async def test_picture_known_too_small_to_enlarge_is_not_downloaded_and_is_marked(db):
    db["probe"] = (180, 251)
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert db["fetches"] == [] and client.created == [(URL, db["inserts"][0]["alt_text"])]
    assert stock.sizing.PENDING_MARKER in db["pending"][0] and "TOO_SMALL_TO_ENLARGE" in db["pending"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("source,code", [(None, "SOURCE_UNAVAILABLE"), (b"broken", "UNREADABLE")])
async def test_unknown_size_and_unusable_source_still_lists_with_the_original(db, source, code):
    db["probe"], db["source_bytes"] = None, source
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert client.created == [(URL, db["inserts"][0]["alt_text"])]
    assert db["files"] == [("READY", "gid://shopify/MediaImage/1", "https://cdn.shopify.com/stock.png")]
    assert code in db["pending"][0]


@pytest.mark.asyncio
async def test_unknown_size_but_big_source_uses_the_original_url_without_a_marker(db):
    db["probe"], db["source_bytes"] = None, _jpeg(600, 838)
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert client.created == [(URL, db["inserts"][0]["alt_text"])] and db["pending"] == []


@pytest.mark.asyncio
async def test_staged_upload_failure_falls_back_to_the_original_picture(db):
    from app.shopify_client import ShopifyApiError
    _small(db)
    db["stage_fail"] = ShopifyApiError("Picture upload to Shopify did not finish")
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert client.created == [(db["url"], db["inserts"][0]["alt_text"])]
    assert "ERROR_ShopifyApiError" in db["pending"][0] and not db["enlarged"]


@pytest.mark.asyncio
async def test_file_create_failure_for_the_enlarged_copy_falls_back_to_the_original(db):
    from app.shopify_client import ShopifyApiError
    _small(db)
    client = Shopify(staged_fail=ShopifyApiError("Shopify rejected file creation"))
    assert (await _ensure(db, client))["state"] == "READY"
    assert client.created == [(db["url"], db["inserts"][0]["alt_text"])]
    assert db["files"] == [("READY", "gid://shopify/MediaImage/1", "https://cdn.shopify.com/stock.png")]
    assert "UPLOAD_ShopifyApiError" in db["pending"][0] and not db["enlarged"]


@pytest.mark.asyncio
async def test_enlarged_copy_that_shopify_cannot_process_falls_back_to_the_original(db):
    _small(db)
    client = Shopify(staged_state="FAILED")
    assert (await _ensure(db, client))["state"] == "READY"
    assert [c[0] for c in client.created] == ["STAGED", db["url"]]
    assert db["files"] == [("READY", "gid://shopify/MediaImage/1", "https://cdn.shopify.com/stock.png")]
    assert "SHOPIFY_COULD_NOT_PROCESS_ENLARGED_COPY" in db["pending"][0] and not db["enlarged"]


@pytest.mark.asyncio
async def test_enlarged_copy_failing_on_a_later_sell_falls_back_to_the_original(db):
    # First Sell: Shopify still processing the enlarged copy; later it reports FAILED.
    _small(db)
    client = Shopify(staged_state="PROCESSING", states=("PROCESSING",))
    assert (await _ensure(db, client))["state"] == "PREPARING"
    asset = db["inserts"][0]
    assert asset["shopify_file_status"] == "PROCESSING" and stock.sizing.NOTE_MARKER in asset["source_status_note"]
    later = Shopify(states=("FAILED", "READY"))
    assert (await _ensure(db, later))["state"] == "READY"
    assert later.created == [(db["url"], asset["alt_text"])]
    assert asset["shopify_file_status"] == "READY" and asset["content_sha256"] is None  # hash no longer true
    assert "SHOPIFY_COULD_NOT_PROCESS_ENLARGED_COPY" in db["pending"][0]


@pytest.mark.asyncio
async def test_slow_source_falls_back_within_the_sell_budget(db, monkeypatch):
    import asyncio
    import time

    _small(db)
    db["probe"] = None

    async def never():
        await asyncio.Event().wait()

    db["source_bytes"] = never
    monkeypatch.setattr(stock, "SELL_BUDGET_SECONDS", 0.2)
    client = Shopify()
    started = time.monotonic()
    assert (await _ensure(db, client))["state"] == "READY"
    assert time.monotonic() - started < 1.0
    assert client.created == [(db["url"], db["inserts"][0]["alt_text"])]
    assert "TIMEOUT" in db["pending"][0]


def test_sell_budget_is_much_tighter_than_the_backfill():
    assert stock.SELL_BUDGET_SECONDS <= 6
    assert stock.SELL_PROBE_SECONDS + stock.SELL_SOURCE_SECONDS <= stock.SELL_BUDGET_SECONDS
    assert stock.SELL_TRANSFER_SECONDS < stock.sizing.TRANSFER_SECONDS
    assert stock.SELL_SOURCE_SECONDS < stock.sizing.SOURCE_SECONDS


@pytest.mark.asyncio
async def test_retry_after_an_unrecorded_upload_reuses_the_file_instead_of_uploading_again(db):
    # The upload reached Shopify Files, then the database save failed: the next
    # Sell finds the same file (same source hash and size) and records it.
    _small(db)
    db["file_sql_fail"] = 1
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "FAILED"
    assert db["inserts"][0]["shopify_file_status"] == "NOT_UPLOADED"
    assert len(client.named) == 1
    assert (await _ensure(db, client))["state"] == "READY"
    assert len(client.named) == 1 and len(db["staged"]) == 1  # no second upload
    assert db["files"][0][1] == "gid://shopify/MediaImage/2"


# --- 3 Dec 2026: a stored Shopify file that no longer exists, or that failed ---
# Pikachu (Base Set 58) had a stock picture row stuck at PROCESSING since 28 Sep
# whose Shopify file had gone (node(id) returns null). Every Sell and sync pass
# asked Shopify for that missing file, got "Shopify file could not be found"
# (logged only as ShopifyApiError) and the publish was refused for ever.


class MissingFileShopify(Shopify):
    """Shopify that no longer has the stored file id; new files work as usual."""

    def __init__(self, missing="gid://shopify/MediaImage/58773330100571", **kwargs):
        super().__init__(**kwargs)
        self.missing, self.asked = missing, []

    async def get_file(self, file_id):
        self.asked.append(file_id)
        if file_id == self.missing:
            raise ShopifyFileNotFound(file_id)
        return await super().get_file(file_id)


def _stuck(**overrides):
    return _asset(**{"shopify_file_status": "PROCESSING",
                     "shopify_file_gid": "gid://shopify/MediaImage/58773330100571",
                     "shopify_cdn_url": None, **overrides})


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["PROCESSING", "UPLOADED"])
async def test_a_stored_file_shopify_no_longer_has_is_made_again_from_the_approved_source(db, status):
    db["assets"] = [_stuck(shopify_file_status=status)]
    client = MissingFileShopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert client.asked[0] == "gid://shopify/MediaImage/58773330100571"
    assert client.created == [(URL, "Kid & Killer")]  # same approved stock source, never a scan
    assert db["files"] == [("READY", "gid://shopify/MediaImage/1", "https://cdn.shopify.com/stock.png")]
    assert db["errors"] == [None] and not db["inserts"] and not db["approvals"]
    # Idempotent: the next call sees READY and does nothing more.
    assert (await _ensure(db, client))["state"] == "READY"
    assert len(client.created) == 1


@pytest.mark.asyncio
async def test_a_missing_file_that_cannot_be_made_again_fails_closed_and_says_why(db, caplog):
    db["assets"] = [_stuck()]
    client = MissingFileShopify(fail=ShopifyApiError("Shopify rejected file creation: Image URL is invalid"))
    with caplog.at_level("ERROR"):
        answer = await _ensure(db, client)
    assert answer["state"] == "FAILED" and not db["files"]
    assert db["assets"][0]["shopify_file_status"] == "PROCESSING"  # nothing marked ready
    line = next(r.getMessage() for r in caplog.records if "STOCK_IMAGE_PREPARE_FAILED" in r.getMessage())
    assert "type=ShopifyApiError" in line and "Image URL is invalid" in line


@pytest.mark.asyncio
async def test_the_real_shopify_message_is_logged_not_only_the_type(db, caplog):
    db["assets"] = [_asset(shopify_file_status="PROCESSING")]

    class Down(Shopify):
        async def get_file(self, file_id):
            raise ShopifyApiError("Shopify Admin API request timed out", retryable=True)

    with caplog.at_level("ERROR"):
        assert (await _ensure(db, Down()))["state"] == "FAILED"
    assert any("detail=Shopify Admin API request timed out" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_file_shopify_still_processes_is_not_made_twice(db):
    db["assets"] = [_stuck()]
    client = MissingFileShopify(missing="gid://shopify/MediaImage/other", states=("PROCESSING",))
    assert (await _ensure(db, client))["state"] == "PREPARING"
    assert not client.created


@pytest.mark.asyncio
async def test_an_old_failed_file_is_tried_again_from_the_source(db):
    old = datetime.now(timezone.utc) - stock.FAILED_RETRY_AFTER - timedelta(minutes=1)
    db["assets"] = [_asset(shopify_file_status="FAILED", shopify_error="Media source returned HTTP 503",
                           updated_at=old)]
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert client.created == [(URL, "Kid & Killer")]
    assert db["errors"] == [None] and db["assets"][0]["shopify_error"] is None


@pytest.mark.asyncio
async def test_a_fresh_failure_is_not_retried_straight_away(db):
    db["assets"] = [_asset(shopify_file_status="FAILED", updated_at=datetime.now(timezone.utc))]
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "FAILED"
    assert not client.created and not client.polled and not db["files"]


@pytest.mark.asyncio
async def test_shopify_failure_reason_is_recorded_on_the_row(db):
    db["assets"] = [_asset(shopify_file_status="NOT_UPLOADED", shopify_file_gid=None)]

    class Fails(Shopify):
        def _row(self):
            return {"id": "gid://shopify/MediaImage/1", "fileStatus": "FAILED", "image": None,
                    "fileErrors": [{"code": "MEDIA_PROCESSING_FAILURE", "message": "Image could not be processed"}]}

    assert (await _ensure(db, Fails()))["state"] == "FAILED"
    assert db["files"][-1][0] == "FAILED"
    assert db["errors"][-1] == ("Shopify file processing failed: MEDIA_PROCESSING_FAILURE Image could not "
                                "be processed")


@pytest.mark.asyncio
async def test_a_slab_gets_its_stock_picture_too_for_the_second_listing_picture(db):
    # Owner decision 5 Dec 2026: a slab lists with the grader's photo first and the stock picture
    # second, so the stock picture is prepared for slabs like any card (media_resolver decides use).
    for change in ({"grading_company": "PSA", "grade": "10"}, {"grade": "9"}):
        db["item"].update(change)
        client = Shopify()
        answer = await _ensure(db, client)
        assert answer["state"] != "SKIPPED"


@pytest.mark.asyncio
async def test_client_reports_a_missing_file_as_its_own_error():
    from app.shopify_client import ShopifyAdminClient

    client = ShopifyAdminClient(shop_domain="synthetic.myshopify.com", client_id="synthetic",
                                client_secret="synthetic", api_version="2026-10")
    seen = []

    async def graphql(*, query, variables):
        seen.append(query)
        return {"node": None}

    client.graphql = graphql
    with pytest.raises(ShopifyFileNotFound) as raised:
        await client.get_file("gid://shopify/MediaImage/58773330100571")
    assert isinstance(raised.value, ShopifyApiError) and raised.value.status_code == 404
    assert "fileErrors { code message }" in seen[0]


# --- the automatic sync acting for a seller it is not a member of (20261205100000) ---

@pytest.mark.asyncio
async def test_sync_creates_and_records_the_picture_through_the_functions_only(db):
    db["member"] = False
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert len(db["fn_creates"]) == 1 and db["inserts"] == [] and db["files"] == []
    inventory_id, owner_id, url, language, variant, _ = db["fn_creates"][0]
    assert (inventory_id, owner_id, url, language, variant) == (ITEM, OWNER, URL, "English", "EB01-003_p2")
    assert [r[1] for r in db["fn_records"]] == ["READY"] and len(client.created) == 1


@pytest.mark.asyncio
async def test_a_second_sync_does_not_upload_a_second_shopify_file(db):
    db["member"] = False
    first, second = Shopify(states=("PROCESSING",)), Shopify()
    await _ensure(db, first)
    assert len(first.created) == 1 and db["assets"][0]["shopify_file_status"] == "PROCESSING"
    await _ensure(db, second)
    assert second.created == []          # the stored file is polled, never made again
    assert db["assets"][0]["shopify_file_status"] == "READY"


@pytest.mark.asyncio
async def test_sync_never_finishes_a_row_the_seller_made_and_never_uploads_for_it(db):
    db["member"] = False
    db["assets"] = [_asset(shopify_file_status="NOT_UPLOADED", shopify_file_gid=None,
                           source_status_note="approved automatically at Sell")]
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "PREPARING"
    assert client.created == [] and db["fn_records"] == [] and db["files"] == []


@pytest.mark.asyncio
async def test_sync_refuses_a_picture_host_that_is_not_official(db):
    db["member"] = False
    db["url"] = "https://assets.tcgdex.net/en/sv/sv1/1/high.png"
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "PREPARING"
    assert db["fn_creates"] == [] and client.created == []


@pytest.mark.asyncio
async def test_the_record_function_refuses_a_row_it_did_not_create(db):
    asset = _asset(shopify_file_status="NOT_UPLOADED", shopify_file_gid=None)
    db["assets"] = [asset]
    with pytest.raises(PermissionError):
        await stock._record(db["connection"], asset, delegated=True, state="READY",
                            file_id="gid://shopify/MediaImage/1")


def test_migration_functions_are_narrow():
    from pathlib import Path
    import re
    sql = (Path(__file__).resolve().parents[1] / "database" / "migrations"
           / "20261205100000_stock_picture_functions.sql").read_text(encoding="utf-8")
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--")).lower()
    assert body.count("security definer") == 2 and body.count("set search_path = ''") == 2
    assert not re.search(r"\bdelete\b|\btruncate\b|\bdrop\s+(table|policy)\b|\balter\s+policy\b|\bcreate\s+policy\b", body)
    assert "grant execute on function tcg.create_stock_picture" in body
    assert "grant execute on function tcg.record_stock_picture_file" in body
    assert body.count(" to tcg_api;") == 2 and "revoke all on tcg.stock_picture_rows" in body
    # The update touches only the Shopify file fields and enlargement provenance.
    update = body[body.index("update tcg.media_assets"):body.index("where id = p_media_id")]
    assignments = re.split(r"\bset\b", update, maxsplit=1)[1]
    assigned = set(re.findall(r"^\s*(\w+)\s*=", assignments, flags=re.M))
    assert assigned == {"shopify_file_status", "shopify_file_gid", "shopify_cdn_url", "shopify_error",
                        "content_sha256", "source_status_note", "version", "updated_at"}
    # Only rows the first function created, only official hosts, only library pictures.
    assert "from tcg.stock_picture_rows s where s.media_asset_id = p_media_id" in body
    assert "'en.onepiece-cardgame.com'" in body and "assets.tcgdex.net" not in body
    assert "from tcg.reference_cards r where r.image_url = p_url" in body
    assert body.count("insert into tcg.audit_events") == 2


# --- 14 Dec 2026: the Sell sheet's "Sell when ready" asks, read only, what Sell would find -------------------

async def _outlook(db):
    return await stock.stock_picture_outlook(db["connection"], inventory_id=ITEM, owner_id=OWNER)


def _nothing_written(db):
    return not (db["inserts"] or db["approvals"] or db["files"] or db["fn_creates"] or db["fn_records"]
                or db["enlarged"] or db["pending"] or db["fetches"] or db["probes"])


OUTLOOK_CASES = {
    "new card with a catalogue picture": (lambda db: None, "READY"),
    "no trusted catalogue picture": (lambda db: db.update(url=None), "NONE"),
    "copy in another language than its catalogue card": (lambda db: db["item"].update(language="Japanese"), "NONE"),
    "no language at all": (lambda db: db["item"].update(language=None, catalogue_language=None), "NONE"),
    "ready picture from another owner": (lambda db: db.update(assets=[_asset(owner_id=OTHER_OWNER)]), "READY"),
    "own picture waiting for approval": (
        lambda db: db.update(assets=[_asset(approval_status="PENDING", shopify_file_status="NOT_UPLOADED",
                                            shopify_file_gid=None)]), "READY"),
    "own picture with unverified rights": (
        lambda db: db.update(assets=[_asset(approval_status="PENDING", rights_status="PENDING")]), "NONE"),
    "own picture rejected": (lambda db: db.update(assets=[_asset(approval_status="REJECTED")]), "REJECTED"),
    "another owner's picture rejected": (
        lambda db: db.update(assets=[_asset(owner_id=OTHER_OWNER, approval_status="REJECTED")]), "REJECTED"),
    "comic": (lambda db: db["item"].update(product_type="COMIC"), "SKIPPED"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(OUTLOOK_CASES))
async def test_outlook_says_what_sell_would_find_and_writes_nothing(db, case):
    arrange, expected = OUTLOOK_CASES[case]
    arrange(db)
    assert await _outlook(db) == expected
    assert _nothing_written(db), "the outlook never creates, approves or uploads anything"
    # The same card, sold: Sell reports no picture exactly when the outlook said so, and rejected likewise.
    sold = (await _ensure(db))["state"]
    assert (sold == "NONE") == (expected == "NONE"), (case, sold)
    assert (sold == "REJECTED") == (expected == "REJECTED"), (case, sold)
    assert (sold == "SKIPPED") == (expected == "SKIPPED"), (case, sold)


@pytest.mark.asyncio
async def test_outlook_for_an_unknown_item_or_another_owner_is_skipped(db):
    assert await stock.stock_picture_outlook(db["connection"], inventory_id=ITEM, owner_id=OWNER) == "READY"
    db["item"] = None
    assert await _outlook(db) == "SKIPPED"


@pytest.mark.asyncio
async def test_outlook_never_raises(db, monkeypatch):
    async def broken(connection, item):
        raise RuntimeError("database went away")
    monkeypatch.setattr(stock, "_reference_url", broken)
    assert await _outlook(db) == "SKIPPED"
