"""Plan 23 WP-S: a Magic scan through the real endpoint function, end to end.

Real: recognize_card, the storage-file index and lookup, grouping, scoring,
resolve_candidates and the response's question list. Faked: the vision call,
the database (an in-memory recorder) and the picture download. No network.
"""
import asyncio
import base64
from contextlib import asynccontextmanager
import io
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import HTTPException
from PIL import Image
import pytest
import pytest_asyncio

from app import r2_first_catalogue as codec
from app import r2_first_service as service
from app import recognition
from app import recognition_r2_reference as scan
from app.recognition_vision import RecognitionVisionResult, RecognitionVisionTelemetry

import plan23_resolver_scenarios as before
from plan23_storage_fixtures import MAGIC, SCRYFALL, build, magic_catalogue, publication
from test_recognition_storage_reference import magic_observation

OWNER, OTHER_OWNER = UUID(int=101), UUID(int=202)
USER = SimpleNamespace(user_id=UUID(int=11))
BOLT = lambda finish: codec.stable_key("mtgjson", "MAGIC_THE_GATHERING", "English", f"mtgjson:bolt-mh2:{finish}")


def photo(shade=120):
    buffer = io.BytesIO()
    image = Image.new("RGB", (320, 448), (shade, 40, 60))
    for x in range(0, 320, 16):
        for y in range(0, 448, 32):
            image.putpixel((x, y), (255 - shade, x % 255, y % 255))
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


class Store:
    def __init__(self):
        self.runs, self.candidates, self.sql, self.links = {}, [], [], {}
        self.publications, self.owner = [], {"id": OWNER, "role": "OWNER"}
        # Whether migration 20261201190000's seller profile rule exists.
        self.profile_rule, self.profile_checks = True, 0


class Connection:
    """Records every statement; only recognition's own tables may be written."""

    def __init__(self, store):
        self.store = store

    def transaction(self):
        @asynccontextmanager
        async def block():
            yield
        return block()

    async def fetchval(self, sql, *args):
        self.store.sql.append(sql)
        if "pg_catalog.pg_policies" in sql:
            assert args == (scan.PROFILE_POLICY,)
            self.store.profile_checks += 1
            if isinstance(self.store.profile_rule, Exception):
                raise self.store.profile_rule
            return self.store.profile_rule
        assert "to_regclass('tcg_private.r2_first_catalogue_publications')" in sql
        return True

    async def fetch(self, sql, *args):
        self.store.sql.append(sql)
        if "from tcg_private.r2_first_catalogue_publications" in sql:
            return list(self.store.publications)
        assert "from tcg_private.r2_first_catalogue_links" in sql and "reference_key=any($1::text[])" in sql
        assert len(args[0]) <= service.REFERENCE_LOOKUP_LIMIT
        return [{"reference_key": key, "catalogue_id": self.store.links[key]}
                for key in args[0] if key in self.store.links]

    async def fetchrow(self, sql, *args):
        self.store.sql.append(sql)
        if "where owner_id=$1 and idempotency_key=$2" in sql:
            return next(({"id": run["id"], "status": run["status"]} for run in self.store.runs.values()
                         if run["owner_id"] == args[0] and run["idempotency_key"] == args[1]), None)
        assert "insert into tcg.recognition_runs" in sql
        run = {"id": uuid4(), "owner_id": args[0], "idempotency_key": args[2], "status": "OBSERVING",
               "risk_flags": [], "decision_reasons": [], "provider_evidence": {}, "top_catalogue_id": None}
        self.store.runs[run["id"]] = run
        return {"id": run["id"]}

    async def execute(self, sql, *args):
        self.store.sql.append(sql)
        if "insert into tcg.recognition_candidates" in sql:
            self.store.candidates.append({
                "id": uuid4(), "run_id": args[0], "candidate_key": args[1], "source_kind": args[2],
                "system_code": args[3], "catalogue_id": args[4], "provider": args[5], "provider_id": args[6],
                "provider_language": args[7], "rank": args[8], "score": float(args[9]), "hard_rejected": args[10],
                "rejection_reasons": json.loads(args[11]), "signals": json.loads(args[12]),
                "candidate_snapshot": json.loads(args[13])})
            return
        assert "update tcg.recognition_runs" in sql
        if "set status='CANDIDATES_READY'" in sql:
            self.store.runs[args[2]].update(status="CANDIDATES_READY", system_code=args[0])
        elif "set status=$1,decision=$1" in sql:
            self.store.runs[args[8]].update(
                status=args[0], decision=args[0], provider_evidence=json.loads(args[1]),
                top_catalogue_id=args[2], decision_reasons=json.loads(args[6]), risk_flags=json.loads(args[7]))
        else:
            run_id = next(value for value in args if value in self.store.runs)
            status = "FAILED" if "status='FAILED'" in sql else "NEEDS_REVIEW" if "status='NEEDS_REVIEW'" in sql else "NO_MATCH"
            self.store.runs[run_id].update(status=status, decision=status, risk_flags=json.loads(args[2]))


@pytest_asyncio.fixture
async def scanner(monkeypatch):
    await service.close()
    scan.reset_profile_capability()
    monkeypatch.setenv("TCG_R2_FIRST_CATALOGUE_ENABLED", "true")
    monkeypatch.delenv(scan.SCAN_SETTING, raising=False)
    monkeypatch.setattr(service, "_load_semaphore", asyncio.Semaphore(1))
    snapshot = await build(magic_catalogue(), MAGIC)
    service._cache[snapshot.manifest_digest] = snapshot
    store = Store()
    store.publications = [publication(snapshot)]
    state = SimpleNamespace(store=store, observation=magic_observation(), vision_calls=0, pictures=[],
                            catalogue=[], picture_error=None, owner_calls=0, owner_switch_after=None)

    @asynccontextmanager
    async def user_connection(pool, user_id, request_id, **options):
        yield Connection(store)

    class Vision:
        def __init__(self, **options):
            pass

        async def observe_with_telemetry(self, image_data_url):
            state.vision_calls += 1
            return RecognitionVisionResult(observation=state.observation, telemetry=RecognitionVisionTelemetry(
                request_ms=1.0, response_id="resp", response_model="model", input_tokens=1, output_tokens=1,
                total_tokens=2, cached_input_tokens=0, reasoning_tokens=0))

    async def owner(connection):
        state.owner_calls += 1
        if state.owner_switch_after is not None and state.owner_calls > state.owner_switch_after:
            return {"id": OTHER_OWNER, "role": "OWNER"}
        return dict(store.owner)

    async def nothing(*args, **kwargs):
        return []

    async def catalogue(*args, **kwargs):
        return [dict(candidate) for candidate in state.catalogue]

    async def noop(*args, **kwargs):
        return None

    async def run_payload(connection, run_id):
        rows = sorted((dict(row) for row in store.candidates if row["run_id"] == run_id), key=lambda row: row["rank"])
        run = dict(store.runs[run_id])
        return {"run": run, "candidates": rows, **recognition._needs_choice(rows),
                "storage_catalogue_notice": recognition._storage_catalogue_notice(run.get("provider_evidence"))}

    async def pictures(url):
        state.pictures.append(url)
        if state.picture_error is not None:
            raise state.picture_error
        return (1, 2, 3, 4)

    monkeypatch.setattr(recognition, "user_connection", user_connection)
    monkeypatch.setattr(recognition, "get_settings", lambda: SimpleNamespace(
        openai_api_key="test", recognition_model="vision-test", recognition_max_image_bytes=10_000_000,
        cardtrader_api_token="", recognition_exact_threshold_bps=9400, recognition_min_margin_bps=800,
        recognition_high_value_review_minor=50_000))
    monkeypatch.setattr(recognition, "OpenAIRecognitionVisionClient", Vision)
    monkeypatch.setattr(recognition, "_owner", owner)
    monkeypatch.setattr(recognition, "close_abandoned_runs", noop)
    monkeypatch.setattr(recognition, "_run_payload", run_payload)
    for name in ("discover_reference_candidate_hints", "discover_learning_candidate_hints",
                 "reference_candidates", "discover_provider_reference_visual_hints"):
        monkeypatch.setattr(recognition, name, nothing)
    monkeypatch.setattr(recognition, "load_catalogue_candidates", catalogue)
    monkeypatch.setattr(recognition, "attach_learning_visual_evidence", noop)
    monkeypatch.setattr(scan, "reference_image_hashes", pictures)

    async def run(image=None, **options):
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                                  state=SimpleNamespace(request_id="request-" + str(len(store.sql))))
        return await recognition.recognize_card(
            recognition.RecognitionRequest(image_data_url=image or photo(), **options), request, USER)

    state.run = run
    yield state
    await service.close()
    snapshot.close()
    scan.reset_profile_capability()


@pytest.mark.asyncio
async def test_magic_scan_returns_the_right_printing_first_needs_review_with_finish_asked(scanner):
    result = await scanner.run()
    run = result["run"]
    assert run["status"] == "NEEDS_REVIEW" and run["system_code"] == "MAGIC_THE_GATHERING"
    assert "UNSUPPORTED_OR_UNKNOWN_GAME" not in run["risk_flags"]
    assert set(run["risk_flags"]) == {"STORAGE_REFERENCE_CANDIDATE", "GAME_PRINTING_VALIDATION_REQUIRED",
                                      "FINISH_CHOICE_REQUIRED"}
    assert run["top_catalogue_id"] is None, "nothing is selected for the seller"
    first = result["candidates"][0]
    card = first["candidate_snapshot"]
    assert (first["rank"], first["hard_rejected"], first["source_kind"]) == (1, False, "PROVIDER")
    assert (card["name"], card["set_id"], card["set_name"], card["card_number"]) == (
        "Lightning Bolt", "MH2", "Modern Horizons 2", "401")
    assert first["system_code"] == "MAGIC_THE_GATHERING" and first["provider"] == "mtgjson"
    assert card["finishes"] == ["etched", "foil", "nonfoil"] and card["variant"] is None
    assert result["needs_choice"] == ["finish"]
    assert result["choices"] == {"finish": [
        {"value": finish, "reference_key": BOLT(finish), "catalogue_id": None}
        for finish in ("etched", "foil", "nonfoil")]}
    assert len(result["candidates"]) == 1, "the printed set code and number named one printing"
    # Pictures: only this scan's candidates, only Scryfall's card-image host.
    assert scanner.pictures == [f"https://cards.scryfall.io/normal/front/1/1/{SCRYFALL['bolt-mh2']}.jpg"]
    evidence = run["provider_evidence"]
    assert evidence["storage_reference_printings"] == 1 and evidence["errors"] == []
    assert result["storage_catalogue_notice"] is None
    assert {"storage_reference", "storage_reference_visual"} <= set(evidence["timings_ms"])
    # Nothing but the scan's own run and candidate rows was written.
    writes = [sql for sql in scanner.store.sql if sql.lstrip().lower().startswith(("insert", "update", "delete"))]
    assert writes and all("tcg.recognition_runs" in sql or "tcg.recognition_candidates" in sql for sql in writes)
    assert not any("catalogue_products" in sql or "inventory_items" in sql or "catalogue_product_profiles" in sql
                   for sql in scanner.store.sql if "pg_catalog.pg_policies" not in sql)
    # The one read about profiles is the capability check of the policy list.
    assert scanner.store.profile_checks == 1

@pytest.mark.asyncio
async def test_the_same_photo_again_replays_the_finished_scan_without_a_second_vision_call(scanner):
    image = photo()
    first = await scanner.run(image)
    rows, statements = len(scanner.store.candidates), len(scanner.store.sql)
    again = await scanner.run(image)
    assert again["run"]["id"] == first["run"]["id"] and again == first
    assert scanner.vision_calls == 1 and len(scanner.store.runs) == 1
    assert len(scanner.store.candidates) == rows, "a retry adds no candidate rows"
    replay = scanner.store.sql[statements:]
    assert not any(sql.lstrip().lower().startswith(("insert", "update")) for sql in replay)
    assert f"recognition:{recognition.ENGINE_VERSION}:vision-test:unassigned:" in next(
        iter(scanner.store.runs.values()))["idempotency_key"]
    # A retry while the first attempt is still running is refused, not doubled.
    next(iter(scanner.store.runs.values()))["status"] = "CANDIDATES_READY"
    with pytest.raises(HTTPException) as busy:
        await scanner.run(image)
    assert busy.value.status_code == 409 and scanner.vision_calls == 1 and len(scanner.store.runs) == 1
    # A different photo is a different scan.
    await scanner.run(photo(shade=30))
    assert scanner.vision_calls == 2 and len(scanner.store.runs) == 2


@pytest.mark.asyncio
async def test_storage_failure_still_returns_the_text_candidates_marked_for_review(scanner, monkeypatch):
    local = before.candidate(game="Magic: The Gathering", system_code="MAGIC_THE_GATHERING",
        name="Lightning Bolt", set_name="Modern Horizons 2", card_number="401", variant="foil",
        rarity="uncommon", language="English", inventory_languages=["English"], taxonomy=[])
    scanner.catalogue = [local]
    for failure in (HTTPException(503, "warming"), codec.R2FirstCatalogueError("corrupt index"),
                    RuntimeError("object storage down"), ConnectionError("database connection lost")):
        async def broken(*args, failure=failure, **kwargs):
            raise failure
        monkeypatch.setattr(service, "reference_lookup", broken)
        result = await scanner.run(photo(shade=len(scanner.store.runs) * 20 + 10))
        run = result["run"]
        assert run["status"] == "NEEDS_REVIEW", type(failure).__name__
        assert [c["candidate_key"] for c in result["candidates"]] == [f"catalogue:{local['catalogue_id']}"]
        assert "GAME_PRINTING_VALIDATION_REQUIRED" in run["risk_flags"]
        assert {"provider": "Storage catalogue", "reason": "STORAGE_CATALOGUE_UNAVAILABLE", "retryable": True} \
            in run["provider_evidence"]["errors"]
        assert run["provider_evidence"]["storage_reference_printings"] == 0
        assert result["needs_choice"] == []
    # With no catalogue card either, the scan ends cleanly rather than failing.
    scanner.catalogue = []
    result = await scanner.run(photo(shade=250))
    assert result["run"]["status"] == "NO_MATCH" and result["candidates"] == []


@pytest.mark.asyncio
async def test_picture_host_failure_still_returns_the_text_candidates_marked_for_review(scanner):
    for failure in (RuntimeError("scryfall unreachable"), asyncio.TimeoutError(), OSError("reset")):
        scanner.picture_error = failure
        result = await scanner.run(photo(shade=len(scanner.store.runs) * 20 + 10))
        run, first = result["run"], result["candidates"][0]
        assert run["status"] == "NEEDS_REVIEW" and result["needs_choice"] == ["finish"]
        assert first["candidate_snapshot"]["set_id"] == "MH2" and not first["hard_rejected"]
        assert first["signals"]["visual"]["available"] is False
        assert {"provider": "Scryfall", "reason": "REFERENCE_IMAGE_UNAVAILABLE", "retryable": True, "count": 1} \
            in run["provider_evidence"]["errors"]


@pytest.mark.asyncio
async def test_a_card_someone_already_confirmed_is_offered_once_with_its_finish_still_asked(scanner):
    confirmed = UUID(int=900)
    scanner.store.links = {BOLT("foil"): confirmed}
    scanner.catalogue = [before.candidate(catalogue_id=confirmed, game="Magic: The Gathering",
        system_code="MAGIC_THE_GATHERING", name="Lightning Bolt", set_name="Modern Horizons 2",
        card_number="401", variant="mtgjson:bolt-mh2:foil", rarity="uncommon", language="English",
        inventory_languages=["English"], taxonomy=[])]
    result = await scanner.run()
    assert [c["source_kind"] for c in result["candidates"]] == ["PROVIDER"], "not listed twice"
    assert result["run"]["top_catalogue_id"] is None, "the confirmed foil copy is not assumed"
    assert result["needs_choice"] == ["finish"]
    assert [(o["value"], o["catalogue_id"]) for o in result["choices"]["finish"]] == [
        ("etched", None), ("foil", str(confirmed)), ("nonfoil", None)]


@pytest.mark.asyncio
async def test_owner_changing_during_a_scan_stores_nothing_for_either_owner(scanner):
    scanner.owner_switch_after = 1  # the first read is the owner; the last is someone else
    with pytest.raises(HTTPException) as changed:
        await scanner.run()
    assert changed.value.status_code == 409 and "Owner context changed" in changed.value.detail
    assert scanner.store.candidates == []
    assert all(run["owner_id"] == OWNER and run["status"] != "NEEDS_REVIEW" for run in scanner.store.runs.values())
    # Another owner scanning the same photo never sees the first owner's run.
    scanner.owner_switch_after, scanner.owner_calls = None, 0
    same_photo = photo(shade=60)
    mine = await scanner.run(same_photo)
    scanner.store.owner = {"id": OTHER_OWNER, "role": "OWNER"}
    theirs = await scanner.run(same_photo)
    assert mine["run"]["id"] != theirs["run"]["id"] and scanner.vision_calls == 3
    assert {run["owner_id"] for run in scanner.store.runs.values()} == {OWNER, OTHER_OWNER}


def test_a_storage_candidate_cannot_be_confirmed_through_the_provider_shortcut():
    """It must go through the catalogue's select/intake, which re-reads the source."""
    strong = {"catalogue_id": None, "candidate_key": "r2:x:" + "a" * 64, "source_kind": "PROVIDER",
              "hard_rejected": False, "provider": "mtgjson", "provider_id": "mtgjson:bolt-mh2",
              "provider_language": "English", "score": 0.99,
              "signals": {"card_number": {"match": 1.0}, "provider": {"match": 1.0}, "language": {"match": 1.0}}}
    assert recognition._candidate_materialization_reason(strong, exact_threshold=0.94) \
        == "STORAGE_REFERENCE_USES_CATALOGUE_SELECT"
    # The pre-existing provider path is untouched for every other candidate.
    assert recognition._candidate_materialization_reason(
        {**strong, "candidate_key": "provider:Punk Records:OP05-119:"}, exact_threshold=0.94) is None


@pytest.mark.asyncio
async def test_confirming_another_owners_scan_is_refused_before_anything_is_written(monkeypatch):
    """Wrong owner on confirm: feedback and the provider shortcut both 404."""
    executed = []

    class OwnedRuns:
        def transaction(self):
            @asynccontextmanager
            async def block():
                yield
            return block()

        async def fetchrow(self, sql, *args):
            executed.append(sql)
            assert "owner_id=$2" in sql or "r.owner_id=$3" in sql, "every run read is owner-scoped"
            return None  # the run belongs to OWNER; this caller is OTHER_OWNER

        async def execute(self, sql, *args):
            raise AssertionError("nothing may be written for another owner's scan: " + sql)

        fetchval = fetch = execute

    @asynccontextmanager
    async def user_connection(pool, user_id, request_id, **options):
        yield OwnedRuns()

    async def other_owner(connection):
        return {"id": OTHER_OWNER, "role": "OWNER"}

    monkeypatch.setattr(recognition, "user_connection", user_connection)
    monkeypatch.setattr(recognition, "_owner", other_owner)
    monkeypatch.setattr(recognition, "get_settings", lambda: SimpleNamespace(recognition_exact_threshold_bps=9400))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="wrong-owner"))
    feedback = recognition.RecognitionFeedbackRequest(outcome="CORRECTED_BY_SEARCH", selected_catalogue_id=uuid4())
    for call in (recognition.record_recognition_feedback(uuid4(), feedback, request, USER),
                 recognition.materialize_provider_candidate(uuid4(), uuid4(), request, USER)):
        with pytest.raises(HTTPException) as refused:
            await call
        assert refused.value.status_code == 404
    assert len(executed) == 2


# --- Safe in either order: migration 20261201190000 absent or present ---------

@pytest.mark.asyncio
async def test_without_the_profile_rule_no_storage_suggestion_is_offered_and_the_reason_is_plain(scanner, monkeypatch):
    """Without the migration a save of a storage suggestion would be refused
    (see the feedback test below), so the scan offers none and says why."""
    looked_up = []

    async def lookup(*args, **kwargs):
        looked_up.append(kwargs)
        return []
    monkeypatch.setattr(service, "reference_lookup", lookup)
    scanner.store.profile_rule = False
    result = await scanner.run()
    run = result["run"]
    assert looked_up == [] and scanner.pictures == [], "the storage catalogue is not read at all"
    assert result["candidates"] == [] and run["status"] == "NO_MATCH"
    assert "STORAGE_REFERENCE_CANDIDATE" not in run["risk_flags"] and result["needs_choice"] == []
    assert run["provider_evidence"]["errors"] == [scan.not_available_notice()]
    assert result["storage_catalogue_notice"] == scan.NOT_AVAILABLE_MESSAGE
    assert "not available yet" in result["storage_catalogue_notice"]
    # A card already in the catalogue is still offered exactly as before.
    local = before.candidate(game="Magic: The Gathering", system_code="MAGIC_THE_GATHERING",
        name="Lightning Bolt", set_name="Modern Horizons 2", card_number="401", variant="foil",
        rarity="uncommon", language="English", inventory_languages=["English"], taxonomy=[])
    scanner.catalogue = [local]
    again = await scanner.run(photo(shade=40))
    assert [c["candidate_key"] for c in again["candidates"]] == [f"catalogue:{local['catalogue_id']}"]
    assert again["run"]["status"] == "NEEDS_REVIEW"


@pytest.mark.asyncio
async def test_the_capability_check_is_cached_fails_closed_and_follows_the_migration(scanner, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(scan, "_monotonic", lambda: clock[0])
    scanner.store.profile_rule = RuntimeError("permission denied for pg_policies")
    first = await scanner.run(photo(shade=10))
    assert first["candidates"] == [] and first["storage_catalogue_notice"] == scan.NOT_AVAILABLE_MESSAGE
    # Cached: a second scan in the same period asks the database nothing more.
    scanner.store.profile_rule = True
    second = await scanner.run(photo(shade=20))
    assert scanner.store.profile_checks == 1 and second["candidates"] == []
    # After the period the migration (now applied) is seen without a redeploy.
    clock[0] += scan.PROFILE_CHECK_SECONDS + 1
    third = await scanner.run(photo(shade=30))
    assert scanner.store.profile_checks == 2
    assert third["needs_choice"] == ["finish"] and third["storage_catalogue_notice"] is None


@pytest.mark.asyncio
async def test_the_off_switch_makes_every_scan_behave_as_before(scanner, monkeypatch):
    for value in ("false", "0", "off", "FALSE"):
        monkeypatch.setenv(scan.SCAN_SETTING, value)
        result = await scanner.run(photo(shade=len(scanner.store.runs) * 20 + 10))
        assert result["candidates"] == [] and result["run"]["status"] == "NO_MATCH"
        assert result["run"]["provider_evidence"]["errors"] == []
        assert result["storage_catalogue_notice"] is None
    assert scanner.store.profile_checks == 0 and scanner.pictures == []
    assert not any("r2_first_catalogue" in sql for sql in scanner.store.sql), "no storage read at all"
    # Browsing's own switch is untouched by this one.
    assert service.enabled() is True
    monkeypatch.setenv(scan.SCAN_SETTING, "true")
    assert scan.storage_reference_available("MAGIC_THE_GATHERING") is True


def test_storage_scans_cover_magic_yugioh_and_lorcana_only():
    assert scan.SCAN_SYSTEMS == {"MAGIC_THE_GATHERING", "YUGIOH", "DISNEY_LORCANA"}
    # Riftbound's only source is deferred pending Riot's permission: no
    # storage catalogue exists for it, so a scan never consults one.
    assert scan.storage_reference_available("RIFTBOUND") is False
    assert scan.storage_reference_available("POKEMON_TCG") is False


@pytest.mark.asyncio
async def test_feedback_refuses_a_search_correction_until_the_card_has_its_profile_row(monkeypatch):
    """The real endpoint: CORRECTED_BY_SEARCH needs a profile row (422 without)."""
    run_id, card = uuid4(), uuid4()
    profiled, written = set(), []

    class Feedback:
        def transaction(self):
            @asynccontextmanager
            async def block():
                yield
            return block()

        async def fetchrow(self, sql, *args):
            if "from tcg.recognition_runs" in sql:
                return {"id": run_id, "owner_id": OWNER, "status": "NEEDS_REVIEW", "top_catalogue_id": None}
            assert "insert into tcg.recognition_feedback" in sql
            written.append(args)
            return {"id": uuid4(), "outcome": args[2], "selected_catalogue_id": args[3]}

        async def fetchval(self, sql, *args):
            if "join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id" in sql:
                return args[0] in profiled
            assert "from tcg.recognition_feedback" in sql
            return None

    @asynccontextmanager
    async def user_connection(pool, user_id, request_id, **options):
        yield Feedback()

    async def owner(connection):
        return {"id": OWNER, "role": "OWNER"}

    async def run_payload(connection, run_id):
        return {"run": {"id": run_id}}

    monkeypatch.setattr(recognition, "user_connection", user_connection)
    monkeypatch.setattr(recognition, "_owner", owner)
    monkeypatch.setattr(recognition, "_run_payload", run_payload)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="feedback"))
    payload = recognition.RecognitionFeedbackRequest(outcome="CORRECTED_BY_SEARCH", selected_catalogue_id=card)
    # Migration absent: the catalogue select added the card but no profile.
    with pytest.raises(HTTPException) as refused:
        await recognition.record_recognition_feedback(run_id, payload, request, USER)
    assert refused.value.status_code == 422 and "recognised catalogue card" in refused.value.detail
    assert written == []
    # Migration present: the select wrote the NEEDS_REVIEW profile; it is recorded.
    profiled.add(card)
    result = await recognition.record_recognition_feedback(run_id, payload, request, USER)
    assert result["recorded_feedback"]["outcome"] == "CORRECTED_BY_SEARCH" and len(written) == 1
    assert result["recorded_learning_example"]["reason"] == "PENDING_DROP_RATE_VERIFICATION"
