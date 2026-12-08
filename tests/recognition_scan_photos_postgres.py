"""Disposable PostgreSQL test of kept scan photos (migration 20261202233000).

Copies production's shape where it matters (see app_audit_writers_postgres.py):
``tcg_api`` is not a superuser and has no INSERT on ``tcg.audit_events``; the
tables and functions belong to a non-superuser owner; owners are read through
RLS. The app's own SQL strings (``recognition_scan_photos.py``) are run as
``tcg_api`` with the same session settings ``app.db.user_connection`` sets.

Checks:

* a seller records a photo only for their own scan with the scan's own hash;
  they cannot update or delete rows, or see another seller's rows;
* every insert and update is copied to tcg.audit_events by the trigger;
* retention: kept while the LATEST feedback is a confirmation; due when it is a
  rejection, when 30 days pass without a confirmation, or when the account is
  closed; the reason is re-checked when retiring (confirmed meanwhile = kept);
* retire and object-removed are idempotent; a marked row whose object was not
  removed comes back for a retry; only platform admins may run the cleanup;
* exemption (20261208130000): founder accounts and the listed test owners keep
  rejected and 30-day-old photos; a closed listed account is still cleaned up;
  a normal seller is due exactly as with the original functions.
* pre-read frames (20261208140000): a seller records frames only for their own
  kept, not deleted scan photo; no UPDATE or DELETE; a frame is due for removal
  only once its photo is marked deleted, and only admins remove it.

Run in CI by .github/workflows/recognition-scan-photos.yml.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app import recognition_scan_frames as frames  # noqa: E402
from app import recognition_scan_photos as photos  # noqa: E402

MIGRATION = ROOT / "database" / "migrations" / "20261202233000_recognition_scan_photos.sql"
EXEMPT_MIGRATION = ROOT / "database" / "migrations" / "20261208130000_exempt_recognition_scan_photos.sql"
FRAMES_MIGRATION = ROOT / "database" / "migrations" / "20261208140000_recognition_scan_frames.sql"
DB_NAME = "recognition_scan_photos_test"

FIXTURE = """
do $$ begin
  if not exists(select 1 from pg_roles where rolname='postgres') then create role postgres; end if;
end $$;
create role tcg_owner nologin nosuperuser nobypassrls;
create role tcg_api nologin nosuperuser nobypassrls noinherit;
create role tcg_auditor nologin;
create role anon nologin;
create role authenticated nologin;
create schema tcg authorization tcg_owner;
grant usage on schema tcg to tcg_api, anon;
set role tcg_owner;

create table tcg.owners(id uuid primary key, owner_type text not null, active boolean not null default true);
create table tcg.owner_memberships(user_id uuid, owner_id uuid references tcg.owners(id), active boolean, role text);
create table tcg.recognition_runs(id uuid primary key, owner_id uuid not null references tcg.owners(id),
  source_image_sha256 text, created_at timestamptz not null default now());
create table tcg.recognition_feedback(id uuid primary key default gen_random_uuid(),
  run_id uuid not null references tcg.recognition_runs(id), owner_id uuid not null references tcg.owners(id),
  outcome text not null, created_at timestamptz not null default clock_timestamp());

create table tcg.audit_events(
  id bigserial primary key,
  occurred_at timestamptz not null default clock_timestamp(),
  actor text not null, request_id text, action text not null,
  entity_type text not null, entity_id uuid not null, old_values jsonb, new_values jsonb);
revoke all on tcg.audit_events from public;
grant insert on tcg.audit_events to tcg_auditor;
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
revoke all on function tcg.current_user_id(), tcg.is_platform_admin() from public;
grant execute on function tcg.current_user_id(), tcg.is_platform_admin() to tcg_api;

grant select on tcg.owners, tcg.owner_memberships to tcg_api;
alter table tcg.owners enable row level security;
alter table tcg.owner_memberships enable row level security;
create policy membership_read on tcg.owner_memberships for select to tcg_api
  using ((user_id = tcg.current_user_id()) and active);
create policy owner_read on tcg.owners for select to tcg_api
  using (active and (tcg.is_platform_admin() or exists (
    select 1 from tcg.owner_memberships m
    where m.owner_id = owners.id and m.user_id = tcg.current_user_id() and m.active)));
reset role;
"""


async def expect_error(coro, *codes: str) -> None:
    try:
        await coro
    except asyncpg.PostgresError as exc:
        assert exc.sqlstate in codes, (exc.sqlstate, str(exc))
        return
    raise AssertionError(f"expected SQLSTATE {codes}")


async def as_user(api, user):
    await api.execute("select set_config('tcg.user_id',$1,false),set_config('tcg.request_id',$2,false)",
                      str(user), f"test-{uuid4()}")


def key(owner, run):
    return f"drop-rate/scan-photos/{owner}/{run}.jpg"


async def main() -> None:
    dsn = os.environ["RECOGNITION_SCAN_PHOTOS_TEST_DSN"]
    parsed = urlsplit(dsn)
    assert parsed.hostname in ("127.0.0.1", "localhost"), "disposable local database only"
    assert parsed.path == f"/{DB_NAME}", "disposable database name required"
    admin_db = await asyncpg.connect(dsn)
    try:
        assert not await admin_db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await admin_db.execute(FIXTURE)
        await admin_db.execute("set role tcg_owner")
        await admin_db.execute(MIGRATION.read_text(encoding="utf-8"))
        await admin_db.execute(EXEMPT_MIGRATION.read_text(encoding="utf-8"))
        await admin_db.execute(FRAMES_MIGRATION.read_text(encoding="utf-8"))
        await admin_db.execute("reset role")

        founder, seller_a, seller_b, closed = uuid4(), uuid4(), uuid4(), uuid4()
        admin, user_a, user_b, user_closed = uuid4(), uuid4(), uuid4(), uuid4()
        await admin_db.execute(
            "insert into tcg.owners values($1,'FOUNDER',true),($2,'CONSIGNOR',true),($3,'CONSIGNOR',true),"
            "($4,'CONSIGNOR',true)", founder, seller_a, seller_b, closed)
        await admin_db.execute(
            """insert into tcg.owner_memberships values
               ($1,$5,true,'PLATFORM_ADMIN'),($2,$6,true,'OWNER'),($3,$7,true,'OWNER'),($4,$8,true,'OWNER')""",
            admin, user_a, user_b, user_closed, founder, seller_a, seller_b, closed)

        def sha(label: str) -> str:
            return hashlib.sha256(label.encode()).hexdigest()

        runs: dict[str, tuple] = {}
        specs = {  # name: (owner, user, age in days)
            "confirmed": (seller_a, user_a, 40), "rejected": (seller_a, user_a, 1),
            "old_unconfirmed": (seller_a, user_a, 31), "fresh_unconfirmed": (seller_a, user_a, 2),
            "confirmed_then_rejected": (seller_a, user_a, 3), "rejected_then_confirmed": (seller_a, user_a, 40),
            "closed_account": (closed, user_closed, 1), "seller_b": (seller_b, user_b, 1),
        }
        for name, (owner, user, age) in specs.items():
            run = uuid4()
            runs[name] = (run, owner, user)
            await admin_db.execute(
                "insert into tcg.recognition_runs values($1,$2,$3,now() - make_interval(days => $4))",
                run, owner, sha(name), age)

        api = await asyncpg.connect(dsn)
        await api.execute("set role tcg_api")

        # --- a seller records their own scans' photos (the app's own SQL) ---
        for name, (run, owner, user) in runs.items():
            await as_user(api, user)
            await api.execute(photos.INSERT_SQL, run, owner, key(owner, run), "image/jpeg", 1234, sha(name))
        await as_user(api, user_a)
        run, owner, _ = runs["confirmed"]
        await api.execute(photos.INSERT_SQL, run, owner, key(owner, run), "image/jpeg", 1234, sha("confirmed"))
        assert await admin_db.fetchval("select count(*) from tcg.recognition_scan_photos") == len(runs)
        # audited by the trigger, though tcg_api cannot write audit_events itself
        assert await admin_db.fetchval(
            "select count(*) from tcg.audit_events where entity_type='recognition_scan_photos' and action='INSERT'"
        ) == len(runs)
        await expect_error(api.execute(
            "insert into tcg.audit_events(actor,action,entity_type,entity_id) values('x','x','x',$1)", run), "42501")

        # wrong hash, someone else's scan, a row starting deleted: refused
        extra = uuid4()
        await admin_db.execute("insert into tcg.recognition_runs values($1,$2,$3)", extra, seller_a, sha("extra"))
        await expect_error(api.execute(photos.INSERT_SQL, extra, seller_a, key(seller_a, extra), "image/jpeg", 10,
                                       sha("not-the-scan")), "42501")
        other_run, other_owner, _ = runs["seller_b"]
        await expect_error(api.execute(photos.INSERT_SQL, extra, seller_b, key(seller_b, extra), "image/jpeg", 10,
                                       sha("extra")), "42501")
        await expect_error(api.execute(
            "insert into tcg.recognition_scan_photos(run_id,owner_id,object_key,content_type,size_bytes,sha256,"
            "deleted_at,delete_reason) values($1,$2,$3,'image/jpeg',10,$4,now(),'REJECTED')",
            extra, seller_a, key(seller_a, extra), sha("extra")), "55000")
        # a public-looking key is refused by the check
        await expect_error(api.execute(photos.INSERT_SQL, extra, seller_a,
                                       f"drop-rate/private-media/{sha('extra')}.webp", "image/jpeg", 10,
                                       sha("extra")), "23514")

        # no UPDATE or DELETE for the app role; sellers see only their own rows
        await expect_error(api.execute("update tcg.recognition_scan_photos set deleted_at=now()"), "42501")
        await expect_error(api.execute("delete from tcg.recognition_scan_photos"), "42501")
        visible = {row["run_id"] for row in await api.fetch("select run_id from tcg.recognition_scan_photos")}
        assert other_run not in visible and runs["confirmed"][0] in visible

        # sellers cannot run the cleanup
        await expect_error(api.fetch(photos.DUE_SQL, 100), "42501")
        await expect_error(api.fetchval(photos.RETIRE_SQL, runs["rejected"][0]), "42501")
        await expect_error(api.fetchval(photos.REMOVED_SQL, runs["rejected"][0]), "42501")

        # --- pre-read frames: own kept scans only ---
        def frame_key(owner, run, index):
            return f"drop-rate/scan-frames/{owner}/{run}/{index}.jpg"
        rej_run, rej_owner, rej_user = runs["rejected"]
        fresh_run, fresh_owner, _ = runs["fresh_unconfirmed"]
        await as_user(api, rej_user)
        await api.execute(frames.INSERT_SQL, rej_run, 0, rej_owner, frame_key(rej_owner, rej_run, 0), 900,
                          sha("frame0"), 12.5, 1.2, "OP01-001", 0.91)
        await api.execute(frames.INSERT_SQL, fresh_run, 0, fresh_owner, frame_key(fresh_owner, fresh_run, 0), 900,
                          sha("frame1"), 3.0, 0.4, None, None)
        await api.execute(frames.INSERT_SQL, fresh_run, 0, fresh_owner, frame_key(fresh_owner, fresh_run, 0), 900,
                          sha("frame1"), 3.0, 0.4, None, None)  # retry: no error, no second row
        assert await admin_db.fetchval("select count(*) from tcg.recognition_scan_frames") == 2
        assert await admin_db.fetchval(
            "select count(*) from tcg.audit_events where entity_type='recognition_scan_frames' and action='INSERT'") == 2
        b_run, b_owner, _ = runs["seller_b"]
        await expect_error(api.execute(frames.INSERT_SQL, b_run, 0, b_owner, frame_key(b_owner, b_run, 0), 10,
                                       sha("x"), 1.0, 0.1, None, None), "42501")  # someone else's scan
        await expect_error(api.execute(frames.INSERT_SQL, fresh_run, 1, fresh_owner, frame_key(b_owner, fresh_run, 1),
                                       10, sha("x"), 1.0, 0.1, None, None), "23514")  # key names another owner
        await expect_error(api.execute(frames.INSERT_SQL, fresh_run, 5, fresh_owner, frame_key(fresh_owner, fresh_run, 5),
                                       10, sha("x"), 1.0, 0.1, None, None), "23514")  # at most 5 frames
        await expect_error(api.execute("update tcg.recognition_scan_frames set sharpness=0"), "42501")
        await expect_error(api.execute("delete from tcg.recognition_scan_frames"), "42501")
        await expect_error(api.fetch(frames.DUE_SQL, 10), "42501")
        await expect_error(api.fetchval(frames.REMOVED_SQL, rej_run, 0), "42501")

        # --- feedback: the latest label decides ---
        async def feedback(name, *outcomes):
            run, owner, _ = runs[name]
            for outcome in outcomes:
                await admin_db.execute(
                    "insert into tcg.recognition_feedback(run_id,owner_id,outcome) values($1,$2,$3)",
                    run, owner, outcome)
        await feedback("confirmed", "CONFIRMED_TOP")
        await feedback("rejected", "REJECTED_ALL")
        await feedback("confirmed_then_rejected", "CORRECTED_BY_SEARCH", "REJECTED_ALL")
        await feedback("rejected_then_confirmed", "REJECTED_ALL", "CORRECTED_TO_CANDIDATE")
        await feedback("closed_account", "CONFIRMED_TOP")
        await admin_db.execute("update tcg.owners set active=false where id=$1", closed)

        await as_user(api, admin)
        due = {row["run_id"]: row["reason"] for row in await api.fetch(photos.DUE_SQL, 100)}
        expected = {runs["rejected"][0]: "REJECTED", runs["confirmed_then_rejected"][0]: "REJECTED",
                    runs["old_unconfirmed"][0]: "NOT_CONFIRMED_30_DAYS", runs["closed_account"][0]: "ACCOUNT_CLOSED"}
        assert due == expected, due
        # the due list never carries a link, only the private key
        assert all(row["object_key"].startswith("drop-rate/scan-photos/") for row in await api.fetch(photos.DUE_SQL, 100))
        assert len(await api.fetch(photos.DUE_SQL, 1)) == 1

        # --- retire re-checks; idempotent ---
        assert await api.fetchval(photos.RETIRE_SQL, runs["rejected"][0]) == "MARKED"
        assert await api.fetchval(photos.RETIRE_SQL, runs["rejected"][0]) == "ALREADY_MARKED"
        assert await api.fetchval(photos.RETIRE_SQL, runs["confirmed"][0]) == "NO_LONGER_DUE"
        assert await api.fetchval(photos.RETIRE_SQL, uuid4()) == "NOT_FOUND"
        # confirmed after the list was read: kept
        await feedback("old_unconfirmed", "CONFIRMED_TOP")
        assert await api.fetchval(photos.RETIRE_SQL, runs["old_unconfirmed"][0]) == "NO_LONGER_DUE"
        # marked but object not yet removed: still listed for a retry, with its recorded reason
        due = {row["run_id"]: row["reason"] for row in await api.fetch(photos.DUE_SQL, 100)}
        assert due[runs["rejected"][0]] == "REJECTED" and runs["old_unconfirmed"][0] not in due
        assert await api.fetchval(photos.REMOVED_SQL, runs["rejected"][0]) is True
        assert await api.fetchval(photos.REMOVED_SQL, runs["rejected"][0]) is False
        assert await api.fetchval(photos.REMOVED_SQL, runs["confirmed"][0]) is False  # never removed unmarked
        due = {row["run_id"] for row in await api.fetch(photos.DUE_SQL, 100)}
        assert runs["rejected"][0] not in due
        # closed account's row is invisible through RLS but still cleaned up
        assert await api.fetchval(photos.RETIRE_SQL, runs["closed_account"][0]) == "MARKED"
        # frames go with their photo: due only once the photo is marked deleted; admin-only; idempotent
        due_frames = {(row["run_id"], row["frame_index"]) for row in await api.fetch(frames.DUE_SQL, 100)}
        assert due_frames == {(rej_run, 0)}, due_frames
        assert await api.fetchval(frames.REMOVED_SQL, rej_run, 0) is True
        assert await api.fetchval(frames.REMOVED_SQL, rej_run, 0) is False
        assert await api.fetchval(frames.REMOVED_SQL, fresh_run, 0) is False  # photo still kept
        assert not await api.fetch(frames.DUE_SQL, 100)
        # no new frame for a photo that is marked deleted
        await as_user(api, rej_user)
        await expect_error(api.execute(frames.INSERT_SQL, rej_run, 1, rej_owner, frame_key(rej_owner, rej_run, 1), 10,
                                       sha("late"), 1.0, 0.1, None, None), "42501")
        await as_user(api, admin)
        row = await admin_db.fetchrow("select * from tcg.recognition_scan_photos where run_id=$1",
                                      runs["rejected"][0])
        assert row["delete_reason"] == "REJECTED" and row["deleted_at"] and row["object_removed_at"]
        assert await admin_db.fetchval(
            "select count(*) from tcg.audit_events where entity_type='recognition_scan_photos' and action='UPDATE'"
        ) == 3  # rejected marked + removed, closed account marked

        # markers are set once; nothing else can change (even for the table owner)
        await admin_db.execute("set role tcg_owner")
        await expect_error(admin_db.execute(
            "update tcg.recognition_scan_photos set delete_reason='ACCOUNT_CLOSED' where run_id=$1",
            runs["rejected"][0]), "55000")
        await expect_error(admin_db.execute(
            "update tcg.recognition_scan_photos set object_key=$2 where run_id=$1",
            runs["confirmed"][0], key(seller_a, uuid4())), "55000", "23514")
        await admin_db.execute("reset role")

        # --- exemption: founder and listed test accounts (20261208130000) ---
        tester, tester_closed, plain = uuid4(), uuid4(), uuid4()
        await admin_db.execute("insert into tcg.owners values($1,'CONSIGNOR',true),($2,'CONSIGNOR',true),"
                               "($3,'CONSIGNOR',true)", tester, tester_closed, plain)
        exempt_specs = {  # name: (owner, age in days, feedback)
            "founder_rejected": (founder, 1, "REJECTED_ALL"), "founder_old": (founder, 31, None),
            "tester_rejected": (tester, 1, "REJECTED_ALL"), "tester_old": (tester, 31, None),
            "tester_closed": (tester_closed, 1, None),
            "plain_rejected": (plain, 1, "REJECTED_ALL"), "plain_old": (plain, 31, None),
            "plain_fresh": (plain, 2, None),
        }
        ex: dict[str, object] = {}
        for name, (owner, age, outcome) in exempt_specs.items():
            run = uuid4()
            ex[name] = run
            await admin_db.execute(
                "insert into tcg.recognition_runs values($1,$2,$3,now() - make_interval(days => $4))",
                run, owner, sha(name), age)
            await admin_db.execute(photos.INSERT_SQL, run, owner, key(owner, run), "image/jpeg", 10, sha(name))
            if outcome:
                await admin_db.execute(
                    "insert into tcg.recognition_feedback(run_id,owner_id,outcome) values($1,$2,$3)",
                    run, owner, outcome)
        await admin_db.execute("update tcg.owners set active=false where id=$1", tester_closed)
        listed = [tester, tester_closed]
        await as_user(api, admin)
        old_rules = {row["run_id"]: row["reason"] for row in await api.fetch(photos.DUE_SQL, 1000)}
        new_rules = {row["run_id"]: row["reason"] for row in await api.fetch(photos.DUE_EXEMPT_SQL, 1000, listed)}
        for name in ("founder_rejected", "founder_old", "tester_rejected", "tester_old"):
            assert name.endswith("rejected") == (old_rules[ex[name]] == "REJECTED"), name
            assert ex[name] not in new_rules, name  # exempt from both rules
            assert await api.fetchval(photos.RETIRE_EXEMPT_SQL, ex[name], listed) == "NO_LONGER_DUE"
        assert new_rules[ex["tester_closed"]] == "ACCOUNT_CLOSED"  # closed accounts still go
        assert new_rules[ex["plain_rejected"]] == "REJECTED" == old_rules[ex["plain_rejected"]]
        assert new_rules[ex["plain_old"]] == "NOT_CONFIRMED_30_DAYS" == old_rules[ex["plain_old"]]
        assert ex["plain_fresh"] not in new_rules
        # a normal seller: the exempt functions give exactly the original answer for every row
        plain_runs = {r for r, (o, _, _) in zip(ex.values(), exempt_specs.values()) if o == plain}
        plain_runs |= {run for run, owner, _ in runs.values()}
        assert {r: v for r, v in new_rules.items() if r in plain_runs} == \
            {r: v for r, v in old_rules.items() if r in plain_runs}
        # an empty or null list still exempts founders, and only founders
        for value in ([], None):
            only_founders = {row["run_id"] for row in await api.fetch(photos.DUE_EXEMPT_SQL, 1000, value)}
            assert ex["founder_old"] not in only_founders and ex["tester_old"] in only_founders
        assert await api.fetchval(photos.RETIRE_EXEMPT_SQL, ex["plain_rejected"], listed) == "MARKED"
        assert await api.fetchval(photos.RETIRE_EXEMPT_SQL, ex["tester_closed"], listed) == "MARKED"
        # sellers cannot call the new functions; the reason helper is never exposed
        await as_user(api, user_a)
        await expect_error(api.fetch(photos.DUE_EXEMPT_SQL, 10, listed), "42501")
        await expect_error(api.fetchval(photos.RETIRE_EXEMPT_SQL, ex["plain_old"], listed), "42501")
        await expect_error(api.fetchval("select tcg.recognition_scan_photo_due_reason($1,$2::uuid[])",
                                        ex["plain_old"], listed), "42501")

        # anon has nothing
        anon = await asyncpg.connect(dsn)
        await anon.execute("set role anon")
        await expect_error(anon.fetch("select * from tcg.recognition_scan_photos"), "42501")
        await expect_error(anon.fetch(photos.DUE_SQL, 10), "42501")
        await expect_error(anon.fetch(photos.DUE_EXEMPT_SQL, 10, []), "42501")
        await expect_error(anon.fetch("select * from tcg.recognition_scan_frames"), "42501")
        await anon.close()
        await api.close()
        print("recognition_scan_photos_postgres: all checks passed")
    finally:
        await admin_db.close()


if __name__ == "__main__":
    asyncio.run(main())
