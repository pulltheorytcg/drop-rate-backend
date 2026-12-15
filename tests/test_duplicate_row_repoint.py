"""Moving held copies off a duplicate catalogue row (duplicate_row_repoint, 15 Dec 2026).

Real-PostgreSQL behaviour of tcg.repoint_copy_to_linked_row is in duplicate_row_repoint_postgres.py.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import duplicate_row_repoint as d
from app.access_control import require_platform_admin_request
from app.auth import AuthenticatedUser, require_user

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database/migrations/20261215140000_repoint_duplicate_row_stock.sql"
OWNER = "a01b132c-5ffb-4e6c-ac2a-e637175283da"
DUP, LINKED = "b7a7c6ac-9ee0-429e-b44b-b63a221afde6", "fb6565b5-e3df-441d-90cc-74eaab5c337a"


def row(rid, **extra):
    return {"id": rid, "product_type": "CARD", "game": "One Piece", "name": "Monkey.D.Luffy", "set_name": "Royal Blood",
            "card_number": "OP10-111", "variant": "Foil", "rarity": "Rare", "language": "English", **extra}


def item(**extra):
    return {"id": "99bc5149-a1a8-4cfc-9fb8-0f38eeba078b", "inventory_code": "INV-99BC5149A1A84CFC9FB80F38EEBA078B",
            "catalogue_id": DUP, "owner_id": OWNER, "status": "APPROVED", "sale_intent": "FOR_SALE",
            "identity_confirmed": True, "version": 2, "language": "English", "condition": "Near Mint",
            "grading_company": None, "grade": None, "seal_status": None, "store_price_minor": 800,
            "condition_review_status": "NOT_REVIEWED", **extra}


def picture(cid, gid, **extra):
    return {"id": str(uuid4()), "scope": "CANONICAL_CARD", "side": "FRONT", "catalogue_id": cid, "inventory_id": None,
            "owner_id": OWNER, "media_kind": "IMAGE", "source_type": "OFFICIAL_PROVIDER", "source_provider": "Bandai",
            "rights_tier": "STOREFRONT_ALLOWED", "media_variant": "Foil", "media_language": "English",
            "approval_status": "APPROVED", "rights_status": "VERIFIED", "shopify_file_status": "READY",
            "shopify_file_gid": gid, "shopify_cdn_url": "https://cdn.shopify.com/x.png", "capture_context": None,
            "permission_evidence_url": "https://www.legislation.gov.uk/ukpga/1988/48/section/63",
            "rights_basis": "listing", "public_source_url": "https://example.invalid/x.png", "source_reference": "r",
            "provider_asset_id": "p", "source_status": "ACTIVE", "revoked_at": None, **extra}


PUBLISHED = {"channel": "SHOPIFY", "state": "PUBLISHED", "listing_key": "inventory:x", "test_mode": False,
             "sold_at": None, "reserved": False}
PRINTING = {"provider_entity_type": "CARD_PRINTING", "match_status": "VERIFIED", "provider_variant_key": "",
            "source_provider": "Punk Records", "provider_id": "OP10-111_p1", "provider_language": "English"}
VERDICT = {"reason": d.VERDICT, "linked_rows": [LINKED]}


def run(it=None, *, source=None, target=None, verdict=VERDICT, links=(PUBLISHED,), source_mappings=(),
        target_mappings=(PRINTING,), media=None):
    gid = "gid://shopify/MediaImage/1"
    media = media if media is not None else [picture(DUP, gid), picture(LINKED, gid)]
    return d.assess(it or item(), source=source or row(DUP), target=target or row(LINKED), verdict=verdict,
                    links=list(links), source_mappings=list(source_mappings), target_mappings=list(target_mappings),
                    media=media)


# --- the verdict ---------------------------------------------------------------------------------

def test_a_copy_whose_listing_reads_the_same_on_both_rows_would_move():
    entry = run()
    assert entry["verdict"] == "WOULD_REPOINT", entry["refusals"]
    assert entry["listing_changes"] == [] and entry["printing"] == "Punk Records:English:OP10-111_p1"
    assert entry["listing_title_now"] == entry["listing_title_after_move"]


def test_only_the_catalogue_id_metafield_is_allowed_to_differ():
    listing = d.listing_from(d.as_listed(item(), row(DUP)), [])
    assert all(m["key"] != "catalogue_id" for m in listing["metafields"])
    assert {"title", "handle", "descriptionHtml", "tags", "seo", "picture"} <= set(listing)


@pytest.mark.parametrize("verdict, refusal", [
    (None, "NOT_VERDICT_PRINTING_LINKED_TO_ANOTHER_ROW"),
    ({"reason": "TWO_ROWS_FOR_ONE_PRINTING", "linked_rows": [LINKED]}, "NOT_VERDICT_PRINTING_LINKED_TO_ANOTHER_ROW"),
    ({"reason": d.VERDICT, "linked_rows": [str(uuid4())]}, "TARGET_IS_NOT_THE_ONE_LINKED_ROW"),
    ({"reason": d.VERDICT, "linked_rows": [LINKED, str(uuid4())]}, "TARGET_IS_NOT_THE_ONE_LINKED_ROW"),
])
def test_wrong_target_or_verdict_is_refused(verdict, refusal):
    entry = run(verdict=verdict)
    assert entry["verdict"] == "REFUSED" and refusal in entry["refusals"]


@pytest.mark.parametrize("status", ["SOLD", "RESERVED", "WITHDRAWN"])
def test_sold_reserved_or_withdrawn_copies_are_refused(status):
    assert f"STATUS_{status}" in run(item(status=status))["refusals"]


@pytest.mark.parametrize("link, refusal", [
    ({**PUBLISHED, "listing_key": "shopify-pool:abc"}, "SHOPIFY_LINK_POOLED_RESERVED_SOLD_OR_TEST"),
    ({**PUBLISHED, "reserved": True}, "SHOPIFY_LINK_POOLED_RESERVED_SOLD_OR_TEST"),
    ({**PUBLISHED, "state": "SOLD"}, "SHOPIFY_LINK_POOLED_RESERVED_SOLD_OR_TEST"),
    ({**PUBLISHED, "test_mode": True}, "SHOPIFY_LINK_POOLED_RESERVED_SOLD_OR_TEST"),
    ({"channel": "POOL", "state": "ACTIVE"}, "POOLED_LISTING_MEMBER"),
    ({"channel": "EBAY", "state": "PUBLISHED"}, "EBAY_LINK"),
    ({"channel": "WHATNOT", "state": "PUBLISHED"}, "WHATNOT_LINK"),
])
def test_pooled_reserved_sold_and_other_channel_copies_are_refused(link, refusal):
    entry = run(links=[link])
    assert entry["verdict"] == "REFUSED" and refusal in entry["refusals"]


def test_two_shopify_links_are_refused():
    assert "SEVERAL_SHOPIFY_LINKS" in run(links=[PUBLISHED, PUBLISHED])["refusals"]


def test_a_known_finish_never_moves_onto_an_unknown_or_other_finish():
    assert "FINISH_DIFFERS" in run(target=row(LINKED, variant="Unknown"))["refusals"]
    assert "FINISH_DIFFERS" in run(target=row(LINKED, variant="Normal"))["refusals"]
    assert d.same_finish("Holofoil", "Foil") and d.same_finish("foil", " Foil ")
    assert not d.same_finish("Unknown", "Unknown") and not d.same_finish("Holofoil", "")


def test_a_japanese_name_without_an_exact_english_one_is_refused_and_shown():
    entry = run(target=row(LINKED, name="モンキー・D・ルフィ"))
    assert entry["verdict"] == "REFUSED" and "LISTING_WOULD_CHANGE_ON_A_LATER_SHOPIFY_REBUILD" in entry["refusals"]
    fields = {c["field"] for c in entry["listing_changes"]}
    assert {"title", "handle", "seo"} <= fields
    assert "モンキー" in entry["listing_title_after_move"] and entry["wording_only"] is False


def test_an_official_set_title_reads_as_the_live_set_name():
    entry = run(target=row(LINKED, set_name="BOOSTER PACK -ROYAL BLOOD- [OP-10]"))
    assert entry["verdict"] == "WOULD_REPOINT" and entry["listing_changes"] == []


def test_wording_only_differences_move_and_are_listed():
    entry = run(source=row(DUP, name="Monkey.D.Luffy (111) (Parallel)", rarity="R"),
                target=row(LINKED, name="Monkey.D.Luffy (Parallel)"))
    assert entry["verdict"] == "WOULD_REPOINT", entry["refusals"]
    assert entry["wording_only"] and entry["picture_same"]
    title = next(c for c in entry["listing_changes"] if c["field"] == "title")
    assert "(111)" in title["now"] and "(111)" not in title["after_move"]


def test_a_japanese_target_with_an_exact_english_name_moves():
    library = {"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "Japanese", "provider_id": "SV5a-078",
               "name": "イーブイ", "card_number": "078/66", "set_id": "SV5a", "set_name": "クリムゾンヘイズ"}
    source = row(DUP, game="Pokemon", name="Eevee", set_name="Crimson Haze", card_number="078/066",
                 variant="Holofoil", rarity="Art Rare", language="Japanese")
    target = row(LINKED, game="Pokemon", name="イーブイ", set_name="クリムゾンヘイズ", card_number="078/66",
                 variant="Holofoil", rarity="Unknown", language="Japanese", library=library)
    printing = {**PRINTING, "source_provider": "TCGdex", "provider_id": "SV5a-078", "provider_language": "Japanese"}
    entry = run(item(language="Japanese"), source=source, target=target, target_mappings=[printing], media=[])
    assert entry["verdict"] == "WOULD_REPOINT", (entry["refusals"], entry["listing_changes"])
    assert entry["listing_title_after_move"] == "Eevee 078/066 Holofoil – Crimson Haze – Japanese – Near Mint"
    assert entry["fills_target_rarity"] == "Art Rare" and entry["listing_changes"] == []


def test_a_lost_rarity_or_other_card_is_not_wording():
    entry = run(source=row(DUP, rarity="Super Rare"), target=row(LINKED, rarity="Common"))
    assert entry["wording_only"] is False and entry["verdict"] == "REFUSED"


def test_a_lost_or_different_picture_is_refused():
    lost = run(media=[picture(DUP, "gid://shopify/MediaImage/1")])
    assert "picture" in {c["field"] for c in lost["listing_changes"]} and lost["verdict"] == "REFUSED"
    other = run(media=[picture(DUP, "gid://1"), picture(LINKED, "gid://2")])
    assert "picture" in {c["field"] for c in other["listing_changes"]}


def test_language_must_match_and_korean_never_moves():
    assert "LANGUAGE_DIFFERS" in run(target=row(LINKED, language="Japanese"))["refusals"]
    assert "LANGUAGE_DIFFERS" in run(source=row(DUP, language="Korean"), target=row(LINKED, language="Korean"),
                                     it=item(language="Korean"))["refusals"]
    # An empty language on the duplicate row is read from the copy, as the function does.
    assert run(source=row(DUP, language=None))["verdict"] == "WOULD_REPOINT"


def test_a_linked_duplicate_row_or_unlinked_target_is_refused():
    assert "DUPLICATE_ROW_HAS_A_LIBRARY_LINK" in run(source_mappings=[PRINTING])["refusals"]
    assert "TARGET_NOT_LINKED_TO_ONE_PRINTING" in run(target_mappings=[])["refusals"]
    review = {**PRINTING, "match_status": "REVIEW", "provider_id": "x"}
    assert "TARGET_NOT_LINKED_TO_ONE_PRINTING" in run(target_mappings=[PRINTING, review])["refusals"]


def test_the_fingerprint_has_the_functions_shape():
    gid = "gid://shopify/MediaImage/1"
    media = [picture(DUP, gid, id="b"), picture(DUP, gid, id="a"), picture(LINKED, gid, id="c")]
    got = d.expected_fingerprint(row(DUP), row(LINKED), media)
    assert set(got) == {"from", "to", "media_from", "media_to"}
    assert set(got["from"]) == set(d.CATALOGUE_FIELDS) and got["media_from"] == ["a", "b"]
    sql = MIGRATION.read_text(encoding="utf-8")
    for field in d.CATALOGUE_FIELDS:
        assert f"'{field}',v_from.{field}" in sql and f"'{field}',v_to.{field}" in sql


# --- apply ---------------------------------------------------------------------------------------

class FakeConnection:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    @asynccontextmanager
    async def _tx(self):
        yield

    def transaction(self):
        return self._tx()

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        if self.fail:
            raise self.fail
        return json.dumps({"status": "REPOINTED", "inventory_id": args[0], "catalogue_id": args[3],
                           "identity_confirmed": True, "version": args[1] + 1})


def _patch_assessments(monkeypatch, entries):
    async def fake(connection, codes, **_):
        return [dict(e) for e in entries]
    monkeypatch.setattr(d, "load_assessments", fake)


def test_apply_sends_only_would_repoint_copies_with_their_fingerprint(monkeypatch):
    good = {**run(), "expected": {"from": {}, "to": {}, "media_from": [], "media_to": []}}
    bad = run(target=row(LINKED, name="イーブイ"))
    _patch_assessments(monkeypatch, [good, {**bad, "inventory_code": "INV-OTHER"}])
    connection = FakeConnection()
    report = asyncio.run(d.apply_codes(connection, ["INV-99BC5149A1A84CFC9FB80F38EEBA078B", "INV-OTHER"]))
    assert [c[0] for c in connection.calls] == [d.APPLY_SQL]
    args = connection.calls[0][1]
    assert args[1:4] == (2, DUP, LINKED) and json.loads(args[4]) == good["expected"]
    assert json.loads(args[5])["shopify_called"] is False
    assert report["counts"] == {"REPOINTED": 1, "REFUSED": 1} and report["shopify_called"] is False


def test_a_database_refusal_is_reported_and_the_rest_carry_on(monkeypatch):
    good = {**run(), "expected": {}}
    _patch_assessments(monkeypatch, [good, {**good, "inventory_code": "INV-SECOND"}])
    error = asyncpg.exceptions.SerializationError("STALE:CATALOGUE_ROWS_OR_PICTURES_CHANGED")
    report = asyncio.run(d.apply_codes(FakeConnection(fail=error), ["a", "b"]))
    assert report["counts"] == {"REFUSED": 2}
    assert report["results"][0]["sqlstate"] == "40001"
    assert "STALE" in report["results"][0]["refusals"][0]


def test_already_repointed_copies_are_not_sent_again(monkeypatch):
    _patch_assessments(monkeypatch, [{"inventory_code": "INV-A", "verdict": "ALREADY_REPOINTED", "refusals": []}])
    connection = FakeConnection()
    report = asyncio.run(d.apply_codes(connection, ["INV-A"]))
    assert connection.calls == [] and report["counts"] == {"ALREADY_REPOINTED": 1}


# --- routes --------------------------------------------------------------------------------------

def test_the_apply_body_needs_codes_and_the_exact_confirm():
    with pytest.raises(ValidationError):
        d.RepointApply(inventory_codes=["INV-A"])
    with pytest.raises(ValidationError):
        d.RepointApply(inventory_codes=["INV-A"], confirm="yes")
    with pytest.raises(ValidationError):
        d.RepointApply(inventory_codes=[], confirm=d.CONFIRMATION)
    with pytest.raises(ValidationError):
        d.RepointApply(inventory_codes=["INV-A", "inv-a"], confirm=d.CONFIRMATION)
    with pytest.raises(ValidationError):
        d.RepointApply(inventory_codes=["31c43a34"], confirm=d.CONFIRMATION)
    body = d.RepointApply(inventory_codes=[" inv-a "], confirm=d.CONFIRMATION)
    assert body.inventory_codes == ["INV-A"]


def _client(monkeypatch, *, founder: bool):
    calls = []

    @asynccontextmanager
    async def fake_connection(*_args, **_kwargs):
        yield object()

    async def fake_admin(_connection):
        if not founder:
            raise HTTPException(status_code=403, detail="Platform administrator access required")
        return {"access_role": "PLATFORM_ADMIN"}

    async def fake_apply(_connection, codes, **_):
        calls.append(codes)
        return {"mode": "APPLY", "counts": {}, "results": [], "shopify_called": False}

    monkeypatch.setattr(d, "user_connection", fake_connection)
    monkeypatch.setattr(d, "require_platform_admin", fake_admin)
    monkeypatch.setattr(d, "apply_codes", fake_apply)
    monkeypatch.setattr(d, "get_settings", lambda: SimpleNamespace(media_physical_photo_threshold_minor=5_000))
    app = FastAPI()
    app.state.db_pool = object()
    app.include_router(d.router)
    app.dependency_overrides[require_user] = lambda: AuthenticatedUser(
        user_id=UUID("00000000-0000-4000-8000-000000000003"), session_id=None)
    app.dependency_overrides[require_platform_admin_request] = fake_admin_request(founder)
    return TestClient(app), calls


def fake_admin_request(founder):
    def dependency():
        if not founder:
            raise HTTPException(status_code=403, detail="Platform administrator access required")
        return {"access_role": "PLATFORM_ADMIN"}
    return dependency


URL = "/api/v1/founder/catalogue/library-links/duplicate-row-stock/apply"


def test_routes_are_founder_only(monkeypatch):
    assert any(dep.dependency is require_platform_admin_request for dep in d.router.dependencies)
    client, calls = _client(monkeypatch, founder=False)
    response = client.post(URL, json={"inventory_codes": ["INV-A"], "confirm": d.CONFIRMATION})
    assert response.status_code == 403 and calls == []


def test_nothing_happens_without_the_confirm_string(monkeypatch):
    client, calls = _client(monkeypatch, founder=True)
    assert client.post(URL, json={"inventory_codes": ["INV-A"]}).status_code == 422
    assert client.post(URL, json={"inventory_codes": ["INV-A"], "confirm": "REPOINT"}).status_code == 422
    assert calls == []
    response = client.post(URL, json={"inventory_codes": ["INV-A"], "confirm": d.CONFIRMATION})
    assert response.status_code == 200 and calls == [["INV-A"]]


# --- static safety -------------------------------------------------------------------------------

def test_the_module_never_calls_shopify():
    source = Path(d.__file__).read_text(encoding="utf-8")
    for forbidden in ("shopify_client", "ShopifyAdminClient", "update_product", "_client(", "httpx"):
        assert forbidden not in source, forbidden


def test_the_migration_is_founder_only_audited_and_keeps_history():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "security definer" in sql and "set search_path to ''" in sql
    assert "<> 'PLATFORM_ADMIN'" in sql
    assert "grant execute on function tcg.repoint_copy_to_linked_row(uuid,integer,uuid,uuid,jsonb,jsonb) to tcg_api" in sql
    assert "from public,anon,authenticated,service_role" in sql
    assert "'SAME_PRINTING_REPOINT'" in sql
    for kept in ("'PHYSICAL_REVIEW'", "'IMPORT_EXACT'", "'IMPORT_DEFAULT_LANGUAGE'", "'PROVIDER_EXACT'",
                 "'CORRECTION'", "'SYSTEM_INVALIDATION'"):
        assert kept in sql, kept
    assert "INVENTORY_REPOINTED_TO_LINKED_ROW" in sql
    lowered = sql.lower()
    assert "delete from" not in lowered and "drop table" not in lowered and "truncate" not in lowered
    assert "update tcg.shopify_inventory_links" not in lowered
    # The one catalogue write: the linked row's blank/'Unknown' rarity from the duplicate row.
    assert lowered.count("update tcg.catalogue_products") == 1
    assert "update tcg.catalogue_products set rarity=v_rarity where id=p_to" in lowered
    assert "store_price_minor" not in lowered.split("create or replace function")[1].split("update tcg.inventory_items")[1]


def test_the_migration_sorts_after_main():
    names = sorted(p.name for p in (ROOT / "database/migrations").glob("*.sql"))
    assert names[-1] == MIGRATION.name or MIGRATION.name > "20261215120000_mirrored_stock_pictures.sql"
