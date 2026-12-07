"""Backfill of library variants (migration 20261207090000) on real PostgreSQL, after 20261207080000.

* a card holding a provider id in variant gets its certain finish or 'Unknown'; a missing VERIFIED
  '' printing link is inserted; a card with a live channel link keeps its variant;
* exact counts or nothing changes; one audit event;
* afterwards a new scan of the same printing returns the SAME card: no v2 duplicate, because every
  library add path looks up the printing's VERIFIED '' link first.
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
from migration_statements import apply_like_the_gate, statements  # noqa: E402
from library_variant_finish_postgres import ADMIN, MAT, OWNER, SCHEMA, SELLER, as_user  # noqa: E402

FINISH = ROOT / "database/migrations/20261207080000_library_variant_finish.sql"
BACKFILL = ROOT / "database/migrations/20261207090000_library_variant_backfill.sql"
CALL = "select tcg.backfill_library_variants($1,$2,$3,$4)"


async def old_card(db, provider_id, system, game, number, language="English"):
    cid = uuid4()
    await db.execute("insert into tcg.catalogue_products(id,identity_key,product_type,game,name,set_name,card_number,"
                     "variant,rarity,language) values($1,$2,'CARD',$3,'Old',$4,$5,$6,'Unknown',$7)",
                     cid, f"manual:v1:{cid}", game, "Old set", number, provider_id, language)
    await db.execute("insert into tcg.catalogue_product_profiles(catalogue_id,system_code,collectible_type,identity_status)"
                     " values($1,$2,'CARD','NEEDS_REVIEW')", cid, system)
    await db.execute("insert into tcg.inventory_items(id,owner_id,catalogue_id,status,sale_intent) values($1,$2,$3,'APPROVED','KEEP')",
                     uuid4(), OWNER, cid)
    return cid


async def main():
    dsn = os.environ["LIBRARY_VARIANT_TEST_DSN"]
    url = urlsplit(dsn)
    assert url.hostname in {"localhost", "127.0.0.1"} and url.path == "/library_variant_test"
    db = await asyncpg.connect(dsn)
    try:
        if not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"):
            await db.execute(SCHEMA)
            await apply_like_the_gate(db, FINISH.read_text(encoding="utf-8"))
        else:  # the finish test ran first in the same database: start from clean catalogue data
            await db.execute("truncate tcg.inventory_items, tcg.provider_catalogue_mappings, tcg.audit_events, "
                             "tcg.shopify_inventory_links, tcg.ebay_inventory_links, tcg.whatnot_inventory_links, "
                             "tcg.listing_inventory_members")
            await db.execute("delete from tcg.catalogue_product_profiles; delete from tcg.catalogue_products")
        create = next(s for s in statements(BACKFILL.read_text(encoding="utf-8"))
                      if s.lstrip().lower().startswith("create or replace function tcg.backfill_library_variants"))
        await db.execute(create)

        await as_user(db, ADMIN)
        foil = await old_card(db, "OP06-119", "ONE_PIECE_CARD_GAME", "One Piece", "OP06-119")          # certain Foil, no link
        unknown = await old_card(db, "sv02-001", "POKEMON_TCG", "Pokemon", "001/193")                    # Unknown, linked
        await db.execute("insert into tcg.provider_catalogue_mappings(catalogue_id,system_code,source_provider,"
                         "provider_entity_type,provider_id,provider_variant_key,provider_language,match_status,"
                         "verification_basis,verified_at) values($1,'POKEMON_TCG','TCGdex','CARD_PRINTING','sv02-001','',"
                         "'English','VERIFIED','DETERMINISTIC_EXACT',now())", unknown)
        live = await old_card(db, "OP06-050", "ONE_PIECE_CARD_GAME", "One Piece", "OP06-050")            # on Shopify
        await db.execute("insert into tcg.shopify_inventory_links select id from tcg.inventory_items where catalogue_id=$1", live)
        rows_before = await db.fetchval("select count(*) from tcg.catalogue_products")

        # Wrong expectations: refused, nothing changed.
        try:
            await db.fetchval(CALL, 9, 9, 9, 9)
            raise AssertionError("not refused")
        except asyncpg.PostgresError as exc:
            assert exc.sqlstate == "23514", exc.sqlstate
        assert await db.fetchval("select variant from tcg.catalogue_products where id=$1", foil) == "OP06-119"
        assert await db.fetchval("select count(*) from tcg.provider_catalogue_mappings") == 1

        result = await db.fetchval(CALL, 1, 1, 1, 1)
        assert '"finish": 1' in result and '"links": 1' in result and '"excluded": 1' in result, result
        variants = {r["id"]: r["variant"] for r in await db.fetch("select id, variant from tcg.catalogue_products")}
        assert variants[foil] == "Foil" and variants[unknown] == "Unknown" and variants[live] == "OP06-050"
        link = await db.fetchrow("select * from tcg.provider_catalogue_mappings where catalogue_id=$1", foil)
        assert (link["provider_id"], link["provider_variant_key"], link["match_status"]) == ("OP06-119", "", "VERIFIED")
        assert await db.fetchval("select count(*) from tcg.audit_events where action='LIBRARY_VARIANT_BACKFILL'") == 1

        # The duplicate check: a later scan of each backfilled printing returns the same card.
        await as_user(db, SELLER)
        assert await db.fetchval(MAT, "Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP06-119") == foil
        assert await db.fetchval(MAT, "TCGdex", "POKEMON_TCG", "English", "sv02-001") == unknown
        assert await db.fetchval("select count(*) from tcg.catalogue_products") == rows_before, "no v2 duplicate"
        assert not await db.fetchval("select exists(select 1 from tcg.catalogue_products where identity_key like '%:v2:%')")
    finally:
        await db.close()
    print("PASS library variant backfill: exact counts, live card kept, links added, later scans reuse the card")


if __name__ == "__main__":
    asyncio.run(main())
