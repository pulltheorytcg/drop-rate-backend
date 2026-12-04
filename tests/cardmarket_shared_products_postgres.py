"""24-F F1 step 2 on a real, disposable PostgreSQL: the write-time guard and the repair pass.

Uses the real migration 20261204150000_cardmarket_shared_product_blocks.sql and
the real repair code. Fixtures are the 2 Dec 2026 report's own groups (Brock and
his Pokemon on 274151, Arceus AR1-AR9 on 278861, Eevee GX promos on 369353),
Dragon Ball Masters leader faces and Magic rows that tell nothing apart.
"""
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

from app import cardmarket_product_sharing as sharing
from app.db import _init_connection

ADMIN = "00000000-0000-0000-0000-000000000001"
ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database/migrations/20261204150000_cardmarket_shared_product_blocks.sql"

SCHEMA = f"""
create schema tcg;
create role tcg_api nologin nobypassrls; create role anon; create role authenticated;
create function tcg.current_user_id() returns uuid language sql stable
  as $$select nullif(current_setting('tcg.user_id',true),'')::uuid$$;
create function tcg.is_platform_admin() returns boolean language sql stable
  as $$select tcg.current_user_id()='{ADMIN}'::uuid$$;
create table tcg.reference_cards(provider text,system_code text,language text,provider_id text,name text,set_id text,
  card_number text,finish text,rarity text,primary key(provider,system_code,language,provider_id));
create table tcg.reference_market_prices(provider text,system_code text,language text,provider_id text,
  market_value_minor bigint check(market_value_minor>0),market_value_high_minor bigint,pricing_updated_at timestamptz,
  quotes jsonb not null default '[]',checked_at timestamptz not null default now(),
  expires_at timestamptz not null default now()+interval '1 day',primary key(provider,system_code,language,provider_id),
  check((market_value_minor is null and quotes='[]'::jsonb and pricing_updated_at is null) or market_value_minor is not null));
create table tcg.reference_catalogue_prices (like tcg.reference_market_prices including all);
create table tcg.r2_first_cardmarket_guides(reference_key text primary key,system_code text,cardmarket_product_id bigint,
  market_value_minor bigint not null,quotes jsonb not null,observed_at timestamptz not null,checked_at timestamptz not null default now(),
  expires_at timestamptz not null,check(expires_at>observed_at));
create table tcg.audit_events(id bigserial primary key,actor text,request_id text,action text,entity_type text,entity_id uuid,
  old_values jsonb,new_values jsonb);
grant usage on schema tcg to tcg_api;
grant select,insert,update on tcg.reference_cards,tcg.reference_market_prices,tcg.reference_catalogue_prices,
  tcg.r2_first_cardmarket_guides to tcg_api;
"""


def tcgdex(product, field="trend"):
    return [{"source": "TCGDEX_CARDMARKET", "product_id": product, "source_field": field}]


def proven(product, name, number, set_id):
    return [{"source": "CARDMARKET_CATALOGUE", "product_id": product, "source_field": "trend",
             "match_basis": sharing.PROVEN_BASIS,
             "reference_identity": {"name": name, "set_id": set_id, "card_number": number}}]


async def cards(db, rows):
    await db.executemany("insert into tcg.reference_cards values('TCGDEX',$1,$2,$3,$4,$5,$6,$7,$8)", rows)


async def write(db, table, rows):
    """One multi-row upsert, as the price jobs write."""
    values = ",".join(f"('TCGDEX',${i*4+1},${i*4+2},${i*4+3},500,600,now(),${i*4+4}::jsonb)" for i in range(len(rows)))
    args = [v for row in rows for v in row]
    await db.execute(f"""insert into tcg.reference_{table}_prices
      (provider,system_code,language,provider_id,market_value_minor,market_value_high_minor,pricing_updated_at,quotes)
      values {values} on conflict(provider,system_code,language,provider_id) do update set
      market_value_minor=excluded.market_value_minor,market_value_high_minor=excluded.market_value_high_minor,
      pricing_updated_at=excluded.pricing_updated_at,quotes=excluded.quotes""", *args)


async def price(db, table, provider_id, language="English"):
    return await db.fetchval(f"select market_value_minor from tcg.reference_{table}_prices where provider_id=$1 and language=$2",
                             provider_id, language)


async def main():
    dsn = os.environ["CARDMARKET_SHARED_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"localhost", "127.0.0.1"} and url.path == "/cardmarket_shared_test"
    db = await asyncpg.connect(dsn)
    await _init_connection(db)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute(SCHEMA)
        await db.execute(MIGRATION.read_text())
        P = "POKEMON_TCG"
        await cards(db, [
            (P, "English", "gym1-15", "Brock", "gym1", "15/132", None, "Holo Rare"),
            (P, "English", "gym1-66", "Brock's Geodude", "gym1", "66/132", None, "Common"),
            (P, "English", "pl4-AR1", "Arceus", "pl4", "AR1/99", None, "Rare"),
            (P, "English", "pl4-AR2", "Arceus", "pl4", "AR2/99", None, "Rare"),
            (P, "English", "pl4-AR3", "Arceus", "pl4", "AR3/99", None, "Rare"),
            ("DRAGON_BALL_SUPER_MASTERS", "English", "428001:BT1-084.png", "Frieza", "428001", "BT1-084", None, "UC"),
            ("DRAGON_BALL_SUPER_MASTERS", "English", "428001:BT1-084_b.png", "Frieza, The Galactic Emperor", "428001", "BT1-084", None, "UC"),
            (P, "English", "sv1-1", "Sprigatito", "sv1", "1/198", None, "Common"),
            (P, "Japanese", "SV1S-1", "Nyahoja", "SV1S", "1/198", None, "Common"),
            (P, "English", "x-1", "Card", "x", "1/10", None, "Common"),
            (P, "English", "x-1h", "Card", "x", "1h/10", None, "Holo"),
            (P, "English", "dup-1", "Twin", "dup", "1/10", None, "Common"),
            (P, "English", "dup-2", "Twin", "dup", "1/10", None, "Common"),
            (P, "English", "smp-SM174", "Eevee GX", "smp", "SM174/248", None, "Promo"),
            (P, "English", "smp-SM175", "Eevee GX", "smp", "SM175/248", None, "Promo"),
            (P, "English", "smp-SM176", "Eevee GX", "smp", "SM176/248", None, "Promo"),
        ])
        await db.execute("set role tcg_api")
        await db.execute("select set_config('tcg.user_id',$1,false)", ADMIN)
        checks = 0

        # 1. Brock: the exact-number catalogue link keeps 274151; TCGdex's share to his Geodude is withheld.
        await write(db, "catalogue", [(P, "English", "gym1-15", json.dumps(proven("274151", "Brock", "15/132", "gym1")))])
        await write(db, "market", [(P, "English", "gym1-15", json.dumps(tcgdex("274151"))),
                                   (P, "English", "gym1-66", json.dumps(tcgdex("274151")))])
        assert await price(db, "catalogue", "gym1-15") == 500 and await price(db, "market", "gym1-15") == 500
        assert await price(db, "market", "gym1-66") is None
        assert await db.fetchval("select quotes from tcg.reference_market_prices where provider_id='gym1-66'") == []
        block = await db.fetchrow("select * from tcg.cardmarket_product_blocks where cardmarket_product_id='274151'")
        assert block["keep_provider_id"] == "gym1-15" and block["reason"] == "NEW_SHARE_AT_WRITE"
        await db.execute("reset role")  # the runtime role cannot read audit_events (as in production)
        assert await db.fetchval("select count(*) from tcg.audit_events where action='CARDMARKET_SHARED_PRODUCT_BLOCKED'"
                                 " and entity_id=$1", block["id"]) == 1
        await db.execute("set role tcg_api")
        checks += 1

        # 2. Arceus AR1-AR3 in one batch: no card is proven, so none shows 278861.
        await write(db, "market", [(P, "English", f"pl4-AR{n}", json.dumps(tcgdex("278861"))) for n in (1, 2, 3)])
        assert [await price(db, "market", f"pl4-AR{n}") for n in (1, 2, 3)] == [None, None, None]
        assert await db.fetchval("select keep_provider_id from tcg.cardmarket_product_blocks where cardmarket_product_id='278861'") is None
        # Retry / daily rewrite: the blocked product is withheld again, idempotently.
        await write(db, "market", [(P, "English", "pl4-AR1", json.dumps(tcgdex("278861")))])
        assert await price(db, "market", "pl4-AR1") is None
        assert await db.fetchval("select count(*) from tcg.cardmarket_product_blocks where cardmarket_product_id='278861'") == 1
        # The proven card is never withheld by its own block on a rewrite.
        await write(db, "market", [(P, "English", "gym1-15", json.dumps(tcgdex("274151")))])
        assert await price(db, "market", "gym1-15") == 500
        checks += 1

        # 3. Expected shares stay priced: two faces of one card, languages, finish fields.
        await write(db, "market", [("DRAGON_BALL_SUPER_MASTERS", "English", "428001:BT1-084.png", json.dumps(tcgdex("316548"))),
                                   ("DRAGON_BALL_SUPER_MASTERS", "English", "428001:BT1-084_b.png", json.dumps(tcgdex("316548"))),
                                   (P, "English", "sv1-1", json.dumps(tcgdex("700001"))),
                                   (P, "Japanese", "SV1S-1", json.dumps(tcgdex("700001"))),
                                   (P, "English", "x-1", json.dumps(tcgdex("800001", "trend"))),
                                   (P, "English", "x-1h", json.dumps(tcgdex("800001", "trend-holo")))])
        for provider_id, language in (("428001:BT1-084.png", "English"), ("428001:BT1-084_b.png", "English"),
                                      ("sv1-1", "English"), ("SV1S-1", "Japanese"), ("x-1", "English"), ("x-1h", "English")):
            assert await price(db, "market", provider_id, language) == 500, provider_id
        assert await db.fetchval("select count(*) from tcg.cardmarket_product_blocks where cardmarket_product_id in ('316548','700001','800001')") == 0
        # Two rows that tell nothing apart are not one printing.
        await write(db, "market", [(P, "English", "dup-1", json.dumps(tcgdex("810001"))),
                                   (P, "English", "dup-2", json.dumps(tcgdex("810001")))])
        assert await price(db, "market", "dup-1") is None and await price(db, "market", "dup-2") is None
        checks += 1

        # 4. A non-founder cannot write a block by hand.
        await db.execute("select set_config('tcg.user_id',$1,false)", "00000000-0000-0000-0000-000000000002")
        try:
            await db.execute("insert into tcg.cardmarket_product_blocks(system_code,cardmarket_product_id,reason)"
                             " values('POKEMON_TCG','1','REPAIR_PASS')")
            raise AssertionError("a non-founder wrote a block")
        except asyncpg.InsufficientPrivilegeError:
            pass
        await db.execute("select set_config('tcg.user_id',$1,false)", ADMIN)
        checks += 1

        # 5. The repair pass on wrong shares written before the guard existed.
        await db.execute("reset role")
        await db.execute("set session_replication_role = replica")  # load old data without the triggers
        await write(db, "catalogue", [(P, "English", "smp-SM174", json.dumps(proven("369353", "Eevee GX", "SM174/248", "smp")))])
        await write(db, "market", [(P, "English", f"smp-SM{n}", json.dumps(tcgdex("369353"))) for n in (174, 175, 176)])
        await db.executemany("""insert into tcg.r2_first_cardmarket_guides(reference_key,system_code,cardmarket_product_id,
            market_value_minor,quotes,observed_at,expires_at) values($1,'MAGIC_THE_GATHERING',16935,49482,$2::jsonb,now()-interval '1 hour',now()+interval '1 day')""",
            [(f"x:{i}", json.dumps([{"source": "CARDMARKET_BULK_SINGLES", "product_id": "16935", "source_field": "trend"}])) for i in range(3)])
        await db.execute("set session_replication_role = origin")
        await db.execute("set role tcg_api")
        await db.execute("select set_config('tcg.user_id',$1,false)", ADMIN)
        before = await db.fetchval("select count(*) from tcg.reference_market_prices where market_value_minor is not null")
        reference, storage = await sharing.build_plan(db)
        assert [(d["cardmarket_product_id"], d["keep"]["provider_id"] if d["keep"] else None) for d in reference] \
            == [("369353", "smp-SM174")], reference
        assert sorted(c["provider_id"] for c in reference[0]["clear"]) == ["smp-SM175", "smp-SM176"]
        assert [d["reference_keys"] for d in storage] == [["x:0", "x:1", "x:2"]]
        summary = sharing.summary(reference, storage)
        assert (summary["cards_lose_price"], summary["cards_keep_corrected_price"]) == (5, 1)
        # A dry run (building the plan) writes nothing.
        assert await db.fetchval("select count(*) from tcg.reference_market_prices where market_value_minor is not null") == before
        written = await sharing.apply_plan(db, reference, storage, actor=ADMIN)
        assert written == {"blocks": 2, "rows_withheld": 2, "storage_rows_expired": 3}, written
        assert await price(db, "market", "smp-SM174") == 500 and await price(db, "catalogue", "smp-SM174") == 500
        assert await price(db, "market", "smp-SM175") is None and await price(db, "market", "smp-SM176") is None
        assert await db.fetchval("select count(*) from tcg.r2_first_cardmarket_guides where expires_at>now()") == 0
        assert await db.fetchval("select count(*) from tcg.r2_first_cardmarket_guides") == 3, "nothing is deleted"
        snapshot = await db.fetchval("select cards from tcg.cardmarket_product_blocks where cardmarket_product_id='369353'")
        assert {"withheld": {"table": "market", "language": "English", "provider_id": "smp-SM175", "market_value_minor": 500}} in snapshot
        # Re-running finds nothing left to do.
        reference, storage = await sharing.build_plan(db)
        assert reference == [] and storage == []
        assert (await sharing.apply_plan(db, reference, storage, actor=ADMIN)) == {"blocks": 0, "rows_withheld": 0, "storage_rows_expired": 0}
        # Tomorrow's Magic refresh writes the row again: it is stored already expired.
        await db.execute("""update tcg.r2_first_cardmarket_guides set observed_at=now()-interval '1 minute',
            expires_at=now()+interval '1 day' where reference_key='x:0'""")
        assert await db.fetchval("select expires_at>now() from tcg.r2_first_cardmarket_guides where reference_key='x:0'") is False
        checks += 1
        print(f"PASS: {checks} Cardmarket shared-product groups: write-time guard, expected shares, founder-only blocks, repair pass")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
