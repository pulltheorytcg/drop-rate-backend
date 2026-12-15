"""Moving a held copy off a duplicate catalogue row (migration 20261215140000), on real PostgreSQL.

* the founder moves a published copy: catalogue_id moves, identity_confirmed stays true, the Shopify
  link, store price and latest pricing snapshot are untouched, a SAME_PRINTING_REPOINT identity event
  and an INVENTORY_REPOINTED_TO_LINKED_ROW audit row are written; replay answers ALREADY_REPOINTED;
* refused, with nothing changed: a seller (not founder), a stale version, changed catalogue rows or
  pictures, the wrong source or target row, a target without exactly one printing link, a different
  finish (incl. onto 'Unknown'), a pooled / reserved / sold / test Shopify link, an eBay or Whatnot link,
  a pooled member, a sold or reserved copy;
* the Python report and apply (duplicate_row_repoint.load_assessments / apply_codes) read this schema
  and agree with the function's fingerprint; a copy whose listing would change is never sent.
"""
import asyncio
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "backend"))
from migration_statements import apply_like_the_gate  # noqa: E402
from app import duplicate_row_repoint as d  # noqa: E402

MIGRATION = ROOT / "database/migrations/20261215140000_repoint_duplicate_row_stock.sql"
HISTORY = ROOT / "database/migrations/20261215160000_repointed_copies_history.sql"
ADMIN = "00000000-0000-0000-0000-0000000000a1"
SELLER = "00000000-0000-0000-0000-0000000000b2"
OWNER = "10000000-0000-0000-0000-000000000001"
LOCATION = "20000000-0000-0000-0000-000000000001"

SCHEMA = f"""
create extension if not exists pgcrypto;
create schema tcg;
create role tcg_api nologin nobypassrls; create role anon; create role authenticated; create role service_role;
create function tcg.current_user_id() returns uuid language sql stable
  as $$select nullif(current_setting('tcg.user_id',true),'')::uuid$$;
create function tcg.current_access_role() returns text language sql stable
  as $$select case tcg.current_user_id() when '{ADMIN}'::uuid then 'PLATFORM_ADMIN'
        when '{SELLER}'::uuid then 'OWNER' end$$;
create table tcg.owners(id uuid primary key, owner_type text, active boolean default true);
create table tcg.storage_locations(id uuid primary key, active boolean default true);
create table tcg.catalogue_products(id uuid primary key default gen_random_uuid(), identity_key text unique,
  product_type text, game text, name text, set_name text, card_number text, variant text, rarity text, language text);
create table tcg.provider_catalogue_mappings(id uuid primary key default gen_random_uuid(), catalogue_id uuid not null,
  system_code text not null, source_provider text not null, provider_entity_type text not null, provider_id text not null,
  provider_variant_key text not null default '', provider_language text not null default '', match_status text not null,
  unique(source_provider,provider_entity_type,provider_id,provider_variant_key,provider_language));
create table tcg.reference_sets(provider text, system_code text, language text, set_id text, name text,
  primary key(provider,system_code,language,set_id));
create table tcg.reference_cards(provider text, system_code text, language text, provider_id text, set_id text,
  name text, card_number text, number_key text, primary key(provider,system_code,language,provider_id));
create table tcg.pricing_snapshots(id uuid primary key, inventory_id uuid, catalogue_id uuid);
create table tcg.inventory_items(id uuid primary key, inventory_code text unique, owner_id uuid, catalogue_id uuid,
  status text, sale_intent text, identity_confirmed boolean default false, version int default 1,
  updated_at timestamptz default now(), language text, condition text, grading_company text, grade text,
  certificate_number text, seal_status text, store_price_minor int, latest_pricing_snapshot_id uuid,
  condition_review_status text default 'NOT_REVIEWED', storage_location_id uuid, currency text default 'GBP');
create function tcg.invalidate_identity_on_catalogue_change() returns trigger language plpgsql as $$
begin if new.catalogue_id is distinct from old.catalogue_id then new.identity_confirmed := false; end if; return new; end $$;
create trigger inventory_identity_invalidation before update of catalogue_id on tcg.inventory_items
  for each row execute function tcg.invalidate_identity_on_catalogue_change();
create table tcg.media_assets(id uuid primary key default gen_random_uuid(), owner_id uuid, catalogue_id uuid,
  inventory_id uuid, scope text, media_kind text default 'IMAGE', side text default 'FRONT', source_type text,
  source_provider text, rights_tier text, approval_status text, rights_status text, shopify_file_status text,
  shopify_file_gid text, shopify_cdn_url text, media_language text, media_variant text, capture_context text,
  permission_evidence_url text, rights_basis text, public_source_url text, source_reference text,
  provider_asset_id text, source_status text default 'ACTIVE', revoked_at timestamptz,
  created_at timestamptz default now());
create table tcg.shopify_inventory_links(id uuid primary key default gen_random_uuid(), inventory_id uuid,
  listing_key text, sync_state text, shopify_product_gid text, test_mode boolean default false,
  synced_price_minor int, sold_at timestamptz, reserved_order_reference text, reserved_line_reference text);
create table tcg.ebay_inventory_links(inventory_id uuid, state text, sold_at timestamptz);
create table tcg.whatnot_inventory_links(inventory_id uuid, state text, sold_at timestamptz);
create table tcg.listing_inventory_members(inventory_id uuid, state text);
create table tcg.audit_events(id bigserial primary key, occurred_at timestamptz default now(), actor text not null,
  request_id text, action text not null, entity_type text not null, entity_id uuid not null,
  old_values jsonb, new_values jsonb);
create table tcg.identity_verification_events(id uuid primary key default gen_random_uuid(), owner_id uuid not null,
  inventory_id uuid not null, catalogue_id uuid not null, event_type text not null, actor_user_id uuid not null,
  verification_method text not null, inventory_version integer not null, catalogue_snapshot jsonb not null,
  physical_snapshot jsonb not null, notes text not null default '',
  constraint identity_verification_events_verification_method_check check (verification_method in
   ('PHYSICAL_REVIEW','IMPORT_EXACT','IMPORT_DEFAULT_LANGUAGE','PROVIDER_EXACT','CORRECTION','SYSTEM_INVALIDATION')));
grant usage on schema tcg to tcg_api;
grant select on all tables in schema tcg to tcg_api;
insert into tcg.owners values('{OWNER}','FOUNDER',true);
insert into tcg.storage_locations values('{LOCATION}',true);
"""

FIELDS = "product_type,game,name,set_name,card_number,variant,rarity,language"
APPLY = d.APPLY_SQL


async def as_user(db, user):
    await db.execute("select set_config('tcg.user_id',$1,false)", user)


async def refused(db, args, code, text=None):
    try:
        async with db.transaction():
            await db.fetchval(APPLY, *args)
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate == code, (exc.sqlstate, str(exc))
        if text:
            assert text in str(exc), str(exc)
        return
    raise AssertionError(f"not refused: {args[0]}")


async def row(db, cid):
    return dict(await db.fetchrow(f"select id,{FIELDS} from tcg.catalogue_products where id=$1", cid))


async def make_row(db, name, set_name, variant, *, rarity="Rare", language="English", link=None,
                   game="One Piece", number="OP10-111", system="ONE_PIECE_CARD_GAME", provider="Punk Records"):
    cid = await db.fetchval(
        "insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name,card_number,variant,rarity,language)"
        " values($1,'CARD',$7,$2,$3,$8,$4,$5,$6) returning id",
        str(uuid4()), name, set_name, variant, rarity, language, game, number)
    if link:
        await db.execute("insert into tcg.provider_catalogue_mappings(catalogue_id,system_code,source_provider,"
                         "provider_entity_type,provider_id,provider_language,match_status)"
                         " values($1,$4,$5,'CARD_PRINTING',$2,$3,'VERIFIED')",
                         cid, link, language, system, provider)
    return cid


async def make_copy(db, code, cid, *, status="APPROVED", confirmed=True, link="PUBLISHED", **link_extra):
    iid = uuid4()
    snap = uuid4()
    await db.execute("insert into tcg.pricing_snapshots values($1,$2,$3)", snap, iid, cid)
    await db.execute("insert into tcg.inventory_items(id,inventory_code,owner_id,catalogue_id,status,sale_intent,"
                     "identity_confirmed,version,language,condition,store_price_minor,latest_pricing_snapshot_id,"
                     "storage_location_id) values($1,$2,$3,$4,$5,'FOR_SALE',$6,3,'English','Near Mint',800,$7,$8)",
                     iid, code, OWNER, cid, status, confirmed, snap, LOCATION)
    if link:
        await db.execute("insert into tcg.shopify_inventory_links(inventory_id,listing_key,sync_state,"
                         "shopify_product_gid,synced_price_minor,test_mode,sold_at,reserved_order_reference)"
                         " values($1,$2,$3,'gid://shopify/Product/1',800,$4,$5,$6)",
                         iid, link_extra.get("listing_key", f"inventory:{iid}"), link,
                         link_extra.get("test_mode", False), link_extra.get("sold_at"),
                         link_extra.get("reserved"))
    return iid


async def expected(db, src, dst):
    media = [dict(r) for r in await db.fetch(d.MEDIA_SQL, [], [src, dst])]
    media = [{k: (str(v) if k.endswith("id") and v is not None else v) for k, v in m.items()} for m in media]
    return d.expected_fingerprint({k: (str(v) if k == "id" else v) for k, v in (await row(db, src)).items()},
                                  {k: (str(v) if k == "id" else v) for k, v in (await row(db, dst)).items()},
                                  media)


async def args_for(db, iid, src, dst, version=3):
    return (iid, version, src, dst, json.dumps(await expected(db, src, dst)), json.dumps({"rule": d.RULE}))


async def snapshot(db, iid):
    return dict(await db.fetchrow(
        "select i.catalogue_id,i.identity_confirmed,i.version,i.store_price_minor,i.latest_pricing_snapshot_id,"
        "l.sync_state,l.listing_key,l.shopify_product_gid,l.synced_price_minor"
        " from tcg.inventory_items i left join tcg.shopify_inventory_links l on l.inventory_id=i.id where i.id=$1", iid))


async def main():
    dsn = os.environ["DUPLICATE_ROW_REPOINT_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"localhost", "127.0.0.1"} and url.path == "/duplicate_row_repoint_test"
    db = await asyncpg.connect(dsn)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute(SCHEMA)
        await apply_like_the_gate(db, MIGRATION.read_text(encoding="utf-8"))
        await apply_like_the_gate(db, HISTORY.read_text(encoding="utf-8"))
        # Production: tcg_api has no SELECT on tcg.audit_events (live 42501, 15 Dec 2026).
        await db.execute("revoke select on tcg.audit_events from tcg_api")
        fn = "tcg.repoint_copy_to_linked_row(uuid,integer,uuid,uuid,jsonb,jsonb)"
        assert await db.fetchval("select has_function_privilege('tcg_api',$1,'EXECUTE')", fn)
        for role in ("anon", "authenticated", "service_role"):
            assert not await db.fetchval("select has_function_privilege($1,$2,'EXECUTE')", role, fn), role
        assert await db.fetchval("select prosecdef from pg_proc where proname='repoint_copy_to_linked_row'")

        # The duplicate row and the linked row read the same, so a Shopify rebuild would be identical.
        dup = await make_row(db, "Monkey.D.Luffy", "Royal Blood", "Foil")
        linked = await make_row(db, "Monkey.D.Luffy", "Royal Blood", "Foil", link="OP10-111_p1")
        other = await make_row(db, "Monkey.D.Luffy", "Royal Blood", "Foil", link="OP10-111")
        unknown = await make_row(db, "Monkey.D.Luffy", "Royal Blood", "Unknown", link="OP10-111_p2")
        copy = await make_copy(db, "INV-A", dup)
        before = await snapshot(db, copy)

        # A seller is refused; nothing changes.
        await as_user(db, SELLER)
        await refused(db, await args_for(db, copy, dup, linked), "42501")
        await as_user(db, ADMIN)
        # Stale version, stale expectation, wrong rows.
        await refused(db, await args_for(db, copy, dup, linked, version=2), "40001", "STALE:INVENTORY_CHANGED")
        stale = list(await args_for(db, copy, dup, linked))
        stale[4] = json.dumps({**json.loads(stale[4]), "to": {**json.loads(stale[4])["to"], "name": "x"}})
        await refused(db, stale, "40001", "STALE:CATALOGUE_ROWS")
        await refused(db, await args_for(db, copy, linked, other), "23514", "COPY_NOT_ON_DUPLICATE_ROW")
        await refused(db, await args_for(db, copy, dup, dup), "22023")
        await refused(db, await args_for(db, copy, dup, unknown), "23514", "FINISH_DIFFERS")
        plain = await make_row(db, "Monkey.D.Luffy", "Royal Blood", "Foil")
        await refused(db, await args_for(db, copy, dup, plain), "23514", "TARGET_NOT_LINKED_TO_ONE_PRINTING")
        assert await snapshot(db, copy) == before
        assert not await db.fetchval("select count(*) from tcg.audit_events")

        # Happy path.
        done = json.loads(await db.fetchval(APPLY, *await args_for(db, copy, dup, linked)))
        assert done["status"] == "REPOINTED" and done["identity_confirmed"] is True, done
        after = await snapshot(db, copy)
        assert after["catalogue_id"] == linked and after["identity_confirmed"] is True and after["version"] == 4
        for key in ("store_price_minor", "latest_pricing_snapshot_id", "sync_state", "listing_key",
                    "shopify_product_gid", "synced_price_minor"):
            assert after[key] == before[key], key
        event = await db.fetchrow("select * from tcg.identity_verification_events where inventory_id=$1", copy)
        assert event["verification_method"] == "SAME_PRINTING_REPOINT" and event["event_type"] == "CONFIRMED"
        assert event["catalogue_id"] == linked and str(event["actor_user_id"]) == ADMIN
        evidence = json.loads(event["physical_snapshot"])["verification_evidence"]
        assert evidence["basis"] == "SAME_PRINTING_UNIQUE_LIBRARY_LINK"
        assert evidence["printing"] == "Punk Records:English:OP10-111_p1"
        audit = await db.fetchrow("select * from tcg.audit_events where entity_id=$1", copy)
        assert audit["action"] == "INVENTORY_REPOINTED_TO_LINKED_ROW" and audit["actor"] == f"user:{ADMIN}"
        assert json.loads(audit["old_values"])["catalogue_id"] == str(dup)
        assert json.loads(audit["new_values"])["catalogue_id"] == str(linked)

        # Replay: no second move, event or audit row.
        again = json.loads(await db.fetchval(APPLY, *await args_for(db, copy, dup, linked, version=4)))
        assert again["status"] == "ALREADY_REPOINTED", again
        assert await db.fetchval("select count(*) from tcg.audit_events where entity_id=$1", copy) == 1
        assert await db.fetchval("select count(*) from tcg.identity_verification_events where inventory_id=$1", copy) == 1

        # An unconfirmed copy moves and stays unconfirmed; no identity event is invented.
        loose = await make_copy(db, "INV-B", dup, confirmed=False, link=None)
        done = json.loads(await db.fetchval(APPLY, *await args_for(db, loose, dup, linked)))
        assert done["identity_confirmed"] is False
        assert not (await snapshot(db, loose))["identity_confirmed"]
        assert not await db.fetchval("select count(*) from tcg.identity_verification_events where inventory_id=$1", loose)

        # Refused copies.
        cases = {
            "STATUS_SOLD": await make_copy(db, "INV-C", dup, status="SOLD"),
            "STATUS_RESERVED": await make_copy(db, "INV-D", dup, status="RESERVED"),
            "SHOPIFY_LINK_POOLED": await make_copy(db, "INV-E", dup, listing_key="shopify-pool:1"),
            "SHOPIFY_LINK_POOLED_RESERVED": await make_copy(db, "INV-F", dup, reserved="order-1"),
            "SHOPIFY_LINK_POOLED_RESERVED_SOLD": await make_copy(db, "INV-G", dup, link="SOLD"),
            "OR_TEST": await make_copy(db, "INV-H", dup, test_mode=True),
        }
        pooled = await make_copy(db, "INV-I", dup)
        await db.execute("insert into tcg.listing_inventory_members values($1,'ACTIVE')", pooled)
        cases["POOLED_LISTING_MEMBER"] = pooled
        ebay = await make_copy(db, "INV-J", dup)
        await db.execute("insert into tcg.ebay_inventory_links values($1,'PUBLISHED',null)", ebay)
        cases["EBAY_LINK"] = ebay
        whatnot = await make_copy(db, "INV-K", dup)
        await db.execute("insert into tcg.whatnot_inventory_links values($1,'PUBLISHED',null)", whatnot)
        cases["WHATNOT_LINK"] = whatnot
        for text, iid in cases.items():
            state = await snapshot(db, iid)
            await refused(db, await args_for(db, iid, dup, linked), "23514", text)
            assert await snapshot(db, iid) == state, text

        # The Python report/apply on this schema (LIBRARY_SQL included): identical rows move; a Japanese
        # target whose library printing gives the English name, set and printed number moves (owner
        # decision 15 Dec: English titles) and takes the duplicate row's rarity for its 'Unknown' one;
        # a Japanese target without that exact English name is refused before the function is called.
        await db.execute("insert into tcg.reference_sets values('TCGdex','POKEMON_TCG','Japanese','SV5a','クリムゾンヘイズ')")
        await db.execute("insert into tcg.reference_cards values('TCGdex','POKEMON_TCG','Japanese','SV5a-078','SV5a',"
                         "'イーブイ','078/66','078/66')")
        pokemon = {"game": "Pokemon", "system": "POKEMON_TCG", "provider": "TCGdex", "language": "Japanese"}
        jp_dup = await make_row(db, "Eevee", "Crimson Haze", "Holofoil", rarity="Art Rare", number="078/066",
                                **{k: v for k, v in pokemon.items() if k in ("game", "language")})
        jp_linked = await make_row(db, "イーブイ", "クリムゾンヘイズ", "Holofoil", rarity="Unknown", number="078/66",
                                   link="SV5a-078", **pokemon)
        jp_copy = await make_copy(db, "INV-JP", jp_dup)
        no_twin_dup = await make_row(db, "Eevee", "Crimson Haze", "Holofoil", number="078/066",
                                     **{k: v for k, v in pokemon.items() if k in ("game", "language")})
        no_twin = await make_row(db, "イーブイ", "クリムゾンヘイズ", "Holofoil", number="078/66", link="SV5a-999",
                                 **pokemon)
        jp_refused = await make_copy(db, "INV-JP2", no_twin_dup)
        await db.execute("update tcg.inventory_items set language='Japanese' where id=any($1::uuid[])",
                         [jp_copy, jp_refused])
        py_dup = await make_row(db, "Monkey.D.Luffy", "Royal Blood", "Foil")
        py_copy = await make_copy(db, "INV-PY", py_dup)

        async def fake_plan(_connection):
            return [{"catalogue_id": str(py_dup), "reason": d.VERDICT, "linked_rows": [str(linked)]},
                    {"catalogue_id": str(jp_dup), "reason": d.VERDICT, "linked_rows": [str(jp_linked)]},
                    {"catalogue_id": str(no_twin_dup), "reason": d.VERDICT, "linked_rows": [str(no_twin)]}]

        d.load_plan = fake_plan
        report = {r["inventory_code"]: r for r in await d.load_assessments(db)}
        assert report["INV-PY"]["verdict"] == "WOULD_REPOINT", report["INV-PY"]
        assert report["INV-JP"]["verdict"] == "WOULD_REPOINT", report["INV-JP"]
        assert report["INV-JP"]["listing_title_after_move"] == "Eevee 078/066 Holofoil – Crimson Haze – Japanese – Near Mint"
        assert report["INV-JP"]["fills_target_rarity"] == "Art Rare"
        assert "LISTING_WOULD_CHANGE_ON_A_LATER_SHOPIFY_REBUILD" in report["INV-JP2"]["refusals"]
        refused_before = await snapshot(db, jp_refused)
        async with db.transaction():
            result = await d.apply_codes(db, ["INV-PY", "INV-JP", "INV-JP2", "INV-NOPE"])
        verdicts = {r["inventory_code"]: r["verdict"] for r in result["results"]}
        assert verdicts == {"INV-PY": "REPOINTED", "INV-JP": "REPOINTED", "INV-JP2": "REFUSED",
                            "INV-NOPE": "REFUSED"}, verdicts
        assert result["shopify_called"] is False
        assert (await snapshot(db, py_copy))["identity_confirmed"] is True
        assert (await snapshot(db, jp_copy))["identity_confirmed"] is True
        assert (await row(db, jp_linked))["rarity"] == "Art Rare"
        assert json.loads(await db.fetchval("select new_values from tcg.audit_events where entity_id=$1",
                                            jp_copy))["filled_rarity"] == "Art Rare"
        assert await snapshot(db, jp_refused) == refused_before
        async with db.transaction():
            replay = await d.apply_codes(db, ["INV-PY"])
        assert replay["results"][0]["verdict"] == "ALREADY_REPOINTED", replay

        # The report and apply as the app's own role, with production's grants: no 42501, and the
        # history comes from the founder-only function, never from the audit table itself.
        await db.execute("set role tcg_api")
        try:
            # The whole report (only INV-JP2 is still on a duplicate row) and the moved copy by name.
            whole = {r["inventory_code"]: r for r in await d.load_assessments(db)}
            assert set(whole) == {"INV-JP2"} and whole["INV-JP2"]["verdict"] == "REFUSED", whole
            as_app = {r["inventory_code"]: r for r in await d.load_assessments(db, ["INV-PY"])}
            assert as_app["INV-PY"]["verdict"] == "ALREADY_REPOINTED", as_app["INV-PY"]
            async with db.transaction():
                again = await d.apply_codes(db, ["INV-PY"])
            assert again["results"][0]["verdict"] == "ALREADY_REPOINTED", again
            try:
                await db.fetch("select * from tcg.audit_events limit 1")
                raise AssertionError("tcg_api must not read the audit table")
            except asyncpg.InsufficientPrivilegeError:
                pass
            await as_user(db, SELLER)
            try:
                await db.fetch("select * from tcg.repointed_copies($1::uuid[])", [py_copy])
                raise AssertionError("a seller must not read the move history")
            except asyncpg.InsufficientPrivilegeError:
                pass
            await as_user(db, ADMIN)
        finally:
            await db.execute("reset role")
        print("duplicate row repoint postgres: ok")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
