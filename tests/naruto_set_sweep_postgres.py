"""Naruto set sweep prices through the existing guarded catalogue write, on real PostgreSQL.

Synthetic data only. --pglite uses the repository's in-memory PGlite transport (as CI runs it; it
returns numbers as text, so values go through int()); otherwise NARUTO_SWEEP_TEST_DSN must name an
empty localhost database. Builds the reference tables the write leans on (cut down to the columns it
reads, a no-op history trigger function), applies the canonical migration that creates
tcg.reference_catalogue_prices (20261010120815), then sends the values ``naruto_set_sweep`` builds
through ``pokewallet_one_piece_market.WRITE_SQL`` as a platform admin under RLS and checks:
a row is written; a rerun replaces it only with a newer check (stale run never wins); a row whose
identity changed is refused; another source's positive price is never replaced; a non-admin cannot
write; and the browse join (catalogue_browser.ENTRY_PRICE_JOINS) shows the figure only while it is
current and its reference identity matches.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "tests"))
from app import naruto_set_sweep as ns  # noqa: E402
from app.pokewallet_one_piece_market import WRITE_SQL  # noqa: E402

ADMIN, OTHER = "00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"
P = "Naruto Card Game Archive"
STUBS = """
do $$ begin
 if not exists(select 1 from pg_roles where rolname='tcg_api') then create role tcg_api; end if;
 if not exists(select 1 from pg_roles where rolname='anon') then create role anon; end if;
 if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated; end if;
end $$;
create schema tcg;
grant usage on schema tcg to tcg_api;
create function tcg.current_user_id() returns uuid language sql stable as
 $$ select nullif(current_setting('tcg.user_id', true), '')::uuid $$;
create function tcg.is_platform_admin() returns boolean language sql stable as
 $$ select tcg.current_user_id()='00000000-0000-0000-0000-000000000001'::uuid $$;
create function tcg.record_reference_market_history() returns trigger language plpgsql as
 $$ begin return new; end $$;
create table tcg.reference_sets(provider text,system_code text,language text,set_id text,name text,release_date date,
 primary key(provider,system_code,language,set_id));
create table tcg.reference_cards(provider text,system_code text,language text,provider_id text,set_id text,
 name text,card_number text,rarity text,image_url text,evidence jsonb not null default '{}',
 primary key(provider,system_code,language,provider_id));
grant select on tcg.reference_sets,tcg.reference_cards to tcg_api;
"""


async def refused(call, text):
    try:
        await call
    except Exception as exc:  # noqa: BLE001 - asyncpg or the PGlite transport
        assert text in str(exc), (text, str(exc))
    else:
        raise AssertionError("expected refusal: " + text)


async def as_user(db, who):
    await db.execute("reset role")
    await db.execute("set role tcg_api")
    await db.execute("select set_config('tcg.user_id',$1,false)", who)


def ref(set_id, set_name, number, name, rarity):
    return {"provider": P, "system_code": ns.KAYOU, "language": "Unknown", "provider_id": f"{set_id}:{number.lower()}",
            "name": name, "set_id": set_id, "card_number": number, "rarity": rarity,
            "image_url": f"https://img/{number}", "set_name": set_name,
            "has_detail": False, "has_other_catalogue": False, "has_other_any": False}


def observations(provider_id, prices, now):
    return [{"provider_id": provider_id, "item_id": f"{provider_id}-{n}", "seller_hash": f"{n:064x}",
             "price_gbp_minor": price, "shipping_gbp_minor": 0, "condition": "Ungraded",
             "title": "Naruto Kayou card", "observed_at": now} for n, price in enumerate(prices, 1)]


async def price_of(db, provider_id):
    row = await db.fetchrow("select market_value_minor,quotes->0->>'source' as source,checked_at "
                            "from tcg.reference_catalogue_prices where provider_id=$1", provider_id)
    return None if row is None else (int(row["market_value_minor"]), row["source"])


def browse_sql() -> str:
    """The catalogue browser's own join on tcg.reference_catalogue_prices, over reference rows."""
    from app.catalogue_browser import ENTRY_PRICE_JOINS
    join = ENTRY_PRICE_JOINS.split("left join tcg.reference_catalogue_prices b", 1)[1]
    join = join.split("left join tcg.reference_sealed_market_prices")[0]
    return ("""with e as (select 'REFERENCE'::text as source_kind,r.provider,r.system_code,r.language,
        r.provider_id,r.name,r.set_id,r.card_number,s.name as set_name from tcg.reference_cards r
        join tcg.reference_sets s using(provider,system_code,language,set_id))
        select e.provider_id,b.market_value_minor from e left join tcg.reference_catalogue_prices b""" + join)


async def browse(db) -> dict:
    return {row["provider_id"]: None if row["market_value_minor"] is None else int(row["market_value_minor"])
            for row in await db.fetch(browse_sql())}


async def checks(db):
    assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"), "database not empty"
    await db.execute(STUBS)
    await db.execute((ROOT / "database/migrations/20261010120815_database_wide_reference_guides.sql").read_text())
    gaara = ref("kayou-t1-w1", "Kayou T1 W1", "SR-055", "Gaara", "SR")
    lee = ref("kayou-t1-w1", "Kayou T1 W1", "R-034", "Rock Lee", "R")
    neji = ref("kayou-t1-w1", "Kayou T1 W1", "R-035", "Neji Hyuga", "R")
    await db.execute("insert into tcg.reference_sets values($1,$2,'Unknown','kayou-t1-w1','Kayou T1 W1',null)", P, ns.KAYOU)
    for r in (gaara, lee, neji):
        await db.execute("insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,"
                         "rarity,image_url) values($1,$2,$3,$4,$5,$6,$7,$8,$9)", r["provider"], r["system_code"],
                         r["language"], r["provider_id"], r["set_id"], r["name"], r["card_number"], r["rarity"], r["image_url"])
    now = datetime.now(timezone.utc).replace(microsecond=0)
    unit = ns.Catalogue([gaara, lee, neji]).units[f"{ns.KAYOU}:SR"]
    refs = {r["provider_id"]: r for r in (gaara, lee, neji)}
    rows = observations(gaara["provider_id"], (500, 550, 600), now) + observations(lee["provider_id"], (200, 210, 220), now) \
        + observations(neji["provider_id"], (300, 310, 320), now)
    figures, _ = ns.price_rows(rows, now=now)
    values, skipped = ns.write_values(refs, figures, unit, now)
    assert len(values) == 3 and not skipped

    # Neji already has another source's positive price; Rock Lee's identity changes before the write.
    await db.execute("""insert into tcg.reference_catalogue_prices(provider,system_code,language,provider_id,quotes,
        market_value_minor,market_value_high_minor,pricing_updated_at,checked_at,expires_at)
        values($1,$2,'Unknown',$3,'[{"source":"OTHER_FEED"}]'::jsonb,999,999,$4,$4,$5)""",
                     P, ns.KAYOU, neji["provider_id"], now, now + timedelta(days=7))
    await db.execute("update tcg.reference_cards set name='Rock Lee (Gate)' where provider_id=$1", lee["provider_id"])

    await as_user(db, OTHER)
    by_row = {value[3]: value for value in values}
    await refused(db.execute(WRITE_SQL, *by_row[gaara["provider_id"]]), "row-level security")
    await as_user(db, ADMIN)
    for value in values:
        await db.execute(WRITE_SQL, *value)
    assert await price_of(db, gaara["provider_id"]) == (550, ns.SOURCE)
    assert await price_of(db, lee["provider_id"]) is None                       # identity changed: refused
    assert await price_of(db, neji["provider_id"]) == (999, "OTHER_FEED")       # another source kept

    # A stale run (older check) never replaces a newer one; a newer run does.
    older = list(by_row[gaara["provider_id"]])
    older[5] = older[6] = 1
    older[8] = now - timedelta(hours=1)
    older[7] = now - timedelta(hours=1)
    await db.execute(WRITE_SQL, *older)
    assert await price_of(db, gaara["provider_id"]) == (550, ns.SOURCE)
    newer = list(by_row[gaara["provider_id"]])
    newer[5] = newer[6] = 560
    newer[7] = newer[8] = now + timedelta(minutes=1)
    await db.execute(WRITE_SQL, *newer)
    assert await price_of(db, gaara["provider_id"]) == (560, ns.SOURCE)
    assert int(await db.fetchval("select count(*) from tcg.reference_catalogue_prices")) == 2

    # The browse join shows the current figure because the quote carries the row identity.
    got = await browse(db)
    assert got[gaara["provider_id"]] == 560 and got[lee["provider_id"]] is None
    await db.execute("reset role")
    await db.execute("update tcg.reference_catalogue_prices set expires_at=now()-interval '1 second', "
                     "checked_at=now()-interval '3 days', pricing_updated_at=now()-interval '3 days' "
                     "where provider_id=$1", gaara["provider_id"])
    await as_user(db, ADMIN)
    assert (await browse(db))[gaara["provider_id"]] is None                    # expired: not shown
    await db.execute("reset role")
    print("naruto_set_sweep_postgres: ok")


async def main(pglite=False):
    if pglite:
        from catalogue_r2_cache_postgres import PGliteConnection
        db = await PGliteConnection.open()
    else:
        import asyncpg
        dsn = os.environ["NARUTO_SWEEP_TEST_DSN"]
        assert urlsplit(dsn).hostname in {"127.0.0.1", "localhost"}, "local disposable databases only"
        db = await asyncpg.connect(dsn)
    try:
        await checks(db)
    finally:
        await db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pglite", action="store_true")
    asyncio.run(main(parser.parse_args().pglite))
