"""New listing-picture sources, 15 Dec 2026 (owner confirmed both on 14 Dec 2026).

* Pokemon: TCGplayer product pictures filled into TCGdex references (TCGCSV pass);
* football: the one checklist front picture of exactly the linked card.

Both are listing (stock) pictures on the CDPA s63 basis, but only ever from Drop Rate's own
VERIFIED stored copy: the Shopify file is made from the copy's bytes; the source address is
never given to Shopify (no hotlinking), not even as a fallback. CLAUDE.md §13: happy path,
refused host/path, copy missing (fail closed), parallel refused, provenance, idempotency.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image

from app import football_checklist_api as fapi
from app import listing_image_backfill as backfill
from app import owner_inventory
from app import stock_listing_image as stock
from app.catalogue_browser import provider_reference_artwork_url
from app.recognition_images import _trusted_reference_url

from test_listing_image_backfill import Database, Shop, SETTINGS, USER as BF_USER, world  # noqa: F401

OWNER, USER, ITEM, CAT = (uuid4() for _ in range(4))
TCGP = "https://tcgplayer-cdn.tcgplayer.com/product/523456_in_1000x1000.jpg"
FOOT = "https://stock-photos.gletech.com/Soccer/2025-26/4321/front_98765.jpg"
STAGED = "https://shopify-staged-uploads.storage.googleapis.com/tmp/"
ROOT = Path(__file__).resolve().parents[1]


def webp(width, height):
    out = io.BytesIO()
    Image.new("RGB", (width, height), (200, 40, 40)).save(out, format="WEBP", quality=80)
    return out.getvalue()


class Shopify:
    def __init__(self):
        self.created, self.named = [], {}

    async def create_file_from_url(self, *, source_url, alt_text):
        assert source_url.startswith(STAGED), f"source address handed to Shopify: {source_url}"
        name = source_url[len(STAGED):]
        width, height = (int(v) for v in name.rsplit("-", 1)[1].split(".")[0].split("x"))
        row = {"id": f"gid://shopify/MediaImage/{10 + len(self.named)}", "fileStatus": "READY",
               "image": {"url": f"https://cdn.shopify.com/s/files/1/{name}", "width": width, "height": height}}
        self.named[name] = row
        self.created.append(name)
        return row

    async def find_image_files(self, *, filename):
        return [dict(self.named[filename])] if filename in self.named else []

    async def get_file(self, file_id):
        return next(r for r in self.named.values() if r["id"] == file_id)


class Store:
    def __init__(self, data):
        self.data, self.reads, self.fail = data, [], None

    def read_verified_media(self, key, *, expected_sha256, expected_size):
        self.reads.append(key)
        if self.fail:
            raise self.fail
        assert hashlib.sha256(self.data).hexdigest() == expected_sha256 and len(self.data) == expected_size
        return self.data


@pytest.fixture
def db(monkeypatch):
    copy = webp(716, 1000)
    state = {"item": {"id": ITEM, "catalogue_id": CAT, "language": "English", "grading_company": None,
                      "grade": None, "product_type": "CARD", "game": "Pokemon", "name": "Pikachu",
                      "set_name": "Base", "card_number": "58", "variant": "base1-58",
                      "catalogue_language": "English"},
             "url": TCGP, "football": None, "assets": [], "inserts": [], "notes": [], "member": True,
             "mirror": {"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "English",
                        "provider_id": "base1-58", "object_key": "p/private-media/x.webp",
                        "content_sha256": hashlib.sha256(copy).hexdigest(), "size_bytes": len(copy)},
             "fn_creates": [], "fn_records": [], "staged": []}
    store = Store(copy)
    state["store"] = store

    class Connection:
        async def fetchval(self, sql, *args):
            if sql == stock.MEMBER_SQL:
                return state["member"]
            if sql == stock.CREATE_COPY_FN_SQL:
                inventory_id, owner_id, url, language, variant, alt = args
                row = {"id": uuid4(), "owner_id": owner_id, "catalogue_id": CAT, "source_type": "LICENSED_PROVIDER",
                       "public_source_url": url, "media_language": language, "media_variant": variant,
                       "alt_text": alt, "approval_status": "APPROVED", "rights_status": "VERIFIED",
                       "source_status_note": "listed only from Drop Rate's stored copy; created by the listing sync",
                       "shopify_file_status": "NOT_UPLOADED", "shopify_file_gid": None}
                state["fn_creates"].append(args); state["assets"].append(row)
                return row["id"]
            if sql == stock.CREATE_FN_SQL:
                raise AssertionError("official-host function must not be used for a copy-only source")
            if sql == stock.RECORD_FN_SQL:
                media_id, status, gid, cdn, error, sha, clear, note = args
                asset = next(a for a in state["assets"] if a["id"] == media_id)
                asset.update(shopify_file_status=status, shopify_file_gid=gid)
                if sha:
                    asset["content_sha256"] = sha
                if note:
                    assert len(note) <= 500
                    asset["source_status_note"] += " · " + note
                state["fn_records"].append(args)
                return media_id
            raise AssertionError(sql)

        async def fetchrow(self, sql, *args):
            if sql == stock.ITEM_SQL:
                return state["item"]
            if sql == stock.COPY_SQL:
                assert args == (state["url"] or state["football"],)
                return state["mirror"]
            if sql == "select * from tcg.media_assets where id=$1":
                return next((a for a in state["assets"] if a["id"] == args[0]), None)
            if sql == stock.INSERT_SQL:
                row = {"id": uuid4(), "owner_id": args[0], "catalogue_id": args[1], "source_type": args[2],
                       "source_provider": args[3], "provider_asset_id": args[4], "source_reference": args[5],
                       "public_source_url": args[6], "permission_evidence_url": args[7],
                       "media_language": args[8], "media_variant": args[9], "rights_basis": args[10],
                       "alt_text": args[12], "source_status_note": args[13], "approval_status": "APPROVED",
                       "rights_status": "VERIFIED", "shopify_file_status": "NOT_UPLOADED", "shopify_file_gid": None}
                state["inserts"].append(row); state["assets"].append(row)
                return row
            if sql == stock.FILE_SQL:
                asset = next(a for a in state["assets"] if a["id"] == args[0])
                asset.update(shopify_file_status=args[2], shopify_file_gid=args[3], shopify_cdn_url=args[4])
                return asset
            if sql in (stock.ENLARGED_SQL, stock.PENDING_SQL):
                asset = next(a for a in state["assets"] if a["id"] == args[0])
                note = args[3] if sql == stock.ENLARGED_SQL else args[2]
                if sql == stock.ENLARGED_SQL:
                    asset["content_sha256"] = args[2]
                asset["source_status_note"] = (asset.get("source_status_note") or "") + " · " + note
                state["notes"].append(note)
                return asset
            raise AssertionError(sql)

        async def fetch(self, sql, *args):
            assert sql == stock.EXISTING_SQL
            return list(state["assets"])

    async def reference(connection, item):
        return state["url"]

    async def football(connection, item):
        return state["football"] if item.get("game") == "Sports Cards" else None

    async def stage_picture(client, picture, filename, *, transfer_seconds):
        state["staged"].append((picture.width, picture.height, picture.mime_type))
        return STAGED + filename

    async def no_network(*args, **kwargs):
        raise AssertionError("the source address must never be fetched or probed for a copy-only source")

    import app.object_storage as object_storage
    monkeypatch.setattr(object_storage, "configured_object_storage", lambda: store)
    monkeypatch.setattr(stock, "_reference_url", reference)
    monkeypatch.setattr(stock, "_football_url", football)
    monkeypatch.setattr(stock.sizing, "stage_picture", stage_picture)
    monkeypatch.setattr(stock.sizing, "fetch_source", no_network)
    monkeypatch.setattr(stock.sizing, "probe_size", no_network)
    state["connection"] = Connection()
    return state


async def _ensure(db, client):
    return await stock.ensure_stock_image(db["connection"], inventory_id=ITEM, owner_id=OWNER, user_id=USER,
                                          client=client)


# --- A. Pokemon: TCGplayer-sourced reference picture -------------------------------------------

@pytest.mark.asyncio
async def test_tcgplayer_reference_becomes_the_listing_picture_from_our_copy(db):
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    row = db["inserts"][0]
    # Provenance is truthful: the real source, our copy, the s63 basis, who decided.
    assert row["public_source_url"] == TCGP and row["source_type"] == "LICENSED_PROVIDER"
    assert "TCGplayer" in row["source_provider"] and "stored copy" in row["source_provider"]
    assert "TCGCSV" in row["source_reference"]
    assert "CDPA 1988 s63" in row["rights_basis"] and row["permission_evidence_url"] == stock.LEGAL_BASIS_URL
    assert "never by its address" in row["source_status_note"] and "14 Dec 2026" in row["source_status_note"]
    # The Shopify file came from the copy's bytes (staged upload), at the copy's own size.
    assert db["store"].reads == [db["mirror"]["object_key"]]
    assert db["staged"] == [(716, 1000, "image/jpeg")] and len(client.created) == 1
    assert row["shopify_file_status"] == "READY"
    assert stock.COPY_MARKER in row["source_status_note"] and len(row["content_sha256"]) == 64
    assert db["mirror"]["content_sha256"][:16] in row["source_status_note"]


@pytest.mark.asyncio
async def test_small_copy_is_enlarged_to_500px_within_2x(db):
    data = webp(400, 558)
    db["store"].data = data
    db["mirror"].update(content_sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data))
    assert (await _ensure(db, Shopify()))["state"] == "READY"
    assert db["staged"] == [(500, 698, "image/jpeg")]
    assert "ENLARGED_FOR_LISTING_V1" in db["inserts"][0]["source_status_note"]


@pytest.mark.asyncio
async def test_copy_too_small_to_enlarge_lists_as_is_and_is_marked_for_google(db):
    data = webp(200, 279)
    db["store"].data = data
    db["mirror"].update(content_sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data))
    assert (await _ensure(db, Shopify()))["state"] == "READY"
    assert db["staged"] == [(200, 279, "image/jpeg")]
    note = db["inserts"][0]["source_status_note"]
    assert "ENLARGE_PENDING_V1: TOO_SMALL_TO_ENLARGE" in note and "our stored copy" in note


@pytest.mark.asyncio
async def test_no_verified_copy_means_no_picture_yet_never_a_hotlink(db):
    db["mirror"] = None    # mirror RETRY / missing: COPY_SQL finds no VERIFIED row
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "PREPARING"
    assert not db["inserts"] and not client.created and not db["staged"]
    assert await stock.stock_picture_outlook(db["connection"], inventory_id=ITEM, owner_id=OWNER) == stock.NONE


@pytest.mark.asyncio
async def test_unreadable_copy_fails_closed_without_falling_back_to_the_source(db):
    db["store"].fail = RuntimeError("R2 down")
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "PREPARING"
    assert not client.created and not db["staged"]
    assert db["inserts"][0]["shopify_file_status"] == "NOT_UPLOADED"   # retried on the next pass


@pytest.mark.asyncio
async def test_outlook_is_ready_when_our_copy_exists(db):
    assert await stock.stock_picture_outlook(db["connection"], inventory_id=ITEM, owner_id=OWNER) == stock.READY


@pytest.mark.asyncio
async def test_rerun_is_idempotent(db):
    client = Shopify()
    await _ensure(db, client)
    assert (await _ensure(db, client))["state"] == "READY"
    assert len(db["inserts"]) == 1 and len(client.created) == 1 and len(db["store"].reads) == 1


@pytest.mark.asyncio
async def test_interrupted_upload_is_reused_not_uploaded_twice(db):
    client = Shopify()
    await _ensure(db, client)
    # The database lost the result (e.g. the transaction rolled back): same copy, same file name.
    db["inserts"][0].update(shopify_file_status="NOT_UPLOADED", shopify_file_gid=None)
    assert (await _ensure(db, client))["state"] == "READY"
    assert len(client.created) == 1 and len(db["staged"]) == 1


@pytest.mark.asyncio
async def test_listing_sync_uses_the_narrow_copy_function(db):
    db["member"] = False    # the automatic sync is not a member of the seller's account
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    assert db["fn_creates"][0][2] == TCGP and not db["inserts"]
    sha_and_note = [(r[5], r[7]) for r in db["fn_records"] if r[7]]
    assert sha_and_note and len(sha_and_note[0][0]) == 64 and stock.COPY_MARKER in sha_and_note[0][1]
    assert db["staged"] and len(client.created) == 1


@pytest.mark.parametrize("url", [
    "http://tcgplayer-cdn.tcgplayer.com/product/523456_in_1000x1000.jpg",
    "https://tcgplayer-cdn.tcgplayer.com/product/523456_in_1000x1000.jpg?x=1",
    "https://tcgplayer-cdn.tcgplayer.com:8443/product/523456_in_1000x1000.jpg",
    "https://tcgplayer-cdn.tcgplayer.com/product/523456_300w.jpg",
    "https://tcgplayer-cdn.tcgplayer.com/avatar/523456_in_1000x1000.jpg",
    "https://evil.tcgplayer-cdn.tcgplayer.com/product/523456_in_1000x1000.jpg",
    "https://www.tcgplayer.com/product/523456_in_1000x1000.jpg",
    "https://stock-photos.gletech.com/Baseball/2025/4321/front_98765.jpg",
    "https://stock-photos.gletech.com/Soccer/2025-26/4321/back_98765.jpg",
])
def test_wrong_host_or_path_is_refused(url):
    assert stock.copy_kind(url) is None
    if "tcgplayer" in url:
        assert not _trusted_reference_url(url)
        assert not provider_reference_artwork_url(url, "TCGdex", "POKEMON_TCG")


def test_exact_paths_are_copy_only():
    assert stock.copy_kind(TCGP) == stock.TCGPLAYER
    assert stock.copy_kind(TCGP.replace("_in_1000x1000", "_400w")) == stock.TCGPLAYER
    assert stock.copy_kind(FOOT) == stock.FOOTBALL
    # An official publisher picture keeps the old path (listed by address as before).
    assert stock.copy_kind("https://en.onepiece-cardgame.com/images/cardlist/card/OP01-001.png") is None


# --- B. Football: exactly the linked card -----------------------------------------------------

BASE = {"subject_name": "Bukayo Saka", "card_number": "12", "parallel": "Base", "print_run": None}


def test_exact_card_base_yes_parallel_no():
    assert fapi.exact_card(dict(BASE), dict(BASE, subject_name="bukayo  SAKA"))
    assert not fapi.exact_card(dict(BASE, parallel="Gold", print_run=50), BASE)       # parallel picked
    assert not fapi.exact_card(dict(BASE, parallel="Purple Refractor"), BASE)         # parallel typed
    assert not fapi.exact_card(dict(BASE, print_run=99), BASE)
    assert not fapi.exact_card(dict(BASE, card_number="13"), BASE)
    assert not fapi.exact_card(dict(BASE, parallel=""), dict(BASE, parallel=""))
    assert not fapi.exact_card(BASE, None)
    # A numbered insert whose own picture the checklist holds is exact when unchanged.
    insert = dict(BASE, parallel="Variation", print_run=25)
    assert fapi.exact_card(dict(insert), insert)


@pytest.fixture
def linked(monkeypatch):
    state = {"sports": dict(BASE), "reference": dict(BASE), "mirror": {"status": "VERIFIED", "source_url": FOOT},
             "source": FOOT}
    key = "x:" + "a" * 64

    class Connection:
        async def fetch(self, sql, *args):
            assert sql == fapi.LINKED_SQL
            return [{"catalogue_id": CAT, "reference_key": key, "sports_card": json.dumps(state["sports"])}]

        async def fetchval(self, sql, *args):
            assert "football_checklist_picture_get" in sql and args == (98765,)
            return json.dumps(state["mirror"])

    async def resolve(connection, value):
        assert value == key
        return {"provider": "sportscardchecklist", "set_id": "scc-4321", "provider_id": "sportscardchecklist:98765",
                "sports_card": state["reference"]}

    async def source(connection, set_id, checklist_id):
        assert (set_id, checklist_id) == (4321, 98765)
        return state["source"]

    monkeypatch.setattr(fapi, "_resolve", resolve)
    monkeypatch.setattr(fapi, "_picture_source", source)
    state["connection"], state["key"] = Connection(), key
    return state


@pytest.mark.asyncio
async def test_linked_exact_football_card_has_our_copied_picture(linked):
    picture = await fapi.exact_linked_picture(linked["connection"], CAT)
    assert picture == {"key": linked["key"], "set_id": 4321, "checklist_id": 98765, "source_url": FOOT,
                       "copied": True}


@pytest.mark.asyncio
async def test_parallel_never_takes_the_base_cards_picture(linked):
    linked["sports"] = dict(BASE, parallel="Gold", print_run=50)
    assert await fapi.exact_linked_picture(linked["connection"], CAT) is None


@pytest.mark.asyncio
async def test_football_copy_not_made_yet_is_reported(linked):
    linked["mirror"] = {"status": "RETRY", "source_url": FOOT}
    assert (await fapi.exact_linked_picture(linked["connection"], CAT))["copied"] is False


@pytest.mark.asyncio
async def test_checklist_lookup_failure_means_no_picture_not_an_error(linked, monkeypatch):
    async def cold(connection, value):
        raise RuntimeError("catalogue snapshot cold")
    monkeypatch.setattr(fapi, "_resolve", cold)
    assert await fapi.linked_pictures(linked["connection"], [CAT]) == {}


@pytest.mark.asyncio
async def test_football_card_lists_with_its_copied_picture(db):
    db["item"].update(game="Sports Cards", name="Bukayo Saka", variant="Base", set_name="2025 Topps PL")
    db["url"], db["football"] = None, FOOT
    db["mirror"].update(provider="sportscardchecklist", system_code="SPORTS_CARDS",
                        provider_id="sportscardchecklist:98765")
    client = Shopify()
    assert (await _ensure(db, client))["state"] == "READY"
    row = db["inserts"][0]
    assert row["public_source_url"] == FOOT and "Sports Card Checklist" in row["source_provider"]
    assert row["media_variant"] == "Base" and db["staged"] and len(client.created) == 1


@pytest.mark.asyncio
async def test_football_parallel_without_its_own_picture_has_none(db):
    # exact_linked_picture refuses the parallel, so _football_url gives nothing: the existing
    # no-stock-picture behaviour (NONE: "no stock picture for this exact printing yet", not listed).
    db["item"].update(game="Sports Cards", variant="Gold · /50")
    db["url"], db["football"] = None, None
    client = Shopify()
    answer = await _ensure(db, client)
    assert answer["state"] == "NONE" and answer["reason"] == stock.REASONS[stock.NONE]
    assert not db["inserts"] and not client.created


@pytest.mark.asyncio
async def test_football_url_reads_the_exact_link_only_for_sports_cards(monkeypatch):
    seen = []

    async def exact(connection, catalogue_id):
        seen.append(catalogue_id)
        return {"source_url": FOOT}
    monkeypatch.setattr(fapi, "exact_linked_picture", exact)
    assert await stock._football_url(None, {"game": "Sports Cards", "catalogue_id": CAT}) == FOOT
    assert await stock._football_url(None, {"game": "Pokemon", "catalogue_id": CAT}) is None
    assert seen == [CAT]


# --- C. The seller's item screen ---------------------------------------------------------------

class InventoryConnection:
    def __init__(self, item=None, key="x:" + "b" * 64):
        self.item, self.key = item, key

    async def fetch(self, sql, *args):
        if sql == owner_inventory.REFERENCE_ART_SQL:
            return [{"id": CAT, "catalogue_language": "English", "urls": None,
                     "football_reference_key": self.key}]
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        return self.item


@pytest.mark.asyncio
async def test_inventory_item_shows_the_football_picture(monkeypatch):
    async def pictures(connection, ids):
        return {CAT: {"key": "x:" + "b" * 64, "source_url": FOOT, "copied": False}}
    monkeypatch.setattr(fapi, "linked_pictures", pictures)
    item = {"id": ITEM, "catalogue_id": CAT, "language": "English", "product_type": "CARD"}
    await owner_inventory.add_reference_artwork(InventoryConnection(), [item])
    assert item["reference_image_path"] == f"/api/v1/owner/inventory/{ITEM}/reference-image"
    assert "reference_image_url" not in item    # never a listing source by address
    # In a list, the path is offered only once our copy exists (tiles never trigger a copy).
    a, b = (dict(item, id=uuid4()) for _ in range(2))
    await owner_inventory.add_reference_artwork(InventoryConnection(), [a, b])
    assert "reference_image_path" not in a and "reference_image_path" not in b
    # Another language or a graded slab never shows it.
    other = dict(item, language="Japanese")
    slab = dict(item, grading_company="PSA", grade="10")
    await owner_inventory.add_reference_artwork(InventoryConnection(), [other])
    await owner_inventory.add_reference_artwork(InventoryConnection(), [slab])
    assert "reference_image_path" not in other and "reference_image_path" not in slab
    # A card with no checklist link never even asks (one query for the whole list, as before).
    unlinked = dict(item, id=uuid4())
    await owner_inventory.add_reference_artwork(InventoryConnection(key=None), [unlinked])
    assert "reference_image_path" not in unlinked


@pytest.mark.asyncio
async def test_inventory_reference_image_route_serves_our_football_copy(monkeypatch):
    connection = InventoryConnection({"id": ITEM, "catalogue_id": CAT, "language": "English",
                                      "product_type": "CARD", "grading_company": None, "grade": None,
                                      "certificate_number": None})
    copied = []

    @asynccontextmanager
    async def user_connection(pool, user_id, request_id):
        yield connection

    async def exact(conn, catalogue_id):
        return {"key": "x:" + "c" * 64, "source_url": FOOT, "copied": True}

    async def copy_picture(pool, user_id, request_id, key, **kwargs):
        copied.append(key)
        return b"RIFF....WEBP"

    async def no_relay(url):
        raise AssertionError("the provider address must not be relayed")

    monkeypatch.setattr(owner_inventory, "user_connection", user_connection)
    monkeypatch.setattr(fapi, "exact_linked_picture", exact)
    monkeypatch.setattr(fapi, "copy_picture", copy_picture)
    monkeypatch.setattr(owner_inventory, "reference_thumbnail", no_relay)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="r1"))
    response = await owner_inventory.reference_image(ITEM, request, SimpleNamespace(user_id=USER),
                                                     {"owner_id": OWNER})
    assert response.body == b"RIFF....WEBP" and response.media_type == "image/webp"
    assert response.headers["X-Drop-Rate-Image"] == "REFERENCE_ONLY" and copied == ["x:" + "c" * 64]


# --- D. Existing live listings ------------------------------------------------------------------

def _pictureless(world, *, source=TCGP, gid=None):
    catalogue = uuid4()
    product = "gid://shopify/Product/7"
    world["shop"].products[product] = []
    world["db"].listing(product, catalogue=catalogue)
    asset = world["db"].asset(catalogue, gid=gid)
    asset["public_source_url"] = source
    if gid:
        world["shop"].files[gid] = {"fileStatus": "READY", "size": (716, 1000)}
    return product, asset


async def _run(world, **kwargs):
    return await backfill.run_backfill(world["db"].connect, world["shop"], settings=SETTINGS, user_id=BF_USER,
                                       fetch=world["fetch"], google_sync=world["google_sync"], **kwargs)


@pytest.mark.asyncio
async def test_live_listing_without_a_picture_gets_its_ready_stock_picture(world):
    product, asset = _pictureless(world, gid="gid://shopify/MediaImage/s1")
    report = await _run(world)
    assert report["counts"] == {"WOULD_ADD": 1} and report["product_ids_to_fix"] == [product]
    assert world["shop"].calls == []
    report = await _run(world, apply=True, product_ids=[product])
    result = report["results"][0]
    assert result["status"] == "FIXED" and result["added"] is True
    assert world["shop"].products[product] == ["gid://shopify/MediaImage/s1"]
    assert not any(call[0] == "detach" for call in world["shop"].calls)
    # Idempotent: a second run finds the picture there.
    assert (await _run(world))["counts"] == {"ALREADY_OK": 1}


@pytest.mark.asyncio
async def test_live_listing_without_a_picture_gets_one_made_through_sell_rules(world, monkeypatch):
    catalogue = uuid4()
    product = "gid://shopify/Product/8"
    world["shop"].products[product] = []
    world["db"].listing(product, catalogue=catalogue)

    async def outlook(connection, *, inventory_id, owner_id):
        return stock.READY

    async def ensure(connection, *, inventory_id, owner_id, user_id, client):
        world["db"].asset(catalogue, gid="gid://shopify/MediaImage/m1")
        world["shop"].files["gid://shopify/MediaImage/m1"] = {"fileStatus": "READY", "size": (716, 1000)}
        return {"state": stock.READY, "reason": None}

    monkeypatch.setattr(stock, "stock_picture_outlook", outlook)
    monkeypatch.setattr(stock, "ensure_stock_image", ensure)
    assert (await _run(world))["sample"][0]["make_picture"] is True
    report = await _run(world, apply=True, product_ids=[product])
    assert report["results"][0]["status"] == "FIXED"
    assert world["shop"].products[product] == ["gid://shopify/MediaImage/m1"]


@pytest.mark.asyncio
async def test_pictureless_listing_with_no_stock_picture_is_left_alone(world, monkeypatch):
    catalogue = uuid4()
    world["shop"].products["gid://shopify/Product/9"] = []
    world["db"].listing("gid://shopify/Product/9", catalogue=catalogue)

    async def outlook(connection, *, inventory_id, owner_id):
        return stock.NONE
    monkeypatch.setattr(stock, "stock_picture_outlook", outlook)
    report = await _run(world, apply=True)
    assert report["counts"] == {"SKIPPED_NO_PICTURE": 1} and world["shop"].calls == []


@pytest.mark.asyncio
async def test_small_copy_only_picture_is_enlarged_from_our_copy_not_downloaded(world, monkeypatch):
    catalogue = uuid4()
    product = "gid://shopify/Product/10"
    world["shop"].add(product, "gid://shopify/MediaImage/old", (400, 558))
    world["db"].listing(product, catalogue=catalogue)
    asset = world["db"].asset(catalogue, gid="gid://shopify/MediaImage/old")
    asset["public_source_url"] = TCGP

    async def our_copy(connection, url, *, timeout_seconds):
        assert url == TCGP
        return webp(400, 558)

    async def fetch(url):
        raise AssertionError("never downloaded from the source address")

    monkeypatch.setattr(stock, "our_copy", our_copy)
    world["fetch"] = fetch
    report = await _run(world, apply=True)
    assert report["counts"] == {"FIXED": 1}
    new_id = world["shop"].products[product][0]
    assert world["shop"].files[new_id]["size"] == (500, 698)


# --- the migration (written, not applied) ---------------------------------------------------------

def test_migration_is_numbered_last_and_keeps_the_guards():
    folder = ROOT / "database/migrations"
    name = "20261215120000_mirrored_stock_pictures.sql"
    names = sorted(p.name for p in folder.glob("*.sql"))
    assert name in names
    # It must run after what it calls: tcg.create_stock_picture / tcg.stock_picture_rows
    # (20261205100000) and tcg_private.football_checklist_link_reference (20261215100000). Later
    # migrations (15 Dec: duplicate-row repoint, English listing names) touch none of these.
    assert name > "20261215100000_football_checklist_staging.sql" > "20261205100000_stock_picture_functions.sql"
    for later in names[names.index(name) + 1:]:
        text = (folder / later).read_text(encoding="utf-8")
        assert "create_mirrored_stock_picture" not in text and "stock_picture_rows" not in text, later
    body = (folder / name).read_text(encoding="utf-8")
    assert "tcg.is_platform_admin()" in body and "v_item.sale_intent <> 'FOR_SALE'" in body
    assert "m.status = 'VERIFIED'" in body and "r.image_url = p_url" in body
    assert "'reference_key' = 'x:' || pg_catalog.encode(pg_catalog.sha256" in body
    assert "created by the listing sync" in body and "insert into tcg.stock_picture_rows" in body
    assert "grant execute on function tcg.create_mirrored_stock_picture" in body
    assert "alter policy" not in body and "create_stock_picture(" not in body.replace("create_mirrored_stock_picture(", "")
    # The SQL path patterns are the Python ones.
    tcg = re.search(r"p_url ~ '(\^https://tcgplayer[^']+)'", body).group(1)
    foot = re.search(r"p_url ~ '(\^https://stock-photos[^']+)'", body).group(1)
    assert re.fullmatch(tcg.replace("[.]", r"\."), TCGP) and re.fullmatch(foot.replace("[.]", r"\."), FOOT)


def test_seller_item_never_shows_a_copy_only_source_address():
    # Until Shopify holds the copy-made file, the item shows no listing image (not the source address).
    sql = owner_inventory.DETAIL_SQL
    assert "tcgplayer-cdn[.]tcgplayer[.]com|stock-photos[.]gletech[.]com" in sql
    assert "then null" in sql
