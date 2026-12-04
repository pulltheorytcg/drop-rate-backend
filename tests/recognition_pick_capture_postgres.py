"""Disposable PostgreSQL test of package 24-B (migration 20261204130000).

The app's own routes and SQL run as ``tcg_api`` (not a superuser, RLS applies)
against the repo's REAL recognition migrations, applied to a minimal base
schema, so every statement is proven against the true table checks, triggers,
policies and grants:

* a pick is saved by the unchanged feedback route: the same pick twice (also
  two at the same moment) is one row; a different pick supersedes; another
  seller's scan is a 404;
* "waiting to be added" is read from the database (pick, leave, come back),
  drops a scan once it has an inventory item, and Discard hides a scan without
  touching its answer (idempotent, audited, own scans only);
* a graded slab gets a scan row and feedback WITHOUT any schema change (checked
  before this package's migration is applied) and stays review-required;
* the founder scoreboard reproduces the brief's reference SQL on a fixture,
  leaves out answers taken from the outside recognition helper, and reports no
  figure about that helper;
* test set v1: only platform admins, only confirmed answers the label policy
  allows with a kept photo, frozen once (a second freeze changes nothing),
  never updated or deleted; the benchmark reads exactly that set.

Run in CI by .github/workflows/recognition-pick-capture.yml.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app import recognition  # noqa: E402
from app import recognition_benchmark_api as bench_api  # noqa: E402
from app import recognition_cardsight as rcs  # noqa: E402
from app import recognition_picks as picks  # noqa: E402
from app import recognition_scoreboard as board  # noqa: E402
from app.db import user_connection  # noqa: E402

MIGRATIONS = ROOT / "database" / "migrations"
DB_NAME = "recognition_pick_capture_test"
# Applied whole, in order.
WHOLE = ["20260927184033_recognition_engine_v1.sql", "20260927205101_recognition_verified_learning.sql"]
# Applied statement by statement: the statements about tables this fixture does
# not carry (reference fingerprints, media, pricing) are skipped; the ones that
# matter here are asserted afterwards.
PARTIAL = ["20260928195408_owner_recognition_access.sql", "20260928201429_owner_batch_scanner.sql"]
LATER = ["20261202233000_recognition_scan_photos.sql", "20261203090000_recognition_label_provenance.sql"]
THIS = "20261204130000_recognition_pick_capture.sql"

POKEMON, ONE_PIECE = "POKEMON_TCG", "ONE_PIECE_CARD_GAME"

BASE = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='postgres') then create role postgres; end if;
end $$;
create role tcg_owner nologin nosuperuser nobypassrls;
create role tcg_api nologin nosuperuser nobypassrls noinherit;
create role anon nologin;
create role authenticated nologin;
create role service_role nologin;
create schema auth;
create table auth.users(id uuid primary key);
grant usage on schema auth to tcg_owner;
grant references on auth.users to tcg_owner;
create schema tcg authorization tcg_owner;
grant usage on schema tcg to tcg_api, anon;
set role tcg_owner;

create table tcg.owners(id uuid primary key, display_name text not null default 'Owner', owner_type text not null,
  active boolean not null default true, founder_slot integer, commission_bps integer not null default 0);
create table tcg.owner_memberships(id uuid primary key default gen_random_uuid(), user_id uuid not null,
  owner_id uuid not null references tcg.owners(id), active boolean not null default true, role text not null,
  created_at timestamptz not null default clock_timestamp());
create table tcg.collectible_systems(code text primary key);
create table tcg.catalogue_products(id uuid primary key, product_type text not null default 'CARD', game text,
  name text, set_name text, card_number text, variant text, rarity text, language text);
create table tcg.catalogue_product_profiles(catalogue_id uuid primary key references tcg.catalogue_products(id),
  system_code text not null references tcg.collectible_systems(code), attributes jsonb not null default '{}'::jsonb);
create table tcg.provider_catalogue_mappings(catalogue_id uuid, source_provider text, provider_entity_type text,
  provider_id text, provider_variant_key text, provider_language text, system_code text, match_status text);
create table tcg.inventory_items(id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references tcg.owners(id), catalogue_id uuid references tcg.catalogue_products(id),
  source_record jsonb not null default '{}'::jsonb, notes text);
create table tcg.media_assets(id uuid primary key default gen_random_uuid(), owner_id uuid, scope text,
  content_sha256 text, source_type text, source_status text, approval_status text, shopify_file_status text,
  shopify_cdn_url text, created_at timestamptz not null default now());

create table tcg.audit_events(
  id bigserial primary key,
  occurred_at timestamptz not null default clock_timestamp(),
  actor text not null, request_id text, action text not null,
  entity_type text not null, entity_id uuid not null, old_values jsonb, new_values jsonb);
revoke all on tcg.audit_events from public;
alter table tcg.audit_events enable row level security;
alter table tcg.audit_events force row level security;
create policy admin_access on tcg.audit_events for all to tcg_owner using (true) with check (true);

create function tcg.current_user_id() returns uuid language sql stable set search_path = pg_catalog as
  $$select nullif(current_setting('tcg.user_id', true), '')::uuid$$;
create function tcg.is_platform_admin() returns boolean language sql stable security definer
  set search_path = pg_catalog as
  $$select exists(select 1 from tcg.owner_memberships m join tcg.owners o on o.id=m.owner_id
                  where m.user_id=tcg.current_user_id() and m.active and m.role='PLATFORM_ADMIN'
                    and o.owner_type='FOUNDER')$$;
create function tcg.current_access_role() returns text language sql stable security definer
  set search_path = pg_catalog as
  $$select m.role from tcg.owner_memberships m
    where m.user_id=tcg.current_user_id() and m.active order by m.created_at limit 1$$;
revoke all on function tcg.current_user_id(), tcg.is_platform_admin(), tcg.current_access_role() from public;
grant execute on function tcg.current_user_id(), tcg.is_platform_admin(), tcg.current_access_role() to tcg_api;

grant select on tcg.owners, tcg.owner_memberships, tcg.collectible_systems, tcg.catalogue_products,
  tcg.catalogue_product_profiles, tcg.provider_catalogue_mappings, tcg.inventory_items, tcg.media_assets to tcg_api;
-- A seller sees only their own account and their own stock, as in production.
alter table tcg.owner_memberships enable row level security;
create policy membership_read on tcg.owner_memberships for select to tcg_api
  using (user_id = tcg.current_user_id() and active);
alter table tcg.owners enable row level security;
create policy owner_read on tcg.owners for select to tcg_api
  using (active and exists (select 1 from tcg.owner_memberships m
                            where m.owner_id = owners.id and m.user_id = tcg.current_user_id() and m.active));
alter table tcg.inventory_items enable row level security;
create policy own_items on tcg.inventory_items for select to tcg_api
  using (owner_id in (select id from tcg.owners));
reset role;
"""

# The brief's reference query, verbatim (also in docs/RECOGNITION_PICK_CAPTURE_20261203.md).
REFERENCE_SQL = """
with fb as (select distinct on (run_id) * from tcg.recognition_feedback order by run_id, created_at desc),
j as (select r.system_code g, (r.ai_observation->'notes')::text ~* 'sleeve|toploader|top loader|holder' sleeved,
  (select min(c.rank) from tcg.recognition_candidates c
     left join tcg.catalogue_product_profiles pr on pr.catalogue_id = fb.selected_catalogue_id
    where c.run_id = r.id and not c.hard_rejected
      and (c.catalogue_id = fb.selected_catalogue_id or c.provider_id = pr.attributes->>'provider_id')) sel_rank,
  (select min(c.rank) from tcg.recognition_candidates c where c.run_id = r.id and not c.hard_rejected) first_rank
  from fb join tcg.recognition_runs r on r.id = fb.run_id where fb.selected_catalogue_id is not null)
select g, sleeved, count(*) answered,
  count(*) filter (where sel_rank = first_rank) first_right,
  count(*) filter (where sel_rank <= first_rank + 2) top_three,
  count(*) filter (where sel_rank is null) not_offered
from j group by g, sleeved order by g, sleeved;
"""

SKIPPABLE = (asyncpg.UndefinedTableError, asyncpg.UndefinedFunctionError, asyncpg.UndefinedObjectError,
             asyncpg.UndefinedColumnError)


def statements(sql: str) -> list[str]:
    """Split a migration into statements (dollar-quoted bodies, quotes and -- comments kept whole)."""
    out, start, index, tag = [], 0, 0, None
    while index < len(sql):
        if tag:
            end = sql.find(tag, index)
            assert end >= 0, "unterminated dollar quote"
            index, tag = end + len(tag), None
            continue
        char = sql[index]
        if sql.startswith("--", index):
            index = sql.find("\n", index) % (len(sql) + 1) or len(sql)
        elif char == "'":
            index = sql.index("'", index + 1) + 1
        elif char == "$":
            end = sql.find("$", index + 1)
            if end > 0 and (sql[index + 1:end] == "" or sql[index + 1:end].replace("_", "").isalnum()):
                tag, index = sql[index:end + 1], end + 1
            else:
                index += 1
        elif char == ";":
            out.append(sql[start:index].strip())
            start = index = index + 1
        else:
            index += 1
    return [text for text in out if text and text.lower() not in ("begin", "commit")]


async def expect_sql_error(coro, *codes: str) -> None:
    try:
        await coro
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate in codes, (exc.sqlstate, str(exc))
        return
    raise AssertionError(f"expected SQLSTATE {codes}")


async def expect_http(coro, status: int) -> str:
    try:
        await coro
    except HTTPException as exc:
        assert exc.status_code == status, (exc.status_code, exc.detail)
        return str(exc.detail)
    raise AssertionError(f"expected HTTP {status}")


def sha(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def photo(label: str) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8" + label.encode()).decode()


async def main() -> None:  # noqa: PLR0915 - one scenario, read top to bottom
    dsn = os.environ["RECOGNITION_PICK_CAPTURE_TEST_DSN"]
    parsed = urlsplit(dsn)
    assert parsed.hostname in ("127.0.0.1", "localhost"), "disposable local database only"
    assert parsed.path == f"/{DB_NAME}", "disposable database name required"
    admin_db = await asyncpg.connect(dsn)
    pool = None
    try:
        assert not await admin_db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await admin_db.execute(BASE)
        # The migrations run as the database owner role "postgres", as through the production gate: their
        # policies are written "to postgres" and their security-definer functions read tables as that role.
        assert await admin_db.fetchval("select current_user") == "postgres"
        for name in WHOLE:
            await admin_db.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
        for name in PARTIAL:
            for statement in statements((MIGRATIONS / name).read_text(encoding="utf-8")):
                try:
                    async with admin_db.transaction():
                        await admin_db.execute(statement)
                except SKIPPABLE:
                    pass
        for name in LATER:
            await admin_db.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
        # The parts of the partially applied migrations this test relies on really are in place.
        assert "CORRECTED_BY_SEARCH" in await admin_db.fetchval(
            "select pg_get_constraintdef(oid) from pg_constraint where conname='recognition_feedback_outcome_check'")
        assert "Search correction must select" in await admin_db.fetchval(
            "select prosrc from pg_proc where proname='validate_recognition_feedback'")
        for table in ("recognition_runs", "recognition_candidates", "recognition_feedback"):
            assert "OWNER" in await admin_db.fetchval(
                "select with_check from pg_policies where schemaname='tcg' and tablename=$1 and policyname='api_insert'",
                table)

        # ------------------------------------------------------------ people and cards
        founder, seller_a, seller_b = uuid4(), uuid4(), uuid4()
        admin, user_a, user_b = uuid4(), uuid4(), uuid4()
        await admin_db.executemany("insert into auth.users values($1)", [(admin,), (user_a,), (user_b,)])
        await admin_db.execute(
            "insert into tcg.owners(id,owner_type,founder_slot) values($1,'FOUNDER',1),($2,'CONSIGNOR',null),"
            "($3,'CONSIGNOR',null)", founder, seller_a, seller_b)
        await admin_db.execute(
            "insert into tcg.owner_memberships(user_id,owner_id,role) values($1,$4,'PLATFORM_ADMIN'),"
            "($2,$5,'OWNER'),($3,$6,'OWNER')", admin, user_a, user_b, founder, seller_a, seller_b)
        await admin_db.execute("insert into tcg.collectible_systems values($1),($2)", POKEMON, ONE_PIECE)
        cards: dict[str, UUID] = {}
        for system, prefix, game in ((POKEMON, "p", "Pokemon"), (ONE_PIECE, "o", "One Piece")):
            for number in range(1, 6):
                key = f"{prefix}{number}"
                cards[key] = uuid4()
                await admin_db.execute(
                    "insert into tcg.catalogue_products(id,game,name,set_name,card_number,language) "
                    "values($1,$2,$3,'Set',$4,'English')", cards[key], game, f"Card {key}", f"{number:03d}")
                await admin_db.execute(
                    "insert into tcg.catalogue_product_profiles values($1,$2,$3::jsonb)", cards[key], system,
                    json.dumps({"provider_id": "OP01-001"} if key == "o5" else {}))
        sealed = uuid4()
        await admin_db.execute("insert into tcg.catalogue_products(id,product_type,name) values($1,'SEALED','Box')",
                               sealed)

        async def seed_run(owner, user, system, *, cands=(), top=None, status="NEEDS_REVIEW", notes=(),
                           number="001", confidence=0.9, evidence=None, created_at=None, label=None) -> UUID:
            run_id = uuid4()
            await admin_db.execute(
                """insert into tcg.recognition_runs(id,owner_id,idempotency_key,source_image_sha256,source_mime_type,
                       source_size_bytes,status,decision,system_code,ai_provider,ai_model,ai_observation,
                       provider_evidence,top_catalogue_id,error_code,error_detail,created_by_user_id,completed_at,
                       created_at)
                   values($1,$2,$3,$4,'image/jpeg',1000,$5,$5,$6,'OpenAI','test',$7::jsonb,$8::jsonb,$9,$10,$10,$11,
                       clock_timestamp(),coalesce($12,clock_timestamp()))""",
                run_id, owner, f"scan-{run_id}", sha(label or str(run_id)), status, system,
                json.dumps({"object_type": "CARD", "card_number": number, "card_number_confidence": confidence,
                            "notes": list(notes)}),
                json.dumps(evidence or {}), cards.get(top) if top else None,
                "TEST" if status == "FAILED" else None, user, created_at)
            for rank, cand in enumerate(cands, start=1):
                rejected = cand.endswith("!")
                key = cand.rstrip("!")
                provider = key.startswith("provider:")
                await admin_db.execute(
                    """insert into tcg.recognition_candidates(run_id,candidate_key,source_kind,system_code,catalogue_id,
                           provider,provider_id,provider_language,rank,score,hard_rejected)
                       values($1,$2,$3,$4,$5,$6,$7,$8,$9,0.5,$10)""",
                    run_id, key, "PROVIDER" if provider else "CATALOGUE", system, None if provider else cards[key],
                    "Library" if provider else None, key.split(":", 1)[1] if provider else None,
                    "English" if provider else None, rank, rejected)
            return run_id

        async def direct_feedback(run_id, owner, user, outcome, card, *, provenance=None, created_at=None,
                                  supersedes=None) -> UUID:
            return await admin_db.fetchval(
                """insert into tcg.recognition_feedback(run_id,owner_id,outcome,selected_catalogue_id,actor_user_id,
                       label_provenance,assist_provider,supersedes_feedback_id,created_at)
                   values($1,$2,$3,$4,$5,$6,$7,$8,coalesce($9,clock_timestamp())) returning id""",
                run_id, owner, outcome, cards[card] if card else None, user, provenance,
                "CARDSIGHT" if provenance and provenance.startswith("CARDSIGHT") else None, supersedes, created_at)

        async def keep_photo(run_id, owner, *, deleted=False) -> None:
            run_sha = await admin_db.fetchval("select source_image_sha256 from tcg.recognition_runs where id=$1",
                                              run_id)
            await admin_db.execute(
                "insert into tcg.recognition_scan_photos(run_id,owner_id,object_key,content_type,size_bytes,sha256) "
                "values($1,$2,$3,'image/jpeg',1000,$4)", run_id, owner, f"drop-rate/scan-photos/{owner}/{run_id}.jpg",
                run_sha)
            if deleted:
                await admin_db.execute(
                    "update tcg.recognition_scan_photos set deleted_at=now(),delete_reason='REJECTED' where run_id=$1",
                    run_id)

        # ------------------------------------------------------------ the app, as tcg_api
        async def as_api(connection) -> None:
            await connection.execute("set role tcg_api")

        pool = await asyncpg.create_pool(dsn, min_size=2, max_size=6, setup=as_api)

        def request():
            return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=pool)),
                                   state=SimpleNamespace(request_id=f"test-{uuid4()}"))

        def who(user_id):
            return SimpleNamespace(user_id=user_id)

        async def run_payload(connection, run_id):  # the review payload reads pricing tables not in this fixture
            return {"run": {"id": str(run_id)}}

        async def no_learning(connection, **_):
            return {"skipped": True, "reason": "NOT_IN_THIS_FIXTURE"}

        recognition._run_payload = run_payload
        recognition.materialize_learning_example = no_learning
        picks.reset_pick_capture_capability()
        rcs.reset_provenance_capability()

        async def pick(user_id, run_id, outcome, card, notes="chosen from scan suggestions"):
            payload = recognition.RecognitionFeedbackRequest(
                outcome=outcome, selected_catalogue_id=cards[card] if card else None, notes=notes)
            return await recognition.record_recognition_feedback(run_id, payload, request(), who(user_id))

        async def waiting(user_id) -> dict:
            return await picks.recognition_waiting(request(), who(user_id))

        async def waiting_ids(user_id) -> set[str]:
            return {item["run_id"] for item in (await waiting(user_id))["items"]}

        async def feedback_rows(run_id):
            return await admin_db.fetch(
                "select * from tcg.recognition_feedback where run_id=$1 order by created_at,id", run_id)

        two = ("p1", "p2")
        r1 = await seed_run(seller_a, user_a, POKEMON, cands=two, top="p1")

        # ============================================================ before this package's migration
        first = await pick(user_a, r1, "CORRECTED_TO_CANDIDATE", "p2")
        assert first["recorded_feedback"]["notes"] == "chosen from scan suggestions"
        assert first["recorded_feedback"]["label_provenance"] == "OUR_MODEL_SUGGESTION"
        before = await waiting(user_a)
        assert before["count"] == 1 and before["can_discard"] is False
        assert before["items"][0]["run_id"] == str(r1) and before["items"][0]["catalogue"]["id"] == str(cards["p2"])
        assert "not available yet" in await expect_http(picks.recognition_discard(r1, request(), who(user_a)), 409)
        assert "20261204130000" in await expect_http(board.recognition_test_set_freeze(
            board.FreezeTestSet(confirm="FREEZE_TEST_SET"), request(), who(admin)), 409)
        assert "20261204130000" in await expect_http(bench_api._load_candidates(request(), who(admin), 200, "v1"), 409)

        # A graded slab gets its scan row and its answer with NO schema change.
        slab_result = {"observation": {"grader": "PSA", "certificate_number": "12345678", "grade": "10",
                                       "card_name": "Card p4", "card_number": "004", "set_name": "Set",
                                       "language": "English", "confidence": 0.9},
                       "provider_result": {"verified": False}, "conflicts": []}
        slab_a = await picks.record_slab_run_safely(pool, user_a, "slab-request-1", image_data_url=photo("slab-a"),
                                                    result=slab_result, model="test-model", timings_ms={"vision": 700})
        assert slab_a, "the slab scan row must be accepted by the existing table checks"
        slab_a = UUID(slab_a)
        slab_row = await admin_db.fetchrow("select * from tcg.recognition_runs where id=$1", slab_a)
        observation = json.loads(slab_row["ai_observation"])
        assert (slab_row["owner_id"], slab_row["status"], slab_row["decision"], slab_row["top_catalogue_id"]) == (
            seller_a, "NEEDS_REVIEW", "NEEDS_REVIEW", None)
        assert observation["object_type"] == "GRADED_CARD" and observation["label"]["grade"] == "10"
        assert observation["certificate_verified"] is False
        assert json.loads(slab_row["risk_flags"]) == ["SLAB_REVIEW_REQUIRED"]
        assert slab_row["source_image_sha256"] == hashlib.sha256(b"\xff\xd8slab-a").hexdigest()
        # The same reading recorded twice (a retried request) is refused by the scan's own key: one row.
        assert await picks.record_slab_run_safely(pool, user_a, "slab-request-1", image_data_url=photo("slab-a"),
                                                  result=slab_result, model="test-model", timings_ms={}) is None
        # An unreadable photo records nothing and breaks nothing.
        assert await picks.record_slab_run_safely(pool, user_a, "slab-request-2", image_data_url="not a photo",
                                                  result=slab_result, model="test-model", timings_ms={}) is None
        assert await admin_db.fetchval(
            "select count(*) from tcg.recognition_runs where ai_observation->>'object_type'='GRADED_CARD'") == 1

        suggestions = [
            {"key": "c:p4", "catalogue_id": str(cards["p4"]), "system_code": POKEMON, "name": "Card p4",
             "card_number": "004", "language": "English"},
            {"key": "c:o1", "catalogue_id": str(cards["o1"]), "system_code": ONE_PIECE, "name": "Other game"},
            {"key": "r:lib-4", "provider": "Library", "provider_id": "lib-4", "system_code": POKEMON,
             "name": "Card p4 (library)", "language": "Japanese"},
            {"key": "r:broken", "system_code": POKEMON, "name": "No id"},
        ]

        async def store(user_id, owner_id, run_id) -> int:
            async with user_connection(pool, user_id, "store-test") as connection:
                return await picks.store_slab_candidates(connection, owner_id=owner_id, run_id=run_id,
                                                         rows=suggestions)

        assert await store(user_b, seller_b, slab_a) == 0, "another seller cannot attach suggestions"
        assert await store(user_b, seller_a, slab_a) == 0, "nor by naming the owner"
        assert await store(user_a, seller_a, slab_a) == 2
        assert await store(user_a, seller_a, slab_a) == 0, "written once"
        assert await store(user_a, seller_a, r1) == 0, "never onto a raw-card scan"
        stored = await admin_db.fetch(
            "select rank,source_kind,catalogue_id,provider_id,signals from tcg.recognition_candidates "
            "where run_id=$1 order by rank", slab_a)
        assert [(row["rank"], row["source_kind"], row["catalogue_id"], row["provider_id"]) for row in stored] == [
            (1, "CATALOGUE", cards["p4"], None), (3, "PROVIDER", None, "lib-4")]
        assert json.loads(stored[0]["signals"]) == {"source": "SLAB_LABEL_SUGGESTION"}
        assert await admin_db.fetchval("select system_code from tcg.recognition_runs where id=$1", slab_a) == POKEMON
        slab_pick = await pick(user_a, slab_a, "CORRECTED_BY_SEARCH", "p4")
        assert slab_pick["recorded_learning_example"]["reason"] == "SLAB_SCAN_NOT_TRAINABLE"
        assert slab_pick["recorded_feedback"]["label_provenance"] == "OUR_SEARCH"
        assert await admin_db.fetchval("select status from tcg.recognition_runs where id=$1", slab_a) == "NEEDS_REVIEW"
        assert str(slab_a) not in await waiting_ids(user_a), "a slab is added from its own review, never from the list"

        # ============================================================ apply this package's migration
        await admin_db.execute((MIGRATIONS / THIS).read_text(encoding="utf-8"))
        picks.reset_pick_capture_capability()
        privileges = await admin_db.fetchrow(
            """select has_table_privilege('tcg_api','tcg.recognition_test_set_runs','select') as s,
                      has_table_privilege('tcg_api','tcg.recognition_test_set_runs','insert') as i,
                      has_table_privilege('tcg_api','tcg.recognition_test_set_runs','update') as u,
                      has_table_privilege('tcg_api','tcg.recognition_test_set_runs','delete') as d,
                      has_table_privilege('tcg_api','tcg.recognition_test_set_runs','truncate') as t,
                      has_table_privilege('anon','tcg.recognition_test_set_runs','select') as anon,
                      has_table_privilege('authenticated','tcg.recognition_test_set_runs','select') as auth""")
        assert dict(privileges) == {"s": True, "i": True, "u": False, "d": False, "t": False, "anon": False,
                                    "auth": False}
        assert await admin_db.fetchval(
            "select relrowsecurity from pg_class where oid='tcg.recognition_test_set_runs'::regclass")
        # Applying it twice must not be possible by accident (the gate applies once); the column add is re-runnable.
        await admin_db.execute("alter table tcg.recognition_runs add column if not exists intake_dismissed_at timestamptz")

        # ------------------------------------------------------------ duplicate, supersede, wrong owner
        again = await pick(user_a, r1, "CORRECTED_TO_CANDIDATE", "p2", notes="chosen from search")
        assert again["feedback_replayed"] is True
        assert again["recorded_feedback"]["id"] == first["recorded_feedback"]["id"]
        assert len(await feedback_rows(r1)) == 1, "the same pick twice is one row"
        changed = await pick(user_a, r1, "CONFIRMED_TOP", "p1")
        rows = await feedback_rows(r1)
        assert [row["outcome"] for row in rows] == ["CORRECTED_TO_CANDIDATE", "CONFIRMED_TOP"]
        assert rows[1]["supersedes_feedback_id"] == rows[0]["id"], "a different pick supersedes the earlier one"
        back = await pick(user_a, r1, "CORRECTED_TO_CANDIDATE", "p2")  # back to the first card: a new current row
        rows = await feedback_rows(r1)
        assert len(rows) == 3 and rows[2]["supersedes_feedback_id"] == rows[1]["id"]
        assert back["recorded_feedback"]["id"] == str(rows[2]["id"]) and "feedback_replayed" not in back
        await pick(user_a, r1, "CONFIRMED_TOP", "p1")
        current = (await feedback_rows(r1))[-1]

        assert await expect_http(pick(user_b, r1, "CONFIRMED_TOP", "p1"), 404) == "Recognition run not found"
        assert await expect_http(picks.recognition_discard(r1, request(), who(user_b)), 404) == "Recognition run not found"
        assert (await waiting(user_b))["count"] == 0
        assert len(await feedback_rows(r1)) == 4, "another seller's attempt wrote nothing"
        # The table itself refuses another seller's row too (the scan is invisible to them), not only the route.
        async with pool.acquire() as raw:
            await raw.execute("select set_config('tcg.user_id',$1,false)", str(user_b))
            await expect_sql_error(raw.execute(
                "insert into tcg.recognition_feedback(run_id,owner_id,outcome,selected_catalogue_id,actor_user_id) "
                "values($1,$2,'CONFIRMED_TOP',$3,$4)", r1, seller_a, cards["p1"], user_b), "23503", "42501")
            await expect_sql_error(raw.execute(
                "insert into tcg.recognition_feedback(run_id,owner_id,outcome,selected_catalogue_id,actor_user_id) "
                "values($1,$2,'CONFIRMED_TOP',$3,$4)", r1, seller_b, cards["p1"], user_b), "23503", "23514", "42501")
            await raw.execute("select set_config('tcg.user_id','',false)")
        # Invalid answers are refused and write nothing.
        await expect_http(pick(user_a, r1, "CORRECTED_TO_CANDIDATE", "p5"), 422)
        await expect_http(pick(user_a, r1, "CONFIRMED_TOP", "p2"), 422)
        await expect_http(pick(user_a, r1, "CORRECTED_BY_SEARCH", None), 422)
        assert len(await feedback_rows(r1)) == 4

        # Two identical picks at the same moment (double tap, two tabs): one row.
        r2 = await seed_run(seller_a, user_a, POKEMON, cands=two, top="p1")
        both = await asyncio.gather(pick(user_a, r2, "CORRECTED_TO_CANDIDATE", "p2"),
                                    pick(user_a, r2, "CORRECTED_TO_CANDIDATE", "p2"))
        assert len(await feedback_rows(r2)) == 1
        assert sorted(bool(result.get("feedback_replayed")) for result in both) == [False, True]

        # ------------------------------------------------------------ pick, leave, come back
        r3 = await seed_run(seller_a, user_a, POKEMON, cands=two, top="p1")
        r4 = await seed_run(seller_a, user_a, POKEMON, cands=two, top="p1")
        r5 = await seed_run(seller_a, user_a, POKEMON, cands=two, top="p1")
        r6 = await seed_run(seller_a, user_a, POKEMON, cands=two, top="p1")
        r7 = await seed_run(seller_a, user_a, POKEMON, cands=two, top="p1")
        await pick(user_a, r3, "CONFIRMED_TOP", "p1")
        gone = await pick(user_a, r4, "REJECTED_ALL", None, notes="none of these: scan removed")
        assert gone["recorded_feedback"]["label_provenance"] == "OUR_REJECTION"
        await direct_feedback(r5, seller_a, user_a, "CONFIRMED_TOP", "p1",
                              created_at=datetime.now(timezone.utc) - timedelta(days=31))
        await pick(user_a, r7, "CONFIRMED_TOP", "p1")
        listed = await waiting(user_a)
        assert {item["run_id"] for item in listed["items"]} == {str(r1), str(r2), str(r3), str(r7)}
        assert listed["can_discard"] is True and listed["count"] == 4
        mine = next(item for item in listed["items"] if item["run_id"] == str(r1))
        assert mine["feedback_id"] == str(current["id"]) and mine["catalogue"]["id"] == str(cards["p1"])
        assert mine["catalogue"]["name"] == "Card p1" and mine["outcome"] == "CONFIRMED_TOP"
        assert str(r6) not in await waiting_ids(user_a), "a scan with no answer is not waiting"

        # "None of these", then the seller finds the card after all: the pick supersedes the rejection.
        assert "no saved choice" in await expect_http(picks.recognition_discard(r4, request(), who(user_a)), 409)
        await pick(user_a, r4, "CORRECTED_TO_CANDIDATE", "p2")
        assert str(r4) in await waiting_ids(user_a)
        assert [row["outcome"] for row in await feedback_rows(r4)] == ["REJECTED_ALL", "CORRECTED_TO_CANDIDATE"]

        # Added to the collection (the intake names the scan): no longer waiting, and cannot be discarded.
        await admin_db.execute(
            "insert into tcg.inventory_items(owner_id,catalogue_id,source_record) values($1,$2,$3::jsonb)",
            seller_a, cards["p2"], json.dumps({"recognition_run_id": str(r2)}))
        assert str(r2) not in await waiting_ids(user_a)
        assert "already in your collection" in await expect_http(
            picks.recognition_discard(r2, request(), who(user_a)), 409)
        # Another seller's stock naming this scan changes nothing for this seller.
        await admin_db.execute(
            "insert into tcg.inventory_items(owner_id,source_record) values($1,$2::jsonb)",
            seller_b, json.dumps({"recognition_run_id": str(r3)}))
        assert str(r3) in await waiting_ids(user_a)

        # ------------------------------------------------------------ discard
        version = await admin_db.fetchval("select version from tcg.recognition_runs where id=$1", r3)
        answers = [dict(row) for row in await feedback_rows(r3)]
        assert await picks.recognition_discard(r3, request(), who(user_a)) == {
            "run_id": str(r3), "discarded": True, "replayed": False}
        assert await picks.recognition_discard(r3, request(), who(user_a)) == {
            "run_id": str(r3), "discarded": True, "replayed": True}
        assert str(r3) not in await waiting_ids(user_a)
        assert [dict(row) for row in await feedback_rows(r3)] == answers, "the answer is kept exactly"
        discarded = await admin_db.fetchrow("select version,intake_dismissed_at from tcg.recognition_runs where id=$1", r3)
        assert discarded["version"] == version + 1 and discarded["intake_dismissed_at"] is not None
        audit = await admin_db.fetchrow(
            "select actor,old_values->>'intake_dismissed_at' as was,new_values->>'intake_dismissed_at' as now_set "
            "from tcg.audit_events where entity_type='recognition_runs' and entity_id=$1 and action='UPDATE' "
            "order by id desc limit 1", r3)
        assert audit["actor"] == str(user_a) and audit["was"] is None and audit["now_set"]
        # Two discards at the same moment: one does it, the other is a replay.
        version = await admin_db.fetchval("select version from tcg.recognition_runs where id=$1", r7)
        results = await asyncio.gather(picks.recognition_discard(r7, request(), who(user_a)),
                                       picks.recognition_discard(r7, request(), who(user_a)))
        assert sorted(result["replayed"] for result in results) == [False, True]
        assert await admin_db.fetchval("select version from tcg.recognition_runs where id=$1", r7) == version + 1
        assert await waiting_ids(user_a) == {str(r1), str(r4)}

        # ============================================================ founder scoreboard
        timed = lambda whole, vision=None: {"timings_ms": {"pipeline_before_persist": whole,  # noqa: E731
                                                           **({"vision": vision} if vision else {})}}
        f1 = await seed_run(founder, admin, POKEMON, cands=two, top="p1", status="EXACT_CANDIDATE", number="025",
                            confidence=0.95, evidence={**timed(1000, 600), "capture_quality": {
                                "refusals": {"BLURRY": 2, "GLARE": 1, "MADE_UP": 9}, "used_anyway": True}})
        f2 = await seed_run(founder, admin, POKEMON, cands=("p1", "p2", "p3"), top="p1", number="",
                            notes=["Card is in a penny sleeve."], evidence={**timed(2000, 900), "capture_quality": {
                                "refusals": {}, "used_anyway": False}})
        f3 = await seed_run(founder, admin, POKEMON, cands=("p1!", "p2", "p3"), top="p2", number="030",
                            confidence=0.5, notes=["Toploader glare"], evidence=timed(3000))
        f4 = await seed_run(founder, admin, ONE_PIECE, cands=("o1", "o2", "o3", "o4"), top="o1")
        f5 = await seed_run(founder, admin, ONE_PIECE, cands=("o1",), top="o1")
        f6 = await seed_run(founder, admin, ONE_PIECE, cands=("provider:OP01-001", "o1"),
                            notes=["in a card holder"])
        f7 = await seed_run(founder, admin, POKEMON, cands=("p1",), top="p1")
        await seed_run(founder, admin, POKEMON, cands=("p1",), top="p1")                    # never answered
        await seed_run(founder, admin, POKEMON, status="FAILED", number="")
        long_ago = datetime.now(timezone.utc) - timedelta(days=60)
        f_old = await seed_run(founder, admin, ONE_PIECE, cands=("o1",), top="o1", created_at=long_ago)
        await pick(admin, f1, "CONFIRMED_TOP", "p1")
        await pick(admin, f2, "CORRECTED_TO_CANDIDATE", "p3")
        await pick(admin, f3, "CONFIRMED_TOP", "p2")
        await pick(admin, f4, "CORRECTED_TO_CANDIDATE", "o4")
        await pick(admin, f5, "CORRECTED_BY_SEARCH", "o2", notes="chosen from search")
        await pick(admin, f6, "CORRECTED_BY_SEARCH", "o5")
        await pick(admin, f7, "REJECTED_ALL", None, notes="none of these: scan removed after searching")
        await direct_feedback(f_old, founder, admin, "CONFIRMED_TOP", "o1", created_at=long_ago)
        f9 = UUID(await picks.record_slab_run_safely(pool, admin, "slab-request-f", image_data_url=photo("slab-f"),
                                                     result=slab_result, model="test-model",
                                                     timings_ms={"vision": 700}))
        assert await store(admin, founder, f9) == 2
        await pick(admin, f9, "CORRECTED_BY_SEARCH", "p4")

        # The founder intake names the scan in its notes: not waiting either.
        assert str(f1) in await waiting_ids(admin)
        await admin_db.execute("insert into tcg.inventory_items(owner_id,catalogue_id,notes) values($1,$2,$3)", founder,
                               cards["p1"], f"Recognition run {f1} · confirmed in scanner review")
        assert str(f1) not in await waiting_ids(admin)

        ever = (datetime(2000, 1, 1, tzinfo=timezone.utc), datetime(2100, 1, 1, tzinfo=timezone.utc))

        async def all_time() -> tuple[dict, list]:
            async with user_connection(pool, admin, "scoreboard-test", readonly_snapshot=True) as connection:
                rows = await board.scoreboard_rows(connection, *ever)
                reference = await connection.fetch(REFERENCE_SQL)
            return board.build_scoreboard(rows), [tuple(row.values()) for row in reference]

        def by_game_and_sleeve(report: dict) -> list[tuple]:
            """The route's groups folded over raw/slab, in the reference query's shape (answered groups only)."""
            folded: dict[tuple, list[int]] = {}
            for group in report["groups"]:
                sums = folded.setdefault((group["game"], group["sleeved"]), [0, 0, 0, 0])
                for index, field in enumerate(("answered", "first_suggestion_was_kept", "kept_in_first_three",
                                               "kept_not_offered")):
                    sums[index] += group[field]
            return [(game, sleeved, *sums) for (game, sleeved), sums in sorted(folded.items()) if sums[0]]

        report, reference = await all_time()
        assert reference == [(ONE_PIECE, False, 3, 1, 1, 1), (ONE_PIECE, True, 1, 1, 1, 0),
                             (POKEMON, False, 2, 2, 2, 0), (POKEMON, True, 2, 1, 2, 0)], reference
        assert by_game_and_sleeve(report) == reference, "the route must reproduce the reference SQL"
        groups = {(g["game"], g["kind"], g["sleeved"]): g for g in report["groups"]}
        assert set(groups) == {(ONE_PIECE, "raw", False), (ONE_PIECE, "raw", True), (POKEMON, "raw", False),
                               (POKEMON, "raw", True), (POKEMON, "slab", False)}
        assert (groups[POKEMON, "slab", False]["scans"], groups[POKEMON, "slab", False]["answered"],
                groups[POKEMON, "slab", False]["first_suggestion_was_kept"]) == (1, 1, 1)
        plain = groups[POKEMON, "raw", False]
        assert (plain["scans"], plain["scans_failed"], plain["answered"], plain["none_of_these"]) == (4, 1, 1, 1)
        total = report["total"]
        assert (total["scans"], total["answered"], total["first_suggestion_was_kept"], total["kept_in_first_three"],
                total["kept_not_offered"], total["none_of_these"]) == (11, 8, 5, 6, 1, 1)
        assert (total["first_suggestion_rate"], total["first_three_rate"], total["not_offered_rate"]) == (
            0.625, 0.75, 0.125)
        assert (total["card_number_confident"], total["card_number_blank"]) == (8, 2)
        assert total["whole_scan"] == {"scans_timed": 3, "p50_ms": 2000.0, "p90_ms": 2800.0}
        assert total["ai_reading"] == {"scans_timed": 3, "p50_ms": 700.0, "p90_ms": 860.0}
        database_says = await admin_db.fetchrow(
            """select percentile_cont(0.5) within group (order by v) as p50,
                      percentile_cont(0.9) within group (order by v) as p90
               from (select (provider_evidence->'timings_ms'->>'vision')::numeric as v from tcg.recognition_runs
                     where owner_id=$1) t where v is not null""", founder)
        assert (float(database_says["p50"]), float(database_says["p90"])) == (700.0, 860.0)
        # Stage one (4 Dec) added capture_path and collector_number_px; these scans carry neither.
        assert {k: v for k, v in total["photo_checks"].items()
                if k not in ("capture_path", "collector_number_px")} == {"scans_with_a_record": 2, "scans_with_a_refusal": 1, "used_anyway": 1,
                                         "refusals_by_reason": {"BLURRY": 2, "GLARE": 1, "TOO_DARK": 0,
                                                                "TOO_BRIGHT": 0, "TOO_ANGLED": 0}}
        # Only the scans this account may see: the sellers' scans above are not in it.
        assert await admin_db.fetchval("select count(*) from tcg.recognition_runs") > total["scans"]

        # Answers taken from the outside helper are left out; nothing about the helper is reported.
        shown = {"assist": {"provider": "CARDSIGHT", "consulted": True, "suggestion_shown": True}}
        f11 = await seed_run(founder, admin, POKEMON, cands=("p1",), top="p1", evidence=shown)
        f12 = await seed_run(founder, admin, POKEMON, cands=("p1",), top="p1", evidence=shown)
        f13 = await seed_run(founder, admin, POKEMON, cands=("p1",), top="p1", evidence=shown)
        f14 = await seed_run(founder, admin, POKEMON, cands=two, top="p1", evidence=shown)
        await direct_feedback(f11, founder, admin, "CONFIRMED_TOP", "p1", provenance="CARDSIGHT_ACCEPTED")
        await direct_feedback(f13, founder, admin, "CORRECTED_BY_SEARCH", "p5",
                              provenance="CARDSIGHT_CORRECTED_BY_SEARCH")   # the seller searched our catalogue: ours
        ours_first = await direct_feedback(f14, founder, admin, "CONFIRMED_TOP", "p1",
                                           provenance="OUR_MODEL_SUGGESTION")
        await direct_feedback(f14, founder, admin, "CORRECTED_TO_CANDIDATE", "p2", provenance="CARDSIGHT_ACCEPTED",
                              supersedes=ours_first)                        # current answer decides
        # Through the real route: the helper showed something and we can no longer tell what -> fail closed.
        unresolved = await pick(admin, f12, "CONFIRMED_TOP", "p1")
        assert unresolved["recorded_feedback"]["label_provenance"] == "CARDSIGHT_UNRESOLVED"
        assert unresolved["recorded_learning_example"]["reason"] == "LABEL_SOURCE_NOT_TRAINABLE"

        report, reference = await all_time()
        plain = {(g["game"], g["kind"], g["sleeved"]): g for g in report["groups"]}[POKEMON, "raw", False]
        assert (plain["scans"], plain["answered"], plain["first_suggestion_was_kept"], plain["kept_not_offered"]) == (
            8, 2, 1, 1), plain
        assert report["total"]["answered"] == 9
        unfiltered = next(row for row in reference if row[:2] == (POKEMON, False))
        assert unfiltered[2] == 6, "the unfiltered reference query would have counted the helper's answers"

        thirty_days = await board.recognition_scoreboard(request(), who(admin), start=None, end=None)
        assert thirty_days["total"]["scans"] == 14 and thirty_days["total"]["answered"] == 8, thirty_days["total"]
        assert thirty_days["label_provenance_recorded"] is True
        assert thirty_days["label_sources_counted"] == ["OUR_MODEL_SUGGESTION", "OUR_REJECTION", "OUR_SEARCH",
                                                        "OUR_STOCK_PHOTO"]
        text = json.dumps(thirty_days, default=str).lower()
        assert "cardsight" not in text and "assist" not in text, "no figure or name of the outside helper"
        day = (datetime.now(timezone.utc) - timedelta(days=60)).date().isoformat()
        old_only = await board.recognition_scoreboard(request(), who(admin), start=day, end=day)
        assert (old_only["total"]["scans"], old_only["total"]["answered"]) == (1, 1)
        assert "Platform administrator" in await expect_http(
            board.recognition_scoreboard(request(), who(user_a), start=None, end=None), 403)

        # ============================================================ fixed test set v1
        for run_id in (f1, f2, f3, f4, f7, f11, f13):
            await keep_photo(run_id, founder)
        await keep_photo(f5, founder, deleted=True)
        await keep_photo(r1, seller_a)                      # a seller's confirmed scan: not visible to the admin
        expected = {f1, f2, f3, f4, f13}                    # confirmed, allowed by the label policy, photo kept

        freeze = lambda user_id: board.recognition_test_set_freeze(  # noqa: E731
            board.FreezeTestSet(confirm="FREEZE_TEST_SET"), request(), who(user_id))
        await expect_http(freeze(user_a), 403)
        assert (await board.recognition_test_set("v1", request(), who(admin)))["frozen"] is False
        # The table refuses everyone but a platform admin, and an admin cannot add a scan they cannot see.
        insert = ("insert into tcg.recognition_test_set_runs(test_set,run_id,frozen_by_user_id) values('v1',$1,$2)")
        async with pool.acquire() as raw:
            await raw.execute("select set_config('tcg.user_id',$1,false)", str(user_a))
            await expect_sql_error(raw.execute(insert, r1, user_a), "42501")
            await raw.execute("select set_config('tcg.user_id',$1,false)", str(admin))
            await expect_sql_error(raw.execute(insert, r1, admin), "42501")
            await expect_sql_error(raw.execute(insert, f1, user_a), "42501")
            await expect_sql_error(raw.execute(
                "insert into tcg.recognition_test_set_runs(test_set,run_id,frozen_by_user_id) values('latest',$1,$2)",
                f1, admin), "23514")
            await raw.execute("select set_config('tcg.user_id','',false)")
        assert await admin_db.fetchval("select count(*) from tcg.recognition_test_set_runs") == 0

        frozen = await freeze(admin)
        assert (frozen["test_set"], frozen["scans"], frozen["already_frozen"]) == ("v1", 5, False)
        assert frozen["per_game"] == {ONE_PIECE: 1, POKEMON: 4}
        members = {row["run_id"] for row in await admin_db.fetch(
            "select run_id from tcg.recognition_test_set_runs where test_set='v1'")}
        assert members == expected
        assert await admin_db.fetchval(
            "select count(*) from tcg.audit_events where entity_type='recognition_test_set_runs' and action='INSERT' "
            "and actor=$1", str(admin)) == 5

        # Freezing again changes nothing, even though another scan now qualifies.
        f15 = await seed_run(founder, admin, POKEMON, cands=("p1",), top="p1")
        await pick(admin, f15, "CONFIRMED_TOP", "p1")
        await keep_photo(f15, founder)
        second = await freeze(admin)
        assert (second["scans"], second["already_frozen"], second["frozen_at"]) == (5, True, frozen["frozen_at"])
        both = await asyncio.gather(freeze(admin), freeze(admin))
        assert all(result["already_frozen"] and result["scans"] == 5 for result in both)
        assert {row["run_id"] for row in await admin_db.fetch(
            "select run_id from tcg.recognition_test_set_runs")} == expected
        summary = await board.recognition_test_set("v1", request(), who(admin))
        assert (summary["frozen"], summary["scans"]) == (True, 5) and "run_id" not in json.dumps(summary, default=str)
        await expect_http(board.recognition_test_set("v1", request(), who(user_a)), 403)

        # Frozen means frozen: nobody updates or deletes a row, the app role is not even allowed to try.
        await expect_sql_error(admin_db.execute("update tcg.recognition_test_set_runs set test_set='v2'"), "55000")
        await expect_sql_error(admin_db.execute("delete from tcg.recognition_test_set_runs"), "55000")
        async with pool.acquire() as raw:
            await raw.execute("select set_config('tcg.user_id',$1,false)", str(admin))
            await expect_sql_error(raw.execute("update tcg.recognition_test_set_runs set test_set='v2'"), "42501")
            await expect_sql_error(raw.execute("delete from tcg.recognition_test_set_runs"), "42501")
            await raw.execute("select set_config('tcg.user_id',$1,false)", str(user_a))
            assert await raw.fetchval("select count(*) from tcg.recognition_test_set_runs") == 0, "sellers see none"
            await raw.execute("select set_config('tcg.user_id','',false)")

        # The benchmark reads exactly the frozen set (and, without it, also the newer scan).
        in_set = await bench_api._load_candidates(request(), who(admin), 200, "v1")
        assert {row["run_id"] for row in in_set} == expected
        assert all(row["kept_object_key"] for row in in_set)
        everything = await bench_api._load_candidates(request(), who(admin), 200)
        assert {row["run_id"] for row in everything} == expected | {f15}
        await expect_http(bench_api._load_candidates(request(), who(user_a), 200, "v1"), 403)

        # Nothing in this package rewrote an answer or a suggestion.
        await expect_sql_error(admin_db.execute("update tcg.recognition_feedback set notes='x'"), "55000")
        await expect_sql_error(admin_db.execute("delete from tcg.recognition_candidates"), "55000")
        print("recognition pick capture: picks, waiting list, discard, slab record, scoreboard and test set passed")
    finally:
        if pool is not None:
            await pool.close()
        await admin_db.close()


if __name__ == "__main__":
    asyncio.run(main())
