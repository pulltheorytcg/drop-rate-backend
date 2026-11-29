"""The owner can end one eBay listing; Shopify is untouched and it never self-restores."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app import ebay_sales
from app.ebay_sell_client import EbaySellApiError

from test_book_connector_import import run_sql

ROOT = Path(__file__).parents[1] / "database/migrations"
BASE = ROOT / "20261030233511_ebay_background_channel_results.sql"
OWNER_END = ROOT / "20261129210000_ebay_owner_ended_withdrawal.sql"


def call_end(monkeypatch, states, withdraw):
    owner = uuid4()
    inventory = uuid4()

    class Connection:
        async def fetchrow(self, sql, *params):
            assert params == (inventory, owner)
            state = states.pop(0)
            return None if state is None else {"id": uuid4(), "state": state}

        async def fetchval(self, sql, *params):
            return states.pop(0)

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield Connection()

    async def owner_record(conn):
        return {"id": owner}

    monkeypatch.setattr(ebay_sales, "user_connection", connection)
    monkeypatch.setattr(ebay_sales, "_owner", owner_record)
    monkeypatch.setattr(ebay_sales, "withdraw_ebay_for_inventory", withdraw)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="t"))
    return inventory, asyncio.run(
        ebay_sales.end_ebay_listing(inventory, request, SimpleNamespace(user_id=uuid4())))


def test_live_listing_is_withdrawn_as_owner_ended(monkeypatch):
    calls = []

    async def withdraw(pool, ids, *, reason):
        calls.append((ids, reason))

    inventory, result = call_end(monkeypatch, ["LIVE", "WITHDRAWN"], withdraw)
    assert calls == [([str(inventory)], "OWNER_ENDED")]
    assert result == {"inventory_id": str(inventory), "state": "WITHDRAWN"}


@pytest.mark.parametrize("state", ["SOLD", "WITHDRAWN", "PUBLISHING"])
def test_finished_listings_are_left_alone(monkeypatch, state):
    async def withdraw(*args, **kwargs):
        raise AssertionError("must not touch eBay")

    _, result = call_end(monkeypatch, [state], withdraw)
    assert result["state"] == state and result["idempotent"] is True


def test_unknown_listing_and_ebay_refusal_fail_closed(monkeypatch):
    async def never(*args, **kwargs):
        raise AssertionError("must not touch eBay")

    with pytest.raises(HTTPException) as missing:
        call_end(monkeypatch, [None], never)
    assert missing.value.status_code == 404

    async def refused(*args, **kwargs):
        raise EbaySellApiError("eBay offer still appears published after withdrawal")

    with pytest.raises(HTTPException) as error:
        call_end(monkeypatch, ["LIVE"], refused)
    assert error.value.status_code == 409


def test_migration_only_adds_owner_ended():
    base = BASE.read_text(encoding="utf-8")
    new = OWNER_END.read_text(encoding="utf-8")
    old_body = base[base.index("create or replace function tcg.record_ebay_channel_result("):]
    old_body = old_body[: old_body.index("$function$;", old_body.index("$function$") + 10)]
    new_body = new[new.index("create or replace function tcg.record_ebay_channel_result("):]
    new_body = new_body[: new_body.index("$function$;", new_body.index("$function$") + 10)]
    assert new_body.replace("\n      or p_reason='OWNER_ENDED')", ")") == old_body
    assert "grant execute on function tcg.record_ebay_channel_result" in new
    assert "revoke all on function tcg.record_ebay_channel_result" in new


def test_owner_ended_withdraws_live_but_never_sold_in_postgres(tmp_path):
    own, card, link = [str(UUID(int=n)) for n in range(1, 4)]
    setup = f"""
    create role tcg_api; create role anon; create role authenticated;
    grant usage on schema tcg to tcg_api;
    create table tcg.owners(id uuid,active boolean);
    create table tcg.inventory_items(id uuid,owner_id uuid,status text,sale_intent text,
      identity_confirmed boolean,language text,storage_location_id uuid,acquisition_cost_minor bigint,
      store_price_minor bigint,grading_company text,grade text,condition text,condition_review_status text);
    create table tcg.ebay_inventory_links(id uuid,inventory_id uuid,owner_id uuid,version integer,
      state text,withdrawal_reason text,listed_price_minor bigint,markup_bps integer,
      offer_id text,listing_id text,withdrawn_at timestamptz,last_verified_at timestamptz,
      last_error_code text,updated_at timestamptz);
    create table tcg.shopify_inventory_links(id uuid,inventory_id uuid,owner_id uuid,
      shop_domain text,shopify_product_gid text,shopify_variant_gid text,shopify_location_gid text,
      test_mode boolean,sync_state text,reserved_order_reference text,reserved_line_reference text);
    create table tcg.shopify_shipping_profiles(owner_id uuid,active boolean,profile_key text);
    create table tcg.media_assets(owner_id uuid,inventory_id uuid,scope text,media_kind text,
      side text,rights_status text,approval_status text,source_status text,revoked_at timestamptz,
      shopify_file_status text,shopify_cdn_url text);
    grant select,update on tcg.inventory_items,tcg.ebay_inventory_links to tcg_api;
    insert into tcg.owners values('{own}',true);
    insert into tcg.inventory_items values
      ('{card}','{own}','APPROVED','FOR_SALE',true,'English','{own}',100,100,null,null,'Near Mint','NOT_REVIEWED');
    insert into tcg.ebay_inventory_links(id,inventory_id,owner_id,version,state,listed_price_minor,markup_bps,offer_id)
      values('{link}','{card}','{own}',1,'LIVE',100,0,'offer');
    """ + BASE.read_text(encoding="utf-8") + OWNER_END.read_text(encoding="utf-8")

    def record(version, reason):
        return (f"set role tcg_api; select tcg.record_ebay_channel_result('{link}',{version},"
                f"'WITHDRAWN',null,null,{reason},null) as ok; reset role;")

    steps = [
        record(1, "'SOMETHING_ELSE'"),
        record(1, "'OWNER_ENDED'"),
        f"select state, withdrawal_reason from tcg.ebay_inventory_links where id='{link}'",
        f"update tcg.ebay_inventory_links set state='SOLD', version=5 where id='{link}'; " + record(5, "'OWNER_ENDED'"),
    ]
    result = run_sql(tmp_path, steps, setup=setup, inspect="select 1")
    assert all(step["ok"] for step in result["results"]), result
    rows = [step["rows"] for step in result["results"]]
    assert rows[0][0]["ok"] is False
    assert rows[1][0]["ok"] is True
    assert rows[2][0] == {"state": "WITHDRAWN", "withdrawal_reason": "OWNER_ENDED"}
    assert rows[3][-1]["ok"] is False
