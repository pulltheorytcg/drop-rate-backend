"""Backfill for live listings with a main picture under 500x500 (owner decision 2 Dec 2026).

CLAUDE.md §13: happy path, source unavailable, wrong printing, too small,
slab untouched, idempotency, partial failure mid-batch, stale version.
"""
from __future__ import annotations

import io
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image

from app import listing_image_backfill as backfill
from app import listing_image_size as sizing
from app.shopify_client import ShopifyApiError

REAL_UPLOAD = sizing.upload_picture
STAGED = "https://shopify-staged-uploads.storage.googleapis.com/tmp/"

OWNER, OTHER, USER = uuid4(), uuid4(), uuid4()
SETTINGS = SimpleNamespace(shopify_google_publication_gid="gid://shopify/Publication/9")
SOURCE = "https://cardtrader.com/uploads/blueprints/image/184828/android-20-skill-absorber-supreme-rivalry.jpg"


def jpeg(width, height):
    out = io.BytesIO()
    Image.new("RGB", (width, height), (10, 120, 200)).save(out, format="JPEG")
    return out.getvalue()


class Shop:
    """Fake Shopify: products hold ordered media ids; files hold sizes."""

    def __init__(self):
        self.products, self.files, self.calls, self.fail = {}, {}, [], {}
        self.uploads = 0

    def add(self, product, file_id, size):
        self.products[product] = [file_id]
        self.files[file_id] = {"fileStatus": "READY", "size": size}

    async def product_media_images(self, product_id):
        return [{"id": f, "width": self.files[f]["size"][0], "height": self.files[f]["size"][1]}
                for f in self.products[product_id]]

    async def get_file(self, file_id):
        row = self.files[file_id]
        return {"id": file_id, "fileStatus": row["fileStatus"],
                "image": {"url": f"https://cdn.shopify.com/{file_id[-4:]}.jpg",
                          "width": row["size"][0], "height": row["size"][1]}}

    async def create_file_from_url(self, *, source_url, alt_text):
        raise AssertionError("only enlarged uploads are expected here")

    async def attach_file_to_product(self, *, file_id, product_id):
        self.calls.append(("attach", product_id, file_id))
        if self.fail.get("attach") == product_id:
            raise ShopifyApiError("Shopify said no")
        if file_id not in self.products[product_id]:
            self.products[product_id].append(file_id)

    async def move_product_media_first(self, *, product_id, media_id):
        self.calls.append(("first", product_id, media_id))
        media = self.products[product_id]
        media.remove(media_id)
        media.insert(0, media_id)

    async def detach_file_from_product(self, *, file_id, product_id):
        self.calls.append(("detach", product_id, file_id))
        self.products[product_id].remove(file_id)


class Database:
    def __init__(self):
        self.live, self.assets, self.own_photos, self.retired, self.inserted = [], [], set(), [], []
        self.stale = False
        self.live_reads = []
        self.ebay = {}  # inventory_id -> live eBay listing id

    def listing(self, product, *, catalogue, language="English", graded=False, variant="Normal"):
        self.live.append({"product_id": product, "owner_id": OWNER, "inventory_id": uuid4(),
                          "catalogue_id": catalogue, "language": language,
                          "grading_company": "PSA" if graded else None, "grade": "10" if graded else None,
                          "product_type": "CARD", "game": "Dragon Ball Super", "name": "Android 20",
                          "set_name": "Supreme Rivalry", "card_number": "BT13-116", "variant": variant,
                          "catalogue_language": "English"})

    def asset(self, catalogue, *, owner=OWNER, language="English", variant="Normal", gid=None,
              provider_asset_id="184828:normal"):
        row = {"id": uuid4(), "owner_id": owner, "catalogue_id": catalogue, "media_language": language,
               "media_variant": variant, "approval_status": "APPROVED", "rights_status": "VERIFIED",
               "shopify_file_status": "READY" if gid else "NOT_UPLOADED", "shopify_file_gid": gid,
               "public_source_url": SOURCE, "alt_text": "Android 20", "provider_asset_id": provider_asset_id,
               "source_status": "ACTIVE", "version": 3, "created_at": len(self.assets)}
        self.assets.append(row)
        return row

    @asynccontextmanager
    async def connect(self):
        yield self

    async def fetch(self, sql, *args):
        if sql == backfill.EBAY_LIVE_SQL:
            owner, inventory_ids = args
            return [{"inventory_id": i, "listing_id": self.ebay[i], "published_at": None}
                    for i in inventory_ids if i in self.ebay and owner == OWNER]
        if sql == backfill.LIVE_SQL:
            # Emulates the SQL: filters, keyset cursor, order and per-page limit.
            after, ids, cursor_gid, cursor_id, page = args
            self.live_reads.append(args)
            rows = sorted(self.live, key=lambda r: (r["product_id"], str(r["inventory_id"])))
            rows = [r for r in rows if (after is None or r["product_id"] > after)
                    and (ids is None or r["product_id"] in ids)
                    and (cursor_gid is None or (r["product_id"], str(r["inventory_id"])) > (cursor_gid, str(cursor_id)))]
            return rows[:page]
        if sql == backfill.EXISTING_SQL:
            catalogue, language, variant, owner = args
            rows = [a for a in self.assets if a["catalogue_id"] == catalogue and a["source_status"] == "ACTIVE"
                    and a["media_language"].lower() == language.lower()
                    and a["media_variant"].lower() == variant.lower()]
            return sorted(rows, key=lambda a: (a["owner_id"] != owner, -a["created_at"]))
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if sql == backfill.OWN_PHOTO_SQL:
            return args[0] in self.own_photos
        if sql == backfill.RETIRE_SQL:
            asset = next(a for a in self.assets if a["id"] == args[0])
            if self.stale or asset["version"] != args[4] or asset["source_status"] != "ACTIVE":
                return None
            asset.update(approval_status="REJECTED", source_status="REVOKED", revoked_by_user_id=args[2],
                         revocation_reason=args[3])
            self.retired.append(asset)
            return asset["id"]
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        assert sql == backfill.REPLACE_SQL
        old = next(a for a in self.assets if a["id"] == args[0])
        assert old["source_status"] == "REVOKED", "old row must be retired first (unique live row)"
        new = {**old, "id": uuid4(), "approval_status": "APPROVED", "source_status": "ACTIVE",
               "approved_by_user_id": args[2], "content_sha256": args[3], "source_status_note": args[4],
               "shopify_file_status": "READY", "shopify_file_gid": args[5], "shopify_cdn_url": args[6],
               "version": 1, "created_at": len(self.assets)}
        self.assets.append(new)
        self.inserted.append(new)
        return new


@pytest.fixture
def world(monkeypatch):
    shop, db = Shop(), Database()
    state = {"source": jpeg(251, 350), "google": []}

    async def fake_upload(client, picture, *, filename, alt_text):
        client.uploads += 1
        file_id = f"gid://shopify/MediaImage/new{client.uploads}"
        size = state.get("shopify_size") or (picture.width, picture.height)
        client.files[file_id] = {"fileStatus": "READY", "size": size}
        return {"id": file_id, "fileStatus": "PROCESSING"}

    async def fetch(url):
        assert url == SOURCE
        return state["source"]

    async def google(shopify, *, settings, product_id):
        size = (await shopify.product_media_images(product_id))[0]
        state["google"].append(product_id)
        return {"status": "OFFERED_TO_GOOGLE" if sizing.big_enough(size["width"], size["height"])
                else "IMAGE_TOO_SMALL"}

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(sizing, "upload_picture", fake_upload)
    monkeypatch.setattr(backfill.asyncio, "sleep", no_wait)
    state.update(shop=shop, db=db, fetch=fetch, google_sync=google)
    return state


async def run(world, **kwargs):
    return await backfill.run_backfill(world["db"].connect, world["shop"], settings=SETTINGS, user_id=USER,
                                       fetch=world["fetch"], google_sync=world["google_sync"], **kwargs)


def small_card(world, product="gid://shopify/Product/1", old="gid://shopify/MediaImage/old1", **asset):
    catalogue = uuid4()
    world["shop"].add(product, old, (251, 350))
    world["db"].listing(product, catalogue=catalogue)
    return world["db"].asset(catalogue, gid=old, **asset)


@pytest.mark.asyncio
async def test_dry_run_reports_and_changes_nothing(world):
    small_card(world)
    report = await run(world)
    assert report["mode"] == "DRY_RUN" and report["counts"] == {"WOULD_FIX": 1}
    sample = report["sample"][0]
    assert sample["size"] == [251, 350] and sample["new_size"] == [500, 698]
    assert world["shop"].calls == [] and world["shop"].uploads == 0
    assert world["db"].retired == [] and world["db"].inserted == [] and world["google"] == []


@pytest.mark.asyncio
async def test_happy_path_replaces_the_main_picture_and_reoffers_to_google(world):
    old = small_card(world)
    report = await run(world, apply=True)
    assert report["counts"] == {"FIXED": 1}
    product = "gid://shopify/Product/1"
    new_id = world["shop"].products[product][0]
    assert world["shop"].products[product] == [new_id]  # old stock picture removed, nothing else
    assert world["shop"].files[new_id]["size"] == (500, 698)
    assert report["sample"][0]["google_channel"] == "OFFERED_TO_GOOGLE"
    # The old row is kept for history, retired with a reason; the new one records the truth.
    assert old["approval_status"] == "REJECTED" and old["source_status"] == "REVOKED"
    assert "Kept for history" in old["revocation_reason"] and old["revoked_by_user_id"] == USER
    new = world["db"].inserted[0]
    assert new["public_source_url"] == SOURCE and new["shopify_file_gid"] == new_id
    assert sizing.NOTE_MARKER in new["source_status_note"] and "251x350" in new["source_status_note"]
    assert len(new["content_sha256"]) == 64


@pytest.mark.asyncio
async def test_rerun_is_a_no_op(world):
    small_card(world)
    await run(world, apply=True)
    calls, uploads = list(world["shop"].calls), world["shop"].uploads
    report = await run(world, apply=True)
    assert report["counts"] == {"ALREADY_OK": 1}
    assert world["shop"].calls == calls and world["shop"].uploads == uploads
    assert len(world["db"].inserted) == 1


@pytest.mark.asyncio
async def test_source_unavailable_leaves_the_listing_alone(world):
    small_card(world)
    world["source"] = None
    report = await run(world, apply=True)
    assert report["counts"] == {"SOURCE_UNAVAILABLE": 1}
    assert world["shop"].calls == [] and world["db"].retired == []
    assert report["needs_attention"][0]["status"] == "SOURCE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_too_small_to_enlarge_is_left_alone(world):
    small_card(world)
    world["source"] = jpeg(180, 251)
    report = await run(world, apply=True)
    assert report["counts"] == {"TOO_SMALL_TO_ENLARGE": 1}
    assert world["shop"].calls == [] and world["db"].retired == []


@pytest.mark.asyncio
async def test_wrong_printing_or_language_or_owner_is_never_used(world):
    catalogue = uuid4()
    world["shop"].add("gid://shopify/Product/1", "gid://shopify/MediaImage/old1", (251, 350))
    world["db"].listing("gid://shopify/Product/1", catalogue=catalogue, variant="Foil")
    world["db"].asset(catalogue, variant="Normal")          # another printing of the same card
    world["db"].asset(catalogue, variant="Foil", language="Japanese")  # another language
    world["db"].asset(catalogue, variant="Foil", owner=OTHER)  # another owner's row
    report = await run(world, apply=True)
    assert report["counts"] == {"NO_STOCK_PICTURE": 1}
    assert world["shop"].calls == [] and world["db"].retired == []


@pytest.mark.asyncio
async def test_graded_slab_is_never_touched(world):
    catalogue = uuid4()
    world["shop"].add("gid://shopify/Product/9", "gid://shopify/MediaImage/slab", (251, 350))
    world["db"].listing("gid://shopify/Product/9", catalogue=catalogue, graded=True)
    world["db"].asset(catalogue, gid="gid://shopify/MediaImage/slab")
    report = await run(world, apply=True)
    assert report["counts"] == {"SKIPPED_GRADED": 1}
    assert world["shop"].calls == [] and world["shop"].products["gid://shopify/Product/9"] == [
        "gid://shopify/MediaImage/slab"]


@pytest.mark.asyncio
async def test_own_photos_and_multi_picture_products_are_left_for_a_person(world):
    small_card(world, product="gid://shopify/Product/1", old="gid://shopify/MediaImage/photo")
    world["db"].own_photos.add("gid://shopify/MediaImage/photo")
    small_card(world, product="gid://shopify/Product/2", old="gid://shopify/MediaImage/old2")
    world["shop"].products["gid://shopify/Product/2"].append("gid://shopify/MediaImage/back")
    world["shop"].files["gid://shopify/MediaImage/back"] = {"fileStatus": "READY", "size": (600, 800)}
    report = await run(world, apply=True)
    assert report["counts"] == {"SKIPPED_OWN_PHOTO": 1, "SKIPPED_SEVERAL_PICTURES": 1}
    assert world["shop"].calls == []


@pytest.mark.asyncio
async def test_pre_release_temporary_pictures_are_held_until_checked(world):
    small_card(world, provider_asset_id="bandai:BT18-004:temporary-sale-reference")
    world["source"] = jpeg(260, 364)
    assert (await run(world, apply=True))["counts"] == {"HELD_FOR_CHECK": 1}
    assert world["shop"].calls == []
    assert (await run(world, apply=True, include_held=True))["counts"] == {"FIXED": 1}


@pytest.mark.asyncio
async def test_partial_failure_mid_batch_finishes_the_rest_and_resumes_cleanly(world):
    for n in (1, 2, 3):
        small_card(world, product=f"gid://shopify/Product/{n}", old=f"gid://shopify/MediaImage/old{n}")
    world["shop"].fail["attach"] = "gid://shopify/Product/2"
    report = await run(world, apply=True)
    assert report["counts"] == {"FAILED": 1, "FIXED": 2}
    assert world["shop"].products["gid://shopify/Product/2"] == ["gid://shopify/MediaImage/old2"]
    uploads = world["shop"].uploads
    world["shop"].fail.clear()
    report = await run(world, apply=True)
    assert report["counts"] == {"ALREADY_OK": 2, "FIXED": 1}
    # The picture made in the first run is reused, not uploaded again.
    assert world["shop"].uploads == uploads and len(world["db"].inserted) == 3


@pytest.mark.asyncio
async def test_shopify_file_that_comes_back_small_is_not_used(world):
    small_card(world)
    world["shopify_size"] = (251, 350)
    report = await run(world, apply=True)
    assert report["counts"] == {"FAILED": 1}
    assert world["db"].retired == [] and world["db"].inserted == []
    assert world["shop"].products["gid://shopify/Product/1"] == ["gid://shopify/MediaImage/old1"]


@pytest.mark.asyncio
async def test_stale_stock_picture_row_fails_closed(world):
    small_card(world)
    world["db"].stale = True
    report = await run(world, apply=True)
    assert report["counts"] == {"FAILED": 1}
    assert world["db"].inserted == []
    assert world["shop"].products["gid://shopify/Product/1"] == ["gid://shopify/MediaImage/old1"]


@pytest.mark.asyncio
async def test_two_listings_of_one_printing_share_one_new_picture(world):
    catalogue = uuid4()
    for n in (1, 2):
        world["shop"].add(f"gid://shopify/Product/{n}", f"gid://shopify/MediaImage/old{n}", (251, 350))
        world["db"].listing(f"gid://shopify/Product/{n}", catalogue=catalogue)
    world["db"].asset(catalogue, gid="gid://shopify/MediaImage/old1")
    report = await run(world, apply=True)
    assert report["counts"] == {"FIXED": 2} and world["shop"].uploads == 1
    assert world["shop"].products["gid://shopify/Product/1"] == world["shop"].products["gid://shopify/Product/2"]


@pytest.mark.asyncio
async def test_apply_requires_an_actor():
    with pytest.raises(ValueError):
        await backfill.run_backfill(None, None, settings=SETTINGS, apply=True)


@pytest.mark.asyncio
async def test_dry_run_reports_live_ebay_listings_that_probably_show_the_old_picture(world):
    small_card(world)
    small_card(world, product="gid://shopify/Product/2", old="gid://shopify/MediaImage/old2")
    on_ebay = world["db"].live[0]["inventory_id"]
    world["db"].ebay[on_ebay] = "110012345678"
    report = await run(world)
    by_product = {o["product_id"]: o for o in report["sample"]}
    assert by_product["gid://shopify/Product/1"]["ebay"]["old_picture"] == "PROBABLY"
    assert by_product["gid://shopify/Product/1"]["ebay"]["live_listings"] == ["110012345678"]
    assert by_product["gid://shopify/Product/2"]["ebay"] == {"live_listings": [], "old_picture": "NO_LIVE_EBAY_LISTING"}
    assert report["ebay_listings_probably_showing_old_picture"] == [
        {"product_id": "gid://shopify/Product/1", "status": "WOULD_FIX", "ebay_listing_ids": ["110012345678"]}]
    assert world["shop"].calls == []  # eBay has no client here at all; Shopify untouched in a dry run


@pytest.mark.asyncio
async def test_sell_time_fallback_marker_is_reported(world):
    asset = small_card(world)
    asset["source_status_note"] = f"x · {sizing.PENDING_MARKER}: TIMEOUT; listed with the original picture"
    report = await run(world)
    assert report["sample"][0]["sell_time_fallback"] is True and report["sample"][0]["status"] == "WOULD_FIX"


class StagingShop(Shop):
    """Shop that runs the real upload path: staged upload, then fileCreate, with file search."""

    def __init__(self):
        super().__init__()
        self.named = {}

    async def create_staged_image_upload(self, *, filename, mime_type, file_size):
        return {"url": "https://shopify-staged-uploads.storage.googleapis.com/", "resourceUrl": STAGED + filename,
                "parameters": [{"name": "key", "value": filename}]}

    async def create_file_from_url(self, *, source_url, alt_text):
        assert source_url.startswith(STAGED)
        name = source_url[len(STAGED):]
        size = tuple(int(v) for v in name.rsplit("-", 1)[1].split(".")[0].split("x"))
        self.uploads += 1
        file_id = f"gid://shopify/MediaImage/{100 + self.uploads}"
        self.files[file_id] = {"fileStatus": "READY", "size": size}
        self.named[name] = file_id
        return {"id": file_id, "fileStatus": "PROCESSING"}

    async def find_image_files(self, *, filename):
        file_id = self.named.get(filename)
        if file_id is None:
            return []
        width, height = self.files[file_id]["size"]
        return [{"id": file_id, "fileStatus": self.files[file_id]["fileStatus"],
                 "image": {"url": f"https://cdn.shopify.com/s/files/1/{filename}?v=1", "width": width,
                           "height": height}}]


@pytest.mark.asyncio
async def test_upload_left_unrecorded_by_a_failed_run_is_reused_not_uploaded_again(world, monkeypatch):
    # Review of #1203 finding 3: the file reached Shopify Files, then the database
    # step failed. The re-run must reuse that file, not leave a second copy.
    async def no_transfer(target, picture, filename, *, seconds):
        return None

    monkeypatch.setattr(sizing, "upload_picture", REAL_UPLOAD)
    monkeypatch.setattr(sizing, "_transfer", no_transfer)
    shop = world["shop"] = StagingShop()
    small_card(world)
    world["db"].stale = True
    assert (await run(world, apply=True))["counts"] == {"FAILED": 1}
    assert shop.uploads == 1 and world["db"].inserted == []
    world["db"].stale = False
    report = await run(world, apply=True)
    assert report["counts"] == {"FIXED": 1}
    assert shop.uploads == 1  # the same file was reused
    assert shop.products["gid://shopify/Product/1"] == ["gid://shopify/MediaImage/101"]


def many_products(world, count, *, rows_each=2):
    """``count`` live products with a big (already fine) picture, each pooled over ``rows_each`` rows."""
    ids = []
    for index in range(count):
        product = f"gid://shopify/Product/{index:05d}"
        world["shop"].add(product, f"gid://shopify/MediaImage/big{index}", (600, 838))
        catalogue = uuid4()
        for _ in range(rows_each):
            world["db"].listing(product, catalogue=catalogue)
        ids.append(product)
    return ids


@pytest.mark.asyncio
async def test_script_default_reads_every_row_past_one_thousand(world):
    # Review of #1218: the read was capped at 1,000 rows, so later products were never seen.
    ids = many_products(world, 700)  # 1,400 rows
    report = await run(world)
    assert report["products_checked"] == 700 and report["counts"] == {"ALREADY_OK": 700}
    assert report["next_after"] is None and report["more_products"] is False
    assert len(world["db"].live_reads) == 2  # keyset pages of ROW_PAGE rows
    assert all(read[4] == backfill.ROW_PAGE for read in world["db"].live_reads)
    assert world["db"].live_reads[1][2] == ids[499]  # second page starts after the first page's last row


@pytest.mark.asyncio
async def test_report_pages_reach_every_product_beyond_row_one_thousand(world):
    ids = many_products(world, 700)
    checked, cursors, after = 0, [], None
    while True:
        report = await run(world, limit=300, after=after)
        checked += report["products_checked"]
        after = report["next_after"]
        if after is None:
            break
        cursors.append(after)
    assert cursors == [ids[299], ids[599]] and checked == 700
    assert report["more_products"] is False


@pytest.mark.asyncio
async def test_page_boundary_inside_a_pooled_product_keeps_all_its_rows(world, monkeypatch):
    monkeypatch.setattr(backfill, "ROW_PAGE", 3)
    many_products(world, 4, rows_each=2)  # 8 rows: pages end mid-product
    async with world["db"].connect() as connection:
        products, more = await backfill._live_products(connection, after=None, product_ids=None,
                                                       max_products=None, page_rows=3)
    assert more is False and [len(rows) for rows in products.values()] == [2, 2, 2, 2]


@pytest.mark.asyncio
async def test_apply_accepts_a_named_product_beyond_row_one_thousand(world):
    many_products(world, 650)  # 1,300 rows before it
    target = "gid://shopify/Product/99999"
    small_card(world, product=target)
    report = await run(world, apply=True, product_ids=[target])
    assert report["counts"] == {"FIXED": 1} and report["results"][0]["product_id"] == target
    # The named product is filtered in the database, not after a capped read.
    assert world["db"].live_reads[-1][1] == [target]


def test_script_default_still_covers_every_product():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "backend" / "scripts" / "fix_small_listing_images.py"
    spec = importlib.util.spec_from_file_location("fix_small_listing_images", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    args = module.build_parser().parse_args(["--actor-user-id", str(USER)])
    assert args.limit is None and args.apply is False
