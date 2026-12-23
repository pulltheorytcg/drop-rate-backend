"""Disposable PostgreSQL test of in-app postage labels (shipping_labels.py).

Applies the real migration on production's order-path schema snapshot, then
runs the real application code as the API role ``tcg_api`` against a fake
Shopify. No live Shopify call is made anywhere.

Proves, on a real database:

* switch off refuses and writes nothing;
* one label per parcel under concurrent taps (Shopify asked to buy once);
* a timeout leaves UNKNOWN, a retry does not buy again, and the purchase is
  resolved by reading Shopify (or by the founder), never by buying;
* "Not bought" reads Shopify first and adopts a label Shopify has; a row stuck
  as RESERVED after a restart is resolved by reading Shopify;
* a cancelled fulfilment whose label is not voided is not a void;
* wrong owner, wrong "who posts", missing address, service not set up,
  refunded line, eBay order, daily label cap and daily spend cap are refused;
* a shared parcel is refused, or split first when splitting is switched on;
* printing returns the document and never buys;
* the cost is recorded once against Drop Rate, reversed on a void, and the
  sellers' ledger is never touched; a seller cannot void, set a cost, read
  costs, or read another seller's address or labels;
* buyer details never appear in logs, responses, audit rows or alerts.

Run in CI by .github/workflows/shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "database" / "migrations"
SCHEMA = ROOT / "tests" / "fixtures" / "shopify_order_schema.sql"
BUYER = "BUYER-JANE-DOE-12-SECRET-STREET"

SETUP = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nobypassrls; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
end $$;
grant usage on schema tcg to tcg_api;
grant select on tcg.owners, tcg.owner_memberships, tcg.founder_app_accounts, tcg.orders, tcg.order_items,
  tcg.inventory_items, tcg.catalogue_products, tcg.shopify_order_item_links to tcg_api;
grant select, insert, update on tcg.action_required_items to tcg_api;
grant execute on function tcg.current_user_id(), tcg.is_platform_admin() to tcg_api;
alter table tcg.owners enable row level security;
alter table tcg.owner_memberships enable row level security;
do $$ begin
  if not exists(select 1 from pg_policies where schemaname='tcg' and tablename='owner_memberships'
                and policyname='membership_read') then
    create policy membership_read on tcg.owner_memberships for select to tcg_api
      using ((user_id = tcg.current_user_id()) and active);
  end if;
  if not exists(select 1 from pg_policies where schemaname='tcg' and tablename='owners'
                and policyname='owner_read') then
    create policy owner_read on tcg.owners for select to tcg_api
      using (active and (tcg.is_platform_admin() or exists (
        select 1 from tcg.owner_memberships m
        where m.owner_id = owners.id and m.user_id = tcg.current_user_id() and m.active)));
  end if;
end $$;
alter table tcg.shopify_shipping_profiles
  add column if not exists package_length_mm numeric(10,2),
  add column if not exists package_width_mm numeric(10,2),
  add column if not exists package_height_mm numeric(10,2),
  add column if not exists empty_package_weight_grams numeric(10,3);
"""


class FakeShopify:
    """Stands in for Shopify's Admin API. Counts every purchase it is asked for."""

    api_version = "2026-07"

    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}
        self.purchases: list[dict] = []
        self.splits = 0
        self.mode = "ok"            # ok | timeout | user_error | pending | failed
        self.results: dict[str, dict] = {}
        self.fulfilments: dict[str, list] = {}
        self.sequence = random.randint(10_000, 900_000) * 1000
        self.method_name = "Royal Mail Tracked 48"   # what the buyer chose at checkout

    def add_order(self, reference: str, lines: dict[str, int], *, country: str = "GB", actions=("SPLIT",)) -> None:
        self.sequence += 1
        self.orders[f"gid://shopify/Order/{reference}"] = {
            "id": f"gid://shopify/Order/{reference}", "cancelledAt": None, "fullyPaid": True,
            "displayFinancialStatus": "PAID", "displayFulfillmentStatus": "UNFULFILLED",
            "fulfillmentOrders": {"pageInfo": {"hasNextPage": False}, "nodes": [
                self._fulfilment_order(reference, lines, country, actions)]},
        }

    def _fulfilment_order(self, reference, lines, country, actions):
        self.sequence += 1
        return {
            "id": f"gid://shopify/FulfillmentOrder/{self.sequence}", "status": "OPEN",
            "requestStatus": "UNSUBMITTED", "orderId": f"gid://shopify/Order/{reference}",
            "supportedActions": [{"action": a} for a in actions],
            "assignedLocation": {"location": {"id": "gid://shopify/Location/40"}},
            "destination": {"countryCode": country},
            "lineItems": {"pageInfo": {"hasNextPage": False}, "nodes": [
                {"id": f"gid://shopify/FulfillmentOrderLineItem/{self.sequence}{index}",
                 "remainingQuantity": quantity, "requiresShipping": True,
                 "lineItem": {"id": f"gid://shopify/LineItem/{line}"}}
                for index, (line, quantity) in enumerate(lines.items())]},
        }

    async def graphql(self, *, query: str, variables: dict | None = None) -> dict:
        from app.shopify_client import ShopifyApiError

        variables = variables or {}
        if "DropRateLabelParcel(" in query:
            return {"order": json.loads(json.dumps(self.orders.get(variables["orderId"])))}
        if "DropRateLabelBuyerMethod(" in query:
            return {"node": {"id": variables["id"], "deliveryMethod": {
                "methodType": "SHIPPING", "presentedName": self.method_name}}}
        if "fulfillmentOrderSplit" in query:
            self.splits += 1
            split = variables["splits"][0]
            for order in self.orders.values():
                nodes = order["fulfillmentOrders"]["nodes"]
                for fulfilment_order in list(nodes):
                    if fulfilment_order["id"] != split["fulfillmentOrderId"]:
                        continue
                    moved = {}
                    for wanted in split["fulfillmentOrderLineItems"]:
                        for line in fulfilment_order["lineItems"]["nodes"]:
                            if line["id"] == wanted["id"]:
                                line["remainingQuantity"] -= wanted["quantity"]
                                moved[line["lineItem"]["id"].rsplit("/", 1)[1]] = wanted["quantity"]
                    nodes.append(self._fulfilment_order(order["id"].rsplit("/", 1)[1], moved, "GB", ("MERGE",)))
            return {"fulfillmentOrderSplit": {"fulfillmentOrderSplits": [], "userErrors": []}}
        if "shippingLabelPurchase(" in query:
            self.purchases.append(variables["shippingLabelPurchase"])
            await asyncio.sleep(0.05)
            if self.mode == "timeout":
                raise ShopifyApiError("Shopify Admin API request timed out", retryable=True)
            if self.mode == "user_error":
                return {"shippingLabelPurchase": {"shippingLabelPurchaseResult": None, "userErrors": [
                    {"field": ["x"], "code": "RATES_NOT_FOUND", "message": f"No rate to {BUYER}"}]}}
            self.sequence += 1
            gid = f"gid://shopify/ShippingLabelPurchaseResult/{self.sequence}"
            status = {"pending": "PENDING_PURCHASE", "failed": "PURCHASE_FAILED"}.get(self.mode, "PURCHASED")
            self.results[gid] = {"status": status, "label": f"gid://shopify/ShippingLabel/{self.sequence}"}
            return {"shippingLabelPurchase": {"shippingLabelPurchaseResult": {"id": gid, "status": "PENDING_PURCHASE"},
                                              "userErrors": []}}
        if "DropRateShopifyShippingLabelStatus" in query:
            result = self.results[variables["id"]]
            done = result["status"] == "PURCHASED"
            return {"node": {
                "id": variables["id"], "status": result["status"], "done": result["status"] != "PENDING_PURCHASE",
                "errors": ([{"code": "CARRIER_NOT_AVAILABLE", "message": f"Cannot deliver to {BUYER}"}]
                           if result["status"] == "PURCHASE_FAILED" else []),
                "shippingLabels": ([{
                    "id": result["label"], "cancellable": True, "printed": False,
                    "trackingInfo": {"number": "AB123456789GB", "company": "Royal Mail",
                                     "url": "https://www.royalmail.com/track/AB123456789GB"},
                    "shippingDocuments": [{"documentType": "LABEL", "format": "PDF",
                                           "url": f"https://labels.example.test/{BUYER}.pdf"}],
                }] if done else []),
            }}
        if "DropRateLabelFulfilments" in query:
            return {"order": {"id": variables["id"], "fulfillments": self.fulfilments.get(variables["id"], [])}}
        if "DropRateShopifyShippingLabelDocuments" in query:
            return {"shippingLabel": {"id": variables["id"], "cancellable": True, "shippingDocuments": [
                {"documentType": "LABEL", "format": "PDF", "url": f"https://labels.example.test/{BUYER}.pdf"}]}}
        raise AssertionError(f"unexpected Shopify call: {query[:60]}")


async def expect_sql(coro, sqlstate):
    try:
        await coro
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate == sqlstate, (exc.sqlstate, str(exc))
        return
    raise AssertionError(f"expected SQLSTATE {sqlstate}")


async def expect_http(coro, status, code=None):
    from fastapi import HTTPException

    try:
        await coro
    except HTTPException as exc:
        assert exc.status_code == status, (exc.status_code, exc.detail)
        if code is not None:
            assert isinstance(exc.detail, dict) and exc.detail["code"] == code, exc.detail
        return exc.detail
    raise AssertionError(f"expected HTTP {status} {code}")


async def main():  # noqa: C901, PLR0915 - one linear journey
    dsn = os.environ["SHOPIFY_ORDER_JOURNEY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/shopify_order_journey_test"

    from app import shipping_labels as labels
    from app.db import _init_connection

    for name in list(os.environ):
        if name.startswith("TCG_SHOPIFY_LABEL"):
            del os.environ[name]

    db = await asyncpg.connect(dsn)
    if not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
        await db.execute(SCHEMA.read_text(encoding="utf-8"))
    for table, migration in (
        ("tcg.shopify_shipping_profiles", "20260925162748_shopify_shipping_profiles.sql"),
        ("tcg.order_item_fulfilments", "20261129100000_order_item_fulfilments.sql"),
        ("tcg.shipping_label_purchases", "20261202190000_shipping_label_purchases.sql"),
    ):
        if await db.fetchval("select to_regclass($1) is null", table):
            await db.execute((MIGRATIONS / migration).read_text(encoding="utf-8"))
    await db.execute(SETUP)

    admin, user_a, user_b = uuid4(), uuid4(), uuid4()
    founder, seller_a, seller_b = uuid4(), uuid4(), uuid4()
    await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now()),($2,now())", user_a, user_b)
    # Founder slots are limited to three and other scripts share this database: reuse its founder.
    existing = await db.fetchrow(
        """select f.user_id,f.owner_id from tcg.founder_app_accounts f
           join tcg.owners o on o.id=f.owner_id and o.active where f.active order by f.founder_slot limit 1""")
    if existing:
        admin, founder = existing["user_id"], existing["owner_id"]
    else:
        await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", admin)
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot) "
                         "values($1,'Founder L','FOUNDER',0,1)", founder)
        await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'PLATFORM_ADMIN')",
                         admin, founder)
        await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,1)",
                         admin, founder)
    await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                     "values($1,'Seller LA','CONSIGNOR',1000),($2,'Seller LB','CONSIGNOR',1000)", seller_a, seller_b)
    await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'OWNER'),($3,$4,'OWNER')",
                     user_a, seller_a, user_b, seller_b)
    catalogue = await db.fetchval(
        "insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name) "
        "values($1,'CARD','One Piece','Label Test Card','OP01') returning id", f"label-test-{uuid4()}")
    for owner, user in ((founder, admin), (seller_a, user_a), (seller_b, user_b)):
        await db.execute(
            """insert into tcg.shopify_shipping_profiles(owner_id,profile_key,label,weight_value,weight_unit,
                 created_by_user_id,package_length_mm,package_width_mm,package_height_mm,empty_package_weight_grams)
               values($1,'RAW_CARD','Raw card',40,'GRAMS',$2,110,145,21,27)
               on conflict (owner_id,profile_key) do update set weight_value=40,weight_unit='GRAMS',active=true,
                 package_length_mm=110,package_width_mm=145,package_height_mm=21,empty_package_weight_grams=27""",
            owner, user)

    shopify = FakeShopify()
    counter = iter(range(random.randint(1, 9) * 10_000_000, 10**9))

    async def sale(owners, *, who_posts="SELF", price=450, source="SHOPIFY", status="PAID", country="GB"):
        """One order with one sold card per listed owner. Returns the order item ids."""

        reference = str(next(counter))
        order = await db.fetchval(
            "insert into tcg.orders(source,source_reference,order_number,status) values($1,$2,$3,$4) returning id",
            source, reference, f"#L{reference[-5:]}", status)
        items, lines = [], {}
        for index, owner in enumerate(owners, start=1):
            record = json.dumps({"quick_sell": {"who_posts": who_posts}})
            inventory = await db.fetchval(
                "insert into tcg.inventory_items(inventory_code,catalogue_id,owner_id,status,sale_intent,"
                "store_price_minor,condition,source_record) values($1,$2,$3,'SOLD','FOR_SALE',$4,'Near Mint',$5::jsonb) "
                "returning id", f"INV-L{reference}-{index}", catalogue, owner, price, record)
            item = await db.fetchval(
                "insert into tcg.order_items(order_id,inventory_id,owner_id,sale_price_minor,sold_at) "
                "values($1,$2,$3,$4,now()) returning id", order, inventory, owner, price)
            line = str(next(counter))
            if source == "SHOPIFY":
                await db.execute(
                    "insert into tcg.shopify_order_item_links(order_item_id,owner_id,created_by_user_id,"
                    "shopify_order_id,shopify_line_item_id,shopify_variant_gid,allocation_index) "
                    "values($1,$2,$3,$4,$5,'gid://shopify/ProductVariant/1',1)", item, owner, admin, reference, line)
            items.append(item)
            lines[line] = 1
        if source == "SHOPIFY":
            shopify.add_order(reference, lines, country=country)
        return items, reference

    async def init(connection):
        await _init_connection(connection)
        await connection.execute("set role tcg_api")
        await connection.execute("set search_path = pg_catalog, tcg")

    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=8, init=init)
    labels.get_settings = lambda: SimpleNamespace(catalogue_maintenance_actor_user_id=str(admin))
    labels.POLL_INTERVAL_SECONDS = 0
    downloads: list[str] = []

    async def fake_fetch(link):
        downloads.append(link)
        return f"%PDF label for {BUYER}".encode(), "application/pdf"

    labels.fetch_document = fake_fetch

    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    logging.getLogger().addHandler(Capture())
    logging.getLogger().setLevel(logging.DEBUG)
    responses: list[str] = []

    async def get(user, item):
        result = await labels.get_label(pool, user, "req-get", item, client=shopify)
        responses.append(json.dumps(result, default=str))
        return result["label"]

    async def status(user, item):
        result = await labels.label_status(pool, user, "req-status", item, client=shopify)
        responses.append(json.dumps(result, default=str))
        return result["label"]

    async def refused(user, item, code, http=409):
        detail = await expect_http(labels.get_label(pool, user, "req-refused", item, client=shopify), http, code)
        responses.append(json.dumps(detail, default=str))

    async def as_api(user):
        connection = await asyncpg.connect(dsn)
        await connection.execute("set role tcg_api")
        await connection.execute("select set_config('tcg.user_id',$1,false)", str(user))
        return connection

    def configure(**extra):
        os.environ.update({
            "TCG_SHOPIFY_LABELS_ENABLED": "true",
            "TCG_SHOPIFY_LABEL_CARRIER_CODE": "royal_mail",
            "TCG_SHOPIFY_LABEL_TRACKED_SERVICE_CODE": "tracked_48",
            "TCG_SHOPIFY_LABEL_SPECIAL_DELIVERY_SERVICE_CODE": "special_delivery_1pm",
            "TCG_SHOPIFY_LABEL_DAILY_MAX_LABELS": "500",
            "TCG_SHOPIFY_LABEL_DAILY_MAX_SPEND_MINOR": "500000",
            "TCG_SHOPIFY_LABEL_DOCUMENT_HOSTS": "labels.example.test",
            **extra,
        })

    ledger_before = await db.fetchval("select count(*) from tcg.financial_ledger_entries")
    try:
        # --- Switch off: refused, nothing written, Shopify never asked -------------
        (item_a,), reference_a = await sale([seller_a])
        await refused(user_a, item_a, "LABELS_OFF")
        assert await db.fetchval("select count(*) from tcg.shipping_label_purchases where owner_id=$1", seller_a) == 0
        assert not shopify.purchases

        configure()
        # --- Service not set up: refused, founder told, nothing bought --------------
        del os.environ["TCG_SHOPIFY_LABEL_TRACKED_SERVICE_CODE"]
        api_a = await as_api(user_a)
        address = ("insert into tcg.owner_posting_addresses(owner_id,first_name,last_name,address1,city,postcode,"
                   "updated_by_user_id) values($1,'Sam','Seller','1 Seller Road','Leeds','LS1 1AA',$2)")
        # --- Missing address ---------------------------------------------------------
        await refused(user_a, item_a, "ADDRESS_MISSING")
        assert (await status(user_a, item_a))["reason"]["code"] == "ADDRESS_MISSING"
        await expect_sql(api_a.execute(address, seller_b, user_a), "42501")   # not another seller's
        await expect_sql(api_a.execute(address, seller_a, user_b), "42501")   # not in another user's name
        await expect_sql(api_a.execute(address.replace("'LS1 1AA'", "'not a postcode'"), seller_a, user_a), "23514")
        await api_a.execute(address, seller_a, user_a)
        api_b = await as_api(user_b)
        assert await api_b.fetchval("select count(*) from tcg.owner_posting_addresses") == 0
        audit = await db.fetchval(
            "select string_agg(coalesce(old_values::text,'')||coalesce(new_values::text,''),' ') "
            "from tcg.audit_events where entity_type='owner_posting_addresses' and entity_id=$1", seller_a)
        assert audit and "Seller Road" not in audit and "LS1" not in audit
        await refused(user_a, item_a, "SERVICE_NOT_SET_UP")
        assert await db.fetchval(
            "select count(*) from tcg.action_required_items where owner_id=$1 and code='LABEL_REFUSED' "
            "and metadata->>'shopify_order_id'=$2", founder, reference_a) == 1
        assert not shopify.purchases
        configure()

        # --- Wrong owner, wrong "who posts", refunded, eBay, overseas ---------------
        await expect_http(labels.get_label(pool, user_b, "req", item_a, client=shopify), 404)
        (held,), _ = await sale([seller_a], who_posts="DROP_RATE")
        await refused(user_a, held, "DROP_RATE_POSTS")
        for order_status in ("PARTIALLY_REFUNDED", "REFUNDED", "CANCELLED"):
            (gone,), _ = await sale([seller_a], status=order_status)
            await refused(user_a, gone, "ORDER_NOT_PAID")
        (ebay,), _ = await sale([seller_a], source="EBAY")
        await refused(user_a, ebay, "EBAY_ORDER")
        (abroad,), _ = await sale([seller_a], country="FR")
        await refused(user_a, abroad, "NOT_UK")
        assert not shopify.purchases
        assert await db.fetchval("select count(*) from tcg.shipping_label_purchases where owner_id=$1", seller_a) == 0

        # --- Concurrent taps: Shopify is asked to buy exactly once ------------------
        views = await asyncio.gather(*(get(user_a, item_a) for _ in range(6)))
        assert len(shopify.purchases) == 1, len(shopify.purchases)
        assert {v["state"] for v in views} <= {"PRINT", "GETTING"} and any(v["state"] == "PRINT" for v in views)
        sent = shopify.purchases[0]
        assert sent["preferredRateSelection"] == {"carrierCode": "royal_mail", "serviceCode": "tracked_48"}
        assert sent["originAddress"]["zip"] == "LS1 1AA" and sent["notifyCustomer"] is False
        assert sent["totalWeight"] == {"value": 40.0, "unit": "GRAMS"}
        row = await db.fetchrow("select * from tcg.shipping_label_purchases where owner_id=$1", seller_a)
        assert row["status"] == "PURCHASED" and row["attempt_no"] == 1 and row["tracking_number"] == "AB123456789GB"
        assert row["charged_minor"] is None and row["price_ceiling_minor"] == 500
        # Tapping again, or asking for the status, never buys again.
        assert (await get(user_a, item_a))["state"] == "PRINT"
        assert (await status(user_a, item_a))["can_print"] is True
        assert len(shopify.purchases) == 1

        # --- Print: the document itself; reprinting never buys ----------------------
        for _ in range(2):
            document = await labels.label_document(pool, user_a, "req-print", item_a, client=shopify)
            assert document.body.startswith(b"%PDF") and document.headers["cache-control"] == "no-store, private"
        assert len(shopify.purchases) == 1
        assert await db.fetchval("select print_count from tcg.shipping_label_purchases where id=$1", row["id"]) == 2
        await expect_http(labels.label_document(pool, user_b, "req-print", item_a, client=shopify), 404)

        # --- Database rules, tried directly as the API role -------------------------
        columns = ("order_id,owner_id,who_posts,order_item_ids,attempt_no,shopify_order_id,"
                   "shopify_fulfillment_order_gid,required_service,carrier_code,service_code,price_ceiling_minor,"
                   "requested_by_user_id")
        insert = f"insert into tcg.shipping_label_purchases({columns}) values($1,$2,'SELF',$3,$4,$5,$6,'ROYAL_MAIL_TRACKED','c','s',500,$7)"
        # A second live label for the same parcel, or the same Shopify fulfilment order: impossible.
        await expect_sql(api_a.execute(insert, row["order_id"], seller_a, [item_a], 2, row["shopify_order_id"],
                                       "gid://shopify/FulfillmentOrder/1", user_a), "23505")
        (other,), other_reference = await sale([seller_a])
        other_order = await db.fetchval("select order_id from tcg.order_items where id=$1", other)
        await expect_sql(api_a.execute(insert, other_order, seller_a, [other], 1, other_reference,
                                       row["shopify_fulfillment_order_gid"], user_a), "23505")
        # Not for another seller's sold line, nor in another seller's name.
        (theirs,), their_reference = await sale([seller_b])
        their_order = await db.fetchval("select order_id from tcg.order_items where id=$1", theirs)
        await expect_sql(api_a.execute(insert, their_order, seller_b, [theirs], 1, their_reference,
                                       "gid://shopify/FulfillmentOrder/2", user_a), "42501")
        await expect_sql(api_a.execute(insert, their_order, seller_a, [theirs], 1, their_reference,
                                       "gid://shopify/FulfillmentOrder/2", user_a), "42501")
        # A seller cannot void, set a cost, rewind, repoint or delete a label, or read label costs.
        change = "update tcg.shipping_label_purchases set {} where id=$1"
        await expect_sql(api_a.execute(change.format(
            "status='VOIDED',voided_at=now(),voided_by_user_id=requested_by_user_id,void_reason='x'"), row["id"]), "42501")
        await expect_sql(api_a.execute(change.format(
            "charged_minor=1,charged_currency='GBP',cost_source='SHOPIFY_API',cost_recorded_at=now()"), row["id"]), "42501")
        await expect_sql(api_a.execute(change.format("status='RESERVED'"), row["id"]), "55000")
        await expect_sql(api_a.execute(change.format("price_ceiling_minor=1"), row["id"]), "55000")
        await expect_sql(api_a.execute(change.format("tracking_number='ZZ999999999GB'"), row["id"]), "55000")
        await expect_sql(api_a.execute("delete from tcg.shipping_label_purchases where id=$1", row["id"]), "42501")
        assert await api_b.fetchval("select count(*) from tcg.shipping_label_purchases") == 0

        # --- Cost: once, against Drop Rate; reversed on a void ----------------------
        cost = await labels.record_label_cost(pool, admin, "req-cost", row["id"], labels.CostRequest(amount_minor=345))
        assert cost == {"state": "RECORDED", "charged_minor": 345, "above_ceiling": False}
        again = await labels.record_label_cost(pool, admin, "req-cost", row["id"], labels.CostRequest(amount_minor=345))
        assert again["state"] == "ALREADY_RECORDED"
        await expect_http(labels.record_label_cost(pool, admin, "req-cost", row["id"],
                                                   labels.CostRequest(amount_minor=999)), 409)
        await expect_http(labels.record_label_cost(pool, user_a, "req-cost", row["id"],
                                                   labels.CostRequest(amount_minor=345)), 403)
        entries = "select coalesce(sum(amount_minor),0)::int, count(*)::int from tcg.shipping_label_cost_entries where label_purchase_id=$1"
        assert tuple(await db.fetchrow(entries, row["id"])) == (-345, 1)
        assert await api_a.fetchval("select count(*) from tcg.shipping_label_cost_entries") == 0
        await expect_sql(api_a.execute(
            "insert into tcg.shipping_label_cost_entries(label_purchase_id,entry_kind,amount_minor,source_key,"
            "recorded_by_user_id) values($1,'VOID_REVERSAL',345,'x',$2)", row["id"], user_a), "42501")
        await expect_sql(db.execute("update tcg.shipping_label_cost_entries set amount_minor=-1"), "55000")

        order_gid = f"gid://shopify/Order/{row['shopify_order_id']}"
        fulfilment = {"id": "gid://shopify/Fulfillment/1", "createdAt": "2026-12-02T10:00:00Z", "status": "SUCCESS",
                      "displayStatus": "LABEL_PURCHASED", "shippingLabel": {"id": row["shopify_label_gid"]},
                      "trackingInfo": [{"company": "Royal Mail", "number": "AB123456789GB", "url": None}],
                      "fulfillmentLineItems": {"nodes": []}}
        shopify.fulfilments[order_gid] = [fulfilment]
        void = labels.VoidRequest(reason="Seller printed the wrong size")
        await expect_http(labels.void_label(pool, user_a, "req-void", row["id"], void, client=shopify), 403)
        # Shopify still shows the label live: refused, nothing reversed.
        await expect_http(labels.void_label(pool, admin, "req-void", row["id"], void, client=shopify), 409)
        assert tuple(await db.fetchrow(entries, row["id"])) == (-345, 1)
        # The fulfilment is cancelled but the label itself is not voided: still paid for, so refused,
        # nothing reversed and no new label can be bought.
        fulfilment.update(displayStatus="CANCELED", status="CANCELLED")
        await expect_http(labels.void_label(pool, admin, "req-void", row["id"], void, client=shopify), 409)
        assert tuple(await db.fetchrow(entries, row["id"])) == (-345, 1)
        assert await db.fetchval("select status from tcg.shipping_label_purchases where id=$1", row["id"]) == "PURCHASED"
        assert (await get(user_a, item_a))["state"] == "PRINT" and len(shopify.purchases) == 1
        fulfilment["displayStatus"] = "LABEL_VOIDED"
        voided = await labels.void_label(pool, admin, "req-void", row["id"], void, client=shopify)
        assert voided == {"state": "VOIDED", "reversed_minor": 345, "confirmed_by": "SHOPIFY"}
        assert (await labels.void_label(pool, admin, "req-void", row["id"], void, client=shopify))["state"] == "ALREADY_VOIDED"
        assert tuple(await db.fetchrow(entries, row["id"])) == (0, 2)
        # The posting job recorded the card as posted from the first label. Voiding that label
        # must not leave the seller stuck: the card still needs a label.
        await db.execute(
            "insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,tracking_number,tracking_source,"
            "posted_at,created_by_user_id) values($1,$2,'SELF','AB123456789GB','SHOPIFY',now(),$3)",
            item_a, seller_a, admin)
        # After a void the seller can get a fresh label: a new attempt, one new purchase.
        assert (await get(user_a, item_a))["state"] == "PRINT"
        assert len(shopify.purchases) == 2
        assert await db.fetchval(
            "select max(attempt_no) from tcg.shipping_label_purchases where order_id=$1", row["order_id"]) == 2

        # A card posted with any other tracking number is simply posted: no label.
        (posted,), _ = await sale([seller_a])
        await db.execute(
            "insert into tcg.order_item_fulfilments(order_item_id,owner_id,who_posted,posted_at,created_by_user_id) "
            "values($1,$2,'SELF',now(),$3)", posted, seller_a, user_a)
        await refused(user_a, posted, "ALREADY_POSTED")

        # --- Timeout: UNKNOWN, a retry does not buy, resolved by reading Shopify ----
        (unclear,), unclear_reference = await sale([seller_a])
        shopify.mode, bought = "timeout", len(shopify.purchases)
        view = await get(user_a, unclear)
        assert view["state"] == "PROBLEM" and view["reason"]["code"] == "UNCLEAR" and view["can_get"] is False
        assert len(shopify.purchases) == bought + 1
        shopify.mode = "ok"
        for _ in range(3):
            assert (await get(user_a, unclear))["reason"]["code"] == "UNCLEAR"
        assert (await status(user_a, unclear))["state"] == "PROBLEM"
        assert len(shopify.purchases) == bought + 1, "a retry after a timeout must never buy again"
        unknown = await db.fetchrow(
            "select id,status from tcg.shipping_label_purchases where shopify_order_id=$1", unclear_reference)
        assert unknown["status"] == "UNKNOWN"
        assert await db.fetchval(
            "select count(*) from tcg.action_required_items where owner_id=$1 and code='LABEL_UNKNOWN' "
            "and metadata->>'label_purchase_id'=$2", founder, str(unknown["id"])) == 1
        # A seller cannot declare it "not bought" (that would allow a second purchase).
        await expect_sql(api_a.execute(
            "update tcg.shipping_label_purchases set status='FAILED',failed_at=now() where id=$1", unknown["id"]), "42501")
        # Shopify does hold a label for exactly this parcel: reading it resolves the purchase.
        line = await db.fetchval("select shopify_line_item_id from tcg.shopify_order_item_links where order_item_id=$1", unclear)
        shopify.fulfilments[f"gid://shopify/Order/{unclear_reference}"] = [{
            "id": "gid://shopify/Fulfillment/2", "createdAt": "2999-01-01T00:00:00Z", "status": "SUCCESS",
            "displayStatus": "LABEL_PURCHASED", "shippingLabel": {"id": "gid://shopify/ShippingLabel/777"},
            "trackingInfo": [{"company": "Royal Mail", "number": "CD123456789GB", "url": None}],
            "fulfillmentLineItems": {"nodes": [{"lineItem": {"id": f"gid://shopify/LineItem/{line}"}}]}}]
        resolved = await labels.resolve_open_labels(pool, admin, "req-sweep", client=shopify)
        assert resolved["resolved"] >= 1
        assert (await status(user_a, unclear))["state"] == "PRINT"
        assert len(shopify.purchases) == bought + 1

        # No label in Shopify: stays unclear until the founder says "not bought"; then one new attempt.
        (lost,), lost_reference = await sale([seller_a])
        shopify.mode, bought = "timeout", len(shopify.purchases)
        await get(user_a, lost)
        shopify.mode = "ok"
        await labels.resolve_open_labels(pool, admin, "req-sweep", client=shopify)
        lost_row = await db.fetchrow("select id,status from tcg.shipping_label_purchases where shopify_order_id=$1",
                                     lost_reference)
        assert lost_row["status"] == "UNKNOWN"
        resolve = labels.ResolveRequest(outcome="NOT_BOUGHT", reason="Checked Shopify admin: no label on the order")
        await expect_http(labels.resolve_unknown(pool, user_a, "req-resolve", lost_row["id"], resolve,
                                                 client=shopify), 403)
        # Shopify is read first and shows no label: only then is it closed as not bought.
        assert (await labels.resolve_unknown(pool, admin, "req-resolve", lost_row["id"], resolve,
                                             client=shopify))["state"] == "FAILED"
        assert (await status(user_a, lost))["can_get"] is True
        assert (await get(user_a, lost))["state"] == "PRINT"
        assert len(shopify.purchases) == bought + 2

        # "Not bought" on a purchase Shopify did make: the label is adopted and Get label stays locked.
        (found,), found_reference = await sale([seller_a])
        shopify.mode, bought = "timeout", len(shopify.purchases)
        await get(user_a, found)
        shopify.mode = "ok"
        found_row = await db.fetchrow("select id,status from tcg.shipping_label_purchases where shopify_order_id=$1",
                                      found_reference)
        assert found_row["status"] == "UNKNOWN"
        found_line = await db.fetchval(
            "select shopify_line_item_id from tcg.shopify_order_item_links where order_item_id=$1", found)
        shopify.fulfilments[f"gid://shopify/Order/{found_reference}"] = [{
            "id": "gid://shopify/Fulfillment/3", "createdAt": "2999-01-01T00:00:00Z", "status": "SUCCESS",
            "displayStatus": "LABEL_PURCHASED", "shippingLabel": {"id": "gid://shopify/ShippingLabel/778"},
            "trackingInfo": [{"company": "Royal Mail", "number": "GH123456789GB", "url": None}],
            "fulfillmentLineItems": {"nodes": [{"lineItem": {"id": f"gid://shopify/LineItem/{found_line}"}}]}}]
        adopted = await labels.resolve_unknown(pool, admin, "req-resolve", found_row["id"], resolve, client=shopify)
        assert adopted == {"state": "PURCHASED", "adopted_from_shopify": True}
        assert (await status(user_a, found))["can_get"] is False
        assert (await get(user_a, found))["state"] == "PRINT"
        assert len(shopify.purchases) == bought + 1, "Not bought must never lead to a second paid label"

        # A row stuck as RESERVED after a restart (Shopify asked, answer never recorded):
        # resolved by reading Shopify, never by buying again.
        (stuck,), stuck_reference = await sale([seller_a])
        stuck_order = await db.fetchval("select order_id from tcg.order_items where id=$1", stuck)
        stuck_fo = shopify.orders[f"gid://shopify/Order/{stuck_reference}"]["fulfillmentOrders"]["nodes"][0]["id"]
        await api_a.execute(
            f"insert into tcg.shipping_label_purchases({columns},reserved_at) values($1,$2,'SELF',$3,1,$4,$5,"
            "'ROYAL_MAIL_TRACKED','royal_mail','tracked_48',500,$6,now()-interval '10 minutes')",
            stuck_order, seller_a, [stuck], stuck_reference, stuck_fo, user_a)
        bought = len(shopify.purchases)
        view = await get(user_a, stuck)
        assert view["state"] == "PROBLEM" and view["reason"]["code"] == "UNCLEAR" and view["can_get"] is False
        assert len(shopify.purchases) == bought
        stuck_line = await db.fetchval(
            "select shopify_line_item_id from tcg.shopify_order_item_links where order_item_id=$1", stuck)
        shopify.fulfilments[f"gid://shopify/Order/{stuck_reference}"] = [{
            "id": "gid://shopify/Fulfillment/4", "createdAt": "2999-01-01T00:00:00Z", "status": "SUCCESS",
            "displayStatus": "LABEL_PURCHASED", "shippingLabel": {"id": "gid://shopify/ShippingLabel/779"},
            "trackingInfo": [{"company": "Royal Mail", "number": "JK123456789GB", "url": None}],
            "fulfillmentLineItems": {"nodes": [{"lineItem": {"id": f"gid://shopify/LineItem/{stuck_line}"}}]}}]
        assert (await status(user_a, stuck))["state"] == "PRINT"
        assert len(shopify.purchases) == bought

        # --- Shopify refuses the service: FAILED, nothing else bought, founder told --
        (no_rate,), no_rate_reference = await sale([seller_a])
        shopify.mode, bought = "user_error", len(shopify.purchases)
        view = await get(user_a, no_rate)
        assert view["state"] == "PROBLEM" and view["reason"]["code"] == "SERVICE_NOT_OFFERED"
        assert len(shopify.purchases) == bought + 1
        failed = await db.fetchrow("select id,status,failure_code from tcg.shipping_label_purchases "
                                   "where shopify_order_id=$1", no_rate_reference)
        assert (failed["status"], failed["failure_code"]) == ("FAILED", "SERVICE_NOT_OFFERED")
        assert await db.fetchval("select count(*) from tcg.action_required_items where owner_id=$1 "
                                 "and code='LABEL_FAILED' and metadata->>'label_purchase_id'=$2",
                                 founder, str(failed["id"])) == 1
        shopify.mode = "failed"
        (carrier_down,), _ = await sale([seller_a])
        assert (await get(user_a, carrier_down))["state"] == "PROBLEM"
        shopify.mode = "ok"

        # --- Special Delivery above GBP 75 -------------------------------------------
        (dear,), dear_reference = await sale([seller_a], price=7501)
        assert (await get(user_a, dear))["service"] == "ROYAL_MAIL_SPECIAL_DELIVERY"
        assert shopify.purchases[-1]["preferredRateSelection"]["serviceCode"] == "special_delivery_1pm"
        assert await db.fetchval("select price_ceiling_minor from tcg.shipping_label_purchases "
                                 "where shopify_order_id=$1", dear_reference) == 1200

        # --- Daily caps (counted across every seller) --------------------------------
        usage = await db.fetchrow("select labels,spend_minor from tcg.shipping_label_daily_usage(date_trunc('day',now() at time zone 'utc') at time zone 'utc')")
        assert usage["labels"] is None or usage["labels"] == 0   # no signed-in user: nothing revealed
        used = await db.fetchrow(
            "select count(*)::int as labels, coalesce(sum(coalesce(charged_minor,price_ceiling_minor)),0)::int as spend "
            "from tcg.shipping_label_purchases where status<>'FAILED' "
            "and reserved_at >= date_trunc('day', now() at time zone 'utc') at time zone 'utc'")
        (capped,), _ = await sale([seller_b])
        await api_b.execute(address, seller_b, user_b)
        bought = len(shopify.purchases)
        configure(TCG_SHOPIFY_LABEL_DAILY_MAX_LABELS=str(used["labels"]))
        await refused(user_b, capped, "DAILY_LABEL_LIMIT")
        configure(TCG_SHOPIFY_LABEL_DAILY_MAX_SPEND_MINOR=str(used["spend"] + 499))
        await refused(user_b, capped, "DAILY_SPEND_LIMIT")
        configure(TCG_SHOPIFY_LABEL_DAILY_MAX_LABELS="not a number")
        await refused(user_b, capped, "DAILY_LABEL_LIMIT")
        assert len(shopify.purchases) == bought
        configure(TCG_SHOPIFY_LABEL_DAILY_MAX_LABELS=str(used["labels"] + 1),
                  TCG_SHOPIFY_LABEL_DAILY_MAX_SPEND_MINOR=str(used["spend"] + 500))
        assert (await get(user_b, capped))["state"] == "PRINT"
        (over,), _ = await sale([seller_b])
        await refused(user_b, over, "DAILY_LABEL_LIMIT")
        configure()

        # --- Cards from two senders on one order --------------------------------------
        (mine, yours), shared_reference = await sale([seller_a, seller_b])
        bought = len(shopify.purchases)
        await refused(user_a, mine, "SHARED_PARCEL")           # splitting is off by default
        assert shopify.splits == 0 and len(shopify.purchases) == bought
        configure(TCG_SHOPIFY_LABEL_SPLIT_ENABLED="true")
        assert (await get(user_a, mine))["state"] == "PRINT"
        assert shopify.splits == 1
        assert (await get(user_b, yours))["state"] == "PRINT"   # what is left is exactly seller B's parcel
        assert shopify.splits == 1 and len(shopify.purchases) == bought + 2
        targets = await db.fetch("select owner_id,shopify_fulfillment_order_gid from tcg.shipping_label_purchases "
                                 "where shopify_order_id=$1", shared_reference)
        assert len({t["shopify_fulfillment_order_gid"] for t in targets}) == 2
        configure(TCG_SHOPIFY_LABEL_SPLIT_ENABLED="false")

        # --- Drop Rate posts: the founder gets the label, from the shop's own address -
        bought = len(shopify.purchases)
        assert (await get(admin, held))["state"] == "PRINT"
        assert "originAddress" not in shopify.purchases[-1] and len(shopify.purchases) == bought + 1
        # ...and the founder can act on a seller's own line too.
        (helped,), _ = await sale([seller_a])
        assert (await get(admin, helped))["state"] == "PRINT"
        assert shopify.purchases[-1]["originAddress"]["zip"] == "LS1 1AA"

        # --- The "to ship" list states, from the database only -------------------------
        from app.access_control import current_access_context
        from app.db import user_connection
        calls = len(shopify.purchases)
        (fresh,), _ = await sale([seller_a])
        async with user_connection(pool, user_a, "req-list") as connection:
            access = await current_access_context(connection)
            states = await labels.to_ship_label_states(connection, access, [item_a, fresh, held, theirs, lost])
        responses.append(json.dumps(list(states.values()), default=str))
        assert states[item_a]["state"] == "PRINT" and states[fresh]["state"] == "GET_LABEL"
        assert held not in states and theirs not in states and len(shopify.purchases) == calls

        # --- Buyer's chosen service: no Shopify codes, the buyer's checkout method is bought ---
        codes = ("TCG_SHOPIFY_LABEL_CARRIER_CODE", "TCG_SHOPIFY_LABEL_TRACKED_SERVICE_CODE",
                 "TCG_SHOPIFY_LABEL_SPECIAL_DELIVERY_SERVICE_CODE")
        for name in codes:
            del os.environ[name]
        (plain,), _ = await sale([seller_a])
        bought = len(shopify.purchases)
        await refused(user_a, plain, "SERVICE_NOT_SET_UP")            # its own switch is off
        os.environ["TCG_SHOPIFY_LABEL_BUYER_SERVICE_ENABLED"] = "true"
        shopify.method_name = "Standard"                              # not the required service: refused
        await refused(user_a, plain, "SERVICE_NOT_SET_UP")
        shopify.method_name = "Royal Mail Tracked 48 or Special Delivery"   # unclear: refused
        await refused(user_a, plain, "SERVICE_NOT_SET_UP")
        assert len(shopify.purchases) == bought
        assert await db.fetchval("select count(*) from tcg.shipping_label_purchases where $1=any(order_item_ids)",
                                 plain) == 0
        shopify.method_name = "Royal Mail Tracked 48"
        assert (await get(user_a, plain))["state"] == "PRINT"
        assert "preferredRateSelection" not in shopify.purchases[-1] and len(shopify.purchases) == bought + 1
        assert (await get(user_a, plain))["state"] == "PRINT" and len(shopify.purchases) == bought + 1   # second tap
        assert await db.fetchval("select carrier_code||'/'||service_code from tcg.shipping_label_purchases "
                                 "where $1=any(order_item_ids)", plain) == "BUYER_CHOICE/BUYER_CHOICE"
        (dear,), _ = await sale([seller_a], price=9000)               # over GBP 75 needs Special Delivery
        await refused(user_a, dear, "SERVICE_NOT_SET_UP")             # buyer chose Tracked: never bought
        shopify.method_name = "Royal Mail Special Delivery Guaranteed by 1pm"
        assert (await get(user_a, dear))["state"] == "PRINT" and len(shopify.purchases) == bought + 2
        os.environ["TCG_SHOPIFY_LABEL_CARRIER_CODE"] = "royal_mail"   # a half-set code is never mixed with this mode
        (half,), _ = await sale([seller_a])
        await refused(user_a, half, "SERVICE_NOT_SET_UP")
        del os.environ["TCG_SHOPIFY_LABEL_BUYER_SERVICE_ENABLED"]
        shopify.method_name = "Royal Mail Tracked 48"
        configure()

        # --- Money: the sellers' ledger is untouched ------------------------------------
        assert await db.fetchval("select count(*) from tcg.financial_ledger_entries") == ledger_before

        # --- Buyer details: only ever inside the label document -------------------------
        everything = " ".join(records + responses)
        assert BUYER not in everything, "buyer details leaked into a log line or a response"
        assert "labels.example.test" not in everything, "a label document link leaked"
        assert "Seller Road" not in " ".join(records), "a seller's address was logged"
        stored = await db.fetchval(
            "select coalesce(string_agg(a.old_values::text||a.new_values::text,' '),'') from tcg.audit_events a "
            "where a.entity_type in ('shipping_label_purchases','shipping_label_cost_entries')")
        alerts = await db.fetchval("select coalesce(string_agg(title||detail||metadata::text,' '),'') "
                                   "from tcg.action_required_items where owner_id=$1", founder)
        journal = await db.fetchval("select coalesce(string_agg(p::text,' '),'') from tcg.shipping_label_purchases p")
        for text in (stored, alerts, journal):
            assert BUYER not in text and "labels.example.test" not in text
        assert downloads and all(BUYER in link for link in downloads)   # the document fetch is the only user

        # --- Every journal change is audited with the acting user ----------------------
        assert await db.fetchval(
            "select count(*) from tcg.audit_events where entity_type='shipping_label_purchases' "
            "and entity_id=$1 and actor=$2", row["id"], str(user_a)) >= 2
        assert await db.fetchval(
            "select count(*) from tcg.audit_events where entity_type='shipping_label_purchases' "
            "and entity_id=$1 and actor=$2 and new_values->>'status'='VOIDED'", row["id"], str(admin)) == 1
        await api_a.close()
        await api_b.close()
    finally:
        await pool.close()
        await db.close()
    print("Shipping labels PostgreSQL: off, one label under concurrent taps, timeout never rebuys, refusals, "
          "caps, split, print, cost once and reversed on void, seller ledger untouched, no buyer details passed")


if __name__ == "__main__":
    asyncio.run(main())
