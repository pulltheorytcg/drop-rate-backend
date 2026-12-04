"""Package 24-D part 2: short reading first, detail only when the engine uses it.

No network and no AI provider: the real vision client talks to
httpx.MockTransport; whole scans run through the in-memory recorder of the
Magic end-to-end test. No sleeps.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app import recognition, recognition_reading as rr
from app.recognition_engine import (
    _provider_identity_fingerprint,
    _round1_marker_present,
    visual_work_short_circuit_reason,
)
from app.recognition_vision import (
    OBSERVATION_SCHEMA,
    VISION_INSTRUCTIONS,
    OpenAIRecognitionVisionClient,
    RecognitionObservation,
    RecognitionVisionError,
    RecognitionVisionResult,
    RecognitionVisionTelemetry,
    vision_clients_from_settings,
)
from app.settings import Settings

from test_recognition_magic_scan_end_to_end import magic_observation, photo, scanner  # noqa: F401  (fixture)
from test_recognition_scan_speed import base_env
from test_recognition_vision_transport import observation_payload

APP = Path(__file__).resolve().parents[1] / "backend" / "app"


@pytest.fixture(autouse=True)
def clean_state():
    rr.reset_refusals()
    yield
    rr.reset_refusals()


def core_reply(**changes):
    reply = {"obj": "CARD", "obj_c": 99, "game": "One Piece", "game_c": 99, "lang": "English", "lang_c": 98,
             "name": "Nami", "name_c": 97, "name_en": "", "name_en_c": 0, "set_code": "", "set_code_c": 0,
             "set_name": "", "set_name_c": 0, "number": "OP01-016", "number_c": 96, "rarity": "R", "rarity_c": 92,
             "finish": "", "finish_c": 30, "art": "base", "art_c": 85, "type": "Character", "type_c": 97,
             "cost": 1, "cost_c": 96, "power": 2000, "power_c": 96, "colors": ["Red"], "colors_c": 95,
             "marks": [], "quality": "GOOD", "sleeve": True, "concern": False}
    reply.update(changes)
    return reply


def detail_reply(**changes):
    reply = {"effect_text": "[On Play] Look at 5 cards from the top of your deck.", "effect_confidence": 0.9,
             "traits": ["Straw Hat Crew"], "traits_confidence": 0.9, "attributes": ["Special"],
             "attributes_confidence": 0.85, "ocr_lines": ["OP01-016 R"], "visible_markers": [],
             "counterfeit_concerns": [], "notes": []}
    reply.update(changes)
    return reply


def full_reply(**changes):
    return {**observation_payload(), **changes}


class Provider:
    """The AI provider: answers by schema name, counts calls, can fail a schema."""

    def __init__(self, *, core=None, detail=None, full=None, fail=None):
        self.replies = {"tcg_recognition_core": core or core_reply(), "tcg_recognition_detail": detail or detail_reply(),
                        "tcg_recognition_observation": full or full_reply()}
        self.fail = dict(fail or {})
        self.calls: list[str] = []
        self.bodies: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = body["text"]["format"]["name"]
        self.calls.append(name)
        self.bodies.append(body)
        failure = self.fail.get(name)
        if isinstance(failure, Exception):
            raise failure
        if isinstance(failure, int):
            return httpx.Response(failure, json={"error": {"message": "refused", "type": "invalid_request_error"}})
        text = failure if isinstance(failure, str) else json.dumps(self.replies[name])
        return httpx.Response(200, json={
            "id": "resp_" + name, "model": "vision-model", "output_text": text,
            "usage": {"input_tokens": 4000, "output_tokens": 150 if name.endswith("core") else 900, "total_tokens": 5000}})


SETTINGS = SimpleNamespace(openai_api_key="test-key", recognition_model="vision-model", recognition_reading="core_first")


def reader_for(provider: Provider, settings=SETTINGS):
    client = httpx.AsyncClient(transport=httpx.MockTransport(provider.handler))
    primary, first_pass = vision_clients_from_settings(settings, OpenAIRecognitionVisionClient, http_client=client)
    return rr.scan_reader_from_settings(settings, OpenAIRecognitionVisionClient, primary, first_pass, http_client=client)


def reading_of(result):
    return result.telemetry.settings["reading"]


# --- 1. The short request ------------------------------------------------------

def test_the_core_schema_is_strict_short_and_has_none_of_the_long_fields():
    properties = rr.CORE_SCHEMA["properties"]
    assert rr.CORE_SCHEMA["additionalProperties"] is False and rr.CORE_SCHEMA["required"] == list(properties)
    assert rr.DETAIL_SCHEMA["additionalProperties"] is False
    assert rr.DETAIL_SCHEMA["required"] == list(rr.DETAIL_SCHEMA["properties"]) == list(rr.DETAIL_FIELDS)
    for long_field in ("effect", "ocr", "traits", "notes", "attributes", "counterfeit", "book"):
        assert not any(long_field in name for name in properties), long_field
    # What the brief asks the short reading to carry.
    for name in ("obj", "game", "lang", "name", "name_en", "set_code", "number", "rarity", "finish", "quality", "sleeve"):
        assert name in properties
    assert properties["sleeve"] == {"type": "boolean"}
    # No free text longer than a card name; lists are short.
    assert max(value["maxLength"] for value in properties.values() if "maxLength" in value) == 120
    assert properties["marks"]["maxItems"] == 6 and properties["colors"]["maxItems"] == 6
    # Every detail field is a field of the long reading, with the same limits.
    for name in rr.DETAIL_FIELDS:
        assert rr.DETAIL_SCHEMA["properties"][name] == OBSERVATION_SCHEMA["properties"][name]


@pytest.mark.parametrize("reply", [
    core_reply(),
    core_reply(game="Pokemon", lang="Japanese", name="リザードンex", name_en="Charizard ex", name_en_c=90,
               set_code="SV4a", set_code_c=88, number="349/190", rarity="SAR", finish="holo", finish_c=70,
               art="special illustration", type="Pokemon", cost=None, cost_c=0, power=330, colors=["Fire"]),
    core_reply(name="Monkey.D.Luffy", number="OP05-119", rarity="SEC", art="manga parallel",
               marks=["ROUND1", "Treasure Cup 2026 stamp"], type="Character", cost=10, power=12000,
               colors=["Purple"], set_name="Awakening of the New Era", set_name_c=60),
])
def test_a_typical_core_reply_is_under_the_250_token_target(reply):
    compact = json.dumps(reply, ensure_ascii=False, separators=(",", ":"))
    # No tokenizer here. Three characters a token is a deliberately high count
    # for JSON of short keys and numbers (English prose is about four).
    assert len(compact) / 3 < rr.CORE_TARGET_OUTPUT_TOKENS, len(compact)
    long_reply = json.dumps(observation_payload(), separators=(",", ":"))
    assert len(compact) < len(long_reply) * 0.7, "under the long reading even when its effect text is one line"


def test_the_exact_copy_line_is_in_the_new_readings_and_the_long_prompt_is_untouched():
    assert rr.EXACT_COPY_LINE in " ".join(rr.CORE_INSTRUCTIONS.split())
    assert rr.EXACT_COPY_LINE in " ".join(rr.DETAIL_INSTRUCTIONS.split())
    assert "never correct them" in rr.EXACT_COPY_LINE and "exactly" in rr.EXACT_COPY_LINE
    # The long reading's instructions are frozen by their own contract test.
    assert rr.EXACT_COPY_LINE not in " ".join(VISION_INSTRUCTIONS.split())
    for rule in ("Never fill any field from what a guessed number or name", "never a statement that a card is fake",
                 "A translation never changes the card's language", "not an exact-printing match"):
        assert rule in " ".join(rr.CORE_INSTRUCTIONS.split()), rule


@pytest.mark.asyncio
async def test_a_confident_card_is_read_with_one_short_request():
    provider = Provider()
    result = await reader_for(provider).first(photo())
    assert provider.calls == ["tcg_recognition_core"], "no detail and no long reading"
    body = provider.bodies[0]
    assert body["text"]["format"]["schema"] == rr.CORE_SCHEMA and body["text"]["format"]["strict"] is True
    assert body["max_output_tokens"] == rr.CORE_MAX_OUTPUT_TOKENS
    assert body["input"][0]["content"][0]["text"] == rr.CORE_INSTRUCTIONS
    observation = result.observation
    assert isinstance(observation, RecognitionObservation)
    assert (observation.object_type, observation.game, observation.language) == ("CARD", "One Piece", "English")
    assert (observation.name_guess, observation.card_number, observation.rarity_text) == ("Nami", "OP01-016", "R")
    assert (observation.cost, observation.power, observation.colors, observation.card_type_text) == (1, 2000, ["Red"], "Character")
    assert observation.card_number_confidence == 0.96 and observation.object_type_confidence == 0.99
    assert observation.in_sleeve_or_toploader is True and observation.image_quality == "GOOD"
    assert (observation.effect_text, observation.ocr_lines, observation.traits, observation.notes,
            observation.counterfeit_concerns) == ("", [], [], [], [])
    assert reading_of(result) == {"mode": "core", "reasons": [], "core": {
        "request_ms": result.telemetry.request_ms, "output_tokens": 150, "input_tokens": 4000,
        "response_model": "vision-model"}}


def test_bad_core_values_are_bounded_not_trusted():
    fields = rr.core_fields(core_reply(number_c=140, name_c=-5, cost=500, power=-3, name="x" * 500, sleeve="yes",
                                       colors=["a"] * 20, marks=["m"] * 50))
    observation = RecognitionObservation.model_validate(fields)
    assert observation.card_number_confidence == 1.0 and observation.name_confidence == 0.0
    assert (observation.cost, observation.power) == (99, 0)
    assert len(observation.name_guess) == 300 and len(observation.colors) == 8 and len(observation.visible_markers) == 30
    assert observation.in_sleeve_or_toploader is None, "only a real true/false is recorded"
    with pytest.raises(ValueError):
        RecognitionObservation.model_validate(rr.core_fields(core_reply(game="Not A Game")))


# --- 2. Which engine code reads the long fields --------------------------------

def _readers(path: Path, names=frozenset({"observation", "observed", "obs", "self"})) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        fields = {item.attr for item in ast.walk(node) if isinstance(item, ast.Attribute)
                  and item.attr in rr.DETAIL_FIELDS and isinstance(item.value, ast.Name)
                  and item.value.id in names}
        if fields:
            found[node.name] = fields
    return found


def test_the_listed_signals_are_exactly_the_code_that_reads_a_detail_field():
    """A new reader of effect text, OCR lines, traits, attributes, markers,
    notes or concerns must be given its data: add it to DETAIL_SIGNALS and to
    the triggers in recognition_reading.py, then to this list."""
    assert _readers(APP / "recognition_engine.py") == {
        "_provider_identity_fingerprint": set(rr.DETAIL_SIGNALS["identity_fingerprint"]),
        "_round1_marker_present": set(rr.DETAIL_SIGNALS["promotion_marker"]),
        "_observed_promotion_marker": set(rr.DETAIL_SIGNALS["promotion_marker"]),
        "visual_work_short_circuit_reason": set(rr.DETAIL_SIGNALS["counterfeit_review"]),
        "resolve_candidates": set(rr.DETAIL_SIGNALS["counterfeit_review"]),
    }
    vision = _readers(APP / "recognition_vision.py")
    assert vision.pop("_don_card_language_from_print") == set(rr.DETAIL_SIGNALS["don_card_language"])
    # The model's own normaliser, and the fast first pass (long reading only).
    assert set(vision) == {"normalize", "first_pass_unsure_reasons"}
    others = {path.name: found for path in sorted(APP.glob("*.py"))
              if path.name not in {"recognition_engine.py", "recognition_vision.py", "recognition_reading.py"}
              and (found := _readers(path, {"observation", "observed", "obs"}))}
    assert others == {"book_observation.py": {"book_route": set(rr.DETAIL_SIGNALS["book_route"])}}, \
        "no other module reads a detail field of the scan observation"
    assert {field for fields in rr.DETAIL_SIGNALS.values() for field in fields} == set(rr.DETAIL_FIELDS)


# --- 3. Each signal still gets its data when it needs it -----------------------

PROVIDER_ROW = {"name": "Nami", "base_card_id": "OP01-016", "cost": 1, "power": 2000, "card_type": "Character",
                "colors": ["Red"], "attributes": ["Special"], "types": ["Straw Hat Crew"], "rarity": "R",
                "effect": "[On Play] Look at 5 cards from the top of your deck."}


@pytest.mark.asyncio
@pytest.mark.parametrize("number,confidence", [("", 0), ("OP01-0", 60), ("OP01-016", 84)])
async def test_identity_fingerprint_gets_effect_traits_and_attributes_when_the_number_is_unsure(number, confidence):
    provider = Provider(core=core_reply(number=number, number_c=confidence))
    result = await reader_for(provider).first(photo())
    assert provider.calls == ["tcg_recognition_core", "tcg_recognition_detail"], "before any lookup"
    assert provider.bodies[1]["text"]["format"]["schema"] == rr.DETAIL_SCHEMA
    matches = _provider_identity_fingerprint(result.observation, PROVIDER_ROW)["identity_matches"]
    assert {"effect", "traits", "attributes"} <= set(matches) and matches["effect"] == 1.0
    assert reading_of(result)["mode"] == "core+detail" and reading_of(result)["reasons"] == ["CARD_NUMBER_UNSURE"]
    # The identity fields are the short reading's own; the detail call cannot change them.
    assert (result.observation.name_guess, result.observation.card_number) == ("Nami", number)
    assert result.telemetry.request_ms >= reading_of(result)["core"]["request_ms"], "both calls are counted"


@pytest.mark.asyncio
async def test_a_sure_number_needs_no_effect_text_and_the_fingerprint_uses_what_the_core_carries():
    result = await reader_for(Provider()).first(photo())
    matches = _provider_identity_fingerprint(result.observation, PROVIDER_ROW)["identity_matches"]
    assert set(matches) == {"name", "card_number", "cost", "power", "card_type", "colors", "rarity"}
    assert all(value == 1.0 for value in matches.values())


@pytest.mark.asyncio
async def test_a_printed_promo_mark_reaches_the_promotion_gate_from_the_short_reading_alone():
    provider = Provider(core=core_reply(marks=["ROUND1"]))
    result = await reader_for(provider).first(photo())
    assert provider.calls == ["tcg_recognition_core"]
    assert _round1_marker_present(result.observation) is True
    plain = await reader_for(Provider()).first(photo())
    assert _round1_marker_present(plain.observation) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("detail,fail,expected", [
    (detail_reply(counterfeit_concerns=["Font weight differs from the set"]), None, ["Font weight differs from the set"]),
    (detail_reply(), None, [rr.GENERIC_PRINT_CONCERN]),        # the long call could not say what
    (None, 500, [rr.GENERIC_PRINT_CONCERN]),                   # the long call failed
])
async def test_a_print_concern_always_reaches_the_counterfeit_review_gate(detail, fail, expected):
    provider = Provider(core=core_reply(concern=True), detail=detail,
                        fail={"tcg_recognition_detail": fail} if fail else None)
    result = await reader_for(provider).first(photo())
    assert provider.calls == ["tcg_recognition_core", "tcg_recognition_detail"]
    assert result.observation.counterfeit_concerns == expected
    assert visual_work_short_circuit_reason(result.observation, None) == "POTENTIAL_COUNTERFEIT_REVIEW"
    assert "PRINT_CONCERN" in reading_of(result)["reasons"]
    if fail:
        assert reading_of(result)["mode"] == "core" and reading_of(result)["detail_status"] == 500


@pytest.mark.asyncio
@pytest.mark.parametrize("detail,language", [
    (detail_reply(ocr_lines=["ドン!!カード", "DON!! CARD"]), "Japanese"),     # Japanese print
    (detail_reply(ocr_lines=["DON!! CARD"], visible_markers=["EN"]), "English"),
    (detail_reply(ocr_lines=["DON!! CARD"]), "Unknown"),                       # nothing printed says which
])
async def test_a_don_card_language_still_comes_from_the_print(detail, language):
    provider = Provider(core=core_reply(name="DON!! CARD", number="", number_c=0, type="DON!!", lang="English", lang_c=99),
                        detail=detail)
    result = await reader_for(provider).first(photo())
    assert provider.calls == ["tcg_recognition_core", "tcg_recognition_detail"]
    assert "DON_CARD_LANGUAGE" in reading_of(result)["reasons"]
    assert result.observation.language == language


@pytest.mark.asyncio
@pytest.mark.parametrize("core,inventory,reason", [
    (core_reply(obj="BOOK", game="Unknown"), False, "BOOK_FLOW"),
    (core_reply(obj="SEALED_PRODUCT"), False, "SEALED_FLOW"),
    (core_reply(obj="GRADED_CARD"), False, "GRADED_SLAB"),
    (core_reply(obj="UNKNOWN", obj_c=80), False, "OBJECT_TYPE_UNSURE"),
    (core_reply(obj="NONE", obj_c=60), False, "OBJECT_TYPE_UNSURE"),
    (core_reply(obj_c=70), False, "OBJECT_TYPE_UNSURE"),
    (core_reply(), True, "INVENTORY_CHECK"),
    # book_route() reads the long reading's notes for a book called "nothing".
    (core_reply(obj="NONE", obj_c=95, game="Unknown", name="", number="", number_c=0), False, "BOOK_ROUTE_CHECK"),
])
async def test_books_sealed_slabs_unsure_objects_and_inventory_checks_get_the_long_reading(core, inventory, reason):
    provider = Provider(core=core)
    result = await reader_for(provider).first(photo(), inventory_check=inventory)
    assert provider.calls == ["tcg_recognition_core", "tcg_recognition_observation"]
    assert provider.bodies[1]["text"]["format"]["schema"] == OBSERVATION_SCHEMA
    assert provider.bodies[1]["input"][0]["content"][0]["text"] == VISION_INSTRUCTIONS
    assert result.observation == RecognitionObservation.model_validate(full_reply()), "exactly today's reading"
    assert reading_of(result)["mode"] == "core+full" and reason in reading_of(result)["reasons"]


@pytest.mark.asyncio
async def test_a_confident_non_card_of_a_known_game_ends_at_the_short_reading():
    provider = Provider(core=core_reply(obj="NONE", obj_c=95, name="", number="", number_c=0))
    result = await reader_for(provider).first(photo())
    assert provider.calls == ["tcg_recognition_core"]
    assert (result.observation.object_type, result.observation.object_type_confidence) == ("NONE", 0.95)


# --- 4. After the candidates are resolved --------------------------------------

def candidate(number, *, rejected=False):
    return {"hard_rejected": rejected, "candidate_snapshot": {"card_number": number}}


def resolved(top="OP01-016", runner="OP01-017", margin=0.02, decision="NEEDS_REVIEW", rejected=False):
    candidates = [candidate(top, rejected=rejected)] + ([candidate(runner, rejected=rejected)] if runner else [])
    return {"candidates": candidates, "top": candidates[0], "runner_up": candidates[1] if runner else None,
            "margin": margin, "decision": decision}


ROWS = [{"base_card_id": "OP01-016", "effect": "Draw 1 card."}, {"base_card_id": "OP01-017", "types": ["Crew"]}]


@pytest.mark.parametrize("state,rows,expected", [
    (resolved(), ROWS, (None, "TIE_EFFECT_OR_TRAITS")),
    (resolved(margin=0.10), ROWS, (None, None)),                       # the margin is already enough
    (resolved(decision="EXACT_CANDIDATE"), ROWS, (None, None)),
    (resolved(runner="op01-016"), ROWS, (None, None)),                 # two printings of one card: same text
    (resolved(runner=None), ROWS, (None, None)),
    (resolved(), [{"base_card_id": "OP01-016"}], (None, None)),        # nothing to compare the text with
    (resolved(), [{"base_card_id": "OP09-001", "effect": "x"}], (None, None)),
    ({"candidates": [], "top": None, "runner_up": None, "margin": None, "decision": "NO_MATCH"}, ROWS, ("NO_CANDIDATE", None)),
    (resolved(rejected=True), ROWS, ("NO_CANDIDATE", None)),            # every candidate hard-rejected
])
def test_what_the_resolved_candidates_ask_for(state, rows, expected):
    assert rr.late_reason(state, rows, min_margin=0.10) == expected


@pytest.mark.asyncio
async def test_a_tie_gets_the_detail_and_no_candidate_gets_the_long_reading_once():
    provider = Provider()
    reader = reader_for(provider)
    await reader.first(photo())
    tie = await reader.second(photo(), resolved(), ROWS, min_margin=0.10)
    assert provider.calls == ["tcg_recognition_core", "tcg_recognition_detail"]
    assert tie.observation.effect_text.startswith("[On Play]") and reading_of(tie)["reasons"] == ["TIE_EFFECT_OR_TRAITS"]
    assert await reader.second(photo(), resolved(), ROWS, min_margin=0.10) is None, "one second reading a photo"

    other = Provider()
    reader = reader_for(other)
    await reader.first(photo())
    assert await reader.second(photo(), resolved(margin=0.5), ROWS, min_margin=0.10) is None
    assert other.calls == ["tcg_recognition_core"], "nothing asked when nothing would use it"
    nothing = {"candidates": [], "top": None, "runner_up": None, "margin": None, "decision": "NO_MATCH"}
    again = await reader.second(photo(), nothing, [], min_margin=0.10)
    assert other.calls == ["tcg_recognition_core", "tcg_recognition_observation"]
    assert reading_of(again) == {"mode": "core+full", "reasons": ["NO_CANDIDATE"], "core": reading_of(again)["core"]}


@pytest.mark.asyncio
async def test_a_reading_that_already_had_its_second_call_is_not_read_a_third_time():
    provider = Provider(core=core_reply(number_c=50))
    reader = reader_for(provider)
    await reader.first(photo())
    nothing = {"candidates": [], "top": None, "runner_up": None, "margin": None, "decision": "NO_MATCH"}
    assert await reader.second(photo(), nothing, [], min_margin=0.10) is None
    assert provider.calls == ["tcg_recognition_core", "tcg_recognition_detail"]


# --- 5. Provider failures ------------------------------------------------------

@pytest.mark.asyncio
async def test_a_refused_short_request_falls_back_to_the_long_reading_and_is_not_sent_again():
    provider = Provider(fail={"tcg_recognition_core": 400})
    result = await reader_for(provider).first(photo())
    assert provider.calls == ["tcg_recognition_core", "tcg_recognition_observation"]
    assert result.observation == RecognitionObservation.model_validate(full_reply())
    assert reading_of(result) == {"mode": "full", "reasons": ["CORE_READING_REFUSED"]}
    second = reader_for(provider)
    assert second.mode == "full"
    await second.first(photo())
    assert provider.calls[2:] == ["tcg_recognition_observation"], "the refused request is not repeated"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["not json", json.dumps({"obj": "CARD"}), json.dumps(core_reply(game="Chess"))])
async def test_an_invalid_short_reply_falls_back_to_the_long_reading(bad):
    provider = Provider(fail={"tcg_recognition_core": bad})
    result = await reader_for(provider).first(photo())
    assert provider.calls == ["tcg_recognition_core", "tcg_recognition_observation"]
    assert reading_of(result)["reasons"] == ["CORE_READING_INVALID"]
    assert reader_for(provider).mode == "core_first", "one bad reply does not switch the short reading off"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,status", [(429, 429), (503, 503), (httpx.ReadTimeout("slow"), None)])
async def test_rate_limits_timeouts_and_outages_are_reported_as_before_without_a_second_paid_call(failure, status):
    provider = Provider(fail={"tcg_recognition_core": failure})
    with pytest.raises(RecognitionVisionError) as error:
        await reader_for(provider).first(photo())
    assert error.value.status_code == status and error.value.retryable is True
    assert provider.calls == ["tcg_recognition_core"]


@pytest.mark.asyncio
async def test_a_failed_detail_call_leaves_the_short_reading_standing():
    provider = Provider(core=core_reply(number_c=50), fail={"tcg_recognition_detail": httpx.ReadTimeout("slow")})
    result = await reader_for(provider).first(photo())
    assert result.observation.card_number == "OP01-016" and result.observation.effect_text == ""
    assert reading_of(result)["mode"] == "core" and "detail_error" in reading_of(result)


@pytest.mark.asyncio
async def test_a_failed_long_reading_for_a_book_fails_the_scan_as_it_does_today():
    provider = Provider(core=core_reply(obj="BOOK", game="Unknown"), fail={"tcg_recognition_observation": 503})
    with pytest.raises(RecognitionVisionError):
        await reader_for(provider).first(photo())


# --- 6. The setting ------------------------------------------------------------

def test_reading_mode_setting_and_idempotency_keys(monkeypatch):
    base_env(monkeypatch)
    settings = Settings.from_env()
    assert settings.recognition_reading == rr.DEFAULT_READING_MODE == "core_first"
    assert recognition._vision_settings_tag(settings) == "", "default keys are unchanged"
    monkeypatch.setenv("TCG_RECOGNITION_READING", "full")
    full = Settings.from_env()
    assert full.recognition_reading == "full" and recognition._vision_settings_tag(full) == ":rfull"
    monkeypatch.setenv("TCG_RECOGNITION_IMAGE_DETAIL", "low")
    assert recognition._vision_settings_tag(Settings.from_env()) == ":vlow-3000-x-x:rfull"
    monkeypatch.setenv("TCG_RECOGNITION_READING", "short")
    with pytest.raises(RuntimeError, match="TCG_RECOGNITION_READING"):
        Settings.from_env()


@pytest.mark.asyncio
async def test_full_mode_is_the_single_long_request_exactly_as_before():
    provider = Provider()
    reader = reader_for(provider, SimpleNamespace(**{**vars(SETTINGS), "recognition_reading": "full"}))
    assert reader.mode == "full"
    result = await reader.first(photo())
    assert provider.calls == ["tcg_recognition_observation"]
    assert result.telemetry.settings["first_pass"] is None and "reading" not in result.telemetry.settings
    nothing = {"candidates": [], "top": None, "runner_up": None, "margin": None, "decision": "NO_MATCH"}
    assert await reader.second(photo(), nothing, [], min_margin=0.10) is None
    # Settings from before this package, and stand-in clients, also read the long way.
    old = SimpleNamespace(openai_api_key="k", recognition_model="m")
    assert rr.scan_reader_from_settings(old, OpenAIRecognitionVisionClient, object(), None).mode == "full"
    assert rr.scan_reader_from_settings(SETTINGS, lambda **options: object(), object(), None).mode == "full"


# --- 7. Whole scans ------------------------------------------------------------

def telemetry(ms, tokens):
    return RecognitionVisionTelemetry(request_ms=ms, response_id="r", response_model="m", input_tokens=4000,
                                      output_tokens=tokens, total_tokens=4000 + tokens, cached_input_tokens=0,
                                      reasoning_tokens=0, settings={"model": "m"})


def core_from(observation: RecognitionObservation, **changes) -> rr._CoreReading:
    """The short reading of the fixture's card: the same identity fields, none of the long ones."""
    fields = observation.model_dump(mode="json")
    for name in rr.DETAIL_FIELDS:
        fields[name] = [] if isinstance(fields[name], list) else 0.0 if name.endswith("confidence") else ""
    fields.update({"in_sleeve_or_toploader": False, **changes})
    return rr._CoreReading(fields, concern=False)


def core_scanner(scanner, monkeypatch, core, *, full_error=None):  # noqa: F811
    calls = {"core": 0, "detail": 0, "full": 0}

    class Core:
        model = "m"

        async def observe_with_telemetry(self, image):
            calls["core"] += 1
            return RecognitionVisionResult(observation=core, telemetry=telemetry(2_000.0, 150))

    class Detail:
        async def observe_with_telemetry(self, image):
            calls["detail"] += 1
            return RecognitionVisionResult(observation=rr.detail_fields(detail_reply()), telemetry=telemetry(8_000.0, 600))

    class Full:
        model = "m"

        async def observe_with_telemetry(self, image):
            calls["full"] += 1
            if full_error:
                raise full_error
            return RecognitionVisionResult(observation=scanner.observation, telemetry=telemetry(15_000.0, 900))

    monkeypatch.setattr(recognition, "scan_reader_from_settings", lambda *args, **kwargs: rr.ScanReader(
        primary=Full(), core=Core(), detail=Detail(), mode="core_first"))
    return calls


def decided(result):
    run = {key: value for key, value in result["run"].items() if key not in {"id", "idempotency_key", "provider_evidence"}}
    return run, [(item["candidate_key"], item["score"], item["hard_rejected"], item["rejection_reasons"])
                 for item in result["candidates"]]


@pytest.mark.asyncio
async def test_a_core_only_scan_resolves_exactly_as_the_long_reading_does_for_this_card(scanner, monkeypatch):  # noqa: F811
    long_way = await scanner.run()
    assert scanner.vision_calls == 1
    scanner.store.runs.clear(); scanner.store.candidates.clear()

    calls = core_scanner(scanner, monkeypatch, core_from(scanner.observation))
    short_way = await scanner.run()
    assert calls == {"core": 1, "detail": 0, "full": 0} and scanner.vision_calls == 1
    assert decided(short_way) == decided(long_way), "same decision, flags, candidates and scores"
    assert any(not item["hard_rejected"] for item in short_way["candidates"])
    evidence = short_way["run"]["provider_evidence"]
    assert evidence["vision_telemetry"]["settings"]["reading"]["mode"] == "core"
    assert evidence["vision_telemetry"]["output_tokens"] == 150
    assert "vision" in evidence["timings_ms"] and "vision_second" not in evidence["timings_ms"]
    assert len(scanner.store.runs) == 1


@pytest.mark.asyncio
async def test_no_candidate_on_the_short_reading_gets_the_long_reading_in_the_same_scan_row(scanner, monkeypatch):  # noqa: F811
    # The short reading misread the number and name, so nothing is found.
    wrong = core_from(scanner.observation, card_number="999", name_guess="Zzzz Qqqq", set_code="ZZZ")
    calls = core_scanner(scanner, monkeypatch, wrong)
    result = await scanner.run()
    assert calls == {"core": 1, "detail": 0, "full": 1}
    assert len(scanner.store.runs) == 1, "one scan row, not two"
    assert any(not item["hard_rejected"] for item in result["candidates"]), "the long reading found the card"
    evidence = result["run"]["provider_evidence"]
    reading = evidence["vision_telemetry"]["settings"]["reading"]
    assert reading["mode"] == "core+full" and reading["reasons"] == ["NO_CANDIDATE"]
    assert evidence["vision_telemetry"]["request_ms"] == 17_000.0, "what the seller waited for: both calls"
    timings = evidence["timings_ms"]
    assert "first_vision" in timings and "vision_second" in timings and "first_resolve" in timings
    # Each candidate is stored once.
    keys = [item["candidate_key"] for item in scanner.store.candidates]
    assert len(keys) == len(set(keys))


@pytest.mark.asyncio
async def test_a_failed_second_reading_keeps_the_short_readings_result(scanner, monkeypatch):  # noqa: F811
    wrong = core_from(scanner.observation, card_number="999", name_guess="Zzzz Qqqq", set_code="ZZZ")
    calls = core_scanner(scanner, monkeypatch, wrong,
                         full_error=RecognitionVisionError("Recognition vision request timed out", retryable=True))
    result = await scanner.run()
    assert calls == {"core": 1, "detail": 0, "full": 1}
    run = next(iter(scanner.store.runs.values()))
    assert run["status"] != "FAILED" and result["run"]["provider_evidence"]["vision_telemetry"]["settings"]["reading"]["mode"] == "core"


@pytest.mark.asyncio
async def test_the_stored_observation_carries_the_sleeve_answer(scanner, monkeypatch):  # noqa: F811
    core_scanner(scanner, monkeypatch, core_from(scanner.observation, in_sleeve_or_toploader=True))
    seen = {}
    original = recognition.resolve_candidates

    def spy(observation, *args, **kwargs):
        seen["observation"] = observation
        return original(observation, *args, **kwargs)

    monkeypatch.setattr(recognition, "resolve_candidates", spy)
    await scanner.run()
    assert seen["observation"].in_sleeve_or_toploader is True
    assert seen["observation"].model_dump(mode="json")["in_sleeve_or_toploader"] is True
    assert magic_observation().in_sleeve_or_toploader is None, "the long reading does not ask"
