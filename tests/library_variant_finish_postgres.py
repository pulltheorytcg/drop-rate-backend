"""Library printings get a finish, never a provider id (migration 20261207080000), on real PostgreSQL.

* a printing becomes one catalogue card: variant = certain finish or 'Unknown'; the printing id in
  identity_key, the profile and a VERIFIED mapping, in the same transaction;
* a base card and its _p1 parallel never merge; two 'Unknown' printings never merge; replays return
  the same card;
* the seller's finish pick moves the copy to that finish's card of the same printing: owner or
  founder only, refused for sale / listed / sold, only the game's finishes, only from 'Unknown',
  idempotent, audited, identity_confirmed kept.
"""
import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from migration_statements import apply_like_the_gate  # noqa: E402

MIGRATION = ROOT / "database/migrations/20261207080000_library_variant_finish.sql"
ADMIN = "00000000-0000-0000-0000-0000000000a1"
SELLER = "00000000-0000-0000-0000-0000000000b2"
STRANGER = "00000000-0000-0000-0000-0000000000c3"
OWNER = "10000000-0000-0000-0000-000000000001"

SCHEMA = f"""
create extension if not exists pgcrypto;
create schema tcg;
create role tcg_api nologin nobypassrls; create role anon; create role authenticated; create role service_role;
create function tcg.current_user_id() returns uuid language sql stable
  as $$select nullif(current_setting('tcg.user_id',true),'')::uuid$$;
create function tcg.current_access_role() returns text language sql stable
  as $$select case tcg.current_user_id() when '{ADMIN}'::uuid then 'PLATFORM_ADMIN'
        when '{SELLER}'::uuid then 'OWNER' when '{STRANGER}'::uuid then 'OWNER' end$$;
create table tcg.owner_memberships(owner_id uuid, user_id uuid, active boolean default true);
create table tcg.reference_sets(provider text, system_code text, language text, set_id text, name text,
  release_date date, primary key(provider,system_code,language,set_id));
create table tcg.reference_cards(provider text, system_code text, language text, provider_id text, set_id text,
  name text, card_number text, rarity text, finish text, evidence jsonb default '{{}}', source_url text,
  primary key(provider,system_code,language,provider_id));
create table tcg.reference_market_prices(provider text, system_code text, language text, provider_id text,
  quotes jsonb, primary key(provider,system_code,language,provider_id));
create table tcg.catalogue_products(id uuid primary key default gen_random_uuid(), identity_key text unique,
  product_type text, game text, name text, set_name text, card_number text, variant text, rarity text, language text);
create table tcg.catalogue_product_profiles(catalogue_id uuid primary key references tcg.catalogue_products(id),
  system_code text, collectible_type text, identity_status text, set_code text, printing_code text, attributes jsonb);
create table tcg.provider_catalogue_mappings(id uuid primary key default gen_random_uuid(), catalogue_id uuid not null,
  system_code text not null, source_provider text not null, provider_entity_type text not null, provider_id text not null,
  provider_variant_key text not null default '', provider_language text not null default '', source_reference text,
  match_status text not null, verification_basis text not null, confidence numeric, verified_by_user_id uuid,
  verified_at timestamptz, metadata jsonb not null default '{{}}',
  unique(source_provider,provider_entity_type,provider_id,provider_variant_key,provider_language));
create table tcg.recognition_runs(id uuid primary key, owner_id uuid, status text);
create table tcg.inventory_items(id uuid primary key, owner_id uuid, catalogue_id uuid, status text, sale_intent text,
  identity_confirmed boolean default false, version int default 1, updated_at timestamptz default now());
create function tcg.clear_identity() returns trigger language plpgsql as $$
begin if new.catalogue_id is distinct from old.catalogue_id then new.identity_confirmed := false; end if; return new; end $$;
create trigger inventory_identity_invalidation before update of catalogue_id on tcg.inventory_items
  for each row execute function tcg.clear_identity();
create table tcg.shopify_inventory_links(inventory_id uuid);
create table tcg.ebay_inventory_links(inventory_id uuid);
create table tcg.whatnot_inventory_links(inventory_id uuid);
create table tcg.listing_inventory_members(inventory_id uuid);
create table tcg.audit_events(id bigserial primary key, actor text, request_id text, action text, entity_type text,
  entity_id uuid, old_values jsonb, new_values jsonb);
grant usage on schema tcg to tcg_api;
grant select on all tables in schema tcg to tcg_api;
insert into tcg.owner_memberships values('{OWNER}','{SELLER}',true);
insert into tcg.reference_sets values
 ('Punk Records','ONE_PIECE_CARD_GAME','English','569106','Wings of the Captain',null),
 ('TCGdex','POKEMON_TCG','English','sv02','Paldea Evolved',null),
 ('Bandai Official','DRAGON_BALL_SUPER_MASTERS','English','428018','Z04 Booster',null);
insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,rarity) values
 ('Punk Records','ONE_PIECE_CARD_GAME','English','OP06-119','569106','Sanji','OP06-119','SecretRare'),
 ('Punk Records','ONE_PIECE_CARD_GAME','English','OP06-119_p1','569106','Sanji','OP06-119','SecretRare'),
 ('Punk Records','ONE_PIECE_CARD_GAME','English','OP06-050','569106','Hody','OP06-050','Common'),
 ('TCGdex','POKEMON_TCG','English','sv02-001','sv02','Pineco','001/193','Common'),
 ('TCGdex','POKEMON_TCG','English','sv02-265','sv02','Pineco','001/193','Common'),
 ('TCGdex','POKEMON_TCG','English','sv02-009','sv02','Forretress ex','009/193','Double rare'),
 ('Bandai Official','DRAGON_BALL_SUPER_MASTERS','English','428018:BT18-004.png','428018','Goku','BT18-004','Common[C]');
insert into tcg.reference_market_prices values
 ('TCGdex','POKEMON_TCG','English','sv02-001','[{{"finish":"Normal"}},{{"finish":"Reverse Holofoil"}}]'),
 ('TCGdex','POKEMON_TCG','English','sv02-265','[{{"finish":"Normal"}},{{"finish":"Reverse Holofoil"}}]'),
 ('TCGdex','POKEMON_TCG','English','sv02-009','[{{"finish":"Holofoil"}}]');
"""


async def as_user(db, user):
    await db.execute("select set_config('tcg.user_id',$1,false)", user)


async def refused(db, sql, *args, code):
    try:
        await db.fetchval(sql, *args)
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate == code, (exc.sqlstate, str(exc))
        return
    raise AssertionError(f"not refused: {args}")


async def card(db, cid):
    return await db.fetchrow("select * from tcg.catalogue_products where id=$1", cid)


MAT = "select tcg.materialize_reference_printing($1,$2,$3,$4,'{}'::jsonb)"
PICK = "select tcg.set_inventory_finish($1,$2)"


async def main():
    dsn = os.environ["LIBRARY_VARIANT_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"localhost", "127.0.0.1"} and url.path == "/library_variant_test"
    db = await asyncpg.connect(dsn)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute(SCHEMA)
        await apply_like_the_gate(db, MIGRATION.read_text(encoding="utf-8"))
        for fn in ("materialize_reference_printing(text,text,text,text,jsonb)", "set_inventory_finish(uuid,text)",
                   "select_recognition_reference(uuid,text,text,text,text)"):
            assert await db.fetchval("select has_function_privilege('tcg_api',$1,'EXECUTE')", "tcg." + fn), fn
            assert not await db.fetchval("select has_function_privilege('anon',$1,'EXECUTE')", "tcg." + fn), fn

        await as_user(db, SELLER)
        # One Piece: base and _p1 parallel are two cards, both Foil (SecretRare / parallel), never merged.
        base = await db.fetchval(MAT, "Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP06-119")
        par = await db.fetchval(MAT, "Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP06-119_p1")
        assert base != par
        assert (await card(db, base))["variant"] == (await card(db, par))["variant"] == "Foil"
        assert "op06-119_p1" in (await card(db, par))["identity_key"]
        assert await db.fetchval(MAT, "Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP06-119") == base, "replay"
        common = await db.fetchval(MAT, "Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP06-050")
        assert (await card(db, common))["variant"] == "Normal"
        for cid, pid in ((base, "OP06-119"), (par, "OP06-119_p1")):
            m = await db.fetchrow("select * from tcg.provider_catalogue_mappings where catalogue_id=$1", cid)
            assert (m["provider_id"], m["provider_variant_key"], m["match_status"]) == (pid, "", "VERIFIED")
            assert (await db.fetchval("select printing_code from tcg.catalogue_product_profiles where catalogue_id=$1", cid)) == pid
        # Pokemon: two quotes (Normal, Reverse) -> Unknown; two Unknown printings of one number stay apart.
        u1 = await db.fetchval(MAT, "TCGdex", "POKEMON_TCG", "English", "sv02-001")
        u2 = await db.fetchval(MAT, "TCGdex", "POKEMON_TCG", "English", "sv02-265")
        assert u1 != u2 and (await card(db, u1))["variant"] == (await card(db, u2))["variant"] == "Unknown"
        holo = await db.fetchval(MAT, "TCGdex", "POKEMON_TCG", "English", "sv02-009")
        assert (await card(db, holo))["variant"] == "Holofoil"
        # Dragon Ball: a common comes in both finishes -> Unknown, never the provider id.
        dbs = await db.fetchval(MAT, "Bandai Official", "DRAGON_BALL_SUPER_MASTERS", "English", "428018:BT18-004.png")
        assert (await card(db, dbs))["variant"] == "Unknown" and (await card(db, dbs))["game"] == "Dragon Ball Super Masters"
        assert not await db.fetchval("select exists(select 1 from tcg.catalogue_products p where p.variant in "
                                     "(select provider_id from tcg.reference_cards))"), "no provider id in variant"
        await refused(db, MAT, "TCGdex", "POKEMON_TCG", "English", "nope-1", code="P0002")

        # The finish pick.
        await as_user(db, ADMIN)
        items = {name: str(uuid4()) for name in ("a", "b", "listed", "for_sale", "holo")}
        for name, cid in (("a", u1), ("b", u1), ("listed", u1), ("for_sale", u1), ("holo", holo)):
            await db.execute("insert into tcg.inventory_items(id,owner_id,catalogue_id,status,sale_intent,identity_confirmed)"
                             " values($1,$2,$3,'APPROVED',$4,true)", items[name], OWNER, cid,
                             "FOR_SALE" if name == "for_sale" else "KEEP")
        await db.execute("insert into tcg.ebay_inventory_links values($1)", items["listed"])
        await as_user(db, STRANGER)
        await refused(db, PICK, items["a"], "Reverse Holofoil", code="42501")
        await as_user(db, SELLER)
        await refused(db, PICK, items["a"], "Foil", code="22023")
        await refused(db, PICK, items["listed"], "Normal", code="23514")
        await refused(db, PICK, items["for_sale"], "Normal", code="23514")
        await refused(db, PICK, items["holo"], "Normal", code="23514")
        assert await db.fetchval(PICK, items["holo"], "Holofoil") == holo, "already that finish: no change"
        rev = await db.fetchval(PICK, items["a"], "Reverse Holofoil")
        assert rev not in (u1, u2)
        assert (await card(db, rev))["variant"] == "Reverse Holofoil"
        assert await db.fetchval(PICK, items["a"], "Reverse Holofoil") == rev, "idempotent"
        assert await db.fetchval(PICK, items["b"], "Reverse Holofoil") == rev, "same printing + finish -> same card"
        row = await db.fetchrow("select * from tcg.inventory_items where id=$1", items["a"])
        assert row["catalogue_id"] == rev and str(row["owner_id"]) == OWNER and row["identity_confirmed"] is True
        m = await db.fetchrow("select * from tcg.provider_catalogue_mappings where catalogue_id=$1", rev)
        assert (m["provider_id"], m["provider_variant_key"], m["match_status"]) == ("sv02-001", "Reverse Holofoil", "VERIFIED")
        assert await db.fetchval("select count(*) from tcg.audit_events where action='INVENTORY_FINISH_PICKED'") == 2
        # A founder who is not a member of the account may pick (support), within the same guards.
        await as_user(db, ADMIN)
        other = str(uuid4())
        await db.execute("insert into tcg.inventory_items(id,owner_id,catalogue_id,status,sale_intent)"
                         " values($1,$2,$3,'APPROVED','KEEP')", other, OWNER, u2)
        normal = await db.fetchval(PICK, other, "Normal")
        assert normal not in (u1, u2, rev) and (await card(db, normal))["variant"] == "Normal"
        await refused(db, PICK, items["listed"], "Normal", code="23514")
    finally:
        await db.close()
    print("PASS library variant finish: certain finish or Unknown, printings never merge, finish pick guarded")


if __name__ == "__main__":
    asyncio.run(main())
