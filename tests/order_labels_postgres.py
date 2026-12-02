"""Disposable PostgreSQL test of uploaded eBay postage labels (owner decision 2 Dec 2026).

Applies the real migrations on production's order-path schema snapshot
(tests/fixtures/shopify_order_schema.sql) with production's owner RLS, then
runs the real application code as the API role ``tcg_api``:

* only a founder (platform admin) can attach, replace or remove a label; a
  seller reads only their own lines' labels; rows are never deleted or edited;
* wrong file types and oversize files are refused and nothing is stored;
* replacing keeps one current label and the history;
* an eBay line appears in the seller's "to ship" list, is marked posted with
  the label's tracking number (recorded once), is delivered (assumed after 5
  days, or by the founder) and its money is released 7 days later;
* Shopify lines behave exactly as before;
* nothing from the label file reaches the logs, the errors or the audit rows.

Run in CI by .github/workflows/shopify-order-journey.yml.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
from fastapi import HTTPException
from PIL import Image

from app import funds_release, order_labels, order_posting, owner_fulfillment
from app.db import _init_connection
from app.object_storage import ObjectStorageConfig, S3ObjectStorage

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "database" / "migrations"
SCHEMA = ROOT / "tests" / "fixtures" / "shopify_order_schema.sql"
BUYER = "Private Buyer 1 Secret Street SW1A 1AA"

ROLES_AND_OWNER_RLS = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api nologin nobypassrls; end if;
  if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
end $$;
grant usage on schema tcg to tcg_api;
grant select on tcg.owners, tcg.owner_memberships, tcg.founder_app_accounts to tcg_api;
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
"""

# Same shape and API-role access as production's table (20260926144848_ebay_cross_channel_v1.sql).
EBAY_LINKS = """
create table if not exists tcg.ebay_order_item_links (
    id uuid primary key default gen_random_uuid(),
    order_id uuid not null references tcg.orders(id),
    order_item_id uuid not null unique references tcg.order_items(id),
    inventory_id uuid not null references tcg.inventory_items(id),
    owner_id uuid not null references tcg.owners(id),
    created_by_user_id uuid not null references auth.users(id),
    ebay_order_id text not null check (btrim(ebay_order_id) <> ''),
    ebay_line_item_id text not null check (btrim(ebay_line_item_id) <> ''),
    ebay_listing_id text not null check (btrim(ebay_listing_id) <> ''),
    created_at timestamptz not null default clock_timestamp(),
    unique(ebay_order_id,ebay_line_item_id)
);
"""

# What the API role can already do on these tables in production.
API_GRANTS = """
grant select on tcg.orders, tcg.order_items, tcg.inventory_items, tcg.catalogue_products,
  tcg.shopify_order_item_links, tcg.ebay_order_item_links, tcg.order_item_reconciliations,
  tcg.action_required_items to tcg_api;
grant select, insert on tcg.financial_ledger_entries to tcg_api;
"""


class FakeS3:
    """In-memory S3 client: private objects only; signing a link is a test failure."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.puts: list[dict] = []

    def get_object(self, Bucket, Key):  # noqa: N803 - boto3 argument names
        if Key not in self.objects:
            error = Exception("missing")
            error.response = {"Error": {"Code": "NoSuchKey"}}
            raise error
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body, **extra):  # noqa: N803
        self.objects[Key] = Body.read()
        self.puts.append({"Key": Key, **extra})

    def generate_presigned_url(self, *args, **kwargs):
        raise AssertionError("a label must never get a signed link")


class FakeShopify:
    def __init__(self, line_gid, number):
        self.order = {"fulfillments": [{
            "id": "gid://shopify/Fulfillment/77", "createdAt": "2026-11-30T10:00:00Z", "deliveredAt": None,
            "displayStatus": "IN_TRANSIT", "trackingInfo": [{"company": "Royal Mail", "number": number, "url": None}],
            "fulfillmentLineItems": {"nodes": [{"lineItem": {"id": line_gid}}]}}]}

    async def graphql(self, *, query, variables):
        return {"order": self.order}


def pdf_bytes(tag: str = "") -> bytes:
    return f"%PDF-1.4\n% {BUYER} {tag}\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n".encode()


def image_bytes(kind: str) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(out, format=kind)
    return out.getvalue()


async def expect_sql(coro, sqlstate):
    try:
        await coro
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate == sqlstate, (exc.sqlstate, str(exc))
        return
    raise AssertionError(f"expected SQLSTATE {sqlstate}")


async def expect_http(coro, status, text=None):
    try:
        await coro
    except HTTPException as exc:
        assert exc.status_code == status, (exc.status_code, exc.detail)
        assert BUYER not in str(exc.detail) and "Secret Street" not in str(exc.detail)
        if text:
            assert text in str(exc.detail), exc.detail
        return str(exc.detail)
    raise AssertionError(f"expected HTTP {status}")


async def main():
    dsn = os.environ["SHOPIFY_ORDER_JOURNEY_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"127.0.0.1", "localhost"} and url.path == "/shopify_order_journey_test"

    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.DEBUG)

    db = await asyncpg.connect(dsn)

    async def as_api(connection):
        await connection.execute("set role tcg_api")

    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4, init=_init_connection, setup=as_api)
    api = await asyncpg.connect(dsn)
    try:
        await _init_connection(db)
        if not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
            await db.execute(SCHEMA.read_text(encoding="utf-8"))
        await db.execute(ROLES_AND_OWNER_RLS)
        for table, name in (("order_item_fulfilments", "20261129100000_order_item_fulfilments.sql"),
                            ("order_item_tracking_events", "20261129120000_order_item_tracking_events.sql")):
            if not await db.fetchval("select to_regclass($1) is not null", f"tcg.{table}"):
                await db.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
        await db.execute(EBAY_LINKS)
        await db.execute(API_GRANTS)

        # --- people -----------------------------------------------------------
        existing = await db.fetchrow("select user_id,owner_id from tcg.founder_app_accounts order by founder_slot limit 1")
        if existing:
            admin, founder = existing["user_id"], existing["owner_id"]
        else:
            admin, founder = uuid4(), uuid4()
            await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now())", admin)
            await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps,founder_slot) "
                             "values($1,'Founder L','FOUNDER',0,1)", founder)
            await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'PLATFORM_ADMIN')",
                             admin, founder)
            await db.execute("insert into tcg.founder_app_accounts(user_id,owner_id,founder_slot) values($1,$2,1)",
                             admin, founder)
        user_a, user_b, seller_a, seller_b = uuid4(), uuid4(), uuid4(), uuid4()
        await db.execute("insert into auth.users(id,email_confirmed_at) values($1,now()),($2,now())", user_a, user_b)
        await db.execute("insert into tcg.owners(id,display_name,owner_type,commission_bps) "
                         "values($1,'Seller LA','CONSIGNOR',1000),($2,'Seller LB','CONSIGNOR',1000)", seller_a, seller_b)
        await db.execute("insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$2,'OWNER'),($3,$4,'OWNER')",
                         user_a, seller_a, user_b, seller_b)

        async def sold(owner, source, price=692, days_ago=1):
            reference = str(uuid4().int)[:14]
            catalogue = await db.fetchval(
                "insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name) "
                "values($1,'CARD','One Piece','Label card','Romance Dawn') returning id", f"label:{reference}")
            inventory = await db.fetchval(
                "insert into tcg.inventory_items(inventory_code,catalogue_id,owner_id,status,sale_intent,"
                "store_price_minor,condition,identity_confirmed) "
                "values($1,$2,$3,'SOLD','FOR_SALE',$4,'Near Mint',true) returning id",
                f"INV-LBL-{reference}", catalogue, owner, max(price, 100))
            order = await db.fetchval(
                "insert into tcg.orders(source,source_reference,order_number,placed_at) "
                "values($1,$2,$2,now()-make_interval(days => $3)) returning id", source, reference, days_ago)
            item = await db.fetchval(
                "insert into tcg.order_items(order_id,inventory_id,owner_id,sale_price_minor,sold_at) "
                "values($1,$2,$3,$4,now()-make_interval(days => $5)) returning id",
                order, inventory, owner, price, days_ago)
            await db.execute(
                "insert into tcg.financial_ledger_entries(owner_id,order_id,order_item_id,entry_type,amount_minor,"
                "funds_status,source_key) values($1,$2,$3,'SALE_REVENUE',$4,'PENDING',$5)",
                owner, order, item, price, f"label-test:{item}:sale")
            if source == "EBAY":
                await db.execute(
                    "insert into tcg.ebay_order_item_links(order_id,order_item_id,inventory_id,owner_id,"
                    "created_by_user_id,ebay_order_id,ebay_line_item_id,ebay_listing_id) "
                    "values($1,$2,$3,$4,$5,$6,$7,$8)", order, item, inventory, owner, admin, reference,
                    f"L{reference}", f"I{reference}")
            else:
                await db.execute(
                    "insert into tcg.shopify_order_item_links(order_item_id,owner_id,created_by_user_id,"
                    "shopify_order_id,shopify_line_item_id,shopify_variant_gid,allocation_index) "
                    "values($1,$2,$3,$4,$5,'gid://shopify/ProductVariant/1',1)", item, owner, admin, reference,
                    reference[:10])
            return item

        ebay_a = await sold(seller_a, "EBAY")
        ebay_b = await sold(seller_b, "EBAY")
        shop_a = await sold(seller_a, "SHOPIFY")

        # Before the migration: the eBay line is already first-class, with "Label on its way".
        def request(body: bytes | None = None, declared: int | None = None):
            async def stream():
                if body is not None:
                    yield body
            headers = {} if body is None else {"content-length": str(declared if declared is not None else len(body))}
            return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)),
                                   state=SimpleNamespace(request_id=f"label-test:{uuid4()}"),
                                   headers=headers, stream=stream)

        def who(user_id):
            return SimpleNamespace(user_id=user_id)

        async def to_ship(user_id):
            result = await owner_fulfillment.owner_to_ship(request(), who(user_id), limit=50, offset=0)
            return {str(i["order_item_id"]): i for i in json.loads(json.dumps(result, default=str))["items"]}

        table_existed = await db.fetchval("select to_regclass('tcg.order_item_labels') is not null")
        if not table_existed:
            order_labels._labels_table_ready = False
            before = await to_ship(user_a)
            assert before[str(ebay_a)]["label"]["state"] == "WAITING"
            assert before[str(ebay_a)]["can_mark_posted"] is False
            await db.execute((MIGRATIONS / "20261202153000_order_item_labels.sql").read_text(encoding="utf-8"))
            print("before the migration: eBay line listed with 'Label on its way'; screens keep working")

        # --- database rules, as the API role ----------------------------------
        await api.execute("set role tcg_api")

        async def as_user(user):
            await api.execute("select set_config('tcg.user_id',$1,false)", str(user) if user else "")

        digest = "a" * 64
        insert = """insert into tcg.order_item_labels(order_item_id,owner_id,uploaded_by_user_id,object_key,content_type,
                      size_bytes,sha256,tracking_number,carrier,service,source)
                    values($1,$2,$3,$4,'application/pdf',100,$5,$6,'Royal Mail','ROYAL_MAIL_TRACKED_48',
                           'EBAY_SELLER_HUB_UPLOAD') returning id"""
        key = f"drop-rate/order-labels/{digest}.pdf"
        await as_user(user_a)   # a seller cannot attach a label, even to their own sale
        await expect_sql(api.fetchval(insert, ebay_a, seller_a, user_a, key, digest, "AB123456789GB"), "42501")
        await as_user(admin)
        # ...and Drop Rate cannot file it under the wrong owner, with a public-looking key, or twice.
        await expect_sql(api.fetchval(insert, ebay_a, seller_b, admin, key, digest, "AB123456789GB"), "42501")
        await expect_sql(api.fetchval(insert, ebay_a, seller_a, admin, f"https://x/{digest}.pdf", digest,
                                      "AB123456789GB"), "23514")
        row_a = await api.fetchval(insert, ebay_a, seller_a, admin, key, digest, "AB123456789GB")
        await expect_sql(api.fetchval(insert, ebay_a, seller_a, admin, key, digest, "AB123456789GB"), "23505")
        await api.fetchval(insert, ebay_b, seller_b, admin, key, digest, "CD123456789GB")
        assert await api.fetchval("select count(*) from tcg.order_item_labels where order_item_id = any($1::uuid[])",
                                  [ebay_a, ebay_b]) == 2
        # A stored label cannot be edited or deleted; only marked replaced / removed, once.
        await expect_sql(api.execute("update tcg.order_item_labels set tracking_number='ZZ123456789GB' where id=$1",
                                     row_a), "55000")
        await expect_sql(api.execute("update tcg.order_item_labels set object_key=$2 where id=$1", row_a,
                                     f"drop-rate/order-labels/{'b' * 64}.pdf"), "55000")
        await expect_sql(api.execute("delete from tcg.order_item_labels where id=$1", row_a), "42501")
        # Each seller reads only their own line's label and cannot change it.
        await as_user(user_a)
        assert [r["order_item_id"] for r in await api.fetch("select order_item_id from tcg.order_item_labels")] == [ebay_a]
        assert await api.execute("update tcg.order_item_labels set removed_at=now(),removed_by_user_id=$2 where id=$1",
                                 row_a, user_a) == "UPDATE 0"
        await as_user(user_b)
        assert [r["order_item_id"] for r in await api.fetch("select order_item_id from tcg.order_item_labels")] == [ebay_b]
        await as_user(None)
        assert await api.fetchval("select count(*) from tcg.order_item_labels") == 0
        await as_user(admin)
        await api.execute("update tcg.order_item_labels set removed_at=now(),removed_by_user_id=$2 "
                          "where order_item_id = any($1::uuid[])", [ebay_a, ebay_b], admin)
        await expect_sql(api.execute("update tcg.order_item_labels set removed_at=null,removed_by_user_id=null "
                                     "where id=$1", row_a), "55000")
        audit = await db.fetch("select actor,action from tcg.audit_events where entity_type='order_item_labels' "
                               "and entity_id=$1 order by id", row_a)
        assert [(r["actor"], r["action"]) for r in audit] == [(str(admin), "INSERT"), (str(admin), "UPDATE")]
        print("database: founder-only writes, owner-only reads, one current label, no edits or deletes, audited")

        # --- the application, as the API role ---------------------------------
        fake_s3 = FakeS3()
        storage = S3ObjectStorage(ObjectStorageConfig(
            "https://example.storage.supabase.co/storage/v1/s3", "private-bucket", "eu-west-2", "k", "s"),
            client=fake_s3)
        order_labels.configured_object_storage = lambda: storage
        order_labels._labels_table_ready = False

        def upload_body(data: bytes, tracking="AB123456789GB", service="ROYAL_MAIL_TRACKED_48", **extra) -> bytes:
            return json.dumps({"file_base64": base64.b64encode(data).decode(), "tracking_number": tracking,
                               "service": service, **extra}).encode()

        async def upload(user_id, item, data, **fields):
            return await order_labels.founder_upload_label(item, request(upload_body(data, **fields)), who(user_id))

        # Not a founder: refused before the file is even read.
        await expect_http(upload(user_a, ebay_a, pdf_bytes()), 403)
        await expect_http(upload(user_b, ebay_a, pdf_bytes()), 403)
        # Wrong type (by content, whatever it claims to be), truncated image, oversize: refused.
        for bad in (b"MZ\x90\x00 not a label", b"<html>" + BUYER.encode(), image_bytes("PNG")[:60],
                    b"%PDF-1.4 cut off", image_bytes("GIF"), image_bytes("WEBP")):
            await expect_http(upload(admin, ebay_a, bad), 422, "PDF, PNG or JPEG")
        await expect_http(upload(admin, ebay_a, b"%PDF-" + b"0" * 5_000_001), 413)
        await expect_http(order_labels.founder_upload_label(
            ebay_a, request(b"{}", declared=order_labels.MAX_UPLOAD_BODY_BYTES + 1), who(admin)), 413)
        await expect_http(upload(admin, ebay_a, pdf_bytes(), tracking="bad!"), 422, "Tracking numbers")
        await expect_http(upload(admin, ebay_a, pdf_bytes(), service="SECOND_CLASS"), 422, "postage service")
        await expect_http(upload(admin, ebay_a, pdf_bytes(), service="OTHER_TRACKED"), 422, "carrier")
        # Only eBay sales take an uploaded label; a Shopify line is refused.
        await expect_http(upload(admin, shop_a, pdf_bytes()), 409, "eBay")
        await expect_http(upload(admin, uuid4(), pdf_bytes()), 404)
        assert fake_s3.objects == {} and await db.fetchval(
            "select count(*) from tcg.order_item_labels where removed_at is null and replaced_at is null "
            "and order_item_id = any($1::uuid[])", [ebay_a, ebay_b, shop_a]) == 0
        print("uploads: non-founders, wrong types, oversize and non-eBay lines refused; nothing stored")

        # Seller's list: the eBay line is there, waiting for its label; the Shopify line is as it always was.
        listed = await to_ship(user_a)
        assert set(listed) == {str(ebay_a), str(shop_a)}
        assert listed[str(ebay_a)]["channel"] == "EBAY" and listed[str(ebay_a)]["label"]["text"] == "Label on its way"
        assert listed[str(ebay_a)]["can_mark_posted"] is False and listed[str(ebay_a)]["post_by"]
        assert "EBAY_ALLOCATION_INCOMPLETE" not in listed[str(ebay_a)]["blockers"]
        assert "SHOPIFY_ALLOCATION_INCOMPLETE" not in listed[str(ebay_a)]["blockers"]
        shop = listed[str(shop_a)]
        assert shop["channel"] == "SHOPIFY" and shop["label"] is None and shop["can_mark_posted"] is True
        assert shop["blockers"] == ["PHYSICAL_SHIPPER_UNVERIFIED", "CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED"]
        assert str(ebay_a) not in await to_ship(user_b)
        # No label yet: the seller cannot mark it posted, and is told why in plain words.
        await expect_http(order_posting.record_posted(
            pool, user_a, "t", ebay_a, order_posting.PostedRequest(), owner_id=seller_a, founder=False),
            409, "on its way")

        # Founder attaches the label. £6.92 card on Tracked 48: no warning.
        first = await upload(admin, ebay_a, pdf_bytes("one"))
        assert first["state"] == "ATTACHED" and first["service_warning"] is None and first["tracking_state"] is None
        assert first["label"]["text"] == "Label ready" and first["label"]["tracking_number"] == "AB123456789GB"
        assert len(fake_s3.objects) == 1
        stored_key = next(iter(fake_s3.objects))
        assert stored_key.startswith("drop-rate/order-labels/") and stored_key.endswith(".pdf")
        assert fake_s3.puts[0]["CacheControl"] == "no-store" and "ACL" not in fake_s3.puts[0]
        # The same upload sent again (a retry) changes nothing.
        again = await upload(admin, ebay_a, pdf_bytes("one"))
        assert again["state"] == "UNCHANGED" and len(fake_s3.objects) == 1
        # Replace (QR code picture this time): one current label, the old one kept as history.
        replaced = await upload(admin, ebay_a, image_bytes("PNG"))
        assert replaced["state"] == "REPLACED" and replaced["label"]["content_type"] == "image/png"
        history = await db.fetch("select content_type,replaced_at is not null as replaced,removed_at is not null as removed "
                                 "from tcg.order_item_labels where order_item_id=$1 order by created_at,id", ebay_a)
        assert [(r["content_type"], r["replaced"], r["removed"]) for r in history] == [
            ("application/pdf", False, True), ("application/pdf", True, False), ("image/png", False, False)]
        assert (await upload(admin, ebay_a, image_bytes("JPEG")))["label"]["content_type"] == "image/jpeg"
        final_pdf = pdf_bytes("final")
        await upload(admin, ebay_a, final_pdf)
        assert await db.fetchval("select count(*) from tcg.order_item_labels where order_item_id=$1 "
                                 "and replaced_at is null and removed_at is null", ebay_a) == 1
        # Two founders saving at the same moment still leave exactly one current label.
        results = await asyncio.gather(upload(admin, ebay_b, pdf_bytes("race-1"), tracking="CD123456789GB"),
                                       upload(admin, ebay_b, pdf_bytes("race-2"), tracking="CD123456789GB"))
        assert sorted(r["state"] for r in results) == ["ATTACHED", "REPLACED"]
        assert await db.fetchval("select count(*) from tcg.order_item_labels where order_item_id=$1 "
                                 "and replaced_at is null and removed_at is null", ebay_b) == 1
        print("attach / retry / replace: one current label, history kept, files private under order-labels/")

        # Who can open the file.
        listed = await to_ship(user_a)
        assert listed[str(ebay_a)]["label"]["state"] == "READY" and listed[str(ebay_a)]["can_mark_posted"] is True
        assert listed[str(ebay_a)]["label"]["can_print"] is True
        opened = await order_labels.open_label(ebay_a, request(), who(user_a))
        assert opened.body == final_pdf and opened.media_type == "application/pdf"
        assert opened.headers["cache-control"] == "no-store, private" and opened.headers["pragma"] == "no-cache"
        assert opened.headers["x-content-type-options"] == "nosniff"
        assert "Secret" not in opened.headers["content-disposition"]
        await expect_http(order_labels.open_label(ebay_a, request(), who(user_b)), 404)   # another seller's label
        await expect_http(order_labels.open_label(shop_a, request(), who(user_a)), 404)   # no label
        await expect_http(order_labels.open_label(ebay_a, request(), who(uuid4())), 403)  # no membership
        assert (await order_labels.open_label(ebay_a, request(), who(admin))).body == final_pdf
        # A tampered stored file is never served.
        fake_s3.objects[next(k for k, v in fake_s3.objects.items() if v == final_pdf)] = b"%PDF-tampered"
        await expect_http(order_labels.open_label(ebay_a, request(), who(user_a)), 503)
        fake_s3.objects[next(k for k, v in fake_s3.objects.items() if v == b"%PDF-tampered")] = final_pdf
        print("open: owner and founder only; another seller gets 404; never cached; tampered file refused")

        # Posted: the label's tracking number is recorded, once.
        await expect_http(order_posting.record_posted(
            pool, user_b, "t", ebay_a, order_posting.PostedRequest(), owner_id=seller_b, founder=False), 404)
        await expect_http(order_posting.record_posted(
            pool, user_a, "t", ebay_a, order_posting.PostedRequest(tracking_number="ZZ999999999GB"),
            owner_id=seller_a, founder=False), 409, "Leave the tracking number blank")
        posted = await order_posting.record_posted(pool, user_a, "t", ebay_a, order_posting.PostedRequest(),
                                                   owner_id=seller_a, founder=False)
        assert posted["state"] == "POSTED"
        assert (posted["fulfilment"]["tracking_number"], posted["fulfilment"]["tracking_source"],
                posted["fulfilment"]["carrier"], posted["fulfilment"]["who_posted"]) == (
            "AB123456789GB", "FOUNDER", "Royal Mail", "SELF")
        repeat = await order_posting.record_posted(pool, user_a, "t", ebay_a, order_posting.PostedRequest(),
                                                   owner_id=seller_a, founder=False)
        assert repeat["state"] == "ALREADY_POSTED" and repeat["fulfilment"]["version"] == 1
        # Re-saving the label after posting does not write the tracking again; a different number is refused.
        assert (await upload(admin, ebay_a, pdf_bytes("reprint")))["tracking_state"] is None
        await expect_http(upload(admin, ebay_a, pdf_bytes("other"), tracking="ZZ999999999GB"), 409, "different tracking")
        assert await db.fetchval("select version from tcg.order_item_fulfilments where order_item_id=$1", ebay_a) == 1
        # Posted by the founder first without a number: the label then adds it, exactly once.
        late = await sold(seller_a, "EBAY")
        assert (await order_posting.record_posted(pool, admin, "t", late, order_posting.PostedRequest(),
                                                  owner_id=None, founder=True))["fulfilment"]["tracking_number"] is None
        assert (await upload(admin, late, pdf_bytes("late"), tracking="EF123456789GB"))["tracking_state"] == "TRACKING_ADDED"
        assert (await upload(admin, late, pdf_bytes("late-2"), tracking="EF123456789GB"))["tracking_state"] is None
        assert await db.fetchrow("select tracking_number,tracking_source,version from tcg.order_item_fulfilments "
                                 "where order_item_id=$1", late) == ("EF123456789GB", "FOUNDER", 2)
        print("posted: label tracking recorded once; a second or different number never overwrites it")

        # Service check: a card over £75 on Tracked 48 warns but is saved; Special Delivery does not warn.
        dear = await sold(seller_a, "EBAY", price=8_000)
        warned = await upload(admin, dear, pdf_bytes("dear"), tracking="GH123456789GB")
        assert warned["state"] == "ATTACHED" and "Special Delivery" in warned["service_warning"]
        fine = await upload(admin, dear, pdf_bytes("dear"), tracking="GH123456789GB",
                            service="ROYAL_MAIL_SPECIAL_DELIVERY")
        assert fine["state"] == "REPLACED" and fine["service_warning"] is None
        evri = await upload(admin, dear, pdf_bytes("dear"), tracking="GH123456789GB", service="OTHER_TRACKED",
                            carrier="Evri")
        assert evri["label"]["carrier"] == "Evri" and "Special Delivery" in evri["service_warning"]

        # Shopify lines: posting, Shopify tracking and delivery refresh exactly as before.
        shop_ref = await db.fetchrow("select shopify_order_id,shopify_line_item_id from tcg.shopify_order_item_links "
                                     "where order_item_id=$1", shop_a)
        shopify = FakeShopify(f"gid://shopify/LineItem/{shop_ref['shopify_line_item_id']}", "JK123456789GB")
        shop_posted = await order_posting.record_posted(pool, user_a, "t", shop_a, order_posting.PostedRequest(),
                                                        owner_id=seller_a, founder=False, client=shopify)
        assert (shop_posted["state"], shop_posted["fulfilment"]["tracking_number"],
                shop_posted["fulfilment"]["tracking_source"]) == ("POSTED", "JK123456789GB", "SHOPIFY")
        typed = await sold(seller_b, "SHOPIFY")
        typed_posted = await order_posting.record_posted(
            pool, user_b, "t", typed, order_posting.PostedRequest(tracking_number="LM123456789GB"),
            owner_id=seller_b, founder=False)
        assert typed_posted["fulfilment"]["tracking_source"] == "SELLER"

        # Delivered: nothing is assumed before 5 days; after 5 days the eBay cards are, the Shopify card is not touched.
        assert (await order_labels.refresh_ebay_deliveries(pool, admin, "t"))["assumed"] == 0
        await expect_http(order_labels.refresh_ebay_deliveries(pool, user_a, "t"), 403)
        later = datetime.now(timezone.utc) + timedelta(days=5, minutes=1)
        counts = await order_labels.refresh_ebay_deliveries(pool, admin, "t", now=later)
        assert counts["assumed"] == 2, counts
        assert (await order_labels.refresh_ebay_deliveries(pool, admin, "t", now=later))["assumed"] == 0
        delivered = await db.fetchrow("select delivered_source, delivered_at - posted_at as wait "
                                      "from tcg.order_item_fulfilments where order_item_id=$1", ebay_a)
        assert delivered["delivered_source"] == "ASSUMED" and delivered["wait"] == timedelta(days=5)
        assert await db.fetchval("select delivered_at from tcg.order_item_fulfilments where order_item_id=$1",
                                 shop_a) is None
        # Once delivered, the seller no longer sees the buyer's address; the founder still can; no new label.
        await expect_http(order_labels.open_label(ebay_a, request(), who(user_a)), 409, "delivered")
        assert (await order_labels.open_label(ebay_a, request(), who(admin))).status_code == 200
        await expect_http(upload(admin, ebay_a, pdf_bytes("after")), 409, "already delivered")
        assert (await to_ship(user_a))[str(ebay_a)]["label"]["can_print"] is False
        print("delivery: eBay cards assumed delivered 5 days after posting, once; Shopify card untouched")

        # Founder marks an eBay card delivered by hand; funds release picks eBay lines up 7 days after delivery.
        old = await sold(seller_a, "EBAY", price=1_000, days_ago=20)
        await upload(admin, old, pdf_bytes("old"), tracking="NP123456789GB")
        await order_posting.record_posted(
            pool, user_a, "t", old, order_posting.PostedRequest(posted_on=(datetime.now(timezone.utc)
                                                                           - timedelta(days=14)).date()),
            owner_id=seller_a, founder=False)
        async with order_posting.user_connection(pool, admin, "t") as connection:
            assert await order_posting.record_delivered(
                connection, old, datetime.now(timezone.utc) - timedelta(days=8), "FOUNDER", "Buyer confirmed", admin)

        async def available(item):
            return await db.fetchval("select coalesce(sum(amount_minor),0)::bigint from tcg.financial_ledger_entries "
                                     "where order_item_id=$1 and funds_status='AVAILABLE'", item)

        await funds_release.release_due_funds(pool, admin)
        assert await available(old) == 0   # fees and postage not confirmed yet: same gate as Shopify sales
        order_id = await db.fetchval("select order_id from tcg.order_items where id=$1", old)
        await db.execute("insert into tcg.order_item_reconciliations(order_item_id,order_id,owner_id,"
                         "fees_reconciled_at,fees_source,shipping_cost_reconciled_at,shipping_cost_source) "
                         "values($1,$2,$3,now(),'TEST',now(),'TEST')", old, order_id, seller_a)
        await funds_release.release_due_funds(pool, admin)
        assert await available(old) == 900          # £10.00 sale less 10% commission
        await funds_release.release_due_funds(pool, admin)
        assert await available(old) == 900          # once
        assert await available(ebay_a) == 0         # delivered (assumed) less than 7 days ago
        print("funds: eBay line released 7 days after delivery, once, after fees and postage are confirmed")

        # Remove: the seller is back to "Label on its way"; the record stays.
        waiting = await sold(seller_b, "EBAY")
        await upload(admin, waiting, pdf_bytes("gone"), tracking="QR123456789GB")
        await expect_http(order_labels.founder_remove_label(waiting, request(), who(user_b)), 403)
        assert (await order_labels.founder_remove_label(waiting, request(), who(admin))) == {"state": "REMOVED"}
        await expect_http(order_labels.founder_remove_label(waiting, request(), who(admin)), 404)
        assert (await to_ship(user_b))[str(waiting)]["label"]["text"] == "Label on its way"
        await expect_http(order_labels.open_label(waiting, request(), who(user_b)), 404)
        assert await db.fetchval("select count(*) from tcg.order_item_labels where order_item_id=$1 "
                                 "and removed_by_user_id=$2", waiting, admin) == 1

        # Nothing from the label (the buyer's name and address) in logs or audit rows; no file names anywhere.
        logged = "\n".join(f"{r.name} {r.getMessage()}" for r in records)
        audited = await db.fetchval("select coalesce(string_agg(coalesce(old_values::text,'')||coalesce(new_values::text,''),"
                                    "' '),'') from tcg.audit_events where entity_type in "
                                    "('order_item_labels','order_item_fulfilments')")
        for secret in ("Private Buyer", "Secret Street", "SW1A", "%PDF"):
            assert secret not in logged and secret not in audited, secret
        assert "AB123456789GB" not in logged
        assert any("ORDER_LABEL_ATTACHED" in r.getMessage() for r in records)
        print("privacy: buyer details absent from logs, errors and audit rows")
        print("uploaded eBay labels: all checks passed")
    finally:
        await api.close()
        await pool.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
