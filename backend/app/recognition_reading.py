"""Short reading first (package 24-D, part 2).

The AI reading took about 15 seconds because its reply was long: full effect
text, up to 40 OCR lines, notes and a confidence for nearly every field. Reply
length sets the time. This module splits the reading in two:

* **core**: what the scan resolves on: object type, game, language, printed
  name (and its English name), set code and name, card number, rarity, finish
  words, art treatment and printed promo/event marks, card type, cost, power,
  colours, image quality, whether the card is in a sleeve or toploader, and
  whether anything about the print looks inconsistent. Short property names
  and whole-number confidences keep the reply well under 250 output tokens.
* **detail**: effect text, OCR lines, traits, attributes, every visible
  marker, notes and counterfeit concerns. Asked for in a second call only when
  the engine would use it (``DETAIL_SIGNALS`` below).

The decision rules are untouched: the same ``RecognitionObservation`` reaches
the same ``resolve_candidates``. Fields the short reading does not ask for are
empty, exactly as when the long reading cannot read them.

Which engine code reads a detail field, and what makes the scan fetch it:

=====================================  ==========================  ==================================
engine code                            detail fields               fetched when
=====================================  ==========================  ==================================
``_provider_identity_fingerprint``     effect_text, traits,        the printed number is missing or
(``discover_provider_evidence``,       attributes                  unsure (< 0.85), or the two best
``score_candidate`` inputs)                                        candidates are tied on cards with
                                                                   different numbers
``_round1_marker_present``,            visible_markers, ocr_lines  never needed: printed promo/event
``_observed_promotion_marker``                                     marks are part of the core reading
                                                                   (``marks`` -> visible_markers)
``resolve_candidates``,                counterfeit_concerns        the core reading notes a print
``visual_work_short_circuit_reason``                               concern
``_don_card_language_from_print``      ocr_lines, visible_markers  a One Piece DON!! card
book flow (``book_route``)             notes, and the whole long   object is a BOOK, or "nothing in
                                       reading                     frame" with no game and no number
sealed flow                            the whole long reading      object is a SEALED_PRODUCT
slab label hints (scanner)             visible_markers             object is a GRADED_CARD
(any)                                  the whole long reading      no candidate, object type unsure,
                                                                   checking an inventory item, or the
                                                                   short reading was refused/invalid
=====================================  ==========================  ==================================

Fail-safe: if the provider refuses the short request or its reply is invalid,
the long reading is used exactly as before, and a refused short request is
not sent again by this process.
"""
from __future__ import annotations

import logging
from typing import Any, Mapping

from .recognition_games import SYSTEM_BY_GAME, collector_key, prompt_game_paragraph
from .recognition_vision import (
    EXACT_COPY_LINE,
    GAME_CHOICES,
    _DON_CARD,
    RecognitionObservation,
    RecognitionVisionError,
    RecognitionVisionResult,
    _snapshot,
    _with_telemetry,
    observe_with_first_pass,
)

logger = logging.getLogger(__name__)

READING_MODES = ("core_first", "full")
DEFAULT_READING_MODE = "core_first"
CORE_MAX_OUTPUT_TOKENS = 1000       # a ceiling, not the length: the schema keeps the reply short
DETAIL_MAX_OUTPUT_TOKENS = 2000
CORE_TARGET_OUTPUT_TOKENS = 250
NUMBER_SURE = 0.85                  # the cut-off provider discovery already uses for the printed number
GENERIC_PRINT_CONCERN = "Possible print or layout inconsistency noted by the short reading."

# Reasons for the long reading in place of the short one.
FULL_BOOK, FULL_SEALED, FULL_SLAB = "BOOK_FLOW", "SEALED_FLOW", "GRADED_SLAB"
FULL_OBJECT, FULL_INVENTORY, FULL_NO_CANDIDATE = "OBJECT_TYPE_UNSURE", "INVENTORY_CHECK", "NO_CANDIDATE"
FULL_BOOK_ROUTE = "BOOK_ROUTE_CHECK"
FULL_CORE_REFUSED, FULL_CORE_INVALID = "CORE_READING_REFUSED", "CORE_READING_INVALID"
# Reasons for the detail call on top of the short reading.
DETAIL_NUMBER, DETAIL_DON, DETAIL_CONCERN, DETAIL_TIE = (
    "CARD_NUMBER_UNSURE", "DON_CARD_LANGUAGE", "PRINT_CONCERN", "TIE_EFFECT_OR_TRAITS")

# engine signal -> the detail fields it reads (kept in step with the engine by
# tests/test_recognition_reading.py).
DETAIL_SIGNALS: dict[str, tuple[str, ...]] = {
    "identity_fingerprint": ("effect_text", "effect_confidence", "traits", "traits_confidence",
                             "attributes", "attributes_confidence"),
    "promotion_marker": ("visible_markers", "ocr_lines"),
    "counterfeit_review": ("counterfeit_concerns",),
    "don_card_language": ("ocr_lines", "visible_markers"),
    "book_route": ("notes",),
}
DETAIL_FIELDS = ("effect_text", "effect_confidence", "traits", "traits_confidence", "attributes",
                 "attributes_confidence", "ocr_lines", "visible_markers", "counterfeit_concerns", "notes")

# Short property name -> RecognitionObservation field. "_c" twins are
# confidences as whole percentages (0-100).
CORE_TEXT = {"name": "name_guess", "name_en": "name_english_guess", "set_code": "set_code",
             "set_name": "set_name_guess", "number": "card_number", "rarity": "rarity_text",
             "finish": "finish_text", "art": "art_treatment_text", "type": "card_type_text"}
CORE_CONFIDENCE = {"obj_c": "object_type_confidence", "game_c": "game_confidence", "lang_c": "language_confidence",
                   "name_c": "name_confidence", "name_en_c": "name_english_confidence",
                   "set_code_c": "set_code_confidence", "set_name_c": "set_name_confidence",
                   "number_c": "card_number_confidence", "rarity_c": "rarity_confidence",
                   "finish_c": "finish_confidence", "art_c": "art_treatment_confidence",
                   "type_c": "card_type_confidence", "cost_c": "cost_confidence", "power_c": "power_confidence",
                   "colors_c": "colors_confidence"}
_PERCENT = {"type": "integer", "minimum": 0, "maximum": 100}
_LANGUAGES = ["English", "Japanese", "Chinese", "Korean", "French", "German", "Italian", "Spanish",
              "Portuguese", "Unknown"]

CORE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "obj": {"type": "string", "enum": ["CARD", "GRADED_CARD", "SEALED_PRODUCT", "BOOK", "NONE", "UNKNOWN"]},
        "obj_c": _PERCENT,
        "game": {"type": "string", "enum": list(GAME_CHOICES)},
        "game_c": _PERCENT,
        "lang": {"type": "string", "enum": _LANGUAGES},
        "lang_c": _PERCENT,
        "name": {"type": "string", "maxLength": 120},
        "name_c": _PERCENT,
        "name_en": {"type": "string", "maxLength": 120},
        "name_en_c": _PERCENT,
        "set_code": {"type": "string", "maxLength": 40},
        "set_code_c": _PERCENT,
        "set_name": {"type": "string", "maxLength": 80},
        "set_name_c": _PERCENT,
        "number": {"type": "string", "maxLength": 40},
        "number_c": _PERCENT,
        "rarity": {"type": "string", "maxLength": 40},
        "rarity_c": _PERCENT,
        "finish": {"type": "string", "maxLength": 60},
        "finish_c": _PERCENT,
        "art": {"type": "string", "maxLength": 60},
        "art_c": _PERCENT,
        "type": {"type": "string", "maxLength": 40},
        "type_c": _PERCENT,
        "cost": {"type": ["integer", "null"], "minimum": 0, "maximum": 99},
        "cost_c": _PERCENT,
        "power": {"type": ["integer", "null"], "minimum": 0, "maximum": 999999},
        "power_c": _PERCENT,
        "colors": {"type": "array", "items": {"type": "string", "maxLength": 20}, "maxItems": 6},
        "colors_c": _PERCENT,
        "marks": {"type": "array", "items": {"type": "string", "maxLength": 40}, "maxItems": 6},
        "quality": {"type": "string", "enum": ["GOOD", "FAIR", "POOR"]},
        "sleeve": {"type": "boolean"},
        "concern": {"type": "boolean"},
    },
}
CORE_SCHEMA["required"] = list(CORE_SCHEMA["properties"])

DETAIL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "effect_text": {"type": "string", "maxLength": 1600},
        "effect_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "traits": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "traits_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "attributes": {"type": "array", "items": {"type": "string"}, "maxItems": 12},
        "attributes_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "ocr_lines": {"type": "array", "items": {"type": "string"}, "maxItems": 40},
        "visible_markers": {"type": "array", "items": {"type": "string"}, "maxItems": 30},
        "counterfeit_concerns": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "notes": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
    },
}
DETAIL_SCHEMA["required"] = list(DETAIL_SCHEMA["properties"])

CORE_INSTRUCTIONS = """
You are the first, short evidence-extraction stage of Drop Rate's collectible
scanner. Report only what is printed and visible in the photograph. Keep every
text value short. Do not transcribe rules text.

obj: the photographed object. CARD, GRADED_CARD (a card inside a grading
slab), SEALED_PRODUCT (booster pack or box, starter deck, tin, case: never an
individual card), BOOK (a physical comic, manga volume or graded comic), NONE
(no collectible in the frame) or UNKNOWN.

{GAME_PARAGRAPH}
lang: the language the card itself is printed in.
name: the name printed on the object, in its original script. name_en: its
established English name only when the printed name is not English and you can
translate it confidently; otherwise empty with confidence 0. A translation
never changes the card's language.
set_code: the short set or expansion code printed on the card as its own
token; empty when none is printed. set_name: the set name only when it is
printed or shown by a legible set mark; otherwise empty.
number: the printed card or collector number. For Yu-Gi-Oh! this is the
printed set code such as LOB-EN001, not the eight-digit passcode.
{EXACT_COPY_LINE}
If the tiny printed number is blurred, give your best literal reading with a
low confidence. Never fill any field from what a guessed number or name
reminds you of.
rarity: the printed rarity mark or wording. finish: finish words only when
printed as text or plainly visible (holo, reverse holo, foil); otherwise
empty. Never decide a Magic finish from a photo.
art: visible special treatment (parallel, alternate art, manga, full art,
promo, stamped), or "base" when ordinary.
marks: every printed collaboration, event, tournament, promo or anniversary
mark, stamp or logo (for example ROUND1), each as short text; for a graded
slab also the grading company, grade and certificate number as printed on the
label. Empty when there are none.
type: the printed card category (Leader, Character, Event, Stage, DON!!,
Pokemon, Trainer, Energy, Creature, ...). cost, power, colors: as printed;
null or empty when not printed or not legible.
quality: GOOD, FAIR or POOR for reading this photo.
sleeve: true when the card is inside a sleeve, toploader or other holder.
concern: true only when the print layout or typography looks visibly
inconsistent. This is an observation, never a statement that a card is fake.

Each *_c value is your confidence in that field as a whole percentage from 0
to 100. It is evidence quality, not permission to approve anything.
A character or name match is not an exact-printing match: preserve
uncertainty rather than guessing. Return only the requested object.
""".strip().replace("{GAME_PARAGRAPH}", prompt_game_paragraph()).replace("{EXACT_COPY_LINE}", EXACT_COPY_LINE)

DETAIL_INSTRUCTIONS = """
You are the second evidence-extraction stage of Drop Rate's collectible
scanner. The card's name and number were already read. Transcribe only what is
visible in the photograph; never fill anything from memory of a known card.
{EXACT_COPY_LINE}

effect_text: the rules or effect text as printed. traits: the printed trait or
type line entries. attributes: printed attribute symbols or words.
ocr_lines: other legible printed lines (copyright line, set line, numbers),
one per entry. visible_markers: every printed collaboration, event,
tournament, promo or anniversary mark, stamp or logo (for example ROUND1), and
for a graded slab the label text.
counterfeit_concerns: observations only, such as visibly inconsistent print
layout or suspicious typography. Never state that a card is counterfeit from a
photo alone. notes: anything else a reviewer should know, briefly.
When something cannot be read, return an empty value and a low confidence.
Return only the requested object.
""".strip().replace("{EXACT_COPY_LINE}", EXACT_COPY_LINE)


def core_fields(parsed: Mapping[str, Any]) -> dict[str, Any]:
    """The short reply as RecognitionObservation fields (detail fields empty)."""
    def percent(key: str) -> float:
        value = parsed.get(key)
        return max(0.0, min(1.0, float(value) / 100.0)) if isinstance(value, (int, float)) else 0.0

    fields: dict[str, Any] = {
        "object_type": parsed.get("obj"),
        "book": None,
        "game": parsed.get("game"),
        "language": parsed.get("lang"),
        "cost": parsed.get("cost") if isinstance(parsed.get("cost"), int) else None,
        "power": parsed.get("power") if isinstance(parsed.get("power"), int) else None,
        "colors": [str(value) for value in (parsed.get("colors") or [])][:8],
        "visible_markers": [str(value) for value in (parsed.get("marks") or [])][:30],
        "image_quality": parsed.get("quality"),
        "in_sleeve_or_toploader": parsed.get("sleeve") if isinstance(parsed.get("sleeve"), bool) else None,
        # Not asked for in the short reading.
        "attributes": [], "attributes_confidence": 0.0, "traits": [], "traits_confidence": 0.0,
        "effect_text": "", "effect_confidence": 0.0, "ocr_lines": [], "counterfeit_concerns": [], "notes": [],
    }
    limits = {name: RecognitionObservation.model_fields[name].metadata for name in CORE_TEXT.values()}
    for short, name in CORE_TEXT.items():
        value = parsed.get(short)
        maximum = next((item.max_length for item in limits[name] if hasattr(item, "max_length")), 300)
        fields[name] = str(value)[:maximum] if isinstance(value, str) else ""
    for short, name in CORE_CONFIDENCE.items():
        fields[name] = percent(short)
    if fields["cost"] is not None:
        fields["cost"] = max(0, min(99, fields["cost"]))
    if fields["power"] is not None:
        fields["power"] = max(0, min(999999, fields["power"]))
    return fields


def detail_fields(parsed: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    limits = {"traits": 20, "attributes": 12, "ocr_lines": 40, "visible_markers": 30,
              "counterfeit_concerns": 20, "notes": 20}
    for name, maximum in limits.items():
        value = parsed.get(name)
        out[name] = [str(item) for item in value][:maximum] if isinstance(value, list) else []
    out["effect_text"] = str(parsed.get("effect_text") or "")[:1600]
    for name in ("effect_confidence", "traits_confidence", "attributes_confidence"):
        value = parsed.get(name)
        out[name] = max(0.0, min(1.0, float(value))) if isinstance(value, (int, float)) else 0.0
    return out


class _CoreReading:
    """What the short call returned: the observation and the fields it was built from."""

    def __init__(self, fields: dict[str, Any], concern: bool):
        self.fields = fields
        self.concern = concern
        self.observation = RecognitionObservation.model_validate(fields)


def merged_observation(core: Mapping[str, Any], detail: Mapping[str, Any], *, concern: bool) -> RecognitionObservation:
    """Core identity fields with the detail call's fields added. Marks from
    both readings are kept; the model's own rules (the DON!! language rule
    among them) run again on the whole."""
    marks = list(dict.fromkeys([*core.get("visible_markers", []), *detail.get("visible_markers", [])]))[:30]
    concerns = list(detail.get("counterfeit_concerns") or [])
    if concern and not concerns:
        # The short reading saw something; the long one could not say what.
        # A person looks at it, as with any noted concern.
        concerns = [GENERIC_PRINT_CONCERN]
    return RecognitionObservation.model_validate(
        {**core, **detail, "visible_markers": marks, "counterfeit_concerns": concerns})


def early_reasons(reading: _CoreReading, *, inventory_check: bool) -> tuple[list[str], list[str]]:
    """(reasons for the long reading, reasons for the detail call) known from the short reading alone."""
    observation = reading.observation
    full: list[str] = []
    if inventory_check:
        full.append(FULL_INVENTORY)
    if observation.object_type == "BOOK":
        full.append(FULL_BOOK)
    elif observation.object_type == "SEALED_PRODUCT":
        full.append(FULL_SEALED)
    elif observation.object_type == "GRADED_CARD":
        full.append(FULL_SLAB)
    elif observation.object_type == "UNKNOWN" or (
            observation.object_type == "NONE" and observation.object_type_confidence < 0.80) or (
            observation.object_type == "CARD" and observation.object_type_confidence < 0.90):
        full.append(FULL_OBJECT)
    elif observation.object_type == "NONE" and observation.game == "Unknown" and not observation.card_number:
        # book_route() recovers a book the reader called "nothing" from the
        # long reading's notes and book evidence: it must have them.
        full.append(FULL_BOOK_ROUTE)
    if full or observation.object_type != "CARD":
        return full, []
    detail: list[str] = []
    if observation.game in SYSTEM_BY_GAME:
        if not observation.card_number or observation.card_number_confidence < NUMBER_SURE:
            detail.append(DETAIL_NUMBER)
        identity = " ".join((observation.card_type_text, observation.name_guess,
                             observation.name_english_guess)).casefold()
        if observation.game.strip().casefold() == "one piece" and _DON_CARD.search(identity):
            detail.append(DETAIL_DON)
    if reading.concern:
        detail.append(DETAIL_CONCERN)
    return full, detail


def late_reason(resolved: Mapping[str, Any], provider_items: list[Mapping[str, Any]], *,
                min_margin: float) -> tuple[str | None, str | None]:
    """(long-reading reason, detail reason) known only after the candidates are resolved."""
    usable = [item for item in resolved.get("candidates") or [] if not item.get("hard_rejected")]
    if not usable:
        return FULL_NO_CANDIDATE, None
    top, runner = resolved.get("top"), resolved.get("runner_up")
    if not top or not runner or resolved.get("decision") == "EXACT_CANDIDATE":
        return None, None
    margin = resolved.get("margin")
    if margin is None or float(margin) >= float(min_margin):
        return None, None

    def number(candidate: Mapping[str, Any]) -> str:
        snapshot = candidate.get("candidate_snapshot") or {}
        return collector_key(snapshot.get("card_number") or snapshot.get("base_card_id"))

    numbers = {number(top), number(runner)}
    if len(numbers) < 2 or "" in numbers:
        # The same card in two printings: effect text and traits are the same
        # on both and cannot separate them.
        return None, None
    informative = any(
        collector_key(item.get("base_card_id")) in numbers and (item.get("effect") or item.get("types"))
        for item in provider_items)
    return (None, DETAIL_TIE) if informative else (None, None)


_CORE_REFUSED: set[str] = set()     # models whose short request the provider refused, this process


def reset_refusals() -> None:
    _CORE_REFUSED.clear()


def _reading_clients(client_factory: Any, model: str, common: Mapping[str, Any]) -> tuple[Any, Any] | None:
    """Short- and detail-reading clients, only for a factory that is a real
    vision client class (it must take the class attributes below). Stand-ins
    used by tests of other code keep the long reading."""
    if not (isinstance(client_factory, type) and hasattr(client_factory, "observation_schema")
            and hasattr(client_factory, "parse_observation")):
        return None

    def parse_core(self, parsed):  # noqa: ANN001
        return _CoreReading(core_fields(parsed), bool(parsed.get("concern")))

    def parse_detail(self, parsed):  # noqa: ANN001
        return detail_fields(parsed)

    core_class = type("CoreReadingClient", (client_factory,), {
        "instructions": CORE_INSTRUCTIONS, "observation_schema": CORE_SCHEMA,
        "schema_name": "tcg_recognition_core", "parse_observation": parse_core})
    detail_class = type("DetailReadingClient", (client_factory,), {
        "instructions": DETAIL_INSTRUCTIONS, "observation_schema": DETAIL_SCHEMA,
        "schema_name": "tcg_recognition_detail", "parse_observation": parse_detail})
    return (core_class(model=model, **{**common, "max_output_tokens": CORE_MAX_OUTPUT_TOKENS}),
            detail_class(model=model, **{**common, "max_output_tokens": DETAIL_MAX_OUTPUT_TOKENS}))


def _call_record(telemetry: Any) -> dict[str, Any]:
    return {"request_ms": getattr(telemetry, "request_ms", None),
            "output_tokens": getattr(telemetry, "output_tokens", None),
            "input_tokens": getattr(telemetry, "input_tokens", None),
            "response_model": getattr(telemetry, "response_model", None)}


class ScanReader:
    """One photo's reading: short first, then detail or the long reading only when needed."""

    def __init__(self, *, primary: Any, first_pass: Any | None = None, core: Any | None = None,
                 detail: Any | None = None, mode: str = "full"):
        self.primary, self.first_pass, self.core, self.detail = primary, first_pass, core, detail
        model = str(getattr(primary, "model", "") or "")
        self.mode = mode if (mode == "core_first" and core is not None and detail is not None
                             and model not in _CORE_REFUSED) else "full"
        self._reading: _CoreReading | None = None
        self._core_call: dict[str, Any] | None = None
        self._core_ms = 0.0
        self.second_done = self.mode == "full"

    # -- records ---------------------------------------------------------
    def _record(self, result: RecognitionVisionResult, reading: str, reasons: list[str],
                extra: Mapping[str, Any] | None = None) -> RecognitionVisionResult:
        settings = dict(getattr(result.telemetry, "settings", None) or _snapshot(self.primary))
        settings["reading"] = {"mode": reading, "reasons": list(reasons),
                               **({"core": self._core_call} if self._core_call else {}), **dict(extra or {})}
        waited = round(self._core_ms + float(getattr(result.telemetry, "request_ms", None) or 0.0), 2)
        changes: dict[str, Any] = {"settings": settings}
        if self._core_call and reading != "core":
            changes["request_ms"] = waited      # what the seller waited for: both calls
        return RecognitionVisionResult(observation=result.observation,
                                       telemetry=_with_telemetry(result.telemetry, **changes))

    async def _full(self, image: Any, reasons: list[str]) -> RecognitionVisionResult:
        self.second_done = True
        result = await observe_with_first_pass(image, primary=self.primary, first_pass=self.first_pass)
        if not self._core_call and not reasons:
            return result                  # the long reading alone: recorded exactly as before
        return self._record(result, "core+full" if self._core_call else "full", reasons)

    async def _with_detail(self, image: Any, reasons: list[str]) -> RecognitionVisionResult:
        self.second_done = True
        reading = self._reading
        assert reading is not None
        try:
            extra = await self.detail.observe_with_telemetry(image)
        except RecognitionVisionError as exc:
            # The scan goes on with the short reading. A noted print concern
            # still sends it to a person.
            logger.warning("RECOGNITION_DETAIL_READING_FAILED status=%s", exc.status_code)
            observation = merged_observation(reading.fields, {}, concern=reading.concern)
            return self._record(
                RecognitionVisionResult(observation=observation, telemetry=self._core_telemetry),
                "core", reasons, {"detail_error": exc.detail, "detail_status": exc.status_code})
        observation = merged_observation(reading.fields, extra.observation, concern=reading.concern)
        return self._record(RecognitionVisionResult(observation=observation, telemetry=extra.telemetry),
                            "core+detail", reasons, {"detail": _call_record(extra.telemetry)})

    # -- the first reading -------------------------------------------------
    async def first(self, image: Any, *, inventory_check: bool = False) -> RecognitionVisionResult:
        if self.mode != "core_first":
            return await self._full(image, [])
        try:
            short = await self.core.observe_with_telemetry(image)
        except RecognitionVisionError as exc:
            refused = exc.status_code is not None and 400 <= exc.status_code < 500 and exc.status_code != 429
            invalid = exc.status_code is None and not exc.retryable
            if not (refused or invalid):
                raise                      # timeout, rate limit, provider down: as for the long reading
            if refused:
                _CORE_REFUSED.add(str(getattr(self.primary, "model", "") or ""))
                logger.warning("RECOGNITION_CORE_READING_REFUSED status=%s", exc.status_code)
            return await self._full(image, [FULL_CORE_REFUSED if refused else FULL_CORE_INVALID])
        self._reading = short.observation
        self._core_telemetry = short.telemetry
        self._core_call = _call_record(short.telemetry)
        self._core_ms = float(getattr(short.telemetry, "request_ms", None) or 0.0)
        full, detail = early_reasons(self._reading, inventory_check=inventory_check)
        if full:
            return await self._full(image, full)
        if detail:
            return await self._with_detail(image, detail)
        return self._record(RecognitionVisionResult(observation=self._reading.observation,
                                                    telemetry=short.telemetry), "core", [])

    # -- after the candidates are resolved -----------------------------------
    async def second(self, image: Any, resolved: Mapping[str, Any], provider_items: list[Mapping[str, Any]], *,
                     min_margin: float) -> RecognitionVisionResult | None:
        """A second reading when the resolved candidates call for one, else None.
        At most one second reading per photo."""
        if self.second_done or self._reading is None:
            return None
        full, detail = late_reason(resolved, provider_items, min_margin=min_margin)
        if full:
            return await self._full(image, [full])
        if detail:
            return await self._with_detail(image, [detail])
        return None


def scan_reader_from_settings(settings: Any, client_factory: Any, primary: Any, first_pass: Any | None,
                              *, http_client: Any | None = None) -> ScanReader:
    mode = str(getattr(settings, "recognition_reading", "full") or "full")
    if mode != "core_first":
        return ScanReader(primary=primary, first_pass=first_pass)
    common: dict[str, Any] = {
        "api_key": settings.openai_api_key,
        "image_detail": getattr(settings, "recognition_image_detail", "high"),
        "reasoning_effort": getattr(settings, "recognition_reasoning_effort", None),
    }
    if http_client is not None:
        common["http_client"] = http_client
    clients = _reading_clients(client_factory, settings.recognition_model, common)
    if clients is None:
        return ScanReader(primary=primary, first_pass=first_pass)
    return ScanReader(primary=primary, first_pass=first_pass, core=clients[0], detail=clients[1], mode="core_first")
