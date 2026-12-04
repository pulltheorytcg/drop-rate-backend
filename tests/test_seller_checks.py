from __future__ import annotations

import json
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import seller_checks as sc

OWNER, ADMIN, ITEM, LOC = (uuid4() for _ in range(4))


@pytest.fixture
def harness(monkeypatch):
    state = {
        "item": {"id": ITEM, "owner_id": OWNER, "version": 5, "status": "INSPECTION",
                 "sale_intent": "FOR_SALE", "storage_location_id": LOC,
                 "quick_sell": json.dumps({"who_posts": "SELF"}),
                 "catalogue_id": uuid4(), "grading_company": None, "grade": None,
                 "product_type": "CARD", "game": "Pokemon"},
        "graded": False, "held": None, "profiles": set(), "update": None, "published": [],
        "settings": SimpleNamespace(shopify_seller_sync_enabled=True, shopify_publish_enabled=True),
        "rows": [],
    }

    class Connection:
        async def fetchrow(self, sql, *args):
            if "for update of i" in sql:
                return deepcopy(state["item"]) if args[0] == ITEM else None
            if "identity_confirmed=true,status='APPROVED'" in sql:
                assert args[1] == OWNER and args[2] == state["item"]["version"]
                state["update"] = {"location": args[3], "check": json.loads(args[4])}
                return {"id": ITEM, "owner_id": OWNER, "inventory_code": "INV-1", "status": "APPROVED",
                        "sale_intent": "FOR_SALE", "version": args[2] + 1}
            if "status='DRAFT',sale_intent='PERSONAL_COLLECTION'" in sql:
                if args[1] != state["item"]["version"] or state["item"]["status"] != "INSPECTION":
                    return None
                state["update"] = {"check": json.loads(args[2])}
                return {"id": ITEM, "inventory_code": "INV-1", "status": "DRAFT",
                        "sale_intent": "PERSONAL_COLLECTION", "version": args[1] + 1}
            raise AssertionError(sql)

        async def fetchval(self, sql, *args):
            if "code=$2" in sql and "select id from tcg.storage_locations" in sql:
                assert args[0] == OWNER and args[1] in (sc.HELD_BY_DROP_RATE_CODE, "SELLER-DISPATCH")
                return state["held"] if args[1] == sc.HELD_BY_DROP_RATE_CODE else state.get("dispatch")
            if "insert into tcg.storage_locations" in sql:
                key = "held" if sc.HELD_BY_DROP_RATE_CODE in (sql, *args) or "Held by Drop Rate" in sql else "dispatch"
                state[key] = uuid4()
                return state[key]
            if "from tcg.shopify_shipping_profiles" in sql:
                state.setdefault("profile_checks", []).append(args[1])
                return args[1] in state["profiles"]
            raise AssertionError(sql)

        async def execute(self, sql, *args):
            if "insert into tcg.shopify_shipping_profiles" in sql:
                assert args[0] == OWNER
                state["profiles"].add(args[1])

        async def fetch(self, sql, *args):
            assert sql == sc.QUEUE_SQL
            return state["rows"]

    @asynccontextmanager
    async def connection(*args):
        yield Connection()

    async def publish(connection, **kwargs):
        state["published"].append(kwargs)
        return {"status": "PUBLISHED_TO_POOL"}

    monkeypatch.setattr(sc, "user_connection", connection)
    async def picture(connection, **kwargs):
        state.setdefault("picture_calls", []).append(kwargs)
        return {"state": "READY", "reason": None}

    monkeypatch.setattr(sc, "ensure_stock_image", picture)
    monkeypatch.setattr(sc, "publish_inventory_to_shopify", publish)
    monkeypatch.setattr(sc, "request_shopify_sync", lambda request: None)
    monkeypatch.setattr(sc, "get_settings", lambda: state["settings"])
    return state


REQUEST = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                          state=SimpleNamespace(request_id="req-1"))
USER = SimpleNamespace(user_id=ADMIN)


@pytest.mark.asyncio
async def test_confirm_marks_identity_approves_and_publishes_as_the_admin(harness):
    result = await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert result["state"] == "LIVE"
    assert harness["update"]["location"] == LOC
    assert harness["update"]["check"]["decision"] == "CONFIRMED"
    assert harness["update"]["check"]["actor_user_id"] == str(ADMIN)
    assert harness["published"][0]["actor_user_id"] == ADMIN
    assert harness["published"][0]["owner_id"] == OWNER and harness["published"][0]["expected_version"] == 6
    assert harness["profiles"] == {"RAW_CARD"}
    # The stock picture belongs to the seller's listing, prepared by the admin.
    assert harness["picture_calls"] == [{"inventory_id": ITEM, "owner_id": OWNER, "user_id": ADMIN}]


@pytest.mark.asyncio
async def test_confirming_a_drop_rate_posted_card_records_it_as_held_by_drop_rate(harness):
    harness["item"]["quick_sell"] = json.dumps({"who_posts": "DROP_RATE"})
    harness["item"]["storage_location_id"] = None
    await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert harness["update"]["location"] == harness["held"] is not None
    assert harness["update"]["check"]["received_by_drop_rate"] is True


@pytest.mark.asyncio
async def test_card_sent_by_the_old_listing_form_can_be_confirmed(harness):
    # Plan 18 WP-A: no one-tap marker and no place recorded. The seller keeps
    # and posts it, so it gets their own dispatch location instead of a 409.
    harness["item"]["quick_sell"] = None
    harness["item"]["storage_location_id"] = None
    result = await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert result["state"] == "LIVE"
    assert harness["update"]["location"] == harness["dispatch"] is not None
    assert harness["held"] is None and harness["update"]["check"]["received_by_drop_rate"] is False


@pytest.mark.asyncio
async def test_graded_card_gets_the_slab_shipping_default(harness):
    harness["item"].update(grading_company="PSA", grade="10")
    await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert harness["profiles"] == {"GRADED_CARD"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change, code", [({"version": 6}, 409), ({"status": "APPROVED"}, 409),
                                          ({"sale_intent": "PERSONAL_COLLECTION"}, 409)])
async def test_confirm_refuses_changed_cards(harness, change, code):
    harness["item"].update(change)
    with pytest.raises(HTTPException) as exc:
        await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert exc.value.status_code == code and harness["update"] is None and harness["published"] == []


@pytest.mark.asyncio
async def test_confirm_unknown_card_is_404(harness):
    with pytest.raises(HTTPException) as exc:
        await sc.confirm(uuid4(), sc.Decision(version=5), REQUEST, USER)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_listing_switched_off_confirms_without_publishing(harness):
    harness["settings"] = SimpleNamespace(shopify_seller_sync_enabled=False, shopify_publish_enabled=True)
    result = await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert result["state"] == "QUEUED" and harness["published"] == []


@pytest.mark.asyncio
async def test_reject_returns_card_to_the_seller_collection_with_reason(harness):
    result = await sc.reject(ITEM, sc.Decision(version=5, reason="This is the alt art"), REQUEST, USER)
    assert result["state"] == "IN_COLLECTION" and result["reasons"] == ["This is the alt art"]
    assert harness["update"]["check"]["decision"] == "REJECTED"


@pytest.mark.asyncio
async def test_reject_of_a_changed_card_is_refused(harness):
    with pytest.raises(HTTPException) as exc:
        await sc.reject(ITEM, sc.Decision(version=4), REQUEST, USER)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_queue_reports_who_posts_each_card(harness):
    harness["rows"] = [{"id": ITEM, "quick_sell": json.dumps({"who_posts": "DROP_RATE"}),
                        "scan_risk_flags": '["HIGH_VALUE_REVIEW"]'}]
    data = await sc.queue(REQUEST, USER)
    assert data["count"] == 1 and data["items"][0]["who_posts"] == "DROP_RATE"
    assert data["items"][0]["scan_risk_flags"] == ["HIGH_VALUE_REVIEW"]


# 3 Dec 2026: a seller's comic was confirmed here, got a RAW_CARD profile,
# and then failed to publish every six hours for want of COMIC_BOOK.

@pytest.mark.asyncio
@pytest.mark.parametrize("game, key", [("Comics", "COMIC_BOOK"), ("Manga", "MANGA_BOOK")])
async def test_comic_without_its_postage_profile_is_not_approved(harness, game, key):
    harness["item"].update(product_type="COMIC", game=game, condition="Very Fine")
    with pytest.raises(HTTPException) as exc:
        await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert exc.value.status_code == 409 and key in exc.value.detail
    assert harness["update"] is None and harness["published"] == []
    # No card profile is invented for a book.
    assert harness["profiles"] == set()


@pytest.mark.asyncio
async def test_comic_with_its_postage_profile_is_approved_without_a_card_profile(harness):
    harness["item"].update(product_type="COMIC", game="Comics")
    harness["profiles"].add("COMIC_BOOK")
    result = await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert result["state"] == "LIVE" and harness["profiles"] == {"COMIC_BOOK"}
    assert harness["profile_checks"] == ["COMIC_BOOK"]


@pytest.mark.asyncio
async def test_figure_is_never_approved_because_no_postage_can_exist(harness):
    harness["item"].update(product_type="FIGURE", game="Figures")
    with pytest.raises(HTTPException) as exc:
        await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert exc.value.status_code == 409 and "UNSUPPORTED_FIGURE" in exc.value.detail
    assert harness["update"] is None and "profile_checks" not in harness


@pytest.mark.asyncio
async def test_sealed_needs_its_own_product_postage(harness):
    harness["item"].update(product_type="SEALED", game="One Piece")
    key = "SEALED_" + harness["item"]["catalogue_id"].hex.upper()
    with pytest.raises(HTTPException) as exc:
        await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert key in exc.value.detail and harness["update"] is None
    harness["profiles"].add(key)
    assert (await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER))["state"] == "LIVE"
    assert harness["profiles"] == {key}


def test_lock_query_reads_the_type_without_locking_the_catalogue():
    import inspect
    source = inspect.getsource(sc.confirm)
    assert "join tcg.catalogue_products p on p.id=i.catalogue_id" in source
    assert "for update of i" in source


# 4 Dec 2026: once a founder has confirmed a kind on Shopify, the check
# queue copies Drop Rate's packaging standard instead of refusing.

@pytest.mark.asyncio
@pytest.mark.parametrize("update, key", [
    ({"product_type": "COMIC", "game": "Comics"}, "COMIC_BOOK"),
    ({"product_type": "COMIC", "game": "Manga"}, "MANGA_BOOK"),
    ({"product_type": "COMIC", "game": "Comics", "grading_company": "CGC", "grade": "9.8"}, "GRADED_COMIC"),
    ({"product_type": "FIGURE", "game": "Figures",
      "figure_details": '{"manufacturer":"Funko","product_line":"Pop! Animation"}'}, "FUNKO_POP_BOX"),
])
async def test_confirmed_kinds_get_the_packaging_standard_when_approved(harness, monkeypatch, update, key):
    monkeypatch.setenv("TCG_POSTAGE_SHOPIFY_READY_KEYS", "COMIC_BOOK,MANGA_BOOK,GRADED_COMIC,FUNKO_POP_BOX")
    harness["item"].update(update)
    result = await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert result["state"] == "LIVE" and harness["profiles"] == {key}


@pytest.mark.asyncio
async def test_a_kind_not_confirmed_on_shopify_is_still_refused_in_the_queue(harness, monkeypatch):
    monkeypatch.setenv("TCG_POSTAGE_SHOPIFY_READY_KEYS", "MANGA_BOOK")
    harness["item"].update(product_type="FIGURE", game="Figures",
                           figure_details={"manufacturer": "Funko", "product_line": "Pop!"})
    with pytest.raises(HTTPException) as exc:
        await sc.confirm(ITEM, sc.Decision(version=5), REQUEST, USER)
    assert exc.value.status_code == 409 and "FUNKO_POP_BOX" in exc.value.detail
    assert harness["update"] is None and harness["profiles"] == set()
