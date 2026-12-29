"""eBay shop categories: the layout, where a card goes, and filing listings (owner request 29 Dec 2026)."""
import asyncio
import inspect
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException

import app.ebay_oauth as ebay_oauth
import app.ebay_sales as ebay_sales
import app.ebay_seller_connection as connection_module
import app.ebay_shop_categories as shop
from app.ebay_sell_client import (
    REQUIRED_SELLER_SCOPES, SELL_STORES_SCOPE, EbaySellApiError, EbaySellClient,
)

SWITCH = "TCG_EBAY_SHOP_CATEGORIES_ENABLED"
WITH_SHOP = (*REQUIRED_SELLER_SCOPES, SELL_STORES_SCOPE)


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)
    shop._tree_cache.clear()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(shop, "_sleep", no_sleep)


def card(game="Pokemon", language="English", **more):
    return {"product_type": "CARD", "game": game, "language": language, **more}


def full_tree():
    return [
        {"categoryId": "1", "categoryName": "Pokémon", "level": 1, "childrenCategories": [
            {"categoryId": "11", "categoryName": "English", "level": 2},
            {"categoryId": "12", "categoryName": "Japanese", "level": 2}]},
        {"categoryId": "2", "categoryName": "One Piece", "level": 1, "childrenCategories": [
            {"categoryId": "21", "categoryName": "English", "level": 2},
            {"categoryId": "22", "categoryName": "Japanese", "level": 2}]},
        {"categoryId": "3", "categoryName": "Dragon Ball", "level": 1},
        {"categoryId": "4", "categoryName": "Graded Cards", "level": 1},
    ]


# --- where a card goes --------------------------------------------------------

def test_a_card_goes_under_its_game_and_language_from_its_own_record():
    assert shop.category_paths(card()) == ["/Pokémon/English"]
    assert shop.category_paths(card("pokémon tcg", "JP")) == ["/Pokémon/Japanese"]
    assert shop.category_paths(card("One Piece", "Japanese")) == ["/One Piece/Japanese"]
    assert shop.category_paths(card("One Piece Card Game", "en")) == ["/One Piece/English"]
    assert shop.category_paths(card("Dragon Ball Super Fusion World", "English")) == ["/Dragon Ball"]
    assert shop.category_paths(card("Dragon Ball Super", "Japanese")) == ["/Dragon Ball"]
    # A title is never read: only the record's own fields decide.
    assert shop.category_paths({**card("Football"), "name": "Pokémon Pikachu One Piece"}) == []


def test_uncovered_cards_are_not_put_in_a_nearest_category():
    assert shop.category_paths(card("Pokemon", "Korean")) == []
    assert shop.category_paths(card("Pokemon", None)) == []
    assert shop.category_paths(card("Lorcana")) == []
    assert shop.category_paths(card(None)) == []
    assert shop.category_paths({**card(), "product_type": "SEALED"}) == []
    assert shop.category_paths({}) == []


def test_a_graded_card_is_also_listed_under_graded_cards():
    assert shop.category_paths(card(grading_company="PSA", grade="10")) == ["/Pokémon/English", "/Graded Cards"]
    assert shop.category_paths(card("Lorcana", grading_company="PSA")) == ["/Graded Cards"]
    assert shop.category_paths(card(grading_company="", grade=None)) == ["/Pokémon/English"]


def test_layout_fits_ebays_limits():
    paths = shop.layout_paths()
    assert paths[0] == "/Pokémon" and paths.index("/Pokémon") < paths.index("/Pokémon/English")
    assert len(paths) == len(set(paths)) == 8
    for path in paths:
        parts = path.strip("/").split("/")
        assert len(parts) <= 3 and all(0 < len(part) <= 35 and part != "Other" for part in parts)
    # Every category a card can be given exists in the layout.
    for item in (card(), card(language="Japanese"), card("One Piece"), card("One Piece", "Japanese"),
                 card("Dragon Ball Super"), card(grading_company="PSA")):
        assert set(shop.category_paths(item)) <= set(paths)


# --- reading eBay's tree ------------------------------------------------------

def test_tree_paths_reads_ebays_tree_and_refuses_bad_data():
    tree = shop.tree_paths(full_tree())
    assert tree["pokémon/english"] == "11" and tree["dragon ball"] == "3"
    assert shop.missing_paths(tree) == []
    assert shop.missing_paths(shop.tree_paths([])) == shop.layout_paths()
    assert shop.tree_paths(None) == {}
    for bad in ("x", [None], [{"categoryName": "A"}], [{"categoryId": "1"}],
                [{"categoryId": "1", "categoryName": "A/B"}],
                [{"categoryId": "1", "categoryName": "A", "childrenCategories": "x"}]):
        with pytest.raises(shop.ShopCategoryError) as error:
            shop.tree_paths(bad)
        assert error.value.code == "EBAY_CATEGORY_TREE_INVALID"
    twice = [{"categoryId": "1", "categoryName": "Pokémon"}, {"categoryId": "9", "categoryName": "pokémon"}]
    with pytest.raises(shop.ShopCategoryError) as error:
        shop.tree_paths(twice)
    assert error.value.code == "EBAY_CATEGORY_TREE_AMBIGUOUS"


# --- creating the layout ------------------------------------------------------

class FakeShop:
    """eBay's shop: categories appear once their background task completes."""

    def __init__(self, tree=None, *, pending_polls=1, fail_on=None, location=True, add_error=None):
        self.tree = tree if tree is not None else []
        self.pending_polls, self.fail_on, self.location, self.add_error = pending_polls, fail_on, location, add_error
        self.added, self.tasks, self.polls = [], {}, 0

    async def get_store_categories(self):
        return self.tree

    def _nodes(self, parent_id):
        if parent_id is None:
            return self.tree
        for top in self.tree:
            if top["categoryId"] == parent_id:
                return top.setdefault("childrenCategories", [])
        raise AssertionError("unknown parent")

    async def add_store_category(self, name, *, parent_category_id=None):
        if self.add_error:
            raise self.add_error
        assert not any(task["left"] > 0 for task in self.tasks.values()), "eBay refuses a second pending change"
        self.added.append((name, parent_category_id))
        task_id = f"T{len(self.added)}"
        self.tasks[task_id] = {"left": self.pending_polls, "name": name, "parent": parent_category_id}
        if not self.location:
            self._apply(task_id)
            return None
        return task_id

    def _apply(self, task_id):
        task = self.tasks[task_id]
        task["left"] = 0
        self._nodes(task["parent"]).append({"categoryId": f"N{task_id}", "categoryName": task["name"]})

    async def get_store_task(self, task_id):
        self.polls += 1
        task = self.tasks[task_id]
        if self.fail_on == task["name"]:
            task["left"] = 0
            return {"id": task_id, "status": "FAILED"}
        if task["left"] > 0:
            task["left"] -= 1
            if task["left"] == 0:
                self._apply(task_id)
            return {"id": task_id, "status": "PENDING"}
        return {"id": task_id, "status": "COMPLETED"}


def test_dry_run_creates_nothing():
    fake = FakeShop()
    result = asyncio.run(shop.ensure_layout(fake, dry_run=True))
    assert result["missing"] == shop.layout_paths() and result["created"] == [] and fake.added == []


def test_layout_is_created_parents_first_one_change_at_a_time_and_is_idempotent():
    fake = FakeShop(pending_polls=2)
    result = asyncio.run(shop.ensure_layout(fake, dry_run=False))
    assert result["created"] == shop.layout_paths() and result["missing"] == [] and result["error"] is None
    assert [name for name, _parent in fake.added] == [
        "Pokémon", "English", "Japanese", "One Piece", "English", "Japanese", "Dragon Ball", "Graded Cards"]
    assert fake.added[1][1] == fake.added[2][1] == "NT1"  # children name their real parent ID
    assert fake.added[0][1] is None
    again = asyncio.run(shop.ensure_layout(fake, dry_run=False))  # retry
    assert again["created"] == [] and again["missing"] == [] and len(fake.added) == 8


def test_existing_categories_are_kept_and_only_the_missing_added():
    tree = [{"categoryId": "1", "categoryName": "POKÉMON", "childrenCategories": [
        {"categoryId": "11", "categoryName": "English"}]}, {"categoryId": "7", "categoryName": "Bargains"}]
    fake = FakeShop(tree)
    result = asyncio.run(shop.ensure_layout(fake, dry_run=False))
    assert "/Pokémon" in result["already_there"] and "/Pokémon/English" in result["already_there"]
    assert ("Japanese", "1") in fake.added and ("Pokémon", None) not in fake.added
    assert any(node["categoryName"] == "Bargains" for node in fake.tree)  # the seller's own category untouched


def test_a_failed_or_unconfirmed_ebay_task_stops_the_run_and_reports_it():
    fake = FakeShop(fail_on="Japanese")
    result = asyncio.run(shop.ensure_layout(fake, dry_run=False))
    assert result["created"] == ["/Pokémon", "/Pokémon/English"]
    assert result["error"] == {"category": "/Pokémon/Japanese", "code": "EBAY_CATEGORY_TASK_FAILED"}
    assert len(fake.added) == 3  # nothing attempted after the failure

    never = FakeShop(pending_polls=10_000)
    result = asyncio.run(shop.ensure_layout(never, dry_run=False))
    assert result["created"] == [] and result["error"]["code"] == "EBAY_CATEGORY_TASK_NOT_CONFIRMED"
    assert len(never.added) == 1


def test_provider_failure_and_missing_task_id():
    refused = FakeShop(add_error=EbaySellApiError("no", status_code=400))
    result = asyncio.run(shop.ensure_layout(refused, dry_run=False))
    assert result["created"] == [] and result["error"] == {"category": "/Pokémon", "code": "EBAY_400"}
    # eBay accepted without naming a task: the category is confirmed by reading the tree.
    quiet = FakeShop(location=False)
    result = asyncio.run(shop.ensure_layout(quiet, dry_run=False))
    assert result["missing"] == [] and quiet.polls == 0


# --- publishing a new listing -------------------------------------------------

def effective(scopes=WITH_SHOP):
    return SimpleNamespace(granted_scopes=scopes, connection_id=uuid4())


def test_publish_names_a_category_only_when_on_granted_and_on_the_shop(monkeypatch):
    fake = FakeShop(full_tree())
    run = lambda *args: asyncio.run(shop.publish_category_names(*args))  # noqa: E731
    assert run(fake, effective(), card()) == []  # switch off
    monkeypatch.setenv(SWITCH, "true")
    assert run(fake, effective(REQUIRED_SELLER_SCOPES), card()) == []  # not reconnected
    assert run(fake, effective(), card()) == ["/Pokémon/English"]
    assert run(fake, effective(), card("Lorcana")) == []
    assert run(FakeShop([]), effective(), card()) == []  # category not on the shop

    class Down:
        async def get_store_categories(self):
            raise EbaySellApiError("down", status_code=503, retryable=True)

    assert run(Down(), effective(), card()) == []  # eBay unreadable never stops a publication
    assert run(FakeShop([{"categoryName": "x"}]), effective(), card()) == []  # invalid provider data


def test_publish_reads_the_tree_once_per_connection_within_the_cache_window(monkeypatch):
    monkeypatch.setenv(SWITCH, "true")
    reads = []

    class Counting(FakeShop):
        async def get_store_categories(self):
            reads.append(1)
            return self.tree

    fake, same = Counting(full_tree()), effective()
    for _ in range(3):
        assert asyncio.run(shop.publish_category_names(fake, same, card())) == ["/Pokémon/English"]
    assert len(reads) == 1
    asyncio.run(shop.publish_category_names(fake, effective(), card()))
    assert len(reads) == 2


def test_publish_flow_is_wired_to_the_shop_category():
    source = inspect.getsource(ebay_sales._publish_inventory_to_ebay)
    assert source.index("publish_category_names(client, effective, item)") < source.index("client.create_offer(")
    assert 'offer_payload["storeCategoryNames"] = shop_categories' in source
    # Repricing sends every field eBay returned, so a filed listing keeps its category.
    assert "storeCategoryNames" not in inspect.getsource(ebay_sales.reprice_live_ebay_listings)
    assert "storeCategoryNames" not in shop._READ_ONLY_OFFER_KEYS


# --- filing the listings already live -----------------------------------------

def offer(categories=None, *, status="PUBLISHED", quantity=1, price="2.18"):
    body = {"offerId": "x", "status": status, "listing": {"listingId": "L"}, "availableQuantity": quantity,
            "sku": "SKU", "categoryId": "183454", "listingPolicies": {"paymentPolicyId": "P"},
            "pricingSummary": {"price": {"currency": "GBP", "value": price}}}
    if categories is not None:
        body["storeCategoryNames"] = categories
    return body


def link(offer_id, **item):
    return {"id": uuid4(), "offer_id": offer_id, "sku": f"SKU-{offer_id}", "grading_company": None,
            "grade": None, **card(**item)}


class Offers(FakeShop):
    def __init__(self, offers, tree=None, *, break_update=None, corrupt=None):
        super().__init__(full_tree() if tree is None else tree)
        self.offers, self.updates, self.break_update, self.corrupt = offers, [], break_update, corrupt

    async def get_offer(self, offer_id):
        value = self.offers[offer_id]
        if isinstance(value, Exception):
            raise value
        return dict(value)

    async def update_offer(self, offer_id, body):
        if self.break_update == offer_id:
            raise EbaySellApiError("refused", status_code=400)
        self.updates.append((offer_id, body))
        stored = {**self.offers[offer_id], **body}
        if self.corrupt == offer_id:
            stored["pricingSummary"] = {"price": {"currency": "GBP", "value": "0.01"}}
        self.offers[offer_id] = stored


def run_file(monkeypatch, rows, client, *, dry_run=False, limit=25, offset=0, scopes=WITH_SHOP, on=True):
    if on:
        monkeypatch.setenv(SWITCH, "true")
    owner, actor, audits = uuid4(), uuid4(), []

    class Connection:
        async def fetch(self, sql, *params):
            assert sql == shop.LIVE_LINKS_SQL and params == (owner,)
            return rows

        async def execute(self, sql, *params):
            assert "'EBAY_SHOP_CATEGORY_SET','EBAY_INVENTORY_LINK'" in sql
            audits.append(params)

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield Connection()

    async def owner_record(conn):
        return {"id": owner}

    async def make_client(*args, **kwargs):
        assert kwargs["owner_id"] == owner  # the shop's own connection, never another owner's
        return client, effective(scopes)

    monkeypatch.setattr(shop, "user_connection", connection)
    monkeypatch.setattr(shop, "_owner", owner_record)
    monkeypatch.setattr(shop, "seller_client", make_client)
    monkeypatch.setattr(shop, "get_settings", lambda: SimpleNamespace())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="test"))
    result = asyncio.run(shop.file_live_listings(
        shop.FileListingsRequest(dry_run=dry_run, limit=limit, offset=offset), request,
        SimpleNamespace(user_id=actor)))
    return result, audits


def test_live_links_query_is_owner_scoped_and_reads_only_live_listings():
    sql = shop.LIVE_LINKS_SQL
    assert "l.owner_id=$1" in sql and "l.state='LIVE'" in sql and "i.owner_id=l.owner_id" in sql
    assert "update" not in sql.lower() and "delete" not in sql.lower()
    assert shop.FileListingsRequest().dry_run is True and shop.SetupRequest().dry_run is True


def test_dry_run_plans_from_records_and_changes_nothing(monkeypatch):
    rows = [link("a"), link("b", game="One Piece", language="Japanese"), link("c", game="Lorcana")]
    client = Offers({})
    result, audits = run_file(monkeypatch, rows, client, dry_run=True)
    assert result["plan"] == {"/Pokémon/English": 1, "/One Piece/Japanese": 1}
    assert result["not_covered"] == 1 and result["not_covered_skus"] == ["SKU-c"]
    assert result["preview"][0] == {"sku": "SKU-a", "categories": ["/Pokémon/English"]}
    assert result["categories_missing_on_shop"] == [] and client.updates == [] and audits == []


def test_filing_keeps_every_other_field_verifies_and_audits(monkeypatch):
    rows = [link("a"), link("b", game="One Piece", language="Japanese", grading_company="PSA")]
    client = Offers({"a": offer(), "b": offer(["/Old"], price="12.38")})
    result, audits = run_file(monkeypatch, rows, client)
    assert result["filed"] == [
        {"sku": "SKU-a", "categories": ["/Pokémon/English"]},
        {"sku": "SKU-b", "categories": ["/One Piece/Japanese", "/Graded Cards"]}]
    assert result["errors"] == [] and result["next_offset"] is None
    offer_id, body = client.updates[0]
    assert body["storeCategoryNames"] == ["/Pokémon/English"]
    assert body["pricingSummary"] == offer()["pricingSummary"] and body["availableQuantity"] == 1
    assert body["listingPolicies"] == {"paymentPolicyId": "P"} and body["categoryId"] == "183454"
    assert not set(body) & {"offerId", "status", "listing", "listingId", "warnings"}
    assert len(audits) == 2 and audits[0][2] == rows[0]["id"]
    assert '"/Old"' in audits[1][3] and "/Graded Cards" in audits[1][4]  # old and new recorded


def test_a_second_run_changes_nothing(monkeypatch):
    rows = [link("a")]
    client = Offers({"a": offer()})
    run_file(monkeypatch, rows, client)
    result, audits = run_file(monkeypatch, rows, client)
    assert result["already_filed"] == 1 and result["filed"] == [] and audits == [] and len(client.updates) == 1
    # eBay returning the same path in another letter case is still "already filed".
    client.offers["a"]["storeCategoryNames"] = ["/pokémon/english"]
    assert run_file(monkeypatch, rows, client)[0]["already_filed"] == 1


def test_sold_ended_uncovered_and_unknown_categories_are_skipped(monkeypatch):
    rows = [link("gone"), link("zero"), link("nocat", game="Lorcana"), link("db", game="Dragon Ball Super")]
    tree = [node for node in full_tree() if node["categoryName"] != "Dragon Ball"]
    client = Offers({"gone": offer(status="UNPUBLISHED"), "zero": offer(quantity=0), "db": offer()}, tree)
    result, audits = run_file(monkeypatch, rows, client)
    assert {(row["sku"], row["reason"]) for row in result["skipped"]} == {
        ("SKU-gone", "not live on eBay"), ("SKU-zero", "not live on eBay"),
        ("SKU-nocat", "no category for this card"), ("SKU-db", "category is not on the shop")}
    assert result["categories_missing_on_shop"] == ["/Dragon Ball"]
    assert client.updates == [] and audits == []


def test_one_listing_failing_does_not_stop_or_falsely_record_the_rest(monkeypatch):
    rows = [link("down"), link("refused"), link("changed"), link("ok")]
    client = Offers({"down": EbaySellApiError("down", status_code=503), "refused": offer(), "changed": offer(),
                     "ok": offer()}, break_update="refused", corrupt="changed")
    result, audits = run_file(monkeypatch, rows, client)
    assert [row["sku"] for row in result["errors"]] == ["SKU-down", "SKU-refused", "SKU-changed"]
    assert "could not be verified" in result["errors"][2]["error"]  # price differed on read-back
    assert [row["sku"] for row in result["filed"]] == ["SKU-ok"] and len(audits) == 1


def test_batches_walk_the_listings_by_offset(monkeypatch):
    rows = [link(str(n)) for n in range(5)]
    client = Offers({str(n): offer() for n in range(5)})
    first, _ = run_file(monkeypatch, rows, client, limit=2)
    assert len(first["filed"]) == 2 and first["next_offset"] == 2
    last, _ = run_file(monkeypatch, rows, client, limit=2, offset=4)
    assert [row["sku"] for row in last["filed"]] == ["SKU-4"] and last["next_offset"] is None
    assert run_file(monkeypatch, rows, client, offset=99)[0]["filed"] == []


def test_refused_when_switched_off_or_not_reconnected(monkeypatch):
    with pytest.raises(HTTPException) as error:
        run_file(monkeypatch, [link("a")], Offers({"a": offer()}), on=False)
    assert error.value.status_code == 409 and "switched off" in error.value.detail
    client = Offers({"a": offer()})
    with pytest.raises(HTTPException) as error:
        run_file(monkeypatch, [link("a")], client, scopes=REQUIRED_SELLER_SCOPES)
    assert error.value.status_code == 409 and "Reconnect eBay" in error.value.detail and client.updates == []


def test_an_unreadable_shop_tree_stops_before_any_listing_is_touched(monkeypatch):
    client = Offers({"a": offer()}, tree=[{"categoryName": "broken"}])
    with pytest.raises(HTTPException) as error:
        run_file(monkeypatch, [link("a")], client)
    assert error.value.status_code == 502 and error.value.detail["code"] == "EBAY_CATEGORY_TREE_INVALID"
    assert client.updates == []


# --- the shop scope and the existing connection -------------------------------

def test_token_refresh_names_the_shop_scope_only_for_a_connection_that_holds_it():
    assert connection_module.seller_token_scopes(REQUIRED_SELLER_SCOPES) == REQUIRED_SELLER_SCOPES
    assert connection_module.seller_token_scopes(()) == REQUIRED_SELLER_SCOPES
    assert connection_module.seller_token_scopes(None) == REQUIRED_SELLER_SCOPES
    assert connection_module.seller_token_scopes(list(WITH_SHOP)) == WITH_SHOP
    assert SELL_STORES_SCOPE not in REQUIRED_SELLER_SCOPES  # today's connection keeps working unchanged
    with pytest.raises(ValueError):
        EbaySellClient(client_id="a", client_secret="b", refresh_token="c", scopes=(SELL_STORES_SCOPE,))


def test_client_sends_its_own_scopes_and_reads_the_task_id(monkeypatch):
    sent = []

    class Http:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            sent.append(kwargs["data"]["scope"])
            return httpx.Response(200, json={"access_token": "t", "expires_in": 7200})

        async def request(self, method, url, **kwargs):
            sent.append((method, url, kwargs.get("json")))
            if method == "POST":
                return httpx.Response(202, headers={"Location": "https://api.ebay.com/sell/stores/v1/store/tasks/1%2A3"})
            return httpx.Response(200, json={"storeCategories": full_tree()})

    monkeypatch.setattr("app.ebay_sell_client.httpx.AsyncClient", Http)
    client = EbaySellClient(client_id="a", client_secret="b", refresh_token="c", scopes=WITH_SHOP)
    assert asyncio.run(client.add_store_category("English", parent_category_id="1")) == "1*3"
    assert sent[0] == " ".join(WITH_SHOP) and client.granted_scopes == frozenset(WITH_SHOP)
    assert sent[1] == ("POST", "https://api.ebay.com/sell/stores/v1/store/categories",
                       {"categoryName": "English", "destinationParentCategoryId": "1"})
    assert len(asyncio.run(client.get_store_categories())) == 4
    plain = EbaySellClient(client_id="a", client_secret="b", refresh_token="c")
    asyncio.run(plain.user_access_token())
    assert sent[-1] == " ".join(REQUIRED_SELLER_SCOPES)


def test_consent_asks_for_the_shop_scope_only_when_switched_on(monkeypatch):
    assert ebay_oauth._consent_scopes() == REQUIRED_SELLER_SCOPES
    monkeypatch.setenv(SWITCH, "true")
    assert ebay_oauth._consent_scopes() == WITH_SHOP
    monkeypatch.setenv(SWITCH, "maybe")  # malformed value reads as off
    assert ebay_oauth._consent_scopes() == REQUIRED_SELLER_SCOPES


def test_reconnect_falls_back_to_required_scopes_when_the_grant_lacks_the_shop_scope(monkeypatch):
    built = []

    def fake_client(refuse):
        class Client:
            def __init__(self, **kwargs):
                self.scopes = kwargs["scopes"]
                built.append(self.scopes)

            async def user_access_token(self):
                if refuse and SELL_STORES_SCOPE in self.scopes:
                    raise EbaySellApiError("invalid_scope", status_code=refuse)
                return "t"
        return Client

    settings = SimpleNamespace(ebay_client_id="a", ebay_client_secret="b", ebay_marketplace_id="EBAY_GB")
    verify = lambda: asyncio.run(ebay_oauth._verified_seller_client(settings, "r"))  # noqa: E731

    monkeypatch.setattr(ebay_oauth, "EbaySellClient", fake_client(None))
    assert verify().scopes == REQUIRED_SELLER_SCOPES  # switch off: exactly as before
    monkeypatch.setenv(SWITCH, "true")
    assert verify().scopes == WITH_SHOP
    monkeypatch.setattr(ebay_oauth, "EbaySellClient", fake_client(400))
    built.clear()
    assert verify().scopes == REQUIRED_SELLER_SCOPES and built == [WITH_SHOP, REQUIRED_SELLER_SCOPES]
    monkeypatch.setattr(ebay_oauth, "EbaySellClient", fake_client(503))  # eBay down is not "scope missing"
    with pytest.raises(EbaySellApiError):
        verify()
