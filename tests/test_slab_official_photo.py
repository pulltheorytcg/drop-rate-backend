"""A slab's grader photo is its listing picture (owner decisions, 5 Dec 2026)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from app import api
from app import media_resolver as resolver
from app import shopify_pipeline
from app import slab_official_photo as photo
from app.grading_certificates import parse_ace_certificate_page

ROOT = Path(__file__).resolve().parents[1]
ACE = parse_ace_certificate_page("590532", (ROOT / "tests/fixtures/ace_cert_590532.html").read_text(encoding="utf-8"))
CATALOGUE_NAME = "Nico Robin (Premium Card Collection -ONE PIECE FILM RED Edition-)"
FRONT = "https://collectible-images.ams3.cdn.digitaloceanspaces.com/public/collectible/590532/590532_front.webp"
MIGRATION = (ROOT / "database/migrations/20261205210000_slab_grader_listing_photo.sql").read_text(encoding="utf-8")


def test_the_grader_photo_is_saved_with_its_source_for_the_matching_card_only():
    rows = photo.photo_rows(ACE, card_name=CATALOGUE_NAME, card_number="OP01-017", grade="10")
    assert [row["side"] for row in rows] == ["FRONT"] and rows[0]["url"] == FRONT
    assert rows[0]["provider"] == "ACE" and rows[0]["certificate"] == "590532"
    assert rows[0]["source_reference"] == "ACE certificate 590532 official record: https://acegrading.com/cert/590532"
    assert "listing picture to sell this slab" in rows[0]["rights_basis"]
    # A mistyped certificate naming another card, an unverified record or another host: nothing.
    assert photo.photo_rows(ACE, card_name="Monkey.D.Luffy", card_number="OP01-017", grade="10") == []
    assert photo.photo_rows(ACE, card_name=CATALOGUE_NAME, card_number="OP05-119", grade="10") == []
    assert photo.photo_rows(ACE.model_copy(update={"verified": False}), card_name=CATALOGUE_NAME,
                            card_number="OP01-017", grade="10") == []
    for url in ("https://evil.test/590532_front.webp", FRONT.replace("590532", "590533")):
        assert photo.photo_rows(ACE.model_copy(update={"front_image_url": url}), card_name=CATALOGUE_NAME,
                                card_number="OP01-017", grade="10") == []


def test_psa_images_come_from_psas_own_image_host_and_other_graders_have_none():
    psa = ACE.model_copy(update={"provider": "PSA", "certificate_number": "113437109",
                                 "front_image_url": "https://d1htnxwo4o0jhw.cloudfront.net/cert/1/front.jpg",
                                 "back_image_url": "https://d1htnxwo4o0jhw.cloudfront.net/cert/1/back.jpg"})
    assert photo.grader_image_url(psa, "FRONT") and photo.grader_image_url(psa, "BACK")
    assert photo.grader_image_url(psa.model_copy(update={"front_image_url": "https://cdn.example/f.jpg"}), "FRONT") is None
    for grader in ("BGS", "CGC", "TAG"):
        assert photo.grader_image_url(ACE.model_copy(update={"provider": grader}), "FRONT") is None


def test_the_database_function_accepts_only_the_graders_own_image_of_the_items_certificate():
    function = MIGRATION.split("create or replace function tcg.save_slab_grader_photo(")[1].split("$$;")[0]
    assert "v_item.grader is distinct from p_provider" in function
    assert "v_item.certificate is distinct from p_certificate" in function
    assert "'https://collectible-images.ams3.cdn.digitaloceanspaces.com/public/collectible/'" in function
    assert "d1htnxwo4o0jhw" in function and "psacard" in function
    assert "rights_tier = 'STOREFRONT_ALLOWED'" in function and "tcg.slab_grader_photo_caller_allowed" in function
    for name in ("save_slab_grader_photo", "record_slab_grader_photo_copy", "record_slab_grader_photo_file",
                 "slab_grader_photo_source"):
        assert f"grant execute on function tcg.{name}(" in MIGRATION, name
        assert f"revoke all on function tcg.{name}(" in MIGRATION, name
    assert MIGRATION.count("security definer") == 6 and MIGRATION.count("set search_path = pg_catalog, tcg") == 6
    assert "\nbegin;\n" in MIGRATION and MIGRATION.rstrip().endswith("commit;")


class _Connection:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchval(self, sql, *args):
        if self.fail:
            raise RuntimeError("refused")
        self.calls.append((sql, args))
        return "media-1"


def test_saving_at_add_uses_the_guarded_function_and_never_fails_the_add():
    ok = _Connection()
    saved = asyncio.run(photo.save_official_slab_photo(ok, owner_id="o", inventory_id="i", user_id="u", record=ACE,
                                                       card_name=CATALOGUE_NAME, card_number="OP01-017", grade="10"))
    assert saved == {"saved": True, "reason": None, "source": "ACE", "source_url": FRONT, "media_ids": ["media-1"]}
    sql, args = ok.calls[0]
    assert sql == photo.SAVE_SQL and args[:5] == ("i", "ACE", "590532", "FRONT", FRONT)
    failed = asyncio.run(photo.save_official_slab_photo(_Connection(fail=True), owner_id="o", inventory_id="i",
                                                        user_id="u", record=ACE, card_name=CATALOGUE_NAME,
                                                        card_number="OP01-017", grade="10"))
    assert failed["saved"] is False and failed["reason"] == "SAVE_FAILED"


def test_the_copy_step_stores_our_own_copy_and_makes_the_shopify_file_from_it(monkeypatch):
    import app.db as db
    recorded = []

    class Connection:
        async def fetchrow(self, sql, *args):
            return {"id": "m1", "public_source_url": FRONT, "alt_text": "Nico Robin · ACE slab photo",
                    "shopify_file_status": "NOT_UPLOADED", "shopify_file_gid": None, "content_sha256": None}

        async def fetchval(self, sql, *args):
            recorded.append((sql, args))
            return True

    @asynccontextmanager
    async def fake_connection(pool, user, request_id):
        yield Connection()

    class Store:
        def put_verified_media(self, data):
            return {"key": "drop-rate/private-media/" + "a" * 64 + ".webp", "sha256": "a" * 64,
                    "size_bytes": len(data), "verified": True}

        def signed_media_url(self, key):
            return "https://storage.example/signed/" + key

    class Shopify:
        created = []

        async def create_file_from_url(self, *, source_url, alt_text):
            self.created.append(source_url)
            return {"id": "gid://shopify/MediaImage/1", "fileStatus": "READY",
                    "image": {"url": "https://cdn.shopify.com/s/files/slab.webp"}}

    async def download(url):
        assert url == FRONT
        from PIL import Image
        import io
        buffer = io.BytesIO()
        Image.new("RGB", (600, 840), (200, 30, 30)).save(buffer, "WEBP")
        return buffer.getvalue()

    monkeypatch.setattr(db, "user_connection", fake_connection)
    monkeypatch.setattr(photo, "_download", download)
    shopify = Shopify()
    result = asyncio.run(photo.prepare_listing_photo(object(), media_id="m1", actor_user_id="00000000-0000-0000-0000-000000000001",
                                                     request_id="r", client=shopify, store=Store()))
    assert result == {"state": "READY", "copied": True}
    assert shopify.created == ["https://storage.example/signed/drop-rate/private-media/" + "a" * 64 + ".webp"]
    assert recorded[0][0] == photo.COPY_SQL and recorded[0][1][1].endswith(".webp")
    assert recorded[1][0] == photo.FILE_SQL and recorded[1][1][1:4] == (
        "READY", "gid://shopify/MediaImage/1", "https://cdn.shopify.com/s/files/slab.webp")


def _slab_item(**changes):
    item = {"id": "inv-1", "owner_id": "owner-1", "catalogue_id": "cat-1", "product_type": "CARD",
            "grading_company": "ACE", "grade": "10", "certificate_number": "590 532", "language": "English",
            "variant": "", "store_price_minor": 4500, "identity_confirmed": True}
    item.update(changes)
    return item


def _asset(id, **fields):
    base = {"id": id, "approval_status": "APPROVED", "rights_status": "VERIFIED", "source_status": "ACTIVE",
            "media_kind": "IMAGE", "shopify_file_status": "READY", "shopify_file_gid": f"gid://shopify/MediaImage/{id}",
            "shopify_cdn_url": f"https://cdn.shopify.com/{id}.webp", "side": "FRONT", "owner_id": "owner-1",
            "approved_at": "2026-12-05T10:00:00Z"}
    base.update(fields)
    return base


GRADER = _asset("grader", scope="INVENTORY_ITEM", inventory_id="inv-1", source_type="OFFICIAL_PROVIDER",
                rights_tier="STOREFRONT_ALLOWED", capture_context="GRADED_SLAB", source_provider="ACE",
                provider_asset_id="ace-certificate:590532:front")
STOCK = _asset("stock", scope="CANONICAL_CARD", catalogue_id="cat-1", source_type="OFFICIAL_PROVIDER",
               rights_tier="STOREFRONT_ALLOWED", media_language="English", media_variant="",
               rights_basis="Stock catalogue picture")
SCAN = _asset("scan", scope="INVENTORY_ITEM", inventory_id="inv-1", source_type="CONSIGNOR_UPLOAD",
              rights_tier="INTERNAL_REFERENCE_ONLY", capture_context="GRADED_SLAB")


def test_a_slab_with_a_verified_grader_photo_lists_it_first_and_the_stock_picture_second():
    for channel in ("SHOPIFY", "EBAY"):
        decision = resolver.resolve_media(_slab_item(), [STOCK, GRADER, SCAN], channel=channel)
        assert decision["complete"] and decision["resolutionSource"] == resolver.OFFICIAL_GRADER_PHOTO, channel
        assert [media["id"] for media in decision["selectedMedia"]] == ["grader", "stock"], channel
        assert decision["shopifyFileIds"][:2] == ["gid://shopify/MediaImage/grader", "gid://shopify/MediaImage/stock"] \
            or channel == "EBAY"
    ebay = resolver.resolve_media(_slab_item(), [STOCK, GRADER], channel="EBAY")
    assert ebay["imageUrls"] == ["https://cdn.shopify.com/grader.webp", "https://cdn.shopify.com/stock.webp"]
    assert ebay["stockImage"] is False


def test_without_a_matching_grader_photo_the_slab_rule_is_unchanged():
    others = (dict(GRADER, provider_asset_id="ace-certificate:111111:front"),      # another certificate
              dict(GRADER, source_provider="PSA"),                                  # another grader
              dict(GRADER, rights_tier="INTERNAL_REFERENCE_ONLY"),                  # not a listing picture
              dict(GRADER, shopify_file_status="PROCESSING"),                       # not ready in Shopify
              dict(GRADER, inventory_id="inv-2"))                                   # another item
    for grader in (None, *others):
        assets = [STOCK] + ([grader] if grader else [])
        for channel in ("SHOPIFY", "EBAY"):
            decision = resolver.resolve_media(_slab_item(), assets, channel=channel)
            assert not decision["complete"] and decision["resolutionSource"] != resolver.OFFICIAL_GRADER_PHOTO
            assert decision["selectedMedia"] == []
    # A condition or identity exception still needs the seller's own photos.
    assert not resolver.resolve_media(_slab_item(identity_confirmed=False), [STOCK, GRADER], channel="SHOPIFY")["complete"]


def test_raw_cards_are_unchanged():
    raw = _slab_item(grading_company=None, grade=None, certificate_number=None, condition="Near Mint")
    decision = resolver.resolve_media(raw, [STOCK, GRADER], channel="SHOPIFY")
    assert decision["complete"] and [media["id"] for media in decision["selectedMedia"]] == ["stock"]
    assert decision["resolutionSource"] == "CANONICAL_STOREFRONT"


def test_shopify_attaches_the_grader_photo_first_and_makes_it_the_main_picture():
    import inspect
    source = inspect.getsource(shopify_pipeline)
    block = source[source.index("grader_first = launch"):source.index("updated_variant = await shopify.update_variant")]
    assert "for file_id in ordered_file_ids:" in block
    assert "move_product_media_first(product_id=product_id, media_id=ordered_file_ids[0])" in block
    assert "else sorted(media_file_ids)" in block                               # other listings unchanged


def test_the_slab_add_saves_the_photos_then_copies_them_in_the_background():
    source = (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")
    add = source[source.index("async def owner_graded_certificate_intake"):source.index("def rejected_candidate_blocks_intake")]
    assert add.index("Graded inventory creation could not be verified") < add.index("save_official_slab_photo(")
    assert "prepare_listing_photos, request.app.state.db_pool" in add
    assert api._inventory_image_source_allowed(FRONT)
    assert not api._inventory_image_direct_browser_allowed(FRONT)


def test_the_backfill_runs_on_railway_as_a_founder_route_dry_run_unless_asked():
    import inspect
    from app import slab_grader_backfill as backfill
    from app.access_control import require_platform_admin_request
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(slab_grader_backfill_router)" in main       # registered (order not asserted)
    routes = {route.path: route for route in backfill.router.routes}
    route = routes["/api/v1/founder/slab-grader-photos/backfill"]
    assert route.methods == {"POST"}
    assert any(dep.call is require_platform_admin_request for dep in route.dependant.dependencies)
    apply_param = inspect.signature(backfill.slab_grader_photo_backfill).parameters["apply"].default
    assert apply_param.default is False
    source = inspect.getsource(backfill)
    assert "readonly_snapshot=not apply" in source and "if apply and images:" in source
    assert '"published_to_channels": 0' in source and "publish_inventory_to_shopify" not in source
    # The log names the certificate and card name only: never a token, a URL or image bytes.
    log_line = source[source.index('log.warning("SLAB_GRADER_BACKFILL'):source.index('entry["card_name"]')]
    assert "token" not in log_line.lower() and "url" not in log_line.lower() and "data" not in log_line
    assert backfill.outcome(None, False, [], "PSA", False) == "NOT_CHECKED_NO_PSA_TOKEN"
    assert backfill.outcome(None, False, ["ACE"], "ACE", False) == "NO_RECORD"
    assert backfill.outcome(ACE, False, ["ACE"], "ACE", False) == "RECORD_IS_ANOTHER_CARD"
    assert backfill.outcome(ACE.model_copy(update={"front_image_url": None}), True, [], "ACE", False) == "MATCH_NO_IMAGE"
    assert backfill.outcome(ACE, True, ["ACE"], "ACE", False) == "MATCH"


FIX = (ROOT / "database/migrations/20261205220000_slab_grader_photo_save_fix.sql").read_text(encoding="utf-8")


def test_the_save_fix_lets_a_grader_photo_sit_beside_the_sellers_photo_and_never_changes_a_tier():
    # Apply on 5 Dec 2026 saved 0: UniqueViolation (one live item photo per side) and RaiseError from the
    # media_asset_identity_immutable trigger (a row's rights_tier cannot change).
    normal = FIX.split("\ncreate unique index media_assets_inventory_live_side_uidx")[1].split(";")[0]
    assert "not (source_type = 'OFFICIAL_PROVIDER' and coalesce(capture_context, '') = 'GRADED_SLAB')" in normal
    assert "approval_status <> 'REJECTED'" in normal and "shopify_file_status <> 'FAILED'" in normal
    grader = FIX.split("\ncreate unique index if not exists media_assets_inventory_grader_live_side_uidx")[1].split(";")[0]
    assert "source_type = 'OFFICIAL_PROVIDER'" in grader and "source_status <> 'REVOKED'" in grader
    function = FIX.split("create or replace function tcg.save_slab_grader_photo(")[1].split("$$;")[0]
    update = function.split("update tcg.media_assets")[1].split(";")[0]
    assert "rights_tier" not in update and "source_status = 'REVOKED'" in update
    assert "revoked_by_user_id = v_user" in update and "revocation_reason" in update
    assert "case when v_ready then v_old.shopify_file_gid end" in function       # keeps the ready Shopify file
    assert "if found and v_old.rights_tier = 'STOREFRONT_ALLOWED' then" in function
    assert "\nbegin;\n" in FIX and FIX.rstrip().endswith("commit;")


def test_a_save_failure_is_readable_in_the_log_and_on_the_founders_screen():
    class RaiseError(Exception):
        message = "slab grader photo: not allowed for this account"
        detail = "secret row text"
    assert photo.error_text(RaiseError()) == "RaiseError: slab grader photo: not allowed for this account"

    class Failing(_Connection):
        async def fetchval(self, sql, *args):
            raise RaiseError()
    errors = []
    saved = asyncio.run(photo.save_grader_photos(Failing(), inventory_id="i", record=ACE, card_name=CATALOGUE_NAME,
                                                 card_number="OP01-017", grade="10", errors=errors))
    assert saved == [] and errors == ["FRONT: RaiseError: slab grader photo: not allowed for this account"]
    js = (ROOT / "backend/app/static/founder-dashboard.js").read_text(encoding="utf-8")
    assert 'errors.length ? ` · ${errors.join("; ")}` : ""' in js
