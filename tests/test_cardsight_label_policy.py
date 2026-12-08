"""A CardSight-accepted label must never reach a training, evaluation, benchmark or replay export.

CardSight's terms and TDM policy forbid using its results (also about our own
photos) to train, test, build or measure any model, or as labels or ground
truth. recognition_label_policy.TRAINING_ALLOWED_LABEL_SOURCES is the single
switch; these tests fail if any export path lets such a label through, if the
scan feedback route stops recording provenance, or if a new module starts
reading labels without going through the policy.
"""
from __future__ import annotations

import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import recognition, recognition_benchmark_api as bench_api
from app import recognition_cardsight as rcs
from app import recognition_evaluation, recognition_learning, recognition_shadow_report as shadow
from app import recognition_label_policy as policy
from app import recognition_picks as picks, recognition_scoreboard as scoreboard

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
SCRIPTS = ROOT / "backend" / "scripts"
CARDSIGHT_CLASSES = ("CARDSIGHT_ACCEPTED", "CARDSIGHT_UNRESOLVED")


def allowed_in_sql(sql: str, provenance: str | None) -> bool:
    """Evaluate the policy's SQL condition for one value (it is a simple null-or-in list)."""
    match = re.search(r"\((\w+)\.label_provenance is null(?: or \1\.label_provenance in \(([^)]*)\))?\)", sql)
    assert match, "label policy filter missing from the query"
    if provenance is None:
        return True
    values = re.findall(r"'([A-Z_]+)'", match.group(2) or "")
    return provenance in values


# ---------------------------------------------------------------- the policy itself
def test_policy_flag_excludes_cardsight_and_allows_our_own_labels():
    assert policy.TRAINING_ALLOWED_LABEL_SOURCES == {"OUR_SEARCH", "OUR_MODEL_SUGGESTION",
                                                     "OUR_STOCK_PHOTO", "OUR_REJECTION"}
    for provenance in CARDSIGHT_CLASSES:
        assert policy.training_allowed(provenance, "CONFIRMED_TOP") is False
        assert provenance not in policy.allowed_provenances()
    # CardSight suggested, the seller searched our catalogue instead: the label is ours.
    assert policy.training_allowed("CARDSIGHT_CORRECTED_BY_SEARCH", "CORRECTED_BY_SEARCH") is True
    assert policy.label_source("CARDSIGHT_CORRECTED_BY_SEARCH", None) == "OUR_SEARCH"
    assert policy.training_allowed(None, "CORRECTED_BY_SEARCH") is True      # pre-CardSight label
    assert policy.training_allowed("SOMETHING_NEW", "CONFIRMED_TOP") is False  # unknown: never trusted
    assert set(policy.PROVENANCE_CLASSES) >= {*CARDSIGHT_CLASSES, "OUR_SEARCH", "OUR_MODEL_SUGGESTION"}


def test_policy_sql_matches_the_python_policy_for_every_class():
    sql = policy.training_label_sql("f")
    for provenance in [None, *policy.PROVENANCE_CLASSES, "SOMETHING_NEW"]:
        assert allowed_in_sql(sql, provenance) == policy.training_allowed(provenance, "CONFIRMED_TOP")
    with pytest.raises(ValueError):
        policy.training_label_sql("f; drop table x")


def test_widening_needs_only_the_one_flag(monkeypatch):
    widened = policy.TRAINING_ALLOWED_LABEL_SOURCES | {policy.CARDSIGHT_LABEL}
    assert allowed_in_sql(policy.training_label_sql("f", widened), "CARDSIGHT_ACCEPTED") is True
    monkeypatch.setattr(policy, "TRAINING_ALLOWED_LABEL_SOURCES", widened)
    assert policy.training_allowed("CARDSIGHT_ACCEPTED") is True
    assert "CARDSIGHT_ACCEPTED" in policy.training_label_sql("f")


def test_migration_classes_match_the_policy():
    sql = (ROOT / "database" / "migrations" / "20261203090000_recognition_label_provenance.sql").read_text(
        encoding="utf-8")
    listed = set(re.findall(r"'((?:OUR|CARDSIGHT)_[A-Z_]+)'", sql.split("label_provenance_check")[2]))
    # 4 Dec: OUR_AUTO_ACCEPT was added by its own migration (scan auto-accept).
    assert listed == set(policy.PROVENANCE_CLASSES) - {"OUR_AUTO_ACCEPT"}
    latest = (ROOT / "database" / "migrations" / "20261204190000_recognition_auto_accept_provenance.sql").read_text(
        encoding="utf-8")
    assert set(re.findall(r"'((?:OUR|CARDSIGHT)_[A-Z_]+)'", latest.split("label_provenance_check")[2])) == set(
        policy.PROVENANCE_CLASSES)
    assert "drop table" not in sql.lower() and "delete from" not in sql.lower()
    # Nothing CardSight said is given a column.
    assert not re.search(r"add column[^;]*(cardsight_card|cardsight_name|cardsight_number|raw)", sql, re.I)
    migrations = sorted(p.name for p in (ROOT / "database" / "migrations").glob("2026*.sql"))
    assert migrations.count("20261203090000_recognition_label_provenance.sql") == 1
    assert [m for m in migrations if m.startswith("20261203090000")] == [
        "20261203090000_recognition_label_provenance.sql"]
    assert "20261203090000" > "20261202233000"


# ---------------------------------------------------------------- every export
def test_benchmark_candidates_exclude_cardsight_labels():
    sql = bench_api.candidates_sql(True)
    assert "f.label_provenance" in sql
    for provenance in CARDSIGHT_CLASSES:
        assert allowed_in_sql(sql, provenance) is False
    assert allowed_in_sql(sql, "OUR_SEARCH") and allowed_in_sql(sql, None)
    # Before the migration no CardSight label can exist (CardSight cannot be switched on).
    assert "label_provenance" not in bench_api.candidates_sql(False)
    assert "{label" not in sql and "{label" not in bench_api.candidates_sql(False)


@pytest.mark.asyncio
async def test_benchmark_route_uses_the_guarded_query(monkeypatch):
    seen = []

    class Conn:
        async def fetch(self, sql, *args):
            seen.append(sql)
            return []

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield Conn()

    async def admin(conn):
        return {}

    async def ready(conn):
        return True

    monkeypatch.setattr(bench_api, "user_connection", connection)
    monkeypatch.setattr(bench_api, "require_platform_admin", admin)
    monkeypatch.setattr(bench_api, "provenance_ready", ready)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    await bench_api._load_candidates(request, SimpleNamespace(user_id=uuid4()), 5)
    assert allowed_in_sql(seen[0], "CARDSIGHT_ACCEPTED") is False


@pytest.mark.asyncio
async def test_learning_examples_are_never_made_from_cardsight_labels():
    for provenance in CARDSIGHT_CLASSES:
        result = await recognition_learning.materialize_learning_example(
            None, run_id=uuid4(), feedback_id=uuid4(), engine_version="v", label_provenance=provenance)
        assert result["skipped"] and result["reason"] == "LABEL_SOURCE_NOT_TRAINABLE"


@pytest.mark.asyncio
async def test_evaluation_examples_exclude_cardsight_labels(monkeypatch):
    seen = []

    class Conn:
        async def fetch(self, sql, *args):
            seen.append(sql)
            return []

    async def ready(conn):
        return True

    monkeypatch.setattr(rcs, "provenance_ready", ready)
    await recognition_evaluation.load_recognition_evaluation_examples(Conn(), owner_id=uuid4(),
                                                                      dataset_split="HOLDOUT")
    assert "f.id=e.feedback_id" in seen[0]
    assert allowed_in_sql(seen[0], "CARDSIGHT_ACCEPTED") is False


def test_shadow_report_excludes_cardsight_labels_and_computes_no_cardsight_figure():
    sql = shadow.shadow_sql(True)
    for provenance in (*CARDSIGHT_CLASSES, "OUR_REJECTION"):
        assert allowed_in_sql(sql, provenance) is False
    for provenance in ("OUR_SEARCH", "OUR_MODEL_SUGGESTION", "OUR_STOCK_PHOTO", "CARDSIGHT_CORRECTED_BY_SEARCH"):
        assert allowed_in_sql(sql, provenance) is True
    source = (APP / "recognition_shadow_report.py").read_text(encoding="utf-8")
    code = source.split('"""', 2)[2]
    assert "assist_provider" not in code and "CARDSIGHT_ACCEPTED" not in code


@pytest.mark.asyncio
async def test_shadow_route_is_founder_only_and_reports_by_game_and_language(monkeypatch):
    calls = []

    class Conn:
        async def fetch(self, sql, *args):
            calls.append((sql, args))
            return [{"game": "Pokemon", "language": "English", "labelled": 10, "engine_top_right": 7},
                    {"game": "One Piece", "language": "Japanese", "labelled": 4, "engine_top_right": 4}]

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield Conn()

    admins = []

    async def admin(conn):
        admins.append(conn)

    async def ready(conn):
        return True

    monkeypatch.setattr(shadow, "user_connection", connection)
    monkeypatch.setattr(shadow, "require_platform_admin", admin)
    monkeypatch.setattr(shadow, "provenance_ready", ready)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    report = await shadow.shadow_accuracy(request, SimpleNamespace(user_id=uuid4()), days=30)
    assert admins and calls[0][1] == (30,)
    assert report["total"] == {"labelled_scans": 14, "engine_first_suggestion_right": 11, "accuracy": 0.7857}
    assert [(g["game"], g["language"]) for g in report["by_game_language"]] == [
        ("Pokemon", "English"), ("One Piece", "Japanese")]
    flat = str({k: v for k, v in report.items() if k != "note"}).lower()
    assert "cardsight" not in flat


def test_shadow_route_refuses_non_admins():
    source = (APP / "recognition_shadow_report.py").read_text(encoding="utf-8")
    assert "await require_platform_admin(connection)" in source and "readonly_snapshot=True" in source


def test_replay_leaves_out_cardsight_labels_and_refuses_an_export_without_provenance():
    sys.path.insert(0, str(SCRIPTS))
    import recognition_replay

    runs = [{"id": "a", "label": "CARDSIGHT_ACCEPTED", "outcome": "CORRECTED_TO_CANDIDATE", "selected": {"id": 1}},
            {"id": "b", "label": "CARDSIGHT_UNRESOLVED", "outcome": "CONFIRMED_TOP", "selected": {"id": 2}},
            {"id": "c", "label": "OUR_SEARCH", "outcome": "CORRECTED_BY_SEARCH", "selected": {"id": 3}},
            {"id": "d", "label": None, "outcome": "CONFIRMED_TOP", "selected": {"id": 4}}]
    kept, excluded = recognition_replay.usable_runs(runs)
    assert [run["id"] for run in kept] == ["c", "d"] and excluded == 2
    with pytest.raises(recognition_replay.ExportWithoutProvenance):
        recognition_replay.usable_runs([{"id": "x", "outcome": "CONFIRMED_TOP", "selected": {"id": 1}}])
    assert len(recognition_replay.usable_runs([{"id": "x", "outcome": "CONFIRMED_TOP", "selected": {"id": 1}}],
                                              pre_provenance_export=True)[0]) == 1


def test_replay_export_query_in_the_doc_carries_the_label():
    doc = (ROOT / "docs" / "RECOGNITION_SCAN_ACCURACY_20261203.md").read_text(encoding="utf-8")
    assert "'label',fb.label_provenance" in doc


# ---------------------------------------------------------------- founder scoreboard and fixed test set
def test_scoreboard_excludes_cardsight_labels():
    sql = scoreboard.scoreboard_sql(True)
    assert "f.label_provenance" in sql
    for provenance in (*CARDSIGHT_CLASSES, "SOMETHING_NEW"):
        assert allowed_in_sql(sql, provenance) is False
    for provenance in sorted(policy.allowed_provenances()):
        assert allowed_in_sql(sql, provenance) is True
    assert allowed_in_sql(sql, None) is True      # an answer from before the outside helper existed
    # The scan's current answer is taken first and the policy applied to it afterwards, and only answers that
    # passed are joined to the counts: an earlier allowed answer can never stand in for a later CardSight one.
    flat = " ".join(sql.split())
    assert flat.index("distinct on (f.run_id)") < flat.index("fb.label_provenance is null")
    assert "left join counted a on a.run_id=s.id" in flat
    assert not re.search(r"\bfb\.(outcome|selected_catalogue_id)\b", flat.split("select s.game", 1)[1]), \
        "the counts read only the filtered answers"
    # Before the provenance migration the helper cannot have been used, so no CardSight label can exist.
    assert "label_provenance" not in scoreboard.scoreboard_sql(False).replace("null::text as label_provenance", "")
    assert "{label" not in sql and "{label" not in scoreboard.scoreboard_sql(False)


def test_scoreboard_follows_the_one_policy_flag(monkeypatch):
    monkeypatch.setattr(policy, "TRAINING_ALLOWED_LABEL_SOURCES",
                        policy.TRAINING_ALLOWED_LABEL_SOURCES - {"OUR_STOCK_PHOTO"})
    assert allowed_in_sql(scoreboard.scoreboard_sql(True), "OUR_STOCK_PHOTO") is False
    assert allowed_in_sql(scoreboard.freeze_sql(True), "OUR_STOCK_PHOTO") is False


def test_scoreboard_computes_no_cardsight_figure_of_any_kind():
    source = (APP / "recognition_scoreboard.py").read_text(encoding="utf-8")
    code = source.split('"""', 2)[2]
    # It never reads what the helper did for a scan, never names it, and never counts what it left out.
    for forbidden in ("assist", "CARDSIGHT", "CardSight", "suggestion_shown", "consulted", "left_out", "excluded"):
        assert forbidden not in code, forbidden
    assert code.count("cardsight") == 1 and "from .recognition_cardsight import provenance_ready" in code
    assert "label_provenance" not in "".join(scoreboard._Tally().report())
    rows = [{"game": "POKEMON_TCG", "slab": False, "sleeved": False, "status": "NEEDS_REVIEW", "card_number": "1",
             "card_number_confidence": 0.9, "whole_scan_ms": 1, "ai_reading_ms": 1, "capture_quality": None,
             "outcome": None, "answered": False, "sel_rank": None, "first_rank": 1}]
    report = str(scoreboard.build_scoreboard(rows)).lower()
    assert "cardsight" not in report and "assist" not in report and "provenance" not in report
    # A scan whose answer the policy left out looks exactly like a scan with no answer: nothing reveals the count.
    assert scoreboard.build_scoreboard(rows)["total"]["answered"] == 0


def test_scoreboard_and_test_set_routes_refuse_non_admins_before_reading():
    source = (APP / "recognition_scoreboard.py").read_text(encoding="utf-8")
    routes = source.split("@router.")[1:]
    assert len(routes) == 3
    for route in routes:
        assert "await require_platform_admin(connection)" in route
        body = route.split("await require_platform_admin(connection)", 1)[0]
        assert "fetch" not in body and "execute" not in body, "nothing is read before the admin check"


def test_fixed_test_set_never_takes_a_cardsight_label():
    sql = scoreboard.freeze_sql(True)
    assert ",f.label_provenance" in sql
    for provenance in (*CARDSIGHT_CLASSES, "SOMETHING_NEW"):
        assert allowed_in_sql(sql, provenance) is False
    assert allowed_in_sql(sql, "OUR_SEARCH") and allowed_in_sql(sql, "CARDSIGHT_CORRECTED_BY_SEARCH")
    flat = " ".join(sql.split())
    assert flat.index("distinct on (f.run_id)") < flat.index("(l.label_provenance is null")
    assert "label_provenance" not in scoreboard.freeze_sql(False)
    # The benchmark applies the policy again when it reads the set (a label can change after freezing).
    fixed = bench_api.candidates_sql(True, test_set=True)
    assert allowed_in_sql(fixed, "CARDSIGHT_ACCEPTED") is False and "recognition_test_set_runs" in fixed


def test_waiting_list_is_operational_and_exports_no_label_statistics():
    source = (APP / "recognition_picks.py").read_text(encoding="utf-8")
    code = source.split('"""', 2)[2]
    assert "f.owner_id=$1" in picks.WAITING_SQL and "count(" not in picks.WAITING_SQL.lower()
    for forbidden in ("assist", "CARDSIGHT", "label_provenance", "recognition_learning_examples"):
        assert forbidden not in code, forbidden


# Every module that reads scan labels must either be an export guarded by the
# policy, or be listed here as operational (not training/eval) after review.
OPERATIONAL_LABEL_READERS = {
    "recognition.py",          # writes the label, decides provenance, skips learning when not allowed
    "owner_portal_api.py",     # shows a seller their own scans
    "quick_sell.py",           # "this is my card" for selling
    "recognition_cardsight.py",
    "recognition_label_policy.py",
    "recognition_picks.py",    # a seller's own picked-but-not-added scans; counts and exports nothing
    "recognition_cardsight_coverage.py",  # founder coverage check: which sets scans were kept as; no CardSight answer
    # Founder scan bench (8 Dec 2026): feedback only orders the queue (has any / latest date / assisted);
    # no answer is read, shown or exported (tests/test_scan_bench.py). Its own labels are a separate table.
    "scan_bench.py",
}
GUARDED_EXPORTS = {
    "recognition_benchmark_api.py", "recognition_evaluation.py", "recognition_learning.py",
    "recognition_shadow_report.py", "recognition_replay.py",
    "recognition_scoreboard.py",   # founder scoreboard and the fixed test set (package 24-B)
    "recognition_auto_accept.py",  # founder auto-accept replay: truth only through the policy
    "recognition_free_path_benchmark.py",  # founder free-path benchmark: seller answers only through the policy
}


def test_no_new_label_reader_bypasses_the_policy():
    readers = set()
    for path in [*APP.glob("*.py"), *SCRIPTS.glob("*.py")]:
        text = path.read_text(encoding="utf-8")
        if re.search(r"recognition_feedback|recognition_learning_examples", text):
            readers.add(path.name)
    unknown = readers - OPERATIONAL_LABEL_READERS - GUARDED_EXPORTS
    assert not unknown, f"classify these label readers (export guarded by the policy, or operational): {unknown}"
    for name in GUARDED_EXPORTS:
        path = APP / name if (APP / name).exists() else SCRIPTS / name
        text = path.read_text(encoding="utf-8")
        assert "training_label_sql" in text or "training_allowed" in text, name


# ---------------------------------------------------------------- the feedback route
class FeedbackConnection:
    def __init__(self, *, ready: bool, evidence):
        self.ready = ready
        self.evidence = evidence
        self.inserts = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchrow(self, sql, *args):
        if "from tcg.recognition_runs" in sql:
            return {"id": args[0], "owner_id": args[1], "status": "NEEDS_REVIEW",
                    "top_catalogue_id": TOP, "provider_evidence": self.evidence}
        if "insert into tcg.recognition_feedback" in sql:
            self.inserts.append((sql, args))
            return {"id": uuid4(), "outcome": args[2]}
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        if "information_schema.columns" in sql:
            return self.ready
        if "from tcg.recognition_candidates c" in sql and "order by c.rank" in sql:
            return ENGINE_CANDIDATE
        if "exists" in sql:
            return True
        if "select id" in sql and "recognition_feedback" in sql:
            return None
        raise AssertionError(sql)


TOP, ENGINE_CANDIDATE, OWNER = uuid4(), uuid4(), uuid4()


async def post_feedback(monkeypatch, conn, *, outcome, selected, role="PLATFORM_ADMIN"):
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
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)),
                              state=SimpleNamespace(request_id="r"))
    body = recognition.RecognitionFeedbackRequest(outcome=outcome, selected_catalogue_id=selected)
    result = await recognition.record_recognition_feedback(uuid4(), body, request,
                                                           SimpleNamespace(user_id=uuid4()))
    return result, learned


@pytest.mark.asyncio
async def test_feedback_records_cardsight_accepted_and_never_makes_a_learning_example(monkeypatch):
    rcs.reset_provenance_capability()
    conn = FeedbackConnection(ready=True, evidence={"assist": {"provider": "CARDSIGHT", "consulted": True,
                                                               "suggestion_shown": True}})
    selected = uuid4()

    async def accepted(*args, **kwargs):
        return policy.CARDSIGHT_ACCEPTED, "CARDSIGHT"

    monkeypatch.setattr(recognition, "decide_provenance", accepted)
    result, learned = await post_feedback(monkeypatch, conn, outcome="CORRECTED_BY_SEARCH", selected=selected)
    sql, args = conn.inserts[0]
    assert "label_provenance,assist_provider" in sql
    assert args[7:] == ("CARDSIGHT_ACCEPTED", "CARDSIGHT", TOP, ENGINE_CANDIDATE)
    assert learned == [] and result["recorded_learning_example"]["reason"] == "LABEL_SOURCE_NOT_TRAINABLE"
    rcs.reset_provenance_capability()


@pytest.mark.asyncio
async def test_feedback_without_cardsight_records_our_source_and_still_learns(monkeypatch):
    rcs.reset_provenance_capability()
    conn = FeedbackConnection(ready=True, evidence={"items": []})
    result, learned = await post_feedback(monkeypatch, conn, outcome="CORRECTED_BY_SEARCH", selected=uuid4())
    assert conn.inserts[0][1][7:9] == ("OUR_SEARCH", None)
    assert learned and learned[0]["label_provenance"] == "OUR_SEARCH"
    rcs.reset_provenance_capability()


@pytest.mark.asyncio
async def test_feedback_before_the_migration_is_exactly_as_before(monkeypatch):
    rcs.reset_provenance_capability()
    conn = FeedbackConnection(ready=False, evidence={"items": []})
    result, learned = await post_feedback(monkeypatch, conn, outcome="CONFIRMED_TOP", selected=TOP)
    sql, args = conn.inserts[0]
    assert "label_provenance" not in sql and len(args) == 7
    assert learned and learned[0]["label_provenance"] is None
    rcs.reset_provenance_capability()


# ---------------------------------------------------------------- switch off: identical payload
@pytest.mark.asyncio
async def test_run_payload_has_no_assist_key_without_a_live_suggestion(monkeypatch):
    run_id, owner = uuid4(), uuid4()

    class Conn:
        async def fetchrow(self, sql, *args):
            return {"id": run_id, "owner_id": owner, "provider_evidence": {}}

        async def fetch(self, sql, *args):
            return []

    monkeypatch.setattr(rcs.SUGGESTIONS, "entries", {})
    payload = await recognition._run_payload(Conn(), run_id)
    assert "assist_suggestion" not in payload
    rcs.SUGGESTIONS.put(run_id, rcs.Suggestion(owner_id=str(uuid4()), expires_at=rcs.SUGGESTIONS.clock() + 60,
                                               confidence="High", candidate_key="k"))
    payload = await recognition._run_payload(Conn(), run_id)
    assert "assist_suggestion" not in payload  # another owner's entry is never shown
    rcs.SUGGESTIONS.entries.clear()


def test_scan_path_only_touches_cardsight_when_switched_on():
    source = (APP / "recognition.py").read_text(encoding="utf-8")
    start = source.index("cardsight_config = CardSightConfig.from_env()")
    block = source[start:start + 700]
    assert "if cardsight_config.active and cardsight_covered(observation, cardsight_config):" in block
    assert block.index("provenance_ready") > block.index("cardsight_config.active")
    # The long-term scan row gets only the marker, and only when CardSight was used.
    assert '**({"assist": cardsight_marker} if cardsight_marker else {})' in source
    # CardSight's suggestion never becomes a stored candidate.
    insert = source[source.index("insert into tcg.recognition_candidates("):]
    insert = insert[:insert.index("await connection.execute(", 10)]
    assert "cardsight" not in insert.lower()


def test_seller_scan_text_mentions_the_us_recognition_service():
    html = (APP / "static" / "owner.html").read_text(encoding="utf-8")
    assert html.count("may be sent to a card-recognition service in the US") == 2
