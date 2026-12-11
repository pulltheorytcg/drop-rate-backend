"""Disposable PostgreSQL test of scan bench labels (migration 20261208150000).

Builds on the kept-scan-photo fixture (recognition_scan_photos_postgres.FIXTURE and its
migration) and runs the app's own SQL strings from app/scan_bench.py as ``tcg_api``:

* founders only: a seller cannot read or write labels or the queue additions;
* append-only: no UPDATE or DELETE; labelled_by and labelled_at come from the database;
  a label replaces only the same founder's label of the same scan, once;
* only a kept, not deleted scan photo is labelled; a candidate must be the scan's own;
* card level and printing level are stored; "not in catalogue" / "can't tell" name no card;
* every label is copied to tcg.audit_events; recognition_feedback is never changed;
* the queue: unlabelled first, then latest feedback on 8 Dec, then founder-added, then
  CardSight-assisted, oldest first; a founder's labelled scans leave their own queue only;
* the candidate list carries no rank or score.

Run in CI by .github/workflows/recognition-scan-photos.yml.
"""
from __future__ import annotations

import asyncio
import json
import hashlib
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "tests"))
from app import scan_bench as bench  # noqa: E402
from recognition_scan_photos_postgres import FIXTURE, MIGRATION, as_user, expect_error, key  # noqa: E402

BENCH_MIGRATION = ROOT / "database" / "migrations" / "20261208150000_recognition_bench_labels.sql"
REVIEW_MIGRATION = ROOT / "database" / "migrations" / "20261208230000_printing_label_reviews.sql"
READS_MIGRATION = ROOT / "database" / "migrations" / "20261209040000_scan_bench_admin_reads.sql"
VERSIONS_MIGRATION = ROOT / "database" / "migrations" / "20261209070000_bench_versions_pick.sql"
WITHDRAWN_MIGRATION = ROOT / "database" / "migrations" / "20261209080000_scan_bench_withdrawn.sql"
SUSPECT_MIGRATION = ROOT / "database" / "migrations" / "20261209090000_bench_suspect_picture_taps.sql"
RECHECK_MIGRATION = ROOT / "database" / "migrations" / "20261209100000_bench_suspect_recheck_rule.sql"
GRADED_MIGRATION = ROOT / "database" / "migrations" / "20261209110000_scan_bench_graded.sql"
NOT_LISTED_MIGRATION = ROOT / "database" / "migrations" / "20261209180000_bench_version_not_listed.sql"
DB_NAME = "recognition_bench_labels_test"

EXTRA_FIXTURE = """
set role tcg_owner;
alter table tcg.recognition_feedback add column assist_provider text, add column selected_catalogue_id uuid;
create table tcg.catalogue_products(id uuid primary key, game text, name text, set_name text,
  card_number text, rarity text, variant text, language text);
create table tcg.recognition_candidates(id uuid primary key, run_id uuid not null references tcg.recognition_runs(id),
  source_kind text, system_code text, catalogue_id uuid references tcg.catalogue_products(id), provider text,
  provider_id text, provider_language text, rank integer, score numeric, candidate_snapshot jsonb not null default '{}');
grant select on tcg.recognition_feedback, tcg.recognition_candidates, tcg.catalogue_products, tcg.recognition_runs
  to tcg_api;
create table tcg.provider_catalogue_mappings(catalogue_id uuid references tcg.catalogue_products(id),
  source_provider text, system_code text, provider_language text, provider_id text, provider_entity_type text,
  match_status text);
grant select on tcg.provider_catalogue_mappings to tcg_api;
reset role;
"""


def sha(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


async def main() -> None:
    dsn = os.environ["RECOGNITION_BENCH_LABELS_TEST_DSN"]
    parsed = urlsplit(dsn)
    assert parsed.hostname in ("127.0.0.1", "localhost"), "disposable local database only"
    assert parsed.path == f"/{DB_NAME}", "disposable database name required"
    db = await asyncpg.connect(dsn)
    try:
        assert not await db.fetchval("select exists(select 1 from pg_namespace where nspname='tcg')")
        await db.execute(FIXTURE)
        await db.execute(EXTRA_FIXTURE)
        # The live table has provider_evidence; the queue skips pane checks tagged in it (20261209060000, carried
        # into 20261209090000's queue).
        await db.execute("alter table tcg.recognition_runs add column if not exists provider_evidence jsonb "
                         "not null default '{}'::jsonb")
        await db.execute("alter table tcg.recognition_runs add column if not exists ai_observation jsonb")
        await db.execute("set role tcg_owner")
        await db.execute(MIGRATION.read_text(encoding="utf-8"))
        await db.execute(BENCH_MIGRATION.read_text(encoding="utf-8"))
        await db.execute(REVIEW_MIGRATION.read_text(encoding="utf-8"))
        await db.execute(READS_MIGRATION.read_text(encoding="utf-8"))
        await db.execute(VERSIONS_MIGRATION.read_text(encoding="utf-8"))
        await db.execute(WITHDRAWN_MIGRATION.read_text(encoding="utf-8"))
        await db.execute(SUSPECT_MIGRATION.read_text(encoding="utf-8"))
        await db.execute(RECHECK_MIGRATION.read_text(encoding="utf-8"))
        await db.execute(GRADED_MIGRATION.read_text(encoding="utf-8"))
        await db.execute(NOT_LISTED_MIGRATION.read_text(encoding="utf-8"))
        await db.execute("reset role")

        founder_owner, seller = uuid4(), uuid4()
        founder_a, founder_b, seller_user = uuid4(), uuid4(), uuid4()
        await db.execute("insert into tcg.owners values($1,'FOUNDER',true),($2,'CONSIGNOR',true)", founder_owner, seller)
        await db.execute("insert into tcg.owner_memberships values($1,$4,true,'PLATFORM_ADMIN'),"
                         "($2,$4,true,'PLATFORM_ADMIN'),($3,$5,true,'OWNER')",
                         founder_a, founder_b, seller_user, founder_owner, seller)
        card = uuid4()
        await db.execute("insert into tcg.catalogue_products values($1,'One Piece','Luffy','Romance Dawn',"
                         "'OP01-024','SR','','English')", card)

        # scans: name -> (scan time, latest feedback (time, outcome, assist)); fixed times, never now()
        specs = {
            "plain_old": ("2026-12-03 10:00+00", None), "plain_new": ("2026-12-07 10:00+00", None),
            "rank_bug": ("2026-12-08 13:05+00", ("2026-12-08 13:06+00", "CONFIRMED_TOP", None)),
            "rank_bug_korean": ("2026-12-08 13:10+00", None),
            "suspect": ("2026-12-02 10:00+00", ("2026-12-02 10:01+00", "CONFIRMED_TOP", None)),
            "added": ("2026-12-04 10:00+00", ("2026-12-04 10:01+00", "CONFIRMED_TOP", None)),
            "cardsight": ("2026-12-04 11:00+00", ("2026-12-04 11:01+00", "CORRECTED_BY_SEARCH", "CARDSIGHT")),
            "seller_confirmed": ("2026-12-06 10:00+00", ("2026-12-06 10:01+00", "CONFIRMED_TOP", None)),
            "after_sample": ("2026-12-09 10:00+00", ("2026-12-09 10:01+00", "CONFIRMED_TOP", None)),
            "deleted": ("2026-12-07 11:00+00", None),
        }
        runs = {}
        for name, (made, fb) in specs.items():
            run = uuid4()
            runs[name] = run
            await db.execute("insert into tcg.recognition_runs values($1,$2,$3,$4::text::timestamptz)",
                             run, seller, sha(name), made)
            await db.execute(
                "insert into tcg.recognition_scan_photos(run_id,owner_id,object_key,content_type,size_bytes,sha256,"
                "created_at) values($1,$2,$3,'image/jpeg',10,$4,$5::text::timestamptz)",
                run, seller, key(seller, run), sha(name), made)
            if fb:
                await db.execute("insert into tcg.recognition_feedback(run_id,owner_id,outcome,created_at,assist_provider,"
                                 "selected_catalogue_id) values($1,$2,$3,$4::text::timestamptz,$5,$6)",
                                 run, seller, fb[1], fb[0], fb[2], card)
        # the migration seeds only ids that exist; this database's suspect is added the same way
        assert await db.fetchval("select count(*) from tcg.recognition_bench_suspects") == 0
        await db.execute("insert into tcg.recognition_bench_suspects values($1,'PRINTING_UNKNOWN','OP10-046')",
                         runs["suspect"])
        await db.execute("update tcg.recognition_scan_photos set deleted_at=now(), delete_reason='REJECTED'"
                         " where run_id=$1", runs["deleted"])
        # candidates for plain_old: rank 1 is the highest number; one CardSight row must never show
        cands = {}
        for name, number, rank, provider in (("a", "OP01-120", 1, "Punk Records"), ("b", "OP01-024", 2, "Bandai Official"),
                                             ("c", "OP01-024", 3, "Punk Records"), ("cs", "OP01-001", 4, "CardSight")):
            cid = uuid4()
            cands[name] = cid
            await db.execute(
                "insert into tcg.recognition_candidates values($1,$2,'PROVIDER','ONE_PIECE_CARD_GAME',null,$3,$4,"
                "'EN',$5,0.9,$6::jsonb)", cid, runs["plain_old"], provider, f"{number}_{name}", rank,
                f'{{"name":"Luffy","card_number":"{number}","set_name":"Set {name}","image_url":"https://x/{name}.png",'
                f'"identity_score":0.99,"retrieval_score":0.5}}')
        other_cand = uuid4()
        await db.execute("insert into tcg.recognition_candidates values($1,$2,'PROVIDER','X',null,'P','q','EN',1,1,'{}')",
                         other_cand, runs["plain_new"])
        feedback_before = await db.fetch("select * from tcg.recognition_feedback order by id")

        api = await asyncpg.connect(dsn)
        await api.execute("set role tcg_api")

        # --- the queue (founder A) ---
        await as_user(api, founder_a)
        owners = [seller]   # the listed test-account owner; founder owners are always in scope
        # without the owner named, the test seller's scans are not in scope (founders' only: none here)
        assert await api.fetch(bench.QUEUE_SQL, [], [], 50) == []
        before = {row["run_id"]: row["queue_reason"] for row in await api.fetch(bench.QUEUE_SQL, owners, [], 50)}
        # before it is added, "added" is a seller confirmation in the recheck sample; added, it moves up
        assert before.get(runs["added"]) == "SELLER_RECHECK", before
        assert runs["deleted"] not in before and runs["after_sample"] not in before
        assert [r["run_id"] for r in await api.fetch(bench.EXTRA_SQL, [runs["added"]], "printing unknown", owners)] ==             [runs["added"]]
        queue = await api.fetch(bench.QUEUE_SQL, owners, [], 50)
        order = [(row["run_id"], row["queue_reason"]) for row in queue]
        # every never-labelled scan first (the Korean one made in the 8 Dec window too), then the suspects
        assert order == [(runs["plain_old"], "UNLABELLED"), (runs["plain_new"], "UNLABELLED"),
                         (runs["rank_bug_korean"], "UNLABELLED"), (runs["rank_bug"], "RANK_BUG_8DEC"),
                         (runs["suspect"], "PRINTING_UNKNOWN"), (runs["added"], "FOUNDER_ADDED"),
                         (runs["cardsight"], "CARDSIGHT_ASSISTED"), (runs["seller_confirmed"], "SELLER_RECHECK")], order
        assert queue[0]["remaining"] == 8   # after_sample (made 9 Dec) is outside the fixed recheck sample
        counts = queue[0]["group_counts"]
        counts = json.loads(counts) if isinstance(counts, str) else counts
        assert counts == {"UNLABELLED": 3, "RANK_BUG_8DEC": 1, "PRINTING_UNKNOWN": 1, "FOUNDER_ADDED": 1,
                          "CARDSIGHT_ASSISTED": 1, "SELLER_RECHECK": 1}, counts
        assert await db.fetchval("select count(*) from tcg.audit_events where action='SCAN_BENCH_QUEUE_READ'") >= 3
        assert [r["run_id"] for r in await api.fetch(bench.QUEUE_SQL, owners, [runs["plain_old"]], 1)] == [runs["plain_new"]]

        # --- graded slabs (20261209110000): only the named in-scope runs the scan read as a slab, audited ---
        await db.execute("update tcg.recognition_runs set ai_observation = '{\"object_type\": \"GRADED_CARD\"}'::jsonb "
                         "where id = $1", runs["plain_new"])
        graded = [r["run_id"] for r in await api.fetch(bench.GRADED_SQL, [runs["plain_old"], runs["plain_new"]], owners)]
        assert graded == [runs["plain_new"]], graded
        assert await api.fetch(bench.GRADED_SQL, [runs["plain_new"]], []) == []      # not in scope without the owner
        assert await db.fetchval("select count(*) from tcg.audit_events where action='SCAN_BENCH_GRADED_READ'") == 2
        await expect_error(api.fetch(bench.GRADED_SQL, [uuid4() for _ in range(51)], owners), "22023")

        # --- candidates: identity and picture only, CardSight never ---
        rows = [dict(r) for r in await api.fetch(bench.CANDIDATES_SQL, runs["plain_old"], owners)]
        assert await api.fetch(bench.CANDIDATES_SQL, runs["plain_old"], []) == []   # not in scope
        photo = await api.fetchrow(bench.PHOTO_SQL, runs["plain_old"], owners)
        assert photo["object_key"] == key(seller, runs["plain_old"]) and photo["content_type"] == "image/jpeg"
        assert await api.fetchrow(bench.PHOTO_SQL, runs["deleted"], owners) is None
        assert {r["candidate_id"] for r in rows} == {cands["a"], cands["b"], cands["c"]}
        assert all("rank" not in r and "score" not in r and "signals" not in r for r in rows)
        groups = bench.neutral_groups(rows)
        assert [g["card_number"] for g in groups] == ["OP01-024", "OP01-120"]  # number order, not rank
        assert all("score" not in str(g) for g in groups)

        # --- labels ---
        label = await api.fetchrow(bench.INSERT_SQL, runs["plain_old"], "PRINTING", cands["b"], None, "Bandai Official",
                                   "OP01-024_b", "One Piece", "OP01-024", "Luffy", "CANDIDATES", "UNLABELLED", 4.2, None)
        row = await db.fetchrow("select * from tcg.recognition_bench_labels where id=$1", label["id"])
        assert row["labelled_by"] == founder_a and row["level"] == "PRINTING"
        # labelled_by cannot be claimed for someone else (the database sets it)
        forged = await api.fetchrow(
            "insert into tcg.recognition_bench_labels(run_id,level,queue_reason,labelled_by) "
            "values($1,'CANT_TELL','UNLABELLED',$2) returning id", runs["plain_new"], founder_b)
        assert await db.fetchval("select labelled_by from tcg.recognition_bench_labels where id=$1",
                                 forged["id"]) == founder_a
        assert await db.fetchval("select count(*) from tcg.audit_events where entity_type='recognition_bench_labels'") == 2
        # the queue drops scans this founder labelled; founder B still sees them
        mine = {r["run_id"] for r in await api.fetch(bench.QUEUE_SQL, owners, [], 50)}
        assert runs["plain_old"] not in mine and runs["plain_new"] not in mine
        await as_user(api, founder_b)
        assert runs["plain_old"] in {r["run_id"] for r in await api.fetch(bench.QUEUE_SQL, owners, [], 50)}
        # founder B cannot replace founder A's label
        await expect_error(api.fetchrow(bench.INSERT_SQL, runs["plain_old"], "CANT_TELL", None, None, None, None, None,
                                        None, None, None, "UNLABELLED", 1.0, label["id"]), "23514")
        # founder B labels differently at card level: disputed
        await api.fetchrow(bench.INSERT_SQL, runs["plain_old"], "CARD", cands["a"], None, None, None, "One Piece",
                           "OP01-120", "Luffy", "CANDIDATES", "UNLABELLED", 3.0, None)
        assert await api.fetchval(bench.DISPUTED_SQL) == 1

        # --- Back: founder A replaces their label once ---
        await as_user(api, founder_a)
        new = await api.fetchrow(bench.INSERT_SQL, runs["plain_old"], "CARD", cands["c"], None, None, None,
                                 "One Piece", "OP01-024", "Luffy", "CANDIDATES", "UNLABELLED", 2.0, label["id"])
        await expect_error(api.fetchrow(bench.INSERT_SQL, runs["plain_old"], "CANT_TELL", None, None, None, None, None,
                                        None, None, None, "UNLABELLED", 1.0, label["id"]), "23505")
        current = await api.fetch("select id, level from tcg.recognition_bench_label_current "
                                  "where run_id=$1 and labelled_by=$2", runs["plain_old"], founder_a)
        assert [(r["id"], r["level"]) for r in current] == [(new["id"], "CARD")]
        counts = {r["level"]: r["n"] for r in await api.fetch(bench.COUNTS_SQL)}
        assert counts == {"CARD": 1, "CANT_TELL": 1}, counts

        # --- Back / Undo: withdrawing appends a WITHDRAWN row; the scan returns to the queue, out of every count ---
        assert (await api.fetchrow(bench.MY_CURRENT_SQL, runs["plain_old"]))["id"] == new["id"]
        withdrawn = await api.fetchrow(bench.WITHDRAW_SQL, runs["plain_old"], "UNLABELLED", new["id"])
        assert await api.fetchrow(bench.MY_CURRENT_SQL, runs["plain_old"]) is None
        assert runs["plain_old"] in {r["run_id"] for r in await api.fetch(bench.QUEUE_SQL, owners, [], 50)}
        counts = {r["level"]: r["n"] for r in await api.fetch(bench.COUNTS_SQL)}
        assert counts == {"CANT_TELL": 1}, counts
        assert await api.fetchval(bench.DISPUTED_SQL) == 0   # founder B's label stands alone now
        # nothing was deleted: all four rows of the chain are still there, the last one WITHDRAWN
        assert [r["level"] for r in await db.fetch(
            "select level from tcg.recognition_bench_labels where run_id=$1 and labelled_by=$2 order by labelled_at, id",
            runs["plain_old"], founder_a)][-1] == "WITHDRAWN"
        # a withdrawal must replace a label, of the same founder, once
        await expect_error(api.fetchrow(bench.WITHDRAW_SQL, runs["plain_old"], "UNLABELLED", None), "23514")
        await expect_error(api.fetchrow(bench.WITHDRAW_SQL, runs["plain_old"], "UNLABELLED", new["id"]), "23505")
        await as_user(api, founder_b)
        await expect_error(api.fetchrow(bench.WITHDRAW_SQL, runs["plain_old"], "UNLABELLED", label["id"]), "23514")
        await as_user(api, founder_a)
        # labelling again replaces the withdrawal: one current label, counted again
        again = await api.fetchrow(bench.INSERT_SQL, runs["plain_old"], "CARD", cands["c"], None, None, None,
                                   "One Piece", "OP01-024", "Luffy", "CANDIDATES", "UNLABELLED", 2.0, withdrawn["id"])
        assert (await api.fetchrow(bench.MY_CURRENT_SQL, runs["plain_old"]))["id"] == again["id"]
        counts = {r["level"]: r["n"] for r in await api.fetch(bench.COUNTS_SQL)}
        assert counts == {"CARD": 1, "CANT_TELL": 1}, counts

        # --- refused shapes ---
        await expect_error(api.execute("update tcg.recognition_bench_labels set level='CANT_TELL'"), "42501")
        await expect_error(api.execute("delete from tcg.recognition_bench_labels"), "42501")
        await expect_error(api.fetchrow(bench.INSERT_SQL, runs["deleted"], "CANT_TELL", None, None, None, None, None,
                                        None, None, None, "UNLABELLED", 1.0, None), "55000")   # photo deleted
        await expect_error(api.fetchrow(bench.INSERT_SQL, runs["plain_old"], "PRINTING", other_cand, None, None, None,
                                        None, None, None, "CANDIDATES", "UNLABELLED", 1.0, None), "23514")  # not its own
        await expect_error(api.fetchrow(bench.INSERT_SQL, runs["plain_new"], "NOT_IN_CATALOGUE", None, card, None, None,
                                        None, None, None, None, "UNLABELLED", 1.0, None), "23514")  # names a card
        await expect_error(api.fetchrow(bench.INSERT_SQL, runs["plain_new"], "PRINTING", None, None, None, None,
                                        None, None, None, "SEARCH", "UNLABELLED", 1.0, None), "23514")  # names nothing
        search = await api.fetchrow(bench.INSERT_SQL, runs["rank_bug"], "PRINTING", None, card, None, None, "One Piece",
                                    "OP01-024", "Luffy", "SEARCH", "RANK_BUG_8DEC", 9.0, None)
        assert search["id"]

        # --- recheck agreement: founder A's blind label of a seller confirmation, against the seller ---
        await as_user(api, founder_a)
        await api.fetchrow(bench.INSERT_SQL, runs["seller_confirmed"], "PRINTING", None, card, None, None, "One Piece",
                           "OP01-024", "Luffy", "SEARCH", "SELLER_RECHECK", 5.0, None)
        report = bench.agreement([dict(r) for r in await api.fetch(bench.RECHECK_AGREEMENT_SQL, owners)])
        assert (report["scans"], report["card_agree"], report["printing_agree"], report["card_agreement_rate"]) ==             (1, 1, 1, 1.0), report

        # --- a label that may have been a picture tap (20261209090000): kept, out of the counts, back in the queue ---
        await as_user(api, founder_a)
        tap = await api.fetchrow(bench.INSERT_SQL, runs["plain_old"], "PRINTING", cands["b"], None, None, None,
                                 "One Piece", "OP01-024", "Luffy", "CANDIDATES", "UNLABELLED", 1.2, again["id"])
        # the database stamps labelled_at itself; move this one into the #1534 window (test database only)
        await db.execute("set session_replication_role = replica")
        await db.execute("update tcg.recognition_bench_labels set labelled_at = timestamptz '2026-12-09 15:00+00' "
                         "where id = $1", tap["id"])
        await db.execute("set session_replication_role = origin")
        assert await api.fetchval("select tcg.recognition_bench_label_suspect_reason(level, picked_from, picked_via, "
                                  "labelled_at) from tcg.recognition_bench_labels where id = $1", tap["id"]) \
            == "SUSPECT_PICTURE_TAP"
        counts = {r["level"]: r["n"] for r in await api.fetch(bench.COUNTS_SQL)}
        assert "PRINTING" not in counts or counts["PRINTING"] == 2, counts   # the two SEARCH picks only
        queue = [(r["run_id"], r["queue_reason"]) for r in await api.fetch(bench.QUEUE_SQL, owners, [], 50)]
        reasons = [reason for _, reason in queue]
        assert (runs["plain_old"], "SUSPECT_TAP_RECHECK") in queue, queue
        assert reasons[0] == "SUSPECT_TAP_RECHECK", queue             # the rechecks come first
        await as_user(api, founder_b)                                  # founder B's queue is not changed by it
        assert runs["plain_old"] not in {r["run_id"] for r in await api.fetch(bench.QUEUE_SQL, owners, [], 50)}
        await as_user(api, founder_a)
        state = "select tcg.recognition_bench_label_recheck_state($1)"
        queued = lambda rows: {r["run_id"] for r in rows}  # noqa: E731
        # the blind recheck DIFFERS (another card): disputed, still not counted, back once more
        assert (await api.fetchrow(bench.MY_CURRENT_SQL, runs["plain_old"]))["id"] == tap["id"]
        other = await api.fetchrow(bench.INSERT_VIA_SQL, runs["plain_old"], "PRINTING", cands["a"], None, None, None,
                                   "One Piece", "OP01-120", "Luffy", "CANDIDATES", "SUSPECT_TAP_RECHECK", 5.0,
                                   tap["id"], "ROW_BUTTON")
        assert await api.fetchval(state, other["id"]) == "DIFFERS"
        assert runs["plain_old"] in queued(await api.fetch(bench.QUEUE_SQL, owners, [], 50))
        counts = {r["level"]: r["n"] for r in await api.fetch(bench.COUNTS_SQL)}
        assert counts.get("PRINTING") == 2, counts
        # an Undo during the recheck is looked past: the next answer still rechecks the suspected tap
        undo = await api.fetchrow(bench.WITHDRAW_SQL, runs["plain_old"], "SUSPECT_TAP_RECHECK", other["id"])
        same = await api.fetchrow(bench.INSERT_VIA_SQL, runs["plain_old"], "PRINTING", cands["b"], None, None, None,
                                  "One Piece", "OP01-024", "Luffy", "CANDIDATES", "SUSPECT_TAP_RECHECK", 4.0,
                                  undo["id"], "TILE_BUTTON")
        assert await api.fetchval(state, same["id"]) == "AGREES"     # two answers agree: truth
        assert runs["plain_old"] not in queued(await api.fetch(bench.QUEUE_SQL, owners, [], 50))
        assert await api.fetchval("select tcg.recognition_bench_label_trusted($1)", same["id"]) is True
        # and a third answer after a differing recheck decides, whatever it is
        third = await api.fetchrow(bench.INSERT_VIA_SQL, runs["plain_old"], "CANT_TELL", None, None, None, None,
                                   None, None, None, None, "SUSPECT_TAP_RECHECK", 3.0, same["id"], "CANT_TELL_BUTTON")
        assert await api.fetchval(state, third["id"]) is None
        assert await api.fetchval("select tcg.recognition_bench_label_trusted($1)", third["id"]) is True
        redo = await api.fetchrow(bench.INSERT_VIA_SQL, runs["plain_old"], "PRINTING", cands["b"], None, None, None,
                                  "One Piece", "OP01-024", "Luffy", "CANDIDATES", "SUSPECT_TAP_RECHECK", 6.0,
                                  third["id"], "ROW_BUTTON")
        assert (await api.fetchrow(bench.MY_CURRENT_SQL, runs["plain_old"]))["id"] == redo["id"]
        assert runs["plain_old"] not in queued(await api.fetch(bench.QUEUE_SQL, owners, [], 50))
        assert await db.fetchval("select picked_via from tcg.recognition_bench_labels where id=$1", redo["id"]) \
            == "ROW_BUTTON"
        assert await db.fetchval("select count(*) from tcg.recognition_bench_labels where id=$1", tap["id"]) == 1  # kept
        await expect_error(api.fetchrow(bench.INSERT_VIA_SQL, runs["plain_new"], "CANT_TELL", None, None, None, None,
                                        None, None, None, None, "UNLABELLED", 1.0, None, "PICTURE"), "23514")
        # 11 Dec 2026: "Right card, but my language/version isn't listed": card level, flagged as a catalogue gap
        gap = await api.fetchrow(bench.INSERT_VIA_SQL, runs["plain_old"], "CARD", cands["b"], None, None, None,
                                 "One Piece", "OP01-024", "Luffy", "CANDIDATES", "SUSPECT_TAP_RECHECK", 7.0,
                                 redo["id"], "VERSION_NOT_LISTED_BUTTON")
        assert await db.fetchval("select catalogue_gap from tcg.recognition_bench_labels where id=$1", gap["id"]) is True
        assert await db.fetchval("select catalogue_gap from tcg.recognition_bench_labels where id=$1", redo["id"]) is False
        await expect_error(api.fetchrow(bench.INSERT_VIA_SQL, runs["plain_old"], "PRINTING", cands["b"], None, None,
                                        None, "One Piece", "OP01-024", "Luffy", "CANDIDATES", "SUSPECT_TAP_RECHECK",
                                        8.0, gap["id"], "VERSION_NOT_LISTED_BUTTON"), "23514")

        # --- queue additions: founders only, append-only, deleted scans ignored ---
        added = await api.fetch(bench.EXTRA_SQL, [runs["cardsight"], runs["deleted"], uuid4()], "printing unknown", owners)
        assert [r["run_id"] for r in added] == [runs["cardsight"]]
        await expect_error(api.execute("delete from tcg.recognition_bench_queue_extra"), "42501")

        # --- printing label reviews (20261208230000): founders only, append-only, who/when by the database ---
        await as_user(api, founder_a)
        review_args = ("Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP:5:67", "SAME_ART",
                       '{"OP05-067": {"label": "Base", "class": "TEXT"}}')
        await api.fetchrow(bench.REVIEW_INSERT_SQL, *review_args, "WRONG", "promo label")
        await api.fetchrow(bench.REVIEW_INSERT_SQL, *review_args, "RIGHT", None)   # changed mind: latest counts
        forged = await api.fetchrow(
            "insert into tcg.printing_label_reviews(provider,system_code,language,number_key,sample_class,labels_shown,"
            "verdict,reviewed_by) values('P','S','English','N:1','TEXT','{}','RIGHT',$1) returning id", founder_b)
        assert await db.fetchval("select reviewed_by from tcg.printing_label_reviews where id=$1",
                                 forged["id"]) == founder_a
        results = {(r["sample_class"], r["verdict"]): r["n"] for r in await api.fetch(bench.REVIEW_RESULTS_SQL)}
        assert results == {("SAME_ART", "RIGHT"): 1, ("TEXT", "RIGHT"): 1}, results
        assert len(await api.fetch(bench.REVIEWED_SQL)) == 3
        await expect_error(api.execute("update tcg.printing_label_reviews set verdict='WRONG'"), "42501")
        await expect_error(api.execute("delete from tcg.printing_label_reviews"), "42501")
        await expect_error(api.fetchrow(bench.REVIEW_INSERT_SQL, *review_args, "MAYBE", None), "23514")
        assert await db.fetchval("select count(*) from tcg.audit_events where entity_type='printing_label_reviews'") == 3

        # --- sellers: nothing ---
        await as_user(api, seller_user)
        assert await api.fetch("select * from tcg.recognition_bench_labels") == []
        await expect_error(api.fetchrow(bench.INSERT_SQL, runs["plain_new"], "CANT_TELL", None, None, None, None, None,
                                        None, None, None, "UNLABELLED", 1.0, None), "42501")
        await expect_error(api.fetch(bench.EXTRA_SQL, [runs["plain_new"]], None, [seller]), "42501")
        for sql, args in ((bench.QUEUE_SQL, ([seller], [], 5)), (bench.CANDIDATES_SQL, (runs["plain_old"], [seller])),
                          (bench.PHOTO_SQL, (runs["plain_old"], [seller])), (bench.RECHECK_AGREEMENT_SQL, ([seller],))):
            await expect_error(api.fetch(sql, *args), "42501")   # the audited reads are founders-only
        assert await api.fetch("select * from tcg.printing_label_reviews") == []
        await expect_error(api.fetchrow(bench.REVIEW_INSERT_SQL, "P", "S", "English", "N:1", "TEXT", "{}", "RIGHT",
                                        None), "42501")
        anon = await asyncpg.connect(dsn)
        await anon.execute("set role anon")
        await expect_error(anon.fetch("select * from tcg.recognition_bench_labels"), "42501")
        await anon.close()

        # seller feedback is untouched by everything above
        assert await db.fetch("select * from tcg.recognition_feedback order by id") == feedback_before
        await api.close()
        print("recognition_bench_labels_postgres: all checks passed")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
