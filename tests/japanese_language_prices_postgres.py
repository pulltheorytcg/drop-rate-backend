"""Japanese-language figures over mixed guides (japanese_language_prices) on real PostgreSQL.

Synthetic data only. --pglite uses the existing in-memory test transport; a native DSN must be the
disposable localhost/japanese_language_prices_test database. Checks the real guarded write (dry
run, apply, rerun, older run, changed identity, another feed's figure, mixed rows untouched) and
what the catalogue shows under each switch state, through current SQL and the R2 snapshot route,
as the restricted API role with row security on.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import asyncpg

from app import catalogue_browser as browser, catalogue_r2_live as live, japanese_language_prices as jl
from app.db import _init_connection
from catalogue_r2_cache_postgres import ACTOR_A, OWNER_A, PGliteConnection, authorized, seed
from test_japanese_language_prices import Client, Fx, bp, offer, printing

OP, JP = jl.ONE_PIECE, "Japanese"
SET_JP, SET_JP_NAME = "jp-op12", "ブースターパック 師弟の絆【OP-12】"
SET_EN, SET_EN_NAME = "en-op12", "BOOSTER PACK -LEGACY OF THE MASTER- [OP-12]"
# provider id, name, Cardmarket Non-English product, mixed guide pence
CARDS = [("OP12-001", "ルフィ", 900001, 30),     # Japanese offers from 3 sellers: priced
         ("OP12-002", "ゾロ", 900003, 40),       # 2 Japanese sellers: no Japanese figure
         ("OP12-003", "ナミ", 900005, 50)]       # another feed's (expired) figure in the catalogue table
ROUTES = {"SQL": {}, "SNAPSHOT": {}, "INDEX": {
    "TCG_R2_LIVE_CATALOGUE_NAVIGATION_ENABLED": "true", "TCG_R2_LIVE_CATALOGUE_EXTENDED_BROWSE_ENABLED": "true"}}
SWITCH_STATES = {"off": {}, "withdraw_only": {jl.WITHDRAW_SETTING: "true"},
                 "apply": {jl.APPLY_SETTING: "true"},
                 "apply_withdraw": {jl.APPLY_SETTING: "true", jl.WITHDRAW_SETTING: "true"}}


def identity(name, number, set_id=SET_JP, set_name=SET_JP_NAME):
    return {"name": name, "set_id": set_id, "card_number": number, "set_name": set_name}


async def install(db):
    await seed(db)
    await db.execute("""create table tcg.reference_sync_runs(id bigserial primary key,source text,status text,
        started_at timestamptz default now(),finished_at timestamptz,sets_loaded int,cards_loaded int,report jsonb)""")
    await db.execute("""insert into tcg.reference_sets(provider,system_code,language,set_id,name,release_date)
      values('Punk Records',$1,'Japanese',$2,$3,current_date-60),('Punk Records',$1,'English',$4,$5,current_date-60)""",
                     OP, SET_JP, SET_JP_NAME, SET_EN, SET_EN_NAME)
    for number, name, product, pence in CARDS:
        await db.execute("""insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,rarity)
          values('Punk Records',$1,'Japanese',$2,$3,$4,$2,'Rare')""", OP, number, SET_JP, name)
        quote = {"source": "CARDMARKET_BULK_SINGLES", "product_id": str(product), "source_field": "trend",
                 "price_gbp_minor": pence, "valuation_role": "MIXED_NON_ENGLISH_REFERENCE",
                 "reference_language": "Japanese", "physical_valuation_eligible": False,
                 "reference_printing_id": number, "reference_identity": identity(name, number)}
        await db.execute("""insert into tcg.reference_market_prices(provider,system_code,language,provider_id,
          market_value_minor,market_value_high_minor,pricing_updated_at,checked_at,expires_at,quotes)
          values('Punk Records',$1,'Japanese',$2,$3,$3,now()-interval '1 hour',now(),now()+interval '2 days',$4::jsonb)""",
                         OP, number, pence, json.dumps([quote], ensure_ascii=False))
    await db.execute("""insert into tcg.reference_catalogue_prices(provider,system_code,language,provider_id,
      market_value_minor,market_value_high_minor,pricing_updated_at,checked_at,expires_at,quotes)
      values('Punk Records',$1,'Japanese','OP12-003',45,45,now()-interval '40 days',now()-interval '40 days',
      now()-interval '30 days',$2::jsonb)""", OP, json.dumps([{"source": "POKEWALLET_CARDMARKET_CATALOGUE",
        "valuation_role": "MIXED_NON_ENGLISH_REFERENCE", "reference_identity": identity("ナミ", "OP12-003")}],
        ensure_ascii=False))
    # An English row with its own guide, and a Japanese Pokemon mixed guide: never touched.
    await db.execute("""insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,rarity)
      values('Punk Records',$1,'English','OP12-001',$2,'Monkey.D.Luffy','OP12-001','Rare')""", OP, SET_EN)
    await db.execute("""insert into tcg.reference_market_prices(provider,system_code,language,provider_id,
      market_value_minor,market_value_high_minor,pricing_updated_at,checked_at,expires_at,quotes)
      values('Punk Records',$1,'English','OP12-001',200,200,now()-interval '1 hour',now(),now()+interval '2 days',$2::jsonb)""",
                     OP, json.dumps([{"source": "CARDMARKET_BULK_SINGLES", "price_gbp_minor": 200,
                                      "valuation_role": "MIXED_LANGUAGE_REFERENCE",
                                      "reference_identity": identity("Monkey.D.Luffy", "OP12-001", SET_EN, SET_EN_NAME)}]))
    await db.execute("""insert into tcg.reference_market_prices(provider,system_code,language,provider_id,
      market_value_minor,market_value_high_minor,pricing_updated_at,checked_at,expires_at,quotes)
      values('TCGdex','POKEMON_TCG','Japanese','fixture-001',70,70,now()-interval '1 hour',now(),now()+interval '2 days',$1::jsonb)""",
                     json.dumps([{"source": "CARDMARKET_BULK_SINGLES", "price_gbp_minor": 70,
                                  "valuation_role": "MIXED_NON_ENGLISH_REFERENCE", "reference_identity":
                                  {"name": "別のカード", "set_id": "cache-fixture", "card_number": "001/100",
                                   "set_name": "Japanese fixture"}}], ensure_ascii=False))


PRINTINGS = {OP: jl.index_printings([printing(number, product) for number, _n, product, _p in CARDS]), jl.FUSION: None}
BLUEPRINTS = {4240: [bp(10 + i, number, [product - 1, product]) for i, (number, _n, product, _p) in enumerate(CARDS)]}
OFFERS = {4240: {10: [offer(10, s, 120 + s) for s in (1, 2, 3)],
                 11: [offer(11, s, 90) for s in (1, 2)],
                 12: [offer(12, s, 150) for s in (1, 2, 3)]}}


async def checks(db):
    await install(db)
    state_m = "select jsonb_agg(to_jsonb(m) order by provider,language,provider_id)::text from tcg.reference_market_prices m"
    state_other = """select jsonb_agg(to_jsonb(b) order by provider_id)::text from tcg.reference_catalogue_prices b
      where coalesce(b.quotes->0->>'source','')<>'CARDTRADER_JAPANESE_ASKING'"""
    mixed_before, other_before = await db.fetchval(state_m), await db.fetchval(state_other)

    class Writer:
        """The connection the pass uses; the PGlite transport has no executemany, so rows go one by one."""
        def __getattr__(self, name):
            return getattr(db, name)

        async def executemany(self, sql, rows):
            if hasattr(db, "executemany"):
                return await db.executemany(sql, rows)
            for row in rows:
                await db.execute(sql, *row)

    @asynccontextmanager
    async def same(*_args):
        yield Writer()

    async def run(at, **options):
        with patch.object(jl, "user_connection", same), patch.object(jl, "require_platform_admin", AsyncMock()), \
                patch.object(jl.asyncio, "sleep", AsyncMock()):
            return await jl.run_pass("pool", "actor", Client(BLUEPRINTS, OFFERS), Fx(), PRINTINGS, now=at, **options)

    async def ours():
        return {r["provider_id"]: (r["market_value_minor"], str(r["checked_at"])) for r in await db.fetch(
            "select provider_id,market_value_minor,checked_at from tcg.reference_catalogue_prices "
            "where quotes->0->>'source'=$1", jl.SOURCE)}

    now = datetime.now(timezone.utc).replace(microsecond=0)
    report = await run(now)
    assert report["dry_run"] and report["mixed_rows"] == 3 and report["candidates"] == 2 and await ours() == {}
    report = await run(now, dry_run=False)
    assert report["writes_applied"] == 1 and set(await ours()) == {"OP12-001"}, report   # OP12-003: refused
    first = await ours()
    assert first["OP12-001"][0] == 122
    later = now + timedelta(minutes=5)
    await run(later, dry_run=False)
    assert (await ours())["OP12-001"] != first["OP12-001"]                    # rerun replaces its own row
    newest = await ours()
    await run(now - timedelta(minutes=5), dry_run=False)                       # an older run arriving late
    assert await ours() == newest
    await db.execute("update tcg.reference_cards set name='ルフィ(訂正)' where language='Japanese' and provider_id='OP12-001'")
    await run(later + timedelta(minutes=5), dry_run=False)                     # changed identity: refused
    assert await ours() == newest
    await db.execute("update tcg.reference_cards set name='ルフィ' where language='Japanese' and provider_id='OP12-001'")
    assert await db.fetchval(state_m) == mixed_before and await db.fetchval(state_other) == other_before
    figure = newest["OP12-001"][0]

    # As the comics test: the indexed shortcut is refused while any verified link exists (synthetic one).
    await db.execute("delete from tcg.provider_catalogue_mappings")
    rows = {relation: json.loads(await db.fetchval(live.chunk_sql(relation), 5000, 0)) for relation in live.RELATIONS}
    snapshot = live.LiveCatalogue(1, "0" * 64, rows, live.SharedReferenceIndex.build(rows))
    expected = {
        "off": {("Japanese", "OP12-001"): 30, ("Japanese", "OP12-002"): 40, ("Japanese", "OP12-003"): 50},
        "withdraw_only": {("Japanese", "OP12-001"): 30, ("Japanese", "OP12-002"): 40, ("Japanese", "OP12-003"): 50},
        "apply": {("Japanese", "OP12-001"): figure, ("Japanese", "OP12-002"): 40, ("Japanese", "OP12-003"): 50},
        "apply_withdraw": {("Japanese", "OP12-001"): figure, ("Japanese", "OP12-002"): None,
                           ("Japanese", "OP12-003"): None},
    }
    checked, served = 0, {route: [] for route in ROUTES}
    for state, flags in SWITCH_STATES.items():
        for route, route_flags in ROUTES.items():
            with patch.dict(os.environ, {**flags, **route_flags}), \
                    patch("app.catalogue_r2_market.read", AsyncMock(return_value=None)), \
                    patch.object(live.log, "info", side_effect=lambda text, *_a, r=route: served[r].append(text.split()[0])), \
                    patch.object(live.log, "warning", side_effect=lambda text, *_a, r=route: served[r].append(text.split()[0])):
                for system in (OP, "POKEMON_TCG"):
                    async with authorized(db, ACTOR_A):
                        query, params = browser.product_query(owner_id=OWNER_A, system_code=system, limit=80)
                        found = [dict(r) for r in await live.fetch(db, query, params,
                                                                   None if route == "SQL" else snapshot)]
                    values = {(r["language"], r["provider_id"]): r["reference_value_minor"] for r in found}
                    sources = {}
                    for r in found:
                        quotes = r["market_quotes"]
                        quotes = json.loads(quotes) if isinstance(quotes, str) else quotes
                        sources[(r["language"], r["provider_id"])] = quotes[0]["source"] if quotes else None
                    values = {k: (None if v is None else int(v)) for k, v in values.items()}
                    if system == OP:
                        for key, value in expected[state].items():
                            assert values[key] == value, (state, route, key, values)
                        assert values[("English", "OP12-001")] == 200, (state, route)
                        assert sources[("Japanese", "OP12-001")] == (
                            jl.SOURCE if state.startswith("apply") else "CARDMARKET_BULK_SINGLES"), (state, route)
                    else:
                        assert values[("Japanese", "fixture-001")] == 70, (state, route)  # Pokemon untouched
                    checked += 1
    assert "CATALOGUE_R2_LIVE_HIT" in served["SNAPSHOT"], served["SNAPSHOT"]
    assert "CATALOGUE_R2_INDEXED_BROWSE_HIT" in served["INDEX"], served["INDEX"]
    for route in ROUTES:
        assert not {"CATALOGUE_R2_LIVE_QUERY_FALLBACK", "CATALOGUE_R2_INDEXED_BROWSE_FALLBACK"} & set(served[route]), served[route]
    assert await db.fetchval(state_m) == mixed_before
    print(f"PASS: guarded write (dry run, apply, rerun, older run, changed identity, another feed) and "
          f"{checked} catalogue reads over 4 switch states x SQL/SNAPSHOT/INDEX as the API role; mixed rows unchanged")


async def main(pglite=False):
    if pglite:
        db = await PGliteConnection.open()
    else:
        parsed = urlsplit(dsn := os.environ["JAPANESE_LANGUAGE_PRICES_TEST_DSN"])
        assert parsed.hostname in ("localhost", "127.0.0.1") and parsed.path == "/japanese_language_prices_test", \
            "Refusing a non-disposable database"
        db = await asyncpg.connect(dsn, server_settings={"statement_timeout": "15000", "TimeZone": "UTC"})
        await _init_connection(db)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"), \
            "Refusing a nonempty database"
        await checks(db)
    finally:
        await db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--pglite", action="store_true")
    asyncio.run(main(parser.parse_args().pglite))
