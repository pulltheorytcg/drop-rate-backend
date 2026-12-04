from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import owner_inventory as api
from app.access_control import require_owner_portal_request
from app.media_resolver import resolve_storefront_media
from app.shopify_completeness import shipping_profile_key


@pytest.fixture
def harness(monkeypatch):
    owner, actor, item_id = uuid4(), uuid4(), uuid4()
    state = {"item": {"id": item_id, "owner_id": owner, "catalogue_id": uuid4(), "version": 3,
                     "inventory_code": "INV-ONE", "status": "DRAFT", "sale_intent": "PERSONAL_COLLECTION",
                     "language": "Japanese", "condition": None, "seal_status": "SEALED",
                     "grading_company": None, "grade": None, "certificate_number": None},
             "receipts": {}, "added": [], "writes": [], "profiles": set()}
    class Connection:
        async def fetchval(self, sql, *args):
            if "select product_type from tcg.catalogue_products" in sql:
                assert args == (state["item"]["catalogue_id"],)
                return state.get("detail", {}).get("product_type", "SEALED")
            if "from tcg.shopify_shipping_profiles" in sql:
                assert args[0] == owner
                if "not active" in sql:
                    return args[1] in state.get("inactive_profiles", ())
                if "active" not in sql:  # any row at all, before a standard is copied
                    return args[1] in state["profiles"] or args[1] in state.get("inactive_profiles", ())
                state.setdefault("profile_checks", []).append(args[1])
                return args[1] in state["profiles"]
            raise AssertionError(sql)
        async def execute(self, sql, *args):
            state["writes"].append((sql, args))
            if "insert into tcg.shopify_shipping_profiles" in sql:
                assert args[0] == owner
                state["profiles"].add(args[1]); state.setdefault("copied", []).append(args)
            if "insert into tcg.request_receipts" in sql:
                state["receipts"][args[1]] = {"payload_hash": args[2], "response": args[3]}
            if "status='WITHDRAWN'" in sql:
                state["item"]["status"] = "WITHDRAWN"
        async def fetchrow(self, sql, *args):
            if sql == api.DETAIL_SQL:
                return deepcopy(state.get("detail"))
            if "status='APPROVED',sale_intent='FOR_SALE'" in sql:
                state["item"].update(store_price_minor=args[3],status="APPROVED",sale_intent="FOR_SALE",identity_confirmed=True,
                                     source_record={"seller_held_approval":__import__('json').loads(args[4])},version=args[2]+1)
                return {k:state["item"][k] for k in ("id","inventory_code","version","status","sale_intent","store_price_minor")}
            if "from tcg.request_receipts" in sql:
                assert args[0] == owner
                return state["receipts"].get(args[1])
            if "select * from tcg.inventory_items" in sql:
                assert "owner_id=$2" in sql and args[1] == owner
                return deepcopy(state["item"]) if args[0] == item_id else None
            if "insert into tcg.inventory_items" in sql:
                assert args[2] == owner and "'DRAFT','PERSONAL_COLLECTION',false" in sql
                row = {"id": args[0], "inventory_code": args[1], "status": "DRAFT", "sale_intent": "PERSONAL_COLLECTION", "version": 1}
                state["added"].append(row)
                return row
            if "update tcg.inventory_items" in sql:
                assert "owner_id=$2 and version=$3" in sql and args[1] == owner
                state["item"].update(store_price_minor=args[3], status=args[4], sale_intent=args[5], version=args[2]+1)
                if len(args)>6 and args[6] is not None:
                    state["item"]["condition"]=args[6]
                return {k:state["item"][k] for k in ("id","inventory_code","version","status","sale_intent","store_price_minor")}
            raise AssertionError(sql)
    @asynccontextmanager
    async def connection(*args):
        before = deepcopy(state)
        try:
            yield Connection()
        except Exception:
            state.clear(); state.update(before); raise
    monkeypatch.setattr(api, "user_connection", connection)
    wake = []
    monkeypatch.setattr(api, "request_shopify_sync", lambda request: wake.append(True))
    async def protect(*args):
        state["item"].update(sale_intent="PERSONAL_COLLECTION", version=state["item"]["version"]+1)
    withdrawal = AsyncMock(side_effect=protect)
    monkeypatch.setattr(api, "change_inventory_sale_intent", withdrawal)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())), state=SimpleNamespace(request_id="fixture"))
    return SimpleNamespace(state=state,id=item_id,owner=owner,request=request,user=SimpleNamespace(user_id=actor),
                           access={"owner_id":owner},wake=wake,withdrawal=withdrawal)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["selling_price", "approval_request", "add_copy", "withdraw_copy"])
@pytest.mark.parametrize("failure", ["foreign", "stale", "SOLD", "RESERVED", "WITHDRAWN"])
async def test_mutations_reject_foreign_stale_and_locked_copies(harness, route, failure):
    h=harness
    if failure in {"SOLD","RESERVED","WITHDRAWN"}: h.state["item"]["status"]=failure
    if route=="withdraw_copy" and failure=="WITHDRAWN":
        result=await api.withdraw_copy(h.id,api.VersionRequest(version=3),h.request,h.user,h.access)
        assert result["replayed"] and not h.withdrawal.called
        return
    item_id=uuid4() if failure=="foreign" else h.id
    version=2 if failure=="stale" else 3
    payload=(api.AddCopy(version=version,confirmed=True) if route=="add_copy" else
             api.VersionRequest(version=version) if route=="withdraw_copy" else api.SellingPrice(version=version,store_price_minor=1000))
    args=[item_id,payload,h.request,h.user,h.access]
    if route=="add_copy":args.append(uuid4())
    with pytest.raises(HTTPException) as error: await getattr(api,route)(*args)
    assert error.value.status_code==(404 if failure=="foreign" else 409)
    assert not h.state["added"] and not h.wake and not h.withdrawal.called


@pytest.mark.asyncio
async def test_seller_approval_requests_inspection_and_never_approves_identity(harness):
    h=harness;h.state["item"].update(identity_confirmed=False,acquisition_cost_minor=None,storage_location_id=None)
    result=await api.approval_request(h.id,api.SellingPrice(version=3,store_price_minor=1234),h.request,h.user,h.access)
    assert result["item"]["status"]=="INSPECTION" and result["item"]["sale_intent"]=="FOR_SALE"
    assert result["item"]["store_price_minor"]==1234 and h.wake==[True]
    assert h.state["item"]["identity_confirmed"] is False
    assert "acquisition_cost_minor" not in result["item"]


@pytest.mark.asyncio
async def test_verified_sealed_seller_can_approve_with_catalogue_photo(harness):
    h=harness
    h.state['profiles'].add(shipping_profile_key({'product_type':'SEALED','catalogue_id':h.state['item']['catalogue_id']}))
    h.state['detail']={**h.state['item'],'owner_type':'CONSIGNOR','product_type':'SEALED',
        'catalogue_identity_status':'VERIFIED','catalogue_language':'Japanese',
        'image_url':'https://cdn.shopify.com/op17.webp','name':'OP17 pack','set_name':'OP17','variant':''}
    result=await api.approval_request(h.id,api.SellingPrice(version=3,store_price_minor=1000),h.request,h.user,h.access)
    assert result['item']['status']=='APPROVED' and h.state['item']['identity_confirmed']
    assert h.state['item']['source_record']['seller_held_approval']['actor_user_id']==str(h.user.user_id)
    assert h.state['item'].get('acquisition_cost_minor') is None and h.state['item'].get('storage_location_id') is None
    assert h.wake==[True]


@pytest.mark.asyncio
async def test_reference_only_art_cannot_be_silently_promoted_by_seller(harness):
    h=harness
    h.state['profiles'].add(shipping_profile_key({'product_type':'SEALED','catalogue_id':h.state['item']['catalogue_id']}))
    h.state['detail']={**h.state['item'],'owner_type':'CONSIGNOR','product_type':'SEALED',
        'catalogue_identity_status':'VERIFIED','catalogue_language':'Japanese','image_url':None}
    with pytest.raises(HTTPException) as e:
        await api.approval_request(h.id,api.SellingPrice(version=3,store_price_minor=1000),h.request,h.user,h.access)
    assert e.value.status_code==422 and h.state['item']['status']=='DRAFT' and not h.wake


@pytest.mark.asyncio
async def test_selling_price_preserves_status_intent_and_market_value(harness):
    h=harness;h.state["item"].update(status="APPROVED",market_value_minor=888)
    await api.selling_price(h.id,api.SellingPrice(version=3,store_price_minor=1500),h.request,h.user,h.access)
    assert h.state["item"]["market_value_minor"]==888
    assert h.state["item"]["status"]=="APPROVED" and h.state["item"]["sale_intent"]=="PERSONAL_COLLECTION"


@pytest.mark.asyncio
async def test_add_copy_replay_survives_parent_change_without_duplicate(harness):
    h=harness;key=uuid4();payload=api.AddCopy(version=3,confirmed=True)
    first=await api.add_copy(h.id,payload,h.request,h.user,h.access,key)
    h.state["item"]["version"]=4
    replay=await api.add_copy(h.id,payload,h.request,h.user,h.access,key)
    assert replay["replayed"] and replay["item"]==first["item"] and len(h.state["added"])==1
    assert first["item"]["status"]=="DRAFT" and first["item"]["sale_intent"]=="PERSONAL_COLLECTION"
    with pytest.raises(HTTPException) as error:
        await api.add_copy(h.id,api.AddCopy(version=4,confirmed=True),h.request,h.user,h.access,key)
    assert error.value.status_code==409


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["grading_company", "grade", "certificate_number"])
async def test_quantity_never_duplicates_a_slab_certificate(harness, field):
    h=harness;h.state["item"][field]="10"
    with pytest.raises(HTTPException) as error:
        await api.add_copy(h.id,api.AddCopy(version=3,confirmed=True),h.request,h.user,h.access,uuid4())
    assert error.value.status_code==422 and not h.state["added"]


@pytest.mark.asyncio
async def test_remote_withdrawal_failure_keeps_history_and_local_protection(harness):
    h=harness
    async def failed(*args):
        h.state["item"].update(sale_intent="PERSONAL_COLLECTION",version=4)
        raise HTTPException(502,"Channel withdrawal needs retry")
    h.withdrawal.side_effect=failed
    with pytest.raises(HTTPException) as error: await api.withdraw_copy(h.id,api.VersionRequest(version=3),h.request,h.user,h.access)
    assert error.value.status_code==502 and h.state["item"]["status"]=="DRAFT"
    assert h.state["item"]["sale_intent"]=="PERSONAL_COLLECTION"
    assert not any("status='WITHDRAWN'" in sql for sql,_ in h.state["writes"])


@pytest.mark.asyncio
async def test_successful_withdrawal_protects_channels_before_lowering_active_stock(harness):
    h=harness
    await api.withdraw_copy(h.id,api.VersionRequest(version=3),h.request,h.user,h.access)
    assert h.withdrawal.await_count==1 and h.state["item"]["status"]=="WITHDRAWN"
    assert not any("delete" in sql.lower() for sql,_ in h.state["writes"])


@pytest.mark.parametrize("payload", [{"version":1,"store_price_minor":99},{"version":1,"store_price_minor":123.4},
    {"version":1,"store_price_minor":100,"owner_id":"foreign"},{"version":1,"store_price_minor":100,"identity_confirmed":True},
    {"version":1,"store_price_minor":100,"status":"APPROVED"}])
def test_seller_input_cannot_expand_authority_or_bypass_price_floor(payload):
    with pytest.raises(ValidationError):api.SellingPrice(**payload)


def test_every_inventory_control_requires_owner_portal_access():
    for route in api.router.routes:
        assert require_owner_portal_request in [dependency.call for dependency in route.dependant.dependencies]


def test_consignor_comic_shows_physical_photo_and_shipping_blockers_not_generic_cover():
    item = {
        "id": uuid4(), "catalogue_id": uuid4(), "owner_type": "CONSIGNOR",
        "product_type": "COMIC", "game": "Marvel Comics", "status": "INSPECTION",
        "identity_ready": False, "intake_ready": False, "cost_recorded": False,
        "location_recorded": False, "language": "English", "condition": "Mint",
        "store_price_minor": 1000,
        # Display-only publisher cover art is not a physical copy listing photo.
        "image_url": "https://example.test/generic-cover.webp",
    }
    item["shopify_shipping_profile_key"] = shipping_profile_key(item)
    item["shopify_shipping_ready"] = False
    item["shopify_media_blockers"] = resolve_storefront_media(item, [])["blockers"]
    reasons = api.approval_blockers(item)
    assert item["shopify_shipping_profile_key"] == "COMIC_BOOK"
    assert "Shopify media: approved first-party physical front image" in reasons
    assert "Drop Rate must configure shipping profile COMIC_BOOK" in reasons
    assert any("exact printing" in reason for reason in reasons)
    assert not any("cost" in reason.lower() for reason in reasons)
    assert any("Storage / dispatch location" in reason for reason in reasons)
    assert not any("Catalogue image is being prepared" in reason for reason in reasons)


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["New", "Like New", "Very Good", "Good", "Fair", "Damaged"])
async def test_figure_with_valid_condition_is_refused_because_figures_have_no_postage(harness, condition):
    # 3 Dec 2026: the publisher needs a shipping profile for every item and
    # none can exist for a figure that is not a standard Funko Pop
    # (UNSUPPORTED_FIGURE), so it could only ever be approved and then stuck.
    h = harness
    h.state["item"].update(seal_status=None, condition=None, identity_confirmed=False)
    h.state["detail"] = {**h.state["item"], "product_type": "FIGURE", "owner_type": "CONSIGNOR"}
    with pytest.raises(HTTPException) as error:
        await api.approval_request(h.id, api.ListingRequest(version=3,store_price_minor=1200,condition=condition), h.request,h.user,h.access)
    assert error.value.status_code == 422 and "Only standard Funko Pop" in error.value.detail
    assert h.state["item"]["status"] == "DRAFT" and h.state["item"]["condition"] is None and not h.wake


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", [None, "Near Mint", "PSA 10"])
async def test_figure_submission_cannot_omit_condition_or_use_card_grading(harness, condition):
    h = harness
    h.state["item"].update(seal_status=None, condition=None)
    h.state["detail"] = {**h.state["item"], "product_type": "FIGURE", "owner_type": "CONSIGNOR"}
    with pytest.raises(HTTPException) as error:
        await api.approval_request(h.id,api.ListingRequest(version=3,store_price_minor=1200,condition=condition),h.request,h.user,h.access)
    assert error.value.status_code == 422
    assert h.state["item"]["status"] == "DRAFT" and not h.wake


def test_figure_readiness_requires_figure_condition_not_packaging():
    item = {"product_type": "FIGURE", "identity_ready": True, "location_recorded": True,
            "language": "English", "store_price_minor": 1000, "condition": "Like New",
            "seal_status": None, "image_url": "https://example.test/approved-photo.webp"}
    assert api.approval_blockers(item) == []
    assert api.approval_blockers(dict(item,condition=None)) == ["Figure condition"]


def test_typed_identity_keeps_edition_fields_and_excludes_private_provenance():
    submitted_by = str(uuid4())
    item = api.public_collectible_identity({"product_type": "FIGURE", "identity_source": "SELLER_ENTERED",
        "figure_details": {"manufacturer": "Bandai", "edition": "First release", "release_year": 2024,
                           "submitted_by_user_id": submitted_by, "internal": {"secret": True}},
        "sports_card": {"team": "Wrong type"}})
    assert item["figure_details"] == {"manufacturer": "Bandai", "edition": "First release", "release_year": 2024}
    assert item["identity_source"] == "SELLER_ENTERED" and "sports_card" not in item
    assert submitted_by not in str(item)
    sports = api.public_collectible_identity({"product_type": "CARD", "identity_source": submitted_by,
        "sports_card": '{"sport":"Basketball","parallel":"Silver","print_run":99,"submitted_by_user_id":"private"}'})
    assert sports["sports_card"] == {"sport": "Basketball", "parallel": "Silver", "print_run": 99}
    assert "identity_source" not in sports


@pytest.mark.asyncio
async def test_ambiguous_or_unsafe_artwork_is_not_guessed():
    catalogue=uuid4();item={"id":uuid4(),"catalogue_id":catalogue}
    for urls in [["https://www.onepiece-cardgame.com/a.png","https://www.onepiece-cardgame.com/b.png"],
                 ["http://127.0.0.1/private"],[]]:
        connection=SimpleNamespace(fetch=AsyncMock(return_value=[{"id":catalogue,"urls":urls}]))
        assert "reference_image_url" not in (await api.add_reference_artwork(connection,[dict(item)]))[0]


# 3 Dec 2026: an approved seller comic could never publish because the seller
# had only a RAW_CARD shipping profile. Items with no Drop Rate default
# postage are refused when the seller asks to list them, not approved.

def _comic(h, **extra):
    h.state["item"].update(seal_status=None, condition="Very Fine", identity_confirmed=False)
    h.state["detail"] = {**h.state["item"], "product_type": "COMIC", "game": "Comics",
                         "owner_type": "CONSIGNOR", **extra}


@pytest.mark.asyncio
async def test_comic_without_comic_postage_is_refused_and_stays_saved(harness):
    h = harness
    _comic(h)
    h.state["profiles"].add("RAW_CARD")  # what one-tap selling gives a seller
    with pytest.raises(HTTPException) as error:
        await api.approval_request(h.id, api.SellingPrice(version=3, store_price_minor=1500), h.request, h.user, h.access)
    assert error.value.status_code == 422
    assert "postage for comics" in error.value.detail and "still saved" in error.value.detail
    assert h.state["item"]["status"] == "DRAFT" and h.state["item"]["sale_intent"] == "PERSONAL_COLLECTION"
    assert h.state["item"]["version"] == 3 and not h.wake


@pytest.mark.asyncio
async def test_comic_with_comic_postage_goes_to_review(harness):
    h = harness
    _comic(h)
    h.state["profiles"].add("COMIC_BOOK")
    result = await api.approval_request(h.id, api.SellingPrice(version=3, store_price_minor=1500), h.request, h.user, h.access)
    assert result["item"]["status"] == "INSPECTION" and h.state["profile_checks"] == ["COMIC_BOOK"]


@pytest.mark.asyncio
async def test_manga_needs_manga_postage_not_comic_postage(harness):
    h = harness
    _comic(h, game="Manga")
    h.state["profiles"].add("COMIC_BOOK")
    with pytest.raises(HTTPException) as error:
        await api.approval_request(h.id, api.SellingPrice(version=3, store_price_minor=1500), h.request, h.user, h.access)
    assert "postage for manga" in error.value.detail and h.state["item"]["status"] == "DRAFT"


@pytest.mark.asyncio
async def test_sealed_without_its_postage_weight_is_not_self_approved(harness):
    h = harness
    h.state['detail'] = {**h.state['item'], 'owner_type': 'CONSIGNOR', 'product_type': 'SEALED',
        'catalogue_identity_status': 'VERIFIED', 'catalogue_language': 'Japanese',
        'image_url': 'https://cdn.shopify.com/op17.webp', 'name': 'OP17 pack', 'set_name': 'OP17', 'variant': ''}
    with pytest.raises(HTTPException) as error:
        await api.approval_request(h.id, api.SellingPrice(version=3, store_price_minor=1000), h.request, h.user, h.access)
    assert error.value.status_code == 422 and "postage weight for this sealed product" in error.value.detail
    assert h.state["item"]["status"] == "DRAFT" and not h.state["item"].get("identity_confirmed") and not h.wake


@pytest.mark.asyncio
async def test_already_approved_comic_price_change_is_not_blocked(harness):
    h = harness
    _comic(h)
    h.state["item"]["status"] = "APPROVED"
    h.state["detail"]["status"] = "APPROVED"
    result = await api.approval_request(h.id, api.SellingPrice(version=3, store_price_minor=1800), h.request, h.user, h.access)
    assert result["item"]["status"] == "APPROVED" and "profile_checks" not in h.state


@pytest.mark.asyncio
async def test_stale_version_is_refused_before_the_postage_check(harness):
    h = harness
    _comic(h)
    with pytest.raises(HTTPException) as error:
        await api.approval_request(h.id, api.SellingPrice(version=2, store_price_minor=1500), h.request, h.user, h.access)
    assert error.value.status_code == 409 and "profile_checks" not in h.state


# 4 Dec 2026: comics, graded comics, manga and standard Funko Pops have a
# Drop Rate packaging standard. It is offered only once a founder has named
# the kind in TCG_POSTAGE_SHOPIFY_READY_KEYS.

FUNKO = {"manufacturer": "Funko", "product_line": "Pop! Animation", "edition": "Standard",
         "franchise": "One Piece", "character": "Luffy"}


def _figure(h, details=FUNKO):
    h.state["item"].update(seal_status=None, condition=None, identity_confirmed=False)
    h.state["detail"] = {**h.state["item"], "product_type": "FIGURE", "game": "Figures",
                         "owner_type": "CONSIGNOR", "figure_details": __import__("json").dumps(details)}


LISTABLE = [
    ("comic", {}, "COMIC_BOOK", "200.000"),
    ("comic", {"game": "Manga"}, "MANGA_BOOK", "300.000"),
    ("comic", {"grading_company": "CGC", "grade": "9.8", "condition": None}, "GRADED_COMIC", "700.000"),
    ("figure", None, "FUNKO_POP_BOX", "400.000"),
]


async def _list(h, kind, extra):
    if kind == "figure":
        _figure(h)
        payload = api.ListingRequest(version=3, store_price_minor=1500, condition="New")
    else:
        _comic(h, **extra)
        payload = api.SellingPrice(version=3, store_price_minor=1500)
    return await api.approval_request(h.id, payload, h.request, h.user, h.access)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, extra, key, weight", LISTABLE)
async def test_each_kind_reaches_listing_review_once_shopify_is_confirmed(harness, monkeypatch, kind, extra, key, weight):
    monkeypatch.setenv("TCG_POSTAGE_SHOPIFY_READY_KEYS", "COMIC_BOOK, manga_book,GRADED_COMIC,FUNKO_POP_BOX")
    h = harness
    result = await _list(h, kind, extra)
    assert result["item"]["status"] == "INSPECTION" and result["item"]["sale_intent"] == "FOR_SALE"
    assert h.state["profile_checks"] == [key]
    (copied,) = h.state["copied"]
    assert copied[1] == key and copied[3] == weight and copied[4] == h.user.user_id and copied[-1] == "Tracked 48"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, extra, key, weight", LISTABLE)
async def test_each_kind_is_refused_plainly_until_shopify_is_confirmed(harness, monkeypatch, kind, extra, key, weight):
    # Another kind being ready does not open this one.
    other = "MANGA_BOOK" if key != "MANGA_BOOK" else "COMIC_BOOK"
    monkeypatch.setenv("TCG_POSTAGE_SHOPIFY_READY_KEYS", other)
    h = harness
    with pytest.raises(HTTPException) as error:
        await _list(h, kind, extra)
    assert error.value.status_code == 422
    assert "on Shopify yet" in error.value.detail and "still saved" in error.value.detail
    assert key not in error.value.detail  # plain words, no internal key
    assert h.state["item"]["status"] == "DRAFT" and h.state["item"]["version"] == 3
    assert "copied" not in h.state and not h.wake


@pytest.mark.asyncio
async def test_listing_twice_copies_the_standard_once_and_keeps_the_sellers_own_profile(harness, monkeypatch):
    monkeypatch.setenv("TCG_POSTAGE_SHOPIFY_READY_KEYS", "COMIC_BOOK")
    h = harness
    await _list(h, "comic", {})
    h.state["detail"]["status"] = "INSPECTION"
    await api.approval_request(h.id, api.SellingPrice(version=4, store_price_minor=1600), h.request, h.user, h.access)
    assert len(h.state["copied"]) == 1


@pytest.mark.asyncio
async def test_a_profile_switched_off_for_the_seller_is_not_replaced_by_the_standard(harness, monkeypatch):
    monkeypatch.setenv("TCG_POSTAGE_SHOPIFY_READY_KEYS", "COMIC_BOOK")
    h = harness
    h.state["inactive_profiles"] = {"COMIC_BOOK"}
    with pytest.raises(HTTPException) as error:
        await _list(h, "comic", {})
    assert error.value.status_code == 422 and "switched off" in error.value.detail
    assert "copied" not in h.state and h.state["item"]["status"] == "DRAFT"


@pytest.mark.asyncio
async def test_a_failed_save_leaves_no_listing_behind_the_copied_profile(harness, monkeypatch):
    # The copy and the status change share one transaction (one connection).
    monkeypatch.setenv("TCG_POSTAGE_SHOPIFY_READY_KEYS", "COMIC_BOOK")
    h = harness
    monkeypatch.setattr(api, "_save_review_price", AsyncMock(side_effect=HTTPException(409, "changed")))
    with pytest.raises(HTTPException):
        await _list(h, "comic", {})
    assert h.state["item"]["status"] == "DRAFT" and "copied" not in h.state and not h.wake


@pytest.mark.asyncio
@pytest.mark.parametrize("details", [
    {**FUNKO, "product_line": "Pop! Jumbo"}, {**FUNKO, "edition": "10 inch"}, {**FUNKO, "scale": "6\""},
    {**FUNKO, "product_line": "Pop! Rides"}, {**FUNKO, "edition": "2-Pack"},
    {**FUNKO, "manufacturer": "Bandai"}, {**FUNKO, "product_line": "Vinyl Soda"}, None, "not json",
])
async def test_only_a_standard_funko_pop_gets_the_funko_box(harness, monkeypatch, details):
    monkeypatch.setenv("TCG_POSTAGE_SHOPIFY_READY_KEYS", "FUNKO_POP_BOX")
    h = harness
    _figure(h, details)
    with pytest.raises(HTTPException) as error:
        await api.approval_request(h.id, api.ListingRequest(version=3, store_price_minor=1500, condition="New"),
                                   h.request, h.user, h.access)
    assert error.value.status_code == 422 and "Only standard Funko Pop" in error.value.detail
    assert "copied" not in h.state and "profile_checks" not in h.state
