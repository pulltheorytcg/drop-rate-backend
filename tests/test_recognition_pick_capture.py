"""Package 24-B with fakes only: answers kept at pick time, the waiting list, slab scan rows, the founder
scoreboard and the fixed test set. The same code is run against a real disposable PostgreSQL with the repo's own
migrations in tests/recognition_pick_capture_postgres.py; these tests cover the branches and failures a database
test cannot reach cheaply, and run in the main test job.
"""
from __future__ import annotations

import base64
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import recognition
from app import recognition_cardsight as rcs
from app import recognition_picks as picks
from app import recognition_scoreboard as board

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261204130000_recognition_pick_capture.sql"
OWNER, USER, TOP, OTHER = uuid4(), uuid4(), uuid4(), uuid4()


def request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                           state=SimpleNamespace(request_id="r"))


@pytest.fixture(autouse=True)
def fresh_capabilities():
    picks.reset_pick_capture_capability()
    rcs.reset_provenance_capability()
    yield
    picks.reset_pick_capture_capability()
    rcs.reset_provenance_capability()


# ---------------------------------------------------------------- the feedback route: one row per answer
class FeedbackConnection:
    """The scan row, its current answer (if any) and every insert the route makes."""

    def __init__(self, *, previous=None, run=None):
        self.previous = previous
        self.run = {"id": uuid4(), "owner_id": OWNER, "status": "NEEDS_REVIEW", "top_catalogue_id": TOP,
                    "provider_evidence": {}, "object_type": "CARD", **(run or {})}
        self.inserts: list[tuple] = []
        self.locked = False

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchrow(self, sql, *args):
        if "from tcg.recognition_runs" in sql:
            assert "for update" in sql, "the scan row is locked so two identical picks cannot both insert"
            assert args[1] == OWNER
            self.locked = True
            return self.run
        if "insert into tcg.recognition_feedback" in sql:
            assert self.locked
            self.inserts.append(args)
            return {"id": uuid4(), "outcome": args[2], "selected_catalogue_id": args[3],
                    "supersedes_feedback_id": args[4], "notes": args[6]}
        if "from tcg.recognition_feedback" in sql and "where id=$1" in sql:
            return self.previous
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if "information_schema.columns" in sql:
            return True
        if "order by c.rank" in sql:
            return None
        if "select exists" in sql.replace("\n", " ").replace("  ", " ") or "exists(" in sql:
            return True
        if "select id" in sql and "recognition_feedback" in sql:
            assert "order by created_at desc,id desc" in sql
            return self.previous["id"] if self.previous else None
        raise AssertionError(sql)


async def post(monkeypatch, conn, *, outcome, selected, notes="chosen from scan suggestions", role="OWNER"):
    learned = []

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield conn

    async def owner(c):
        return {"id": OWNER, "role": role}

    async def materialize(c, **kwargs):
        learned.append(kwargs)
        return {"skipped": False}

    async def payload(c, run_id):
        return {}

    monkeypatch.setattr(recognition, "user_connection", connection)
    monkeypatch.setattr(recognition, "_owner", owner)
    monkeypatch.setattr(recognition, "materialize_learning_example", materialize)
    monkeypatch.setattr(recognition, "_run_payload", payload)
    body = recognition.RecognitionFeedbackRequest(outcome=outcome, selected_catalogue_id=selected, notes=notes)
    result = await recognition.record_recognition_feedback(uuid4(), body, request(), SimpleNamespace(user_id=USER))
    return result, learned


def answer(outcome, selected):
    return {"id": uuid4(), "outcome": outcome, "selected_catalogue_id": selected}


def test_same_answer_means_same_outcome_and_same_card():
    assert recognition.same_answer(answer("CONFIRMED_TOP", TOP), "CONFIRMED_TOP", TOP)
    assert recognition.same_answer(answer("REJECTED_ALL", None), "REJECTED_ALL", None)
    assert not recognition.same_answer(answer("CONFIRMED_TOP", TOP), "CORRECTED_BY_SEARCH", TOP)
    assert not recognition.same_answer(answer("CORRECTED_BY_SEARCH", TOP), "CORRECTED_BY_SEARCH", OTHER)
    assert not recognition.same_answer(answer("REJECTED_ALL", None), "CONFIRMED_TOP", TOP)
    assert not recognition.same_answer(None, "CONFIRMED_TOP", TOP)


@pytest.mark.asyncio
async def test_first_pick_writes_one_row_with_the_note_and_no_supersede(monkeypatch):
    conn = FeedbackConnection()
    result, _ = await post(monkeypatch, conn, outcome="CONFIRMED_TOP", selected=TOP)
    assert len(conn.inserts) == 1
    assert conn.inserts[0][4] is None and conn.inserts[0][6] == "chosen from scan suggestions"
    assert "feedback_replayed" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("notes", ["chosen from scan suggestions", "chosen from search", ""])
async def test_the_same_pick_sent_again_writes_nothing(monkeypatch, notes):
    previous = answer("CORRECTED_BY_SEARCH", OTHER)
    conn = FeedbackConnection(previous=previous)
    result, learned = await post(monkeypatch, conn, outcome="CORRECTED_BY_SEARCH", selected=OTHER, notes=notes,
                                 role="PLATFORM_ADMIN")
    assert conn.inserts == [] and learned == []
    assert result["feedback_replayed"] is True and result["recorded_feedback"]["id"] == str(previous["id"])
    assert result["recorded_learning_example"] == {
        "skipped": True, "reason": "SAME_ANSWER_ALREADY_RECORDED", "feedback_id": str(previous["id"])}


@pytest.mark.asyncio
async def test_a_different_pick_supersedes_the_current_answer(monkeypatch):
    previous = answer("CONFIRMED_TOP", TOP)
    conn = FeedbackConnection(previous=previous)
    await post(monkeypatch, conn, outcome="CORRECTED_BY_SEARCH", selected=OTHER, notes="chosen from search")
    assert len(conn.inserts) == 1
    assert conn.inserts[0][4] == previous["id"] and conn.inserts[0][3] == OTHER


@pytest.mark.asyncio
async def test_none_of_these_after_a_pick_and_a_pick_after_none_of_these_both_supersede(monkeypatch):
    conn = FeedbackConnection(previous=answer("CONFIRMED_TOP", TOP))
    await post(monkeypatch, conn, outcome="REJECTED_ALL", selected=None, notes="none of these: scan removed")
    assert conn.inserts[0][2:5] == ("REJECTED_ALL", None, conn.previous["id"])
    conn = FeedbackConnection(previous=answer("REJECTED_ALL", None))
    await post(monkeypatch, conn, outcome="CONFIRMED_TOP", selected=TOP)
    assert conn.inserts[0][4] == conn.previous["id"]
    # "None of these" twice is one row.
    conn = FeedbackConnection(previous=answer("REJECTED_ALL", None))
    result, _ = await post(monkeypatch, conn, outcome="REJECTED_ALL", selected=None)
    assert conn.inserts == [] and result["feedback_replayed"] is True


@pytest.mark.asyncio
async def test_another_sellers_scan_is_not_found_and_nothing_is_written(monkeypatch):
    conn = FeedbackConnection()
    conn.run = None

    async def fetchrow(sql, *args):
        assert "from tcg.recognition_runs" in sql and "owner_id=$2" in sql
        return None

    conn.fetchrow = fetchrow
    with pytest.raises(HTTPException) as refused:
        await post(monkeypatch, conn, outcome="CONFIRMED_TOP", selected=TOP)
    assert refused.value.status_code == 404 and conn.inserts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["OWNER", "PLATFORM_ADMIN"])
async def test_a_slab_answer_is_recorded_but_never_becomes_picture_training(monkeypatch, role):
    conn = FeedbackConnection(run={"object_type": "GRADED_CARD", "top_catalogue_id": None})
    result, learned = await post(monkeypatch, conn, outcome="CORRECTED_BY_SEARCH", selected=OTHER, role=role)
    assert len(conn.inserts) == 1 and learned == []
    assert result["recorded_learning_example"]["reason"] == "SLAB_SCAN_NOT_TRAINABLE"


@pytest.mark.asyncio
async def test_a_raw_card_answer_by_a_platform_admin_still_makes_a_learning_example(monkeypatch):
    conn = FeedbackConnection()
    _, learned = await post(monkeypatch, conn, outcome="CONFIRMED_TOP", selected=TOP, role="PLATFORM_ADMIN")
    assert len(learned) == 1


def test_the_route_still_checks_what_it_checked_before():
    source = (ROOT / "backend" / "app" / "recognition.py").read_text(encoding="utf-8")
    route = source.split('@router.post("/runs/{run_id}/feedback")', 1)[1].split("@router.", 1)[0]
    for kept in ("Confirmed-top feedback must select the top candidate",
                 "Selected catalogue product is not a viable candidate from this run",
                 "Search correction must select a recognised catalogue card",
                 "Recognition run is not ready for human feedback", "decide_provenance(", "training_allowed("):
        assert kept in route, kept
    # The duplicate check comes after every validation and before the insert.
    assert route.index("Search correction must select") < route.index("same_answer(") < route.index(
        "insert into tcg.recognition_feedback")


# ---------------------------------------------------------------- waiting list and discard
def test_waiting_query_is_the_sellers_own_current_answers_with_no_inventory_item():
    for ready in (True, False):
        sql = picks.waiting_sql(ready)
        assert "{" not in sql
        assert sql.count("$1") >= 2 and "f.owner_id=$1" in sql and "r.owner_id=$1" in sql
        assert "distinct on (f.run_id)" in sql and "order by f.run_id,f.created_at desc,f.id desc" in sql
        assert "l.selected_catalogue_id is not null" in sql           # "none of these" is not waiting
        assert "i.source_record->>'recognition_run_id'=r.id::text" in sql  # seller intake
        assert "'Recognition run '||r.id::text||' %'" in sql              # founder intake
        assert "i.owner_id=r.owner_id" in sql
        assert "<>'GRADED_CARD'" in sql and "p.product_type='CARD'" in sql
        assert ("r.intake_dismissed_at is null" in sql) is ready
        assert not re.search(r"\b(insert|update|delete)\b", sql, re.I), "read-only"
    assert picks.WAITING_DAYS == 30


class WaitingConnection:
    def __init__(self, *, ready=True, rows=(), state=None):
        self.ready, self.rows, self.state = ready, list(rows), state
        self.fetched: list[tuple] = []
        self.executed: list[tuple] = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchval(self, sql, *args):
        assert "intake_dismissed_at" in sql and "recognition_test_set_runs" in sql
        if isinstance(self.ready, Exception):
            raise self.ready
        return self.ready

    async def fetch(self, sql, *args):
        self.fetched.append((sql, args))
        return self.rows

    async def fetchrow(self, sql, *args):
        assert "for update of r" in sql and "r.id=$1 and r.owner_id=$2" in sql
        self.fetched.append((sql, args))
        return self.state

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


def waiting_row(name="Pikachu"):
    now = datetime(2026, 12, 3, tzinfo=timezone.utc)
    return {"run_id": uuid4(), "feedback_id": uuid4(), "outcome": "CONFIRMED_TOP", "scanned_at": now,
            "picked_at": now, "catalogue_id": uuid4(), "game": "Pokemon", "name": name, "set_name": "Set",
            "card_number": "025", "variant": None, "rarity": None, "language": "English"}


@pytest.mark.asyncio
async def test_waiting_list_shape_and_arguments():
    row = waiting_row()
    conn = WaitingConnection(rows=[row])
    result = await picks.waiting_scans(conn, OWNER)
    assert result["count"] == 1 and result["can_discard"] is True
    assert result["items"][0] == {
        "run_id": str(row["run_id"]), "feedback_id": str(row["feedback_id"]), "outcome": "CONFIRMED_TOP",
        "scanned_at": row["scanned_at"], "picked_at": row["picked_at"],
        "catalogue": {"id": str(row["catalogue_id"]), "game": "Pokemon", "name": "Pikachu", "set_name": "Set",
                      "card_number": "025", "variant": None, "rarity": None, "language": "English"}}
    assert conn.fetched[0][1] == (OWNER, 30, 200)
    assert "Nothing is added until you press Add" in result["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [False, RuntimeError("permission denied")])
async def test_waiting_list_works_before_the_migration_without_discard(ready):
    conn = WaitingConnection(ready=ready, rows=[waiting_row()])
    result = await picks.waiting_scans(conn, OWNER)
    assert result["count"] == 1 and result["can_discard"] is False
    assert "intake_dismissed_at" not in conn.fetched[0][0]
    with pytest.raises(HTTPException) as refused:
        await picks.discard_waiting_scan(conn, OWNER, uuid4())
    assert refused.value.status_code == 409 and conn.executed == []


@pytest.mark.asyncio
async def test_discard_branches():
    run_id = uuid4()

    async def discard(state):
        conn = WaitingConnection(state=state)
        try:
            return await picks.discard_waiting_scan(conn, OWNER, run_id), conn
        except HTTPException as exc:
            return exc, conn

    result, conn = await discard(None)
    assert result.status_code == 404 and conn.executed == [] and conn.fetched[0][1] == (run_id, OWNER)
    base = {"id": run_id, "intake_dismissed_at": None, "selected_catalogue_id": uuid4(), "in_collection": False}
    result, conn = await discard({**base, "in_collection": True})
    assert result.status_code == 409 and conn.executed == []
    result, conn = await discard({**base, "selected_catalogue_id": None})
    assert result.status_code == 409 and conn.executed == []
    result, conn = await discard({**base, "intake_dismissed_at": datetime.now(timezone.utc)})
    assert result == {"run_id": str(run_id), "discarded": True, "replayed": True} and conn.executed == []
    result, conn = await discard(base)
    assert result == {"run_id": str(run_id), "discarded": True, "replayed": False}
    sql, args = conn.executed[0]
    assert args == (run_id, OWNER)
    assert "set intake_dismissed_at=clock_timestamp()" in sql and "version=version+1" in sql
    assert "where id=$1 and owner_id=$2 and intake_dismissed_at is null" in sql
    assert "recognition_feedback" not in sql, "the answer itself is never touched"


def test_this_package_never_updates_or_deletes_an_answer_or_a_suggestion():
    for name in ("recognition_picks.py", "recognition_scoreboard.py"):
        source = (ROOT / "backend" / "app" / name).read_text(encoding="utf-8").lower()
        assert not re.search(r"(update|delete\s+from)\s+tcg\.recognition_(feedback|candidates)", source), name
        assert "truncate" not in source and "signed" not in source.split('"""', 2)[2], name


# ---------------------------------------------------------------- slab scans
def data_url(payload=b"\xff\xd8slab", mime="image/jpeg"):
    return f"data:{mime};base64," + base64.b64encode(payload).decode()


def test_photo_identity_accepts_only_a_readable_photo():
    sha256, mime, size = picks.photo_identity(data_url())
    assert re.fullmatch(r"[0-9a-f]{64}", sha256) and (mime, size) == ("image/jpeg", 6)
    for bad in ("", "nonsense", "data:text/plain;base64,AAAA", "data:image/jpeg,AAAA",
                "data:image/jpeg;base64,***", "data:image/jpeg;base64,"):
        with pytest.raises(ValueError):
            picks.photo_identity(bad)


def test_slab_observation_marks_the_scan_as_a_slab_and_keeps_the_label_reading():
    result = {"observation": {"grader": "PSA", "grade": "10", "certificate_number": "1", "card_name": "Eevee",
                              "card_number": "078", "set_name": "SV5a", "language": "Japanese", "confidence": 0.92},
              "provider_result": {"verified": True}, "conflicts": []}
    seen = picks.slab_observation(result)
    assert seen["object_type"] == "GRADED_CARD" and seen["scan_kind"] == "SLAB"
    assert (seen["card_number"], seen["card_number_confidence"], seen["name_guess"]) == ("078", 0.92, "Eevee")
    assert seen["label"] == result["observation"] and seen["notes"] == []
    assert seen["certificate_verified"] is True
    assert picks.slab_observation({**result, "conflicts": ["grade"]})["certificate_verified"] is False
    empty = picks.slab_observation({})
    assert (empty["card_number"], empty["card_number_confidence"], empty["certificate_verified"]) == ("", 0.0, False)
    json.dumps(seen)


@pytest.mark.asyncio
async def test_slab_run_is_always_review_required_and_keyed_by_request_and_photo():
    seen = {}

    class Conn:
        async def fetchval(self, sql, *args):
            seen.update(sql=sql, args=args)
            return uuid4()

    await picks.record_slab_run(Conn(), owner_id=OWNER, user_id=USER, request_id="req-1", image_data_url=data_url(),
                                result={"observation": {"card_number": "078"}}, model="m", timings_ms={"vision": 512.345})
    sql, args = seen["sql"], seen["args"]
    assert "'NEEDS_REVIEW','NEEDS_REVIEW'" in sql and "EXACT_CANDIDATE" not in sql
    assert "top_catalogue_id" not in sql, "a slab is never matched for the seller"
    sha256 = picks.photo_identity(data_url())[0]
    assert args[0] == OWNER and args[1] == f"slab:req-1:{sha256}" and args[2] == sha256 and args[-1] == USER
    assert json.loads(args[7]) == {"scan_kind": "SLAB", "timings_ms": {"vision": 512.35}}
    assert json.loads(args[9]) == ["SLAB_REVIEW_REQUIRED"]


@pytest.mark.asyncio
async def test_a_failed_slab_record_never_fails_the_slab_reading(monkeypatch):
    @asynccontextmanager
    async def broken(*args, **kwargs):
        raise RuntimeError("database unavailable")
        yield

    monkeypatch.setattr(picks, "user_connection", broken)
    assert await picks.record_slab_run_safely(None, USER, "r", image_data_url=data_url(), result={}, model="m",
                                              timings_ms={}) is None
    await picks.store_slab_candidates_safely(None, USER, "r", owner_id=OWNER, run_id=uuid4(), rows=[])


def test_slab_routes_record_the_scan_and_keep_review_required():
    grading = (ROOT / "backend" / "app" / "grading_certificates.py").read_text(encoding="utf-8")
    assert "record_slab_run_safely(" in grading and '"recognition_run_id"' in grading
    browser = (ROOT / "backend" / "app" / "catalogue_browser.py").read_text(encoding="utf-8")
    assert "store_slab_candidates_safely(" in browser and 'owner_id=access["owner_id"]' in browser
    scanner = (ROOT / "backend" / "app" / "static" / "scanner-flow.js").read_text(encoding="utf-8")
    assert "feedbackOptional" in scanner and "recognition_run_id" in scanner


# ---------------------------------------------------------------- scoreboard
def scan(**values):
    return {"game": "POKEMON_TCG", "slab": False, "sleeved": False, "status": "NEEDS_REVIEW", "card_number": "025",
            "card_number_confidence": 0.9, "whole_scan_ms": None, "ai_reading_ms": None, "capture_quality": None,
            "outcome": None, "answered": False, "sel_rank": None, "first_rank": None, **values}


def kept(sel, first, **values):
    return scan(outcome="CONFIRMED_TOP", answered=True, sel_rank=sel, first_rank=first, **values)


def test_percentile_matches_postgres_percentile_cont():
    assert board.percentile([], 0.5) is None
    assert board.percentile([400], 0.9) == 400
    assert board.percentile([1000, 3000, 2000], 0.5) == 2000 and board.percentile([1000, 3000, 2000], 0.9) == 2800
    assert board.percentile([600, 900, 700], 0.9) == 860
    assert board.percentile([1, 2, 3, 4], 0.5) == 2.5


def test_scoreboard_counts_follow_the_reference_rules():
    rows = [
        kept(1, 1), kept(2, 2),                       # first suggestion not ruled out was kept
        kept(3, 1), kept(4, 2),                       # within the first three, not first
        kept(4, 1),                                   # offered, but below the first three
        kept(None, 1), kept(None, None),              # not offered (also when nothing was offered)
        scan(outcome="REJECTED_ALL"), scan(),         # none of these; never answered
        scan(status="FAILED", card_number="", card_number_confidence=None),
    ]
    total = board.build_scoreboard(rows)["total"]
    assert (total["scans"], total["scans_failed"], total["answered"], total["none_of_these"]) == (10, 1, 7, 1)
    assert (total["first_suggestion_was_kept"], total["kept_in_first_three"], total["kept_not_offered"]) == (2, 4, 2)
    assert total["first_suggestion_rate"] == round(2 / 7, 4) and total["not_offered_rate"] == round(2 / 7, 4)
    assert (total["card_number_confident"], total["card_number_blank"]) == (9, 1)
    assert board.build_scoreboard([])["total"]["first_suggestion_rate"] is None


def test_scoreboard_splits_by_game_raw_or_slab_and_sleeved():
    rows = [kept(1, 1), kept(1, 1, sleeved=True), kept(1, 1, slab=True), scan(game=None),
            kept(None, 1, game="ONE_PIECE_CARD_GAME", sleeved=True)]
    report = board.build_scoreboard(rows)
    assert [(g["game"], g["kind"], g["sleeved"], g["scans"]) for g in report["groups"]] == [
        ("ONE_PIECE_CARD_GAME", "raw", True, 1), ("POKEMON_TCG", "raw", False, 1), ("POKEMON_TCG", "raw", True, 1),
        ("POKEMON_TCG", "slab", False, 1), ("UNKNOWN", "raw", False, 1)]
    assert report["total"]["scans"] == 5 == sum(group["scans"] for group in report["groups"])


def test_scoreboard_card_number_timing_and_photo_checks():
    rows = [
        scan(card_number_confidence=0.8, whole_scan_ms=1000, ai_reading_ms=600,
             capture_quality={"refusals": {"BLURRY": 2, "GLARE": 1, "UNKNOWN_REASON": 5}, "used_anyway": True}),
        scan(card_number_confidence=0.79, whole_scan_ms=3000,
             capture_quality=json.dumps({"refusals": {"TOO_DARK": 1}, "used_anyway": False})),   # as asyncpg returns it
        scan(card_number="", card_number_confidence=0.99, capture_quality={"refusals": {"BLURRY": True, "GLARE": -1}}),
        scan(card_number_confidence=None, capture_quality="not json"),
        scan(capture_quality={"refusals": "broken", "used_anyway": "yes"}),
    ]
    total = board.build_scoreboard(rows)["total"]
    assert (total["card_number_confident"], total["card_number_blank"]) == (2, 1)
    assert total["whole_scan"] == {"scans_timed": 2, "p50_ms": 2000.0, "p90_ms": 2800.0}
    assert total["ai_reading"] == {"scans_timed": 1, "p50_ms": 600, "p90_ms": 600}
    assert total["photo_checks"] == {
        "scans_with_a_record": 4, "scans_with_a_refusal": 2, "used_anyway": 1,
        "refusals_by_reason": {"BLURRY": 2, "GLARE": 1, "TOO_DARK": 1, "TOO_BRIGHT": 0, "TOO_ANGLED": 0},
        "capture_path": {}, "collector_number_px": {"scans": 0, "p10": None, "p50": None}}


def test_scoreboard_query_reads_what_the_brief_names():
    sql = board.scoreboard_sql(True)
    assert "{" not in sql and "{" not in board.scoreboard_sql(False)
    for needed in ("'sleeve|toploader|top loader|holder'", "r.ai_observation->'notes'", "~*",
                   "'timings_ms'->'pipeline_before_persist'", "'timings_ms'->'vision'", "'capture_quality'",
                   "'card_number_confidence'", "pr.attributes->>'provider_id'", "not c.hard_rejected",
                   "c.catalogue_id=a.selected_catalogue_id", "r.created_at >= $1 and r.created_at < $2",
                   "order by f.run_id,f.created_at desc,f.id desc"):
        assert needed in sql, needed
    assert not re.search(r"\b(insert|update|delete)\b", sql, re.I)
    # The current answer is chosen first, the label policy applied after: a later not-allowed answer hides the scan's
    # earlier allowed one instead of resurrecting it.
    assert sql.index("distinct on (f.run_id)") < sql.index("fb.label_provenance is null")
    assert board.NUMBER_CONFIDENT == 0.8


def test_photo_check_reasons_match_the_scanner():
    scanner = (ROOT / "backend" / "app" / "static" / "scanner-flow.js").read_text(encoding="utf-8")
    for reason in board.PHOTO_CHECK_REASONS:
        assert reason in scanner, reason


def test_period_defaults_and_refusals():
    now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
    assert board.period(None, None, now=now) == (now - timedelta(days=30), now)
    start, end = board.period("2026-12-01", "2026-12-03")
    assert start == datetime(2026, 12, 1, tzinfo=timezone.utc) and end == datetime(2026, 12, 4, tzinfo=timezone.utc)
    start, end = board.period("2026-12-01T10:00:00Z", "2026-12-01T12:00:00+01:00")
    assert end - start == timedelta(hours=1)
    assert board.period("2026-12-01T10:00:00", "2026-12-01T11:00:00")[0].tzinfo is timezone.utc
    assert board.period("2026-11-01", None, now=now)[0] == datetime(2026, 11, 1, tzinfo=timezone.utc)
    for bad in (("yesterday", None), ("2026-12-03", "2026-12-01"), ("2025-01-01", "2026-12-03"),
                ("2026-13-01", None),
                ("2026-12-01T10:00:00Z", "2026-12-01T11:00:00+01:00")):
        with pytest.raises(HTTPException) as refused:
            board.period(*bad, now=now)
        assert refused.value.status_code == 422


class BoardConnection:
    def __init__(self, rows=()):
        self.rows, self.calls = list(rows), []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return self.rows


def patch_board(monkeypatch, conn, *, admin=True, provenance=True, capture=True):
    opened = []

    @asynccontextmanager
    async def connection(pool, user_id, request_id, **kwargs):
        opened.append(kwargs)
        yield conn

    async def require_admin(connection):
        if not admin:
            raise HTTPException(status_code=403, detail="Platform administrator access required")

    async def provenance_ready(connection):
        return provenance

    async def capture_ready(connection):
        return capture

    monkeypatch.setattr(board, "user_connection", connection)
    monkeypatch.setattr(board, "require_platform_admin", require_admin)
    monkeypatch.setattr(board, "provenance_ready", provenance_ready)
    monkeypatch.setattr(board, "pick_capture_ready", capture_ready)
    return opened


@pytest.mark.asyncio
async def test_scoreboard_route_is_founder_only_read_only_and_names_no_outside_helper(monkeypatch):
    conn = BoardConnection([kept(1, 1), scan()])
    opened = patch_board(monkeypatch, conn)
    report = await board.recognition_scoreboard(request(), SimpleNamespace(user_id=USER), start="2026-12-01",
                                                end="2026-12-03")
    assert opened == [{"readonly_snapshot": True}]
    assert report["total"]["scans"] == 2 and report["total"]["answered"] == 1
    assert conn.calls[0][1][:2] == (datetime(2026, 12, 1, tzinfo=timezone.utc),
                                    datetime(2026, 12, 4, tzinfo=timezone.utc))
    assert "fb.label_provenance is null" in conn.calls[0][0]
    flat = json.dumps(report, default=str).lower()
    assert "cardsight" not in flat and "assist" not in flat and "left_out" not in flat and "excluded" not in flat

    conn = BoardConnection([kept(1, 1)])
    patch_board(monkeypatch, conn, admin=False)
    with pytest.raises(HTTPException) as refused:
        await board.recognition_scoreboard(request(), SimpleNamespace(user_id=USER), start=None, end=None)
    assert refused.value.status_code == 403 and conn.calls == [], "refused before any scan is read"


@pytest.mark.asyncio
async def test_scoreboard_refuses_a_period_too_large_to_read(monkeypatch):
    monkeypatch.setattr(board, "MAX_SCANS", 2)
    conn = BoardConnection([scan(), scan(), scan()])
    patch_board(monkeypatch, conn)
    with pytest.raises(HTTPException) as refused:
        await board.recognition_scoreboard(request(), SimpleNamespace(user_id=USER), start=None, end=None)
    assert refused.value.status_code == 422 and conn.calls[0][1][2] == 3


def test_new_routes_are_registered_once_under_the_recognition_prefix(monkeypatch):
    from app.main import create_app
    from app.settings import get_settings

    for key, value in {"TCG_AUTH_ISSUER": "https://example.supabase.co/auth/v1",
                       "TCG_DATABASE_URL": "postgresql://test:test@localhost/test",
                       "TCG_AUTH_AUDIENCE": "authenticated", "TCG_SUPABASE_PUBLISHABLE_KEY": "test-only"}.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    try:
        app = create_app()
    finally:
        get_settings.cache_clear()
    paths = [(route.path, sorted(route.methods)) for route in app.routes if hasattr(route, "methods")]
    for expected in (("/api/v1/recognition/waiting", ["GET"]), ("/api/v1/recognition/runs/{run_id}/discard", ["POST"]),
                     ("/api/v1/recognition/scoreboard", ["GET"]), ("/api/v1/recognition/test-set/freeze", ["POST"]),
                     ("/api/v1/recognition/test-set/{test_set}", ["GET"])):
        assert paths.count(expected) == 1, expected


# ---------------------------------------------------------------- fixed test set
def test_freeze_needs_the_confirm_word_and_only_knows_v1():
    assert board.FreezeTestSet(confirm="FREEZE_TEST_SET").test_set == "v1"
    for bad in ({}, {"confirm": "yes"}, {"confirm": "freeze_test_set"}, {"confirm": "FREEZE_TEST_SET", "test_set": "v2"},
                {"confirm": "FREEZE_TEST_SET", "run_ids": []}):
        with pytest.raises(ValidationError):
            board.FreezeTestSet(**bad)


def test_freeze_query_takes_confirmed_allowed_answers_with_a_kept_photo():
    sql = board.freeze_sql(True)
    assert "{" not in sql and "{" not in board.freeze_sql(False)
    for needed in ("distinct on (f.run_id)", "kept.deleted_at is null", "kept.sha256=r.source_image_sha256",
                   "kept.owner_id=r.owner_id", "l.outcome=any($3::text[])", "l.selected_catalogue_id is not null",
                   "on conflict (test_set,run_id) do nothing", "(l.label_provenance is null or"):
        assert needed in sql, needed
    assert "object_key" not in sql and "sha256" not in sql.split("select $1,r.id,$2")[0], "ids only are stored"


class FreezeConnection:
    def __init__(self, *, existing=(), after=()):
        self.counts = [list(existing), list(after)]
        self.executed: list[tuple] = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetch(self, sql, *args):
        assert "from tcg.recognition_test_set_runs t" in sql and args == ("v1",)
        return self.counts.pop(0)

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


def count_row(game, scans):
    return {"game": game, "scans": scans, "frozen_at": datetime(2026, 12, 4, tzinfo=timezone.utc)}


@pytest.mark.asyncio
async def test_freeze_is_done_once_under_a_lock(monkeypatch):
    conn = FreezeConnection(after=[count_row("POKEMON_TCG", 3), count_row("ONE_PIECE_CARD_GAME", 2)])
    patch_board(monkeypatch, conn)
    result = await board.freeze_test_set(conn, USER)
    assert (result["scans"], result["already_frozen"]) == (5, False)
    assert result["per_game"] == {"POKEMON_TCG": 3, "ONE_PIECE_CARD_GAME": 2}
    assert "pg_advisory_xact_lock" in conn.executed[0][0] and conn.executed[0][1] == ("recognition-test-set:v1",)
    assert "insert into tcg.recognition_test_set_runs" in conn.executed[1][0]
    assert conn.executed[1][1] == ("v1", USER, ["CONFIRMED_TOP", "CORRECTED_BY_SEARCH", "CORRECTED_TO_CANDIDATE"])

    conn = FreezeConnection(existing=[count_row("POKEMON_TCG", 5)])
    patch_board(monkeypatch, conn)
    result = await board.freeze_test_set(conn, USER)
    assert (result["scans"], result["already_frozen"]) == (5, True)
    assert len(conn.executed) == 1, "a second freeze takes the lock, reads, and writes nothing"


@pytest.mark.asyncio
async def test_freeze_refuses_with_nothing_to_freeze_or_without_the_table(monkeypatch):
    conn = FreezeConnection()
    patch_board(monkeypatch, conn)
    with pytest.raises(HTTPException) as refused:
        await board.freeze_test_set(conn, USER)
    assert refused.value.status_code == 409 and "nothing was frozen" in refused.value.detail
    conn = FreezeConnection()
    patch_board(monkeypatch, conn, capture=False)
    with pytest.raises(HTTPException) as refused:
        await board.freeze_test_set(conn, USER)
    assert refused.value.status_code == 409 and conn.executed == []


@pytest.mark.asyncio
async def test_freeze_and_read_routes_are_founder_only(monkeypatch):
    conn = FreezeConnection(after=[count_row("POKEMON_TCG", 1)])
    patch_board(monkeypatch, conn, admin=False)
    for call in (board.recognition_test_set_freeze(board.FreezeTestSet(confirm="FREEZE_TEST_SET"), request(),
                                                   SimpleNamespace(user_id=USER)),
                 board.recognition_test_set("v1", request(), SimpleNamespace(user_id=USER))):
        with pytest.raises(HTTPException) as refused:
            await call
        assert refused.value.status_code == 403
    assert conn.executed == [] and len(conn.counts) == 2


# ---------------------------------------------------------------- the migration and the documents
def migration_statements() -> str:
    """The migration without its comments, lower case."""
    return "\n".join(line for line in MIGRATION.read_text(encoding="utf-8").lower().splitlines()
                     if not line.strip().startswith("--"))


def test_migration_is_additive_keeps_rls_and_follows_the_neighbouring_grant_pattern():
    sql = migration_statements()
    for forbidden in ("drop ", "delete from", "truncate table", "disable row level security", "alter policy",
                      "grant all", "to anon", "to authenticated", "to public", "security definer"):
        assert forbidden not in sql, forbidden
    assert "add column if not exists intake_dismissed_at timestamptz" in sql
    assert "alter table tcg.recognition_test_set_runs enable row level security" in sql
    assert "grant select, insert on tcg.recognition_test_set_runs to tcg_api" in sql
    assert "revoke update, delete, truncate on tcg.recognition_test_set_runs from tcg_api" in sql
    assert "revoke all on tcg.recognition_test_set_runs from public, anon, authenticated" in sql
    assert sql.count("tcg.is_platform_admin()") == 2 and "frozen_by_user_id = tcg.current_user_id()" in sql
    assert "tcg.prevent_recognition_candidate_mutation()" in sql and "tcg.audit_recognition_change()" in sql
    assert sql.strip().startswith("begin;") and sql.strip().endswith("commit;")
    # Ids only: no photo, card or label column.
    table = sql.split("create table tcg.recognition_test_set_runs", 1)[1].split(");", 1)[0]
    assert not re.search(r"object_key|sha256|catalogue|label|outcome|url", table)


def test_grants_fixture_expects_the_new_table_for_the_app_role():
    grants = json.loads((ROOT / "tests" / "fixtures" / "tcg_api_production_grants.json").read_text(encoding="utf-8"))
    assert grants["tcg.recognition_test_set_runs"] == "s i"
    assert "u" in grants["tcg.recognition_runs"].split(), "discard updates the seller's own scan row"
    assert "20261204130000" in grants["_comment"]


def test_document_carries_the_reference_query_the_database_test_runs():
    doc = (ROOT / "docs" / "RECOGNITION_PICK_CAPTURE_20261203.md").read_text(encoding="utf-8")
    test = (ROOT / "tests" / "recognition_pick_capture_postgres.py").read_text(encoding="utf-8")
    reference = test.split('REFERENCE_SQL = """', 1)[1].split('"""', 1)[0].strip()
    assert reference in doc
    assert "count(*) filter (where sel_rank <= first_rank + 2) top_three" in reference
    for name in ("20261204130000_recognition_pick_capture.sql", "FREEZE_TEST_SET", "/api/v1/recognition/scoreboard",
                 "/api/v1/recognition/waiting"):
        assert name in doc, name
