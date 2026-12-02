"""Disposable PostgreSQL contract test; refuses remote or nonempty databases.

Run with ASKING_TEST_DSN=postgresql://...@127.0.0.1:5432/asking_test.
This test makes no provider requests and never connects to production.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
ADMIN = UUID("00000000-0000-0000-0000-000000000001")
SECOND_ADMIN = UUID("00000000-0000-0000-0000-000000000003")
OWNER = UUID("00000000-0000-0000-0000-000000000002")
FIELDS = (
    "provider", "system_code", "language", "provider_id", "snapshot_id",
    "reference_identity", "estimate_minor", "estimate_high_minor", "currency",
    "listing_count", "seller_count", "observed_at", "checked_at", "expires_at",
    "method_version", "evidence",
)
INSERT_HISTORY = (
    "insert into tcg.reference_asking_history(" + ",".join(FIELDS) + ",run_id,actor_user_id) "
    "values(" + ",".join(f"${i}" for i in range(1, len(FIELDS) + 3)) + ")"
)
UPSERT_CACHE = (
    "insert into tcg.reference_asking_prices(" + ",".join(FIELDS) + ") "
    "select " + ",".join(FIELDS) + " from tcg.reference_asking_history where snapshot_id=$1 "
    "on conflict(provider,system_code,language,provider_id) do update set "
    + ",".join(f"{field}=excluded.{field}" for field in FIELDS[4:])
)


async def codec(db):
    await db.set_type_codec("jsonb", schema="pg_catalog", encoder=json.dumps,
                            decoder=json.loads, format="text")


async def actor(db, who=ADMIN):
    await db.execute("set role tcg_api")
    await db.execute("select set_config('tcg.user_id',$1,false)", str(who))


async def rejected(db, sql, args=(), errors=(asyncpg.PostgresError,), message=None):
    try:
        async with db.transaction():
            await db.execute(sql, *args)
    except errors as exc:
        if message:
            assert message in str(exc), (message, str(exc))
    else:
        raise AssertionError("Unexpectedly accepted invalid database operation")


def evidence(run_id, *, snapshot_id=None, amount=1000, observed=None, **changes):
    observed = observed or datetime.now(timezone.utc) - timedelta(minutes=2)
    values = {
        "provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "English",
        "provider_id": "fixture-001", "snapshot_id": snapshot_id or uuid4(),
        "reference_identity": {"name": "Pineco", "set_id": "fixture", "card_number": "001",
                               "set_name": "Fixture", "finish": "Normal", "rarity": "Common"},
        "estimate_minor": amount, "estimate_high_minor": amount + 200, "currency": "GBP",
        "listing_count": 3, "seller_count": 3, "observed_at": observed,
        "checked_at": observed + timedelta(seconds=1), "expires_at": observed + timedelta(days=3),
        "method_version": "EBAY_UK_RAW_ASK_V1",
        "evidence": {"source": "EBAY_OFFICIAL_BROWSE", "shipping_basis": "ITEM_PLUS_SHIPPING",
                     "shipping_context": "CONFIGURED_SHOP_POSTCODE_BENCHMARK",
                     "condition": "Near Mint", "finish": "Normal", "confidence": "LOW",
                     "physical_valuation_eligible": False},
        "run_id": run_id, "actor_user_id": ADMIN,
    }
    values.update(changes)
    return values


async def history(db, item):
    await db.execute(INSERT_HISTORY, *(item[field] for field in FIELDS),
                     item["run_id"], item["actor_user_id"])


async def assert_security_metadata(db):
    for table in ("reference_asking_runs", "reference_asking_history", "reference_asking_prices"):
        assert await db.fetchval("select relrowsecurity and relforcerowsecurity from pg_class where oid=$1::regclass",
                                 "tcg." + table)
        for role in ("anon", "authenticated", "service_role"):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert not await db.fetchval("select has_table_privilege($1,$2,$3)", role, "tcg." + table, privilege)
    assert not await db.fetchval("select has_table_privilege('tcg_api','tcg.audit_events','INSERT')")
    for function in ("tcg.guard_reference_asking_run()", "tcg.reserve_reference_asking_request(uuid)"):
        assert not await db.fetchval("select prosecdef from pg_proc where oid=$1::regprocedure", function)
        for role in ("anon", "authenticated", "tcg_api"):
            allowed = role == "tcg_api" and "reserve_reference_asking_request" in function
            assert await db.fetchval("select has_function_privilege($1,$2,'EXECUTE')", role, function) == allowed


async def race_last_reservation(dsn, first_run, second_run):
    left, right = await asyncpg.connect(dsn), await asyncpg.connect(dsn)
    try:
        await actor(left)
        await actor(right)
        attempts = await asyncio.gather(
            left.fetchval("select tcg.reserve_reference_asking_request($1)", first_run),
            right.fetchval("select tcg.reserve_reference_asking_request($1)", second_run),
            return_exceptions=True,
        )
        assert sum(isinstance(value, int) for value in attempts) == 1, attempts
        assert any("ASKING_DAILY_REQUEST_BUDGET_EXHAUSTED" in str(value) for value in attempts), attempts
    finally:
        await left.close()
        await right.close()


async def assert_acquisition_scope_query(db):
    """Execute production candidate SQL with typed exact targets in PostgreSQL."""
    from app.reference_asking_backfill import CANDIDATES_SQL, CURRENT_SQL, acquisition_scope
    from app.reference_asking_display import matching_reference_evidence
    transaction = db.transaction()
    await transaction.start()
    try:
        await db.execute("""
          alter table tcg.reference_cards add column evidence jsonb not null default '{}';
          create table tcg.reference_market_prices(provider text,system_code text,language text,
            provider_id text,market_value_minor bigint,pricing_updated_at timestamptz,quotes jsonb);
          create table tcg.reference_catalogue_prices (like tcg.reference_market_prices);
          grant select on tcg.reference_market_prices,tcg.reference_catalogue_prices to tcg_api;
          insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,finish,rarity) values
            ('TCGdex','POKEMON_TCG','English','scope-priced','fixture','Pineco','002','Normal','Common'),
            ('TCGdex','POKEMON_TCG','English','scope-missing','fixture','Pineco','003','Normal','Common'),
            ('TCGdex','POKEMON_TCG','English','scope-asking','fixture','Pineco','004','Normal','Common');
          insert into tcg.reference_market_prices values
            ('TCGdex','POKEMON_TCG','English','scope-priced',1200,now(),'[]'::jsonb);
        """)
        await actor(db)
        run_id = await db.fetchval("insert into tcg.reference_asking_runs(actor_user_id) values($1) returning id", ADMIN)
        await db.fetchval("select tcg.reserve_reference_asking_request($1)", run_id)
        item = evidence(run_id, provider_id="scope-asking")
        item["reference_identity"]["card_number"] = "004"
        item["evidence"].update(matching_reference_evidence=matching_reference_evidence({}), reference_group_count=1)
        await history(db, item)
        await db.execute(UPSERT_CACHE, item["snapshot_id"])
        keys = [["TCGdex", "POKEMON_TCG", "English", "scope-" + suffix]
                for suffix in ("priced", "missing", "asking")]
        async def candidates(include_priced, targets=keys, cursor=None, language=None):
            scope = acquisition_scope(include_priced=include_priced, reference_keys=targets)
            return await db.fetch(CANDIDATES_SQL, *(cursor or ["", "", "", ""]), 25,
                                  None, language, scope.get("include_priced", False), scope.get("reference_keys"))
        default = await candidates(False)
        assert [row["provider_id"] for row in default] == ["scope-missing"]
        overlap = await candidates(True)
        assert [row["provider_id"] for row in overlap] == ["scope-missing", "scope-priced"]
        assert overlap[1]["needs_price"] is False and overlap[1]["has_current_asking"] is False
        assert await candidates(True, [["TCGdex", "POKEMON_TCG", "Japanese", "scope-priced"]]) == []
        assert await candidates(True, [["Other provider", "POKEMON_TCG", "English", "scope-priced"]]) == []
        assert await candidates(True, language="Japanese") == []
        after = await candidates(True, cursor=["TCGdex", "POKEMON_TCG", "English", "scope-missing"])
        assert [row["provider_id"] for row in after] == ["scope-priced"]
        # With no named cards the printing groups of every asking set are
        # counted, so the card with a current ask is still recognised.
        unscoped = {row["provider_id"] for row in await candidates(True, targets=None)}
        assert {"scope-missing", "scope-priced"} <= unscoped and "scope-asking" not in unscoped
        # The catalogue page queries run as written in real PostgreSQL: of a
        # page of cards only the one with a still-exact cached ask is returned.
        from app.reference_asking_display import ASKING_DISPLAY_SQL
        from app.uk_eu_reference_display import MODEL_DISPLAY_SQL
        page = [{"key": "k:" + suffix, "provider": "TCGdex", "system_code": "POKEMON_TCG",
                 "language": "English", "provider_id": "scope-" + suffix}
                for suffix in ("priced", "missing", "asking", "absent")]
        shown_at = datetime.now(timezone.utc)
        for sql in (ASKING_DISPLAY_SQL, MODEL_DISPLAY_SQL):
            shown = await db.fetch(sql, page, shown_at)
            assert [(row["key"], row["provider_id"], row["estimate_minor"],
                     row["current_reference_group_count"]) for row in shown] == [
                ("k:asking", "scope-asking", 1000, 1)], sql
            assert shown[0]["current_identity"] == item["reference_identity"]
            assert await db.fetch(sql, page[:2] + page[3:], shown_at) == []
            assert await db.fetch(sql, [], shown_at) == []
            # After the three-day window the same row is no longer current.
            assert await db.fetch(sql, page, shown_at + timedelta(days=4)) == []
        # Catalogue coverage finds the same current ask from the cache first.
        from app.catalogue_coverage import ASKING_CURRENT_CTES
        coverage_asks = ASKING_CURRENT_CTES + " select provider_id from asking_current"
        assert [row["provider_id"] for row in await db.fetch(coverage_asks)] == ["scope-asking"]
        await db.execute("reset role")
        current = await db.fetchrow(CURRENT_SQL, "TCGdex", "POKEMON_TCG", "English", "scope-asking")
        assert current["has_current_asking"] is True and current["needs_price"] is False
        assert current["english_twins"] is None
        # A Japanese One Piece card carries its English printing's name and
        # release, found by the same collector number; English cards carry none.
        await db.execute("""
          insert into tcg.reference_sets values
            ('Punk Records','ONE_PIECE_CARD_GAME','English','op10','BOOSTER PACK -ROYAL BLOOD- [OP-10]'),
            ('Punk Records','ONE_PIECE_CARD_GAME','Japanese','550110','ブースターパック 王族の血統【OP-10】');
          insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,
            card_number,finish,rarity,number_key) values
            ('Punk Records','ONE_PIECE_CARD_GAME','English','OP10-049','op10','Sabo','OP10-049',null,'SR','OP:10:49'),
            ('Punk Records','ONE_PIECE_CARD_GAME','Japanese','OP10-049','550110','サボ','OP10-049',null,'SR','OP:10:49');
        """)
        japanese = await db.fetchrow(CURRENT_SQL, "Punk Records", "ONE_PIECE_CARD_GAME", "Japanese", "OP10-049")
        assert japanese["english_twins"] == [{"name": "Sabo", "set_name": "BOOSTER PACK -ROYAL BLOOD- [OP-10]"}]
        english = await db.fetchrow(CURRENT_SQL, "Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP10-049")
        assert english["english_twins"] is None
        # A second printing with the same number that is NOT on the requested
        # page still counts: the group is taken over the whole set, so the
        # cached ask (recorded for a group of one) stops being shown.
        await db.execute("""insert into tcg.reference_cards(provider,system_code,language,provider_id,
            set_id,name,card_number,finish,rarity) values
            ('TCGdex','POKEMON_TCG','English','scope-twin','fixture','Pineco','04','Holo','Common')""")
        await actor(db)
        for sql in (ASKING_DISPLAY_SQL, MODEL_DISPLAY_SQL):
            assert await db.fetch(sql, page, shown_at) == [], sql
        assert await db.fetch(coverage_asks) == []
        # The price run counts the same whole-set group, named card or not, so
        # the stale ask no longer holds the card back.
        assert "scope-asking" in [row["provider_id"] for row in await candidates(True)]
        assert "scope-asking" in {row["provider_id"] for row in await candidates(True, targets=None)}
        await db.execute("reset role")
        recheck = await db.fetchrow(CURRENT_SQL, "TCGdex", "POKEMON_TCG", "English", "scope-asking")
        assert recheck["has_current_asking"] is False and recheck["needs_price"] is True
    finally:
        await transaction.rollback()


async def main():
    dsn = os.environ["ASKING_TEST_DSN"]
    target = urlsplit(dsn)
    assert target.hostname in {"127.0.0.1", "localhost"} and target.path == "/asking_test", \
        "Only a disposable local asking_test database is allowed"
    db = await asyncpg.connect(dsn)
    await codec(db)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')"), \
            "Refusing to alter a nonempty application database"
        await db.execute("""
          create schema tcg;
          do $$ declare r text; begin
            foreach r in array array['tcg_api','anon','authenticated','service_role'] loop
              if not exists(select 1 from pg_roles where rolname=r) then
                execute format('create role %I nologin nobypassrls',r);
              end if;
            end loop;
          end $$;
          create function tcg.current_user_id() returns uuid language sql stable as
            $$select nullif(current_setting('tcg.user_id',true),'')::uuid$$;
          create function tcg.is_platform_admin() returns boolean language sql stable as
            $$select tcg.current_user_id() in
                ('00000000-0000-0000-0000-000000000001'::uuid,
                 '00000000-0000-0000-0000-000000000003'::uuid)$$;
          create table tcg.reference_sets(provider text,system_code text,language text,set_id text,name text,
            primary key(provider,system_code,language,set_id));
          create table tcg.reference_cards(provider text,system_code text,language text,provider_id text,
            set_id text,name text,card_number text,finish text,rarity text,number_key text,
            primary key(provider,system_code,language,provider_id));
          create table tcg.audit_events(id bigint generated always as identity primary key,
            occurred_at timestamptz not null default clock_timestamp(),actor text not null,
            request_id text,action text not null,entity_type text not null,entity_id uuid not null,
            old_values jsonb,new_values jsonb);
          insert into tcg.reference_sets values('TCGdex','POKEMON_TCG','English','fixture','Fixture');
          insert into tcg.reference_cards values
            ('TCGdex','POKEMON_TCG','English','fixture-001','fixture','Pineco','001','Normal','Common');
          grant usage on schema tcg to tcg_api;
          grant select on tcg.reference_cards,tcg.reference_sets to tcg_api;
        """)
        migrations = sorted((ROOT / "database/migrations").glob("*_reference_asking_prices.sql"))
        assert len(migrations) <= 1, "Ambiguous asking-price migration"
        sql_path = migrations[0] if migrations else ROOT / "database/proposals/reference_asking_prices.sql"
        await db.execute(sql_path.read_text(encoding="utf-8"))

        await assert_security_metadata(db)

        await assert_acquisition_scope_query(db)

        await actor(db)
        run_id = await db.fetchval("insert into tcg.reference_asking_runs(actor_user_id) values($1) returning id", ADMIN)
        assert await db.fetchval("select tcg.reserve_reference_asking_request($1)", run_id) == 1
        other = await asyncpg.connect(dsn)
        try:
            await actor(other)
            assert await other.fetchval("select requests from tcg.reference_asking_runs where id=$1", run_id) == 1, \
                "Reservation was not durably committed before provider I/O"
        finally:
            await other.close()

        # Callers outside the collector (book listings, market adapter, probes)
        # charge one call as one finished run row of their own kind, in one
        # transaction. Rolled back here so the budget counts below are unchanged.
        from app.ebay_call_ledger import BOOK_JOB, CLOSE_SQL, OPEN_SQL, RESERVE_SQL, USED_TODAY_SQL
        from app.reference_asking_schedule import STATE_SQL
        side_call = db.transaction()
        await side_call.start()
        side = uuid4()
        await db.execute(OPEN_SQL, side, ADMIN, {"version": 1, "job": BOOK_JOB, "requests": 1})
        assert await db.fetchval(RESERVE_SQL, side) == 1
        await db.execute(CLOSE_SQL, side)
        closed = await db.fetchrow(
            "select status,requests,finished_at,report->>'job' as job from tcg.reference_asking_runs where id=$1", side)
        assert (closed["status"], closed["requests"], closed["job"]) == ("COMPLETE", 1, BOOK_JOB)
        assert closed["finished_at"] is not None
        assert await db.fetchval(USED_TODAY_SQL) == 2
        await rejected(db, RESERVE_SQL, (side,), errors=(asyncpg.InsufficientPrivilegeError,))
        # The scheduler's pacing figures count only its own runs that made calls.
        paced = uuid4()
        keys = [["TCGdex", "POKEMON_TCG", "English", "fixture-001"], ["TCGdex", "POKEMON_TCG", "English", "x"]]
        await db.execute(OPEN_SQL, paced, ADMIN, {"scope": {"reference_keys": keys}})
        await db.execute(OPEN_SQL, uuid4(), ADMIN, {"scope": {"reference_keys": keys}})
        assert await db.fetchval(RESERVE_SQL, paced) == 1
        state = await db.fetchrow(STATE_SQL, ADMIN)
        assert (state["used_today"], state["paced_requests"], state["paced_targets"]) == (3, 1, 2)
        assert state["last_started"] is not None
        await side_call.rollback()
        assert await db.fetchval(USED_TODAY_SQL) == 1

        first = evidence(run_id)
        async with db.transaction():
            await history(db, first)
            await db.execute(UPSERT_CACHE, first["snapshot_id"])
        assert await db.fetchval("select estimate_minor from tcg.reference_asking_prices") == 1000
        await db.execute("reset role")
        audit = await db.fetchrow("select actor,entity_id,new_values from tcg.audit_events")
        assert audit["actor"] == str(ADMIN) and audit["entity_id"] == first["snapshot_id"]
        assert audit["new_values"]["estimate_minor"] == 1000
        await actor(db)

        # Earlier committed history cannot justify a later cache-only change.
        orphan = evidence(run_id)
        await history(db, orphan)
        await rejected(db, UPSERT_CACHE, (orphan["snapshot_id"],),
                       message="ASKING_PRICE_REQUIRES_MATCHING_TRANSACTION_HISTORY")
        await rejected(db, "update tcg.reference_asking_prices set estimate_minor=999",
                       message="ASKING_PRICE_REQUIRES_MATCHING_TRANSACTION_HISTORY")
        await rejected(db, "delete from tcg.reference_asking_history", errors=(asyncpg.InsufficientPrivilegeError,))
        await rejected(db, "update tcg.reference_asking_history set estimate_minor=999", errors=(asyncpg.InsufficientPrivilegeError,))

        # Even a different platform admin cannot claim another actor's snapshot.
        async with db.transaction():
            cross_actor = evidence(run_id)
            await history(db, cross_actor)
            await actor(db, SECOND_ADMIN)
            await rejected(db, UPSERT_CACHE, (cross_actor["snapshot_id"],),
                           message="ASKING_PRICE_REQUIRES_MATCHING_TRANSACTION_HISTORY")
            await actor(db)
        other_run = await db.fetchval("insert into tcg.reference_asking_runs(actor_user_id) values($1) returning id", ADMIN)
        unreserved = evidence(other_run)
        await rejected(db, INSERT_HISTORY,
                       tuple(unreserved[field] for field in FIELDS) + (other_run, ADMIN),
                       message="ASKING_HISTORY_ACTIVE_ADMIN_RUN_REQUIRED")

        # Invalid sample counts, basis, future/stale timestamps and changed
        # identities fail in the database rather than becoming visible prices.
        invalids = [
            {"listing_count": 2}, {"seller_count": 2}, {"seller_count": 4},
            {"estimate_minor": 0}, {"estimate_high_minor": 999}, {"currency": "USD"},
            {"expires_at": first["observed_at"] + timedelta(days=4)},
            {"expires_at": first["observed_at"]},
            {"observed_at": datetime.now(timezone.utc) + timedelta(hours=1)},
            {"reference_identity": {**first["reference_identity"], "name": "Changed"}},
            {"evidence": {**first["evidence"], "source": "EBAY_SOLD"}},
            {"evidence": {**first["evidence"], "shipping_context": "EXACT_CUSTOMER_QUOTE"}},
            {"evidence": {k: v for k, v in first["evidence"].items() if k != "shipping_context"}},
            {"evidence": {**first["evidence"], "physical_valuation_eligible": True}},
            {"evidence": {k: v for k, v in first["evidence"].items() if k != "confidence"}},
            {"evidence": {**first["evidence"], "unbounded": "x" * 32768}},
        ]
        for changes in invalids:
            item = evidence(run_id, **changes)
            await rejected(db, INSERT_HISTORY, tuple(item[field] for field in FIELDS) + (run_id, ADMIN))

        before_history = await db.fetchval("select count(*) from tcg.reference_asking_history")
        rolled = evidence(run_id, amount=2000, observed=first["observed_at"] + timedelta(seconds=20))
        transaction = db.transaction()
        await transaction.start()
        await history(db, rolled)
        await db.execute(UPSERT_CACHE, rolled["snapshot_id"])
        await transaction.rollback()
        assert await db.fetchval("select count(*) from tcg.reference_asking_history") == before_history
        assert await db.fetchval("select estimate_minor from tcg.reference_asking_prices") == 1000
        await db.execute("reset role")
        assert await db.fetchval("select count(*) from tcg.audit_events") == 1
        await actor(db)

        replacement = evidence(run_id, amount=2000, observed=first["observed_at"] + timedelta(seconds=30))
        async with db.transaction():
            await history(db, replacement)
            await db.execute(UPSERT_CACHE, replacement["snapshot_id"])
        assert await db.fetchval("select estimate_minor from tcg.reference_asking_prices") == 2000
        async with db.transaction():
            mismatched = evidence(run_id, amount=2100, observed=first["observed_at"] + timedelta(seconds=40))
            await history(db, mismatched)
            bad_upsert = UPSERT_CACHE.replace(
                "estimate_minor=excluded.estimate_minor", "estimate_minor=excluded.estimate_minor+1")
            await rejected(db, bad_upsert, (mismatched["snapshot_id"],),
                           message="ASKING_PRICE_REQUIRES_MATCHING_TRANSACTION_HISTORY")
        async with db.transaction():
            older = evidence(run_id, observed=first["observed_at"])
            await history(db, older)
            await rejected(db, UPSERT_CACHE, (older["snapshot_id"],),
                           message="ASKING_PRICE_IDENTITY_OR_FRESHNESS_REGRESSION")

        # Non-admin authenticated backend readers may see labelled estimates;
        # they cannot create runs/history, replace prices or reset request use.
        await actor(db, OWNER)
        assert await db.fetchval("select count(*) from tcg.reference_asking_prices") == 1
        assert await db.fetchval("select count(*) from tcg.reference_asking_runs") == 0
        await rejected(db, "insert into tcg.reference_asking_runs(actor_user_id) values($1)", (OWNER,),
                       errors=(asyncpg.InsufficientPrivilegeError,))
        await rejected(db, "select tcg.reserve_reference_asking_request($1)", (run_id,),
                       errors=(asyncpg.InsufficientPrivilegeError,))
        await db.execute("select set_config('tcg.user_id','',false)")
        assert await db.fetchval("select count(*) from tcg.reference_asking_prices") == 0
        await actor(db)
        await rejected(db, "update tcg.reference_asking_runs set requests=0 where id=$1", (run_id,),
                       message="ASKING_REQUEST_COUNTER_MUST_INCREMENT_BY_ONE")
        await rejected(db, "update tcg.reference_asking_runs set requests=requests+2 where id=$1", (run_id,),
                       message="ASKING_REQUEST_COUNTER_MUST_INCREMENT_BY_ONE")

        # Consume all but one request, then race two connections. Exactly one
        # reservation may commit; starting a fresh run cannot reset the day.
        await db.execute("""do $$ declare n integer; begin for n in 1..498 loop
          perform tcg.reserve_reference_asking_request('%s'::uuid); end loop; end $$""" % run_id)
        assert await db.fetchval("select sum(requests) from tcg.reference_asking_runs") == 499
        await race_last_reservation(dsn, run_id, other_run)
        assert await db.fetchval("select sum(requests) from tcg.reference_asking_runs") == 500
        restarted = await db.fetchval("insert into tcg.reference_asking_runs(actor_user_id) values($1) returning id", ADMIN)
        await rejected(db, "select tcg.reserve_reference_asking_request($1)", (restarted,),
                       message="ASKING_DAILY_REQUEST_BUDGET_EXHAUSTED")
        await db.execute("update tcg.reference_asking_runs set status='COMPLETE',finished_at=clock_timestamp() where id=$1", run_id)
        await rejected(db, "select tcg.reserve_reference_asking_request($1)", (run_id,),
                       errors=(asyncpg.InsufficientPrivilegeError,))
        await rejected(db, "update tcg.reference_asking_runs set status='RUNNING',finished_at=null where id=$1", (run_id,),
                       message="ASKING_RUN_IDENTITY_OR_FINAL_STATE_IMMUTABLE")

        # The additive migration preserves the original day's 500 reservations,
        # history, audits and permissions; it makes another 1,500 available.
        await db.execute("reset role")
        before_runs = await db.fetch("select * from tcg.reference_asking_runs order by id")
        before_history = await db.fetch("select * from tcg.reference_asking_history order by snapshot_id")
        before_audits = await db.fetch("select * from tcg.audit_events order by id")
        budget_migrations = sorted((ROOT / "database/migrations").glob("*_reference_asking_budget_2000.sql"))
        assert len(budget_migrations) == 1, "Expected one additive 2,000-request budget migration"
        await db.execute(budget_migrations[0].read_text(encoding="utf-8"))
        assert await db.fetch("select * from tcg.reference_asking_runs order by id") == before_runs
        assert await db.fetch("select * from tcg.reference_asking_history order by snapshot_id") == before_history
        assert await db.fetch("select * from tcg.audit_events order by id") == before_audits
        constraint = await db.fetchval("""select pg_get_constraintdef(oid) from pg_constraint
          where conrelid='tcg.reference_asking_runs'::regclass
          and conname='reference_asking_runs_requests_check'""")
        assert "requests >= 0" in constraint and "requests <= 2000" in constraint, constraint
        await assert_security_metadata(db)

        await actor(db, OWNER)
        assert await db.fetchval("select count(*) from tcg.reference_asking_runs") == 0
        await rejected(db, "insert into tcg.reference_asking_runs(actor_user_id) values($1)", (OWNER,),
                       errors=(asyncpg.InsufficientPrivilegeError,))
        await rejected(db, "select tcg.reserve_reference_asking_request($1)", (restarted,),
                       errors=(asyncpg.InsufficientPrivilegeError,))
        await actor(db, SECOND_ADMIN)
        await rejected(db, "select tcg.reserve_reference_asking_request($1)", (restarted,),
                       errors=(asyncpg.InsufficientPrivilegeError,))
        await actor(db)
        await rejected(db, "update tcg.reference_asking_runs set requests=requests+2 where id=$1", (restarted,),
                       message="ASKING_REQUEST_COUNTER_MUST_INCREMENT_BY_ONE")
        await rejected(db, "update tcg.reference_asking_runs set status='RUNNING',finished_at=null where id=$1", (run_id,),
                       message="ASKING_RUN_IDENTITY_OR_FINAL_STATE_IMMUTABLE")
        await db.execute("""do $$ declare n integer; begin for n in 1..1499 loop
          perform tcg.reserve_reference_asking_request('%s'::uuid); end loop; end $$""" % restarted)
        assert await db.fetchval("select requests from tcg.reference_asking_runs where id=$1", restarted) == 1499
        assert await db.fetchval("select sum(requests) from tcg.reference_asking_runs") == 1999
        await race_last_reservation(dsn, restarted, other_run)
        assert await db.fetchval("select sum(requests) from tcg.reference_asking_runs") == 2000
        exhausted_run = await db.fetchval("insert into tcg.reference_asking_runs(actor_user_id) values($1) returning id", ADMIN)
        await rejected(db, "select tcg.reserve_reference_asking_request($1)", (exhausted_run,),
                       message="ASKING_DAILY_REQUEST_BUDGET_EXHAUSTED")
        assert await db.fetchval("select sum(requests) from tcg.reference_asking_runs") == 2000

        # The 4,500 migration (eBay's 5,000 less 500 headroom, 28 Nov 2026)
        # keeps today's 2,000 reservations, history, audits and permissions
        # and makes another 2,500 available under the same guards.
        await db.execute("reset role")
        before_runs = await db.fetch("select * from tcg.reference_asking_runs order by id")
        before_history = await db.fetch("select * from tcg.reference_asking_history order by snapshot_id")
        before_audits = await db.fetch("select * from tcg.audit_events order by id")
        raised = sorted((ROOT / "database/migrations").glob("*_reference_asking_budget_4500.sql"))
        assert len(raised) == 1, "Expected one additive 4,500-request budget migration"
        await db.execute(raised[0].read_text(encoding="utf-8"))
        assert await db.fetch("select * from tcg.reference_asking_runs order by id") == before_runs
        assert await db.fetch("select * from tcg.reference_asking_history order by snapshot_id") == before_history
        assert await db.fetch("select * from tcg.audit_events order by id") == before_audits
        constraint = await db.fetchval("""select pg_get_constraintdef(oid) from pg_constraint
          where conrelid='tcg.reference_asking_runs'::regclass
          and conname='reference_asking_runs_requests_check'""")
        assert "requests >= 0" in constraint and "requests <= 4500" in constraint, constraint
        await assert_security_metadata(db)

        await actor(db)
        await rejected(db, "update tcg.reference_asking_runs set requests=requests+2 where id=$1", (exhausted_run,),
                       message="ASKING_REQUEST_COUNTER_MUST_INCREMENT_BY_ONE")
        await db.execute("""do $$ declare n integer; begin for n in 1..2499 loop
          perform tcg.reserve_reference_asking_request('%s'::uuid); end loop; end $$""" % exhausted_run)
        assert await db.fetchval("select requests from tcg.reference_asking_runs where id=$1", exhausted_run) == 2499
        assert await db.fetchval("select sum(requests) from tcg.reference_asking_runs") == 4499
        final_run = await db.fetchval("insert into tcg.reference_asking_runs(actor_user_id) values($1) returning id", ADMIN)
        await race_last_reservation(dsn, exhausted_run, final_run)
        assert await db.fetchval("select sum(requests) from tcg.reference_asking_runs") == 4500
        late_run = await db.fetchval("insert into tcg.reference_asking_runs(actor_user_id) values($1) returning id", ADMIN)
        await rejected(db, "select tcg.reserve_reference_asking_request($1)", (late_run,),
                       message="ASKING_DAILY_REQUEST_BUDGET_EXHAUSTED")
        assert await db.fetchval("select sum(requests) from tcg.reference_asking_runs") == 4500

        # With the day spent, a side caller's reservation is refused by the
        # same trigger, so its eBay call is never made.
        refused = db.transaction()
        await refused.start()
        spent = uuid4()
        await db.execute(OPEN_SQL, spent, ADMIN, {"version": 1, "job": BOOK_JOB, "requests": 1})
        await rejected(db, RESERVE_SQL, (spent,), message="ASKING_DAILY_REQUEST_BUDGET_EXHAUSTED")
        await refused.rollback()
        assert await db.fetchval(USED_TODAY_SQL) == 4500

        # History is append-only even for its database owner, not merely an
        # application-role privilege convention.
        await db.execute("reset role")
        await rejected(db, "update tcg.reference_asking_history set estimate_minor=1",
                       errors=(asyncpg.InsufficientPrivilegeError,), message="ASKING_HISTORY_IS_APPEND_ONLY")
        await rejected(db, "delete from tcg.reference_asking_history",
                       errors=(asyncpg.InsufficientPrivilegeError,), message="ASKING_HISTORY_IS_APPEND_ONLY")
    finally:
        await db.close()
    print("PASS: asking cache/history atomicity, identity/basis guards, audit, RLS, 500-to-2000-to-4500 budget migrations and concurrency")


if __name__ == "__main__":
    asyncio.run(main())

