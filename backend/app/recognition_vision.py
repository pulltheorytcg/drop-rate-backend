from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field, is_dataclass, replace
from threading import Lock
from typing import Any, Literal, Mapping

import httpx
from pydantic import BaseModel, Field, model_validator
from .recognition_games import SYSTEM_BY_GAME, UNKNOWN_GAME, prompt_game_paragraph
from .book_observation import BookObservation, BOOK_VISION_INSTRUCTIONS


logger = logging.getLogger(__name__)

_SHARED_HTTP_CLIENT: httpx.AsyncClient | None = None
_SHARED_HTTP_CLIENT_LOCK = Lock()


def _shared_http_client() -> httpx.AsyncClient:
    """Reuse keep-alive connections across recognition scans in one API worker."""
    global _SHARED_HTTP_CLIENT
    with _SHARED_HTTP_CLIENT_LOCK:
        if _SHARED_HTTP_CLIENT is None or _SHARED_HTTP_CLIENT.is_closed:
            _SHARED_HTTP_CLIENT = httpx.AsyncClient(
                limits=httpx.Limits(
                    max_connections=20,
                    max_keepalive_connections=10,
                    keepalive_expiry=60.0,
                )
            )
        return _SHARED_HTTP_CLIENT


async def close_shared_vision_http_client() -> None:
    """Close the worker-level transport during FastAPI shutdown."""
    global _SHARED_HTTP_CLIENT
    with _SHARED_HTTP_CLIENT_LOCK:
        client = _SHARED_HTTP_CLIENT
        _SHARED_HTTP_CLIENT = None
    if client is not None and not client.is_closed:
        await client.aclose()


def _optional_int(value: object) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class RecognitionVisionTelemetry:
    request_ms: float
    response_id: str | None
    response_model: str | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cached_input_tokens: int | None
    reasoning_tokens: int | None
    # Which vision settings and model produced this reading (task 17c), so
    # runs made with different settings can be compared from the database.
    settings: dict[str, Any] | None = field(default=None)
    # Provider-seam additions (4 Dec). Left None by the OpenAI reader, so its
    # stored telemetry is unchanged; the Claude reader fills them.
    provider: str | None = field(default=None)
    cache_creation_input_tokens: int | None = field(default=None)
    first_token_ms: float | None = field(default=None)
    identity_fields_ms: float | None = field(default=None)
    # Set only when the main reader failed and the fallback reader answered.
    failover: dict[str, Any] | None = field(default=None)

    def to_dict(self) -> dict[str, Any]:
        data = {
            "request_ms": self.request_ms,
            "response_id": self.response_id,
            "response_model": self.response_model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "reasoning_tokens": self.reasoning_tokens,
        }
        for name in ("provider", "cache_creation_input_tokens", "first_token_ms", "identity_fields_ms", "failover"):
            value = getattr(self, name)
            if value is not None:
                data[name] = value
        if self.settings is not None:
            data["settings"] = dict(self.settings)
        return data


@dataclass(frozen=True, slots=True)
class RecognitionVisionResult:
    observation: "RecognitionObservation"
    telemetry: RecognitionVisionTelemetry


def _telemetry_from_response(
    payload: Mapping[str, Any],
    *,
    request_ms: float,
) -> RecognitionVisionTelemetry:
    usage = payload.get("usage")
    usage_map = usage if isinstance(usage, Mapping) else {}
    input_details = usage_map.get("input_tokens_details")
    input_details_map = input_details if isinstance(input_details, Mapping) else {}
    output_details = usage_map.get("output_tokens_details")
    output_details_map = output_details if isinstance(output_details, Mapping) else {}
    return RecognitionVisionTelemetry(
        request_ms=round(float(request_ms), 2),
        response_id=(
            str(payload.get("id")).strip()
            if payload.get("id") is not None
            else None
        ),
        response_model=(
            str(payload.get("model")).strip()
            if payload.get("model") is not None
            else None
        ),
        input_tokens=_optional_int(usage_map.get("input_tokens")),
        output_tokens=_optional_int(usage_map.get("output_tokens")),
        total_tokens=_optional_int(usage_map.get("total_tokens")),
        cached_input_tokens=_optional_int(input_details_map.get("cached_tokens")),
        reasoning_tokens=_optional_int(output_details_map.get("reasoning_tokens")),
    )


class RecognitionVisionError(RuntimeError):
    def __init__(
        self,
        detail: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.retryable = retryable
        # "RATE_LIMITED" or "QUOTA_EXHAUSTED" when the provider refused for a
        # limit (both are 429: the scan is busy, never "No match found").
        self.limit_kind: str | None = None


# Generated from the registry: never a second hand-written list.
GAME_CHOICES = (*SYSTEM_BY_GAME, UNKNOWN_GAME)
GameName = Literal[GAME_CHOICES]


_DON_CARD = re.compile(r"\bdon\s*!!\s*card\b|^\s*don\s*!!\s*$|ドン\s*[!！]{2}\s*カード")
_JAPANESE_SCRIPT = re.compile(r"[぀-ヿ㐀-鿿ｦ-ﾟ]")


# Answer fields added after the plan 23 contract fixture. Each is optional when
# parsing (an older answer without it still parses) and none feeds card identity.
LATER_OBSERVATION_FIELDS: list[str] = []


class RecognitionObservation(BaseModel):
    object_type: Literal["CARD", "GRADED_CARD", "SEALED_PRODUCT", "BOOK", "NONE", "UNKNOWN"] = "CARD"
    book: BookObservation | None = None
    object_type_confidence: float = Field(default=1.0, ge=0, le=1)
    sealed_product_type: Literal["BOOSTER_PACK", "BOOSTER_BOX", "STARTER_DECK", "COLLECTION", "TIN", "CASE", "OTHER", "UNKNOWN"] = "UNKNOWN"
    sealed_product_type_confidence: float = Field(default=0.0, ge=0, le=1)
    product_code: str = Field(default="", max_length=100)
    product_code_confidence: float = Field(default=0.0, ge=0, le=1)
    # The character or artwork subject printed on sealed packaging (scan test
    # 4 Dec: a tin showed only its artwork, no product code or name).
    art_subject: str = Field(default="", max_length=160)
    art_subject_confidence: float = Field(default=0.0, ge=0, le=1)
    game: GameName
    game_confidence: float = Field(ge=0, le=1)
    language: Literal["English", "Japanese", "Chinese", "Korean", "French", "German", "Italian", "Spanish", "Portuguese", "Unknown"]
    language_confidence: float = Field(ge=0, le=1)
    name_guess: str = Field(max_length=300)
    name_confidence: float = Field(ge=0, le=1)
    # Display-only translation; never substitute for printed-language identity.
    name_english_guess: str = Field(default="", max_length=300)
    name_english_confidence: float = Field(default=0.0, ge=0, le=1)
    set_name_guess: str = Field(max_length=300)
    set_name_confidence: float = Field(ge=0, le=1)
    # The short set/expansion code printed on the card itself (Magic "MH2").
    # Transcribed, never derived from the set name or from memory.
    set_code: str = Field(default="", max_length=40)
    set_code_confidence: float = Field(default=0.0, ge=0, le=1)
    card_number: str = Field(max_length=100)
    card_number_confidence: float = Field(ge=0, le=1)
    cost: int | None = Field(default=None, ge=0, le=99)
    cost_confidence: float = Field(ge=0, le=1)
    power: int | None = Field(default=None, ge=0, le=999999)
    power_confidence: float = Field(ge=0, le=1)
    colors: list[str] = Field(max_length=8)
    colors_confidence: float = Field(ge=0, le=1)
    attributes: list[str] = Field(max_length=12)
    attributes_confidence: float = Field(ge=0, le=1)
    traits: list[str] = Field(max_length=20)
    traits_confidence: float = Field(ge=0, le=1)
    effect_text: str = Field(max_length=1600)
    effect_confidence: float = Field(ge=0, le=1)
    rarity_text: str = Field(max_length=120)
    rarity_confidence: float = Field(ge=0, le=1)
    card_type_text: str = Field(max_length=120)
    card_type_confidence: float = Field(ge=0, le=1)
    art_treatment_text: str = Field(max_length=160)
    art_treatment_confidence: float = Field(ge=0, le=1)
    finish_text: str = Field(max_length=160)
    finish_confidence: float = Field(ge=0, le=1)
    visible_markers: list[str] = Field(max_length=30)
    ocr_lines: list[str] = Field(max_length=40)
    image_quality: Literal["GOOD", "FAIR", "POOR"]
    counterfeit_concerns: list[str] = Field(max_length=20)
    notes: list[str] = Field(max_length=20)
    # A graded slab's label, read for the certificate look-up (scan test 4 Dec):
    # the certificate used to be readable only from free-text markers.
    grader: Literal["PSA", "ACE", "CGC", "BGS", "BVG", "BCCG", "TAG", "Unknown"] = "Unknown"
    certificate_number: str = Field(default="", max_length=40)
    certificate_number_confidence: float = Field(default=0.0, ge=0, le=1)
    grade: str = Field(default="", max_length=40)

    @model_validator(mode="after")
    def normalize(self) -> "RecognitionObservation":
        for field_name in (
            "product_code",
            "art_subject",
            "name_guess",
            "name_english_guess",
            "set_name_guess",
            "set_code",
            "card_number",
            "effect_text",
            "rarity_text",
            "card_type_text",
            "art_treatment_text",
            "finish_text",
            "grade",
        ):
            setattr(self, field_name, " ".join(getattr(self, field_name).strip().split()))
        self.certificate_number = "".join(self.certificate_number.split())
        self.colors = [
            " ".join(str(value).strip().split())[:80]
            for value in self.colors
            if str(value).strip()
        ]
        self.attributes = [
            " ".join(str(value).strip().split())[:80]
            for value in self.attributes
            if str(value).strip()
        ]
        self.traits = [
            " ".join(str(value).strip().split())[:120]
            for value in self.traits
            if str(value).strip()
        ]
        self.visible_markers = [
            " ".join(str(value).strip().split())[:200]
            for value in self.visible_markers
            if str(value).strip()
        ]
        self.ocr_lines = [
            " ".join(str(value).strip().split())[:300]
            for value in self.ocr_lines
            if str(value).strip()
        ]
        self.counterfeit_concerns = [
            " ".join(str(value).strip().split())[:300]
            for value in self.counterfeit_concerns
            if str(value).strip()
        ]
        self.notes = [
            " ".join(str(value).strip().split())[:300]
            for value in self.notes
            if str(value).strip()
        ]
        self._don_card_language_from_print()
        return self

    def _don_card_language_from_print(self) -> None:
        """A One Piece DON!! card's language comes from what is printed, not a guess.

        DON!! cards carry no card number, and Japanese printings also print
        "DON!! CARD" and the turn bonus in English, so the reader reported
        "English" at 0.99 for Japanese DON!! cards whose own OCR lines held the
        katakana "ドン!!" (2 Dec 2026: six Japanese DON!! cards were added as an
        English "DON!! Card" row). The printed evidence decides: Japanese script
        on the card means Japanese, the printed "EN" mark means English, and
        neither means the language is not known. Other cards are untouched
        (their effect text may mention ドン!! in any language).
        """
        if self.game.strip().casefold() != "one piece":
            return
        identity = " ".join((self.card_type_text, self.name_guess, self.name_english_guess)).casefold()
        if not _DON_CARD.search(identity):
            return
        printed = [self.name_guess, *self.ocr_lines, *self.visible_markers]
        japanese = any(_JAPANESE_SCRIPT.search(value) for value in printed)
        english_mark = any(value.strip().upper() == "EN" for value in printed)
        if japanese and not english_mark:
            self.language, self.language_confidence = "Japanese", min(max(self.language_confidence, 0.9), 0.95)
        elif english_mark and not japanese:
            self.language = "English"
        else:
            self.language, self.language_confidence = "Unknown", 0.0



_CONFIDENCE_FIELDS = (
    "object_type_confidence",
    "sealed_product_type_confidence",
    "product_code_confidence",
    "art_subject_confidence",
    "game_confidence",
    "language_confidence",
    "name_confidence",
    "name_english_confidence",
    "set_name_confidence",
    "set_code_confidence",
    "card_number_confidence",
    "cost_confidence",
    "power_confidence",
    "colors_confidence",
    "attributes_confidence",
    "traits_confidence",
    "effect_confidence",
    "rarity_confidence",
    "card_type_confidence",
    "art_treatment_confidence",
    "finish_confidence",
    "certificate_number_confidence",
)

_STRING_LIMITS = {
    "product_code": 100,
    "art_subject": 160,
    "name_guess": 300,
    "name_english_guess": 300,
    "set_name_guess": 300,
    "set_code": 40,
    "card_number": 100,
    "effect_text": 1600,
    "rarity_text": 120,
    "card_type_text": 120,
    "art_treatment_text": 160,
    "finish_text": 160,
    "certificate_number": 40,
    "grade": 40,
}

_LIST_LIMITS = {
    "colors": 8,
    "attributes": 12,
    "traits": 20,
    "visible_markers": 30,
    "ocr_lines": 40,
    "counterfeit_concerns": 20,
    "notes": 20,
}


def _repair_observation_payload(parsed: Mapping[str, Any]) -> dict[str, Any]:
    """Bound provider output to the same limits already enforced by our model.

    The OpenAI structured-output schema historically omitted several Pydantic
    max/min constraints. A response could therefore satisfy the provider schema
    but still fail local validation because of a 1.00001 confidence, oversized
    OCR list, or long free-text field. This helper only clamps/truncates those
    representational overflows; it never invents identity fields.
    """

    repaired = dict(parsed)
    for field_name in _CONFIDENCE_FIELDS:
        value = repaired.get(field_name)
        if isinstance(value, (int, float)):
            repaired[field_name] = max(0.0, min(1.0, float(value)))

    for field_name, max_length in _STRING_LIMITS.items():
        value = repaired.get(field_name)
        if isinstance(value, str):
            repaired[field_name] = value[:max_length]

    for field_name, max_items in _LIST_LIMITS.items():
        value = repaired.get(field_name)
        if isinstance(value, list):
            repaired[field_name] = value[:max_items]

    cost = repaired.get("cost")
    if isinstance(cost, int):
        repaired["cost"] = max(0, min(99, cost))
    power = repaired.get("power")
    if isinstance(power, int):
        repaired["power"] = max(0, min(999999, power))
    return repaired


OBSERVATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "object_type": {"type": "string", "enum": ["CARD", "GRADED_CARD", "SEALED_PRODUCT", "BOOK", "NONE", "UNKNOWN"]},
        "book": {"anyOf": [{"$ref": "#/$defs/BookObservation"}, {"type": "null"}]},
        "object_type_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "sealed_product_type": {"type": "string", "enum": ["BOOSTER_PACK", "BOOSTER_BOX", "STARTER_DECK", "COLLECTION", "TIN", "CASE", "OTHER", "UNKNOWN"]},
        "sealed_product_type_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "product_code": {"type": "string", "maxLength": 100},
        "product_code_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "art_subject": {"type": "string", "maxLength": 160},
        "art_subject_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "game": {"type": "string", "enum": list(GAME_CHOICES)},
        "game_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "language": {"type": "string", "enum": ["English", "Japanese", "Chinese", "Korean", "French", "German", "Italian", "Spanish", "Portuguese", "Unknown"]},
        "language_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "name_guess": {"type": "string", "maxLength": 300},
        "name_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "name_english_guess": {"type": "string", "maxLength": 300},
        "name_english_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "set_name_guess": {"type": "string", "maxLength": 300},
        "set_name_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "set_code": {"type": "string", "maxLength": 40},
        "set_code_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "card_number": {"type": "string", "maxLength": 100},
        "card_number_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "cost": {"type": ["integer", "null"], "minimum": 0, "maximum": 99},
        "cost_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "power": {"type": ["integer", "null"], "minimum": 0, "maximum": 999999},
        "power_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "colors": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
        "colors_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "attributes": {"type": "array", "items": {"type": "string"}, "maxItems": 12},
        "attributes_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "traits": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "traits_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "effect_text": {"type": "string", "maxLength": 1600},
        "effect_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "rarity_text": {"type": "string", "maxLength": 120},
        "rarity_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "card_type_text": {"type": "string", "maxLength": 120},
        "card_type_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "art_treatment_text": {"type": "string", "maxLength": 160},
        "art_treatment_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "finish_text": {"type": "string", "maxLength": 160},
        "finish_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "visible_markers": {"type": "array", "items": {"type": "string"}, "maxItems": 30},
        "ocr_lines": {"type": "array", "items": {"type": "string"}, "maxItems": 40},
        "image_quality": {"type": "string", "enum": ["GOOD", "FAIR", "POOR"]},
        "counterfeit_concerns": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "notes": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        "grader": {"type": "string", "enum": ["PSA", "ACE", "CGC", "BGS", "BVG", "BCCG", "TAG", "Unknown"]},
        "certificate_number": {"type": "string", "maxLength": 40},
        "certificate_number_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "grade": {"type": "string", "maxLength": 40},
    },
    "required": [
        "object_type",
        "book",
        "object_type_confidence",
        "sealed_product_type",
        "sealed_product_type_confidence",
        "product_code",
        "product_code_confidence",
        "art_subject",
        "art_subject_confidence",
        "game",
        "game_confidence",
        "language",
        "language_confidence",
        "name_guess",
        "name_confidence",
        "name_english_guess",
        "name_english_confidence",
        "set_name_guess",
        "set_name_confidence",
        "set_code",
        "set_code_confidence",
        "card_number",
        "card_number_confidence",
        "cost",
        "cost_confidence",
        "power",
        "power_confidence",
        "colors",
        "colors_confidence",
        "attributes",
        "attributes_confidence",
        "traits",
        "traits_confidence",
        "effect_text",
        "effect_confidence",
        "rarity_text",
        "rarity_confidence",
        "card_type_text",
        "card_type_confidence",
        "art_treatment_text",
        "art_treatment_confidence",
        "finish_text",
        "finish_confidence",
        "visible_markers",
        "ocr_lines",
        "image_quality",
        "counterfeit_concerns",
        "notes",
        "grader",
        "certificate_number",
        "certificate_number_confidence",
        "grade",
    ],
}
LATER_OBSERVATION_FIELDS += ["grader", "certificate_number", "certificate_number_confidence", "grade"]
_book_schema = BookObservation.model_json_schema()
OBSERVATION_SCHEMA["$defs"] = {**_book_schema.pop("$defs"), "BookObservation": _book_schema}
LATER_OBSERVATION_FIELDS += ["art_subject", "art_subject_confidence"]


VISION_INSTRUCTIONS = """
You are the evidence-extraction stage of Drop Rate's collectible recognition system.

First classify the photographed object itself. object_type must be CARD, GRADED_CARD,
SEALED_PRODUCT, BOOK, NONE or UNKNOWN. Physical comics, manga volumes and graded
comic books are BOOK even when the user opened the default card scanner. They
are never NONE or UNKNOWN merely because they are not trading cards. For BOOK,
fill the nested book evidence from this same photo, set game=Unknown and leave
card-only fields empty/zero. Do not put a comic issue number in card_number.
For all other object types, book must be null. Manga artwork on a trading card
does not make that card a book. A booster wrapper, booster box, starter deck,
collection box, tin or case is SEALED_PRODUCT and must never be interpreted as an
individual card merely because card artwork or characters are printed on its packaging.
Use NONE when no collectible is actually present in the scan guide.

For SEALED_PRODUCT, identify the visible sealed_product_type and transcribe any
manufacturer/set product code such as OP-17 into product_code. Keep card-only fields
empty or low-confidence unless they are genuinely printed as packaging metadata.
Put the main character or artwork subject shown on sealed packaging in
art_subject (for example the character's printed or well-known name), with
art_subject_confidence. Leave it empty with confidence 0 for every other object.
For CARD or GRADED_CARD, use product_code as an empty string and
sealed_product_type=UNKNOWN.

Analyse only what is visible in the supplied photograph. Do not decide whether
the card is safe to publish, price, buy, sell, grade, or certify as authentic.
Do not invent unreadable text. When a field cannot be established from the image,
return an empty string or Unknown and lower the corresponding confidence.

Keep name_guess as the name actually printed on the object, in its original
script. When the name is in Japanese, Korean or another non-English language,
put the established English character/card name in name_english_guess only if
it can be translated confidently from the visible name; otherwise leave it
empty with confidence 0. An English display translation NEVER changes the
physical card's language and must not be used as an exact-printing match.
Do not infer a set, variant, rarity or edition from a translated name.

CRITICAL: extract every field independently from pixels. A guessed card number must
never be used to fill or "correct" the set, colour, rarity, traits, effect, power,
cost, card type, art treatment or any other field from prior knowledge. Likewise,
do not choose a card number because other visible fields remind you of a known card.
If the tiny printed ID is blurred, return the best literal OCR guess with appropriately
low confidence while preserving independently visible collaboration/event marks such
as ROUND1, tournament stamps, promo logos or anniversary marks. Do not infer metadata
from that OCR guess.

{GAME_PARAGRAPH}
set_code is the short set/expansion code printed on the card as its own token
(for example Magic's three-to-five character code beside the collector number).
Transcribe it only when it is printed and legible; never derive it from the set
name, the artwork or memory. Otherwise return an empty string with confidence 0.
For Magic: The Gathering, transcribe the printed collector number as card_number
and the printed set code as set_code. Do not decide foil, non-foil or etched from
a photograph: leave finish_text empty unless the finish is printed as text.
For Yu-Gi-Oh!, transcribe the printed set code (e.g. LOB-EN001) as card_number,
not the eight-digit gameplay passcode; preserve edition, region and rarity clues.
For Riftbound preserve the complete printed set/card identifier and art markers.
For Lorcana preserve collector number, set code, subtitle and language clues.
For GRADED_CARD, also transcribe the grading label: grader is the grading company
named on the label (or Unknown), certificate_number is the label's certificate or
serial number digits exactly as printed, and grade is the grade as printed (for
example "GEM MT 10" or "10"). Never infer a certificate from a barcode you cannot
read. For every other object type use grader=Unknown, empty strings and 0.
For Naruto preserve Kayou wave/tier/rarity codes and distinguish legacy Bandai
from the upcoming game. For Dragon Ball distinguish Masters from Fusion World.
For Pokemon, distinguish English vs Japanese, collector number, set clues, rarity
wording/symbols, card category, holo/reverse-holo/normal clues and visible special
art treatment when possible.
For One Piece, distinguish English vs Japanese, printed card ID, Leader/Character/
Event/Stage/DON!! category, printed rarity, and visible signs of base, parallel,
alternate-art, manga/super-parallel, SP/promo/reprint treatment when visible.
Also extract visible cost, power, card colour(s), attribute(s), trait/type line and
rules/effect text. These fields are important identity fingerprints when glare or
a sleeve makes the tiny printed card ID unreadable. Transcribe only what is visible.

A character/name match is not an exact-printing match. Two cards with the same
name and number can be different printings. Preserve uncertainty rather than
guessing. Confidence is probability-like evidence quality from 0 to 1, not a
permission to auto-approve.

Counterfeit concerns are observations only (for example visibly inconsistent print
layout or suspicious typography). Never state that a card is counterfeit from a
photo alone.

Return only the requested structured object.
""".strip().replace("{GAME_PARAGRAPH}", prompt_game_paragraph()) + "\n\nWhen object_type=BOOK, follow these book evidence rules:\n" + BOOK_VISION_INSTRUCTIONS


IMAGE_DETAILS = ("high", "auto", "low")
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high")
DEFAULT_IMAGE_DETAIL = "high"
DEFAULT_MAX_OUTPUT_TOKENS = 3000
# OpenAI reasoning models (o-series and GPT-5 onwards) take reasoning.effort;
# GPT-4o/4.1 and "-chat" models reject the parameter. Any other model gets no
# reasoning parameter at all, so the setting cannot break today's model.
_REASONING_MODEL = re.compile(r"^(o[1-9]|gpt-([5-9]|[1-9][0-9]))([.-]|$)", re.IGNORECASE)


# (model, effort) pairs the provider refused in this process: not sent again
# until restart, so a wrong setting costs one refused request, not one per scan.
_REFUSED_REASONING: set[tuple[str, str]] = set()


_REASONING_REFUSAL_CODES = {"unsupported_parameter", "unsupported_value"}
_REASONING_IN_MESSAGE = re.compile(r"unsupported (?:parameter|value)\W+(?:'|\")?reasoning\b", re.IGNORECASE)


def refuses_reasoning_parameter(response: Any) -> bool:
    """True only when a 400 error body names the reasoning parameter.

    OpenAI errors look like {"error": {"message", "type", "param", "code"}}.
    Matched conservatively: ``param`` is ``reasoning`` / ``reasoning.effort``,
    or the code says unsupported parameter/value and the message names
    reasoning. Anything else (no body, another parameter, an image problem)
    is not a reasoning refusal.
    """
    try:
        payload = response.json()
    except (ValueError, AttributeError):
        return False
    error = payload.get("error") if isinstance(payload, Mapping) else None
    if not isinstance(error, Mapping):
        return False
    param = str(error.get("param") or "").strip().casefold()
    code = str(error.get("code") or "").strip().casefold()
    message = str(error.get("message") or "")
    if param:
        return param == "reasoning" or param.startswith("reasoning.")
    if code in _REASONING_REFUSAL_CODES and "reasoning" in message.casefold():
        return True
    return bool(_REASONING_IN_MESSAGE.search(message))


def model_accepts_reasoning_effort(model: str) -> bool:
    name = str(model or "").strip()
    return bool(_REASONING_MODEL.match(name)) and "chat" not in name.casefold()


def _output_text(payload: Mapping[str, Any]) -> str:
    direct = payload.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct
    output = payload.get("output")
    if not isinstance(output, list):
        return ""
    for item in output:
        if not isinstance(item, Mapping) or item.get("type") != "message":
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if (
                isinstance(part, Mapping)
                and part.get("type") == "output_text"
                and isinstance(part.get("text"), str)
                and part["text"].strip()
            ):
                return part["text"]
    return ""


def _openai_error_code(response: Any) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    error = payload.get("error") if isinstance(payload, Mapping) else None
    code = error.get("code") if isinstance(error, Mapping) else None
    return str(code) if code else None


class OpenAIRecognitionVisionClient:
    provider = "OpenAI"
    instructions = VISION_INSTRUCTIONS
    observation_schema = OBSERVATION_SCHEMA
    schema_name = "tcg_recognition_observation"
    max_output_tokens = 3000

    def parse_observation(self, parsed):
        return RecognitionObservation.model_validate(_repair_observation_payload(parsed))

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_seconds: float = 45.0,
        base_url: str = "https://api.openai.com/v1",
        http_client: httpx.AsyncClient | None = None,
        image_detail: str = DEFAULT_IMAGE_DETAIL,
        max_output_tokens: int | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("OpenAI API key is required")
        if not model.strip():
            raise ValueError("Recognition model is required")
        detail = str(image_detail or DEFAULT_IMAGE_DETAIL).strip().casefold()
        if detail not in IMAGE_DETAILS:
            raise ValueError(f"image_detail must be one of {IMAGE_DETAILS}")
        effort = str(reasoning_effort or "").strip().casefold() or None
        if effort is not None and effort not in REASONING_EFFORTS:
            raise ValueError(f"reasoning_effort must be one of {REASONING_EFFORTS}")
        tokens = self.max_output_tokens if max_output_tokens is None else int(max_output_tokens)
        if tokens < 1:
            raise ValueError("max_output_tokens must be positive")
        self._api_key = api_key.strip()
        self._model = model.strip()
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = float(timeout_seconds)
        self._timeout = httpx.Timeout(timeout_seconds)
        self._http_client = http_client
        self._image_detail = detail
        self._max_output_tokens = tokens
        self._reasoning_requested = effort
        # Sent only when set AND the model is one that takes the parameter.
        self._reasoning_effort = effort if effort and model_accepts_reasoning_effort(self._model) else None
        self._reasoning_rejected = bool(
            self._reasoning_effort and (self._model, self._reasoning_effort) in _REFUSED_REASONING
        )

    @property
    def model(self) -> str:
        return self._model

    def settings_snapshot(self) -> dict[str, Any]:
        """The request settings, recorded with each reading (no secrets)."""
        return {
            "model": self._model,
            "image_detail": self._image_detail,
            "max_output_tokens": self._max_output_tokens,
            "reasoning_effort_requested": self._reasoning_requested,
            "reasoning_effort_sent": None if self._reasoning_rejected else self._reasoning_effort,
            "reasoning_effort_rejected": self._reasoning_rejected,
            "timeout_seconds": self._timeout_seconds,
        }

    async def observe(self, image_data_url: str) -> RecognitionObservation:
        result = await self.observe_with_telemetry(image_data_url)
        return result.observation

    async def observe_with_telemetry(
        self,
        image_data_url: str,
    ) -> RecognitionVisionResult:
        body = {
            "model": self._model,
            "store": False,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": self.instructions},
                        *[{
                            "type": "input_image",
                            "image_url": url,
                            "detail": self._image_detail,
                        } for url in (image_data_url if isinstance(image_data_url, list) else [image_data_url])],
                    ],
                }
            ],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": self.schema_name,
                    "strict": True,
                    "schema": self.observation_schema,
                }
            },
            "max_output_tokens": self._max_output_tokens,
        }
        if self._reasoning_effort and not self._reasoning_rejected:
            body["reasoning"] = {"effort": self._reasoning_effort}
        request_started = time.perf_counter()
        try:
            response = await self._post(body)
            if response.status_code == 400 and "reasoning" in body and refuses_reasoning_parameter(response):
                # The provider said, by name, that it refuses the reasoning
                # setting (a refused request is not a reading). Send the same
                # request once without it, exactly as before the setting
                # existed, and record that. Any other 400 (a bad photo, a
                # schema problem) is reported as before and changes nothing.
                logger.warning(
                    "RECOGNITION_REASONING_EFFORT_REJECTED model=%s effort=%s",
                    self._model,
                    self._reasoning_effort,
                )
                self._reasoning_rejected = True
                _REFUSED_REASONING.add((self._model, str(self._reasoning_effort)))
                body.pop("reasoning", None)
                request_started = time.perf_counter()
                response = await self._post(body)
        except httpx.TimeoutException as exc:
            raise RecognitionVisionError(
                "Recognition vision request timed out",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise RecognitionVisionError(
                "Recognition vision request failed",
                retryable=True,
            ) from exc

        if response.status_code == 429:
            error = RecognitionVisionError(
                "Recognition vision rate limit reached",
                status_code=429,
                retryable=True,
            )
            error.limit_kind = "QUOTA_EXHAUSTED" if _openai_error_code(response) == "insufficient_quota" else "RATE_LIMITED"
            raise error
        if 400 <= response.status_code < 500:
            raise RecognitionVisionError(
                "Recognition vision request was rejected",
                status_code=response.status_code,
            )
        if response.status_code >= 500:
            raise RecognitionVisionError(
                "Recognition vision provider is unavailable",
                status_code=response.status_code,
                retryable=True,
            )

        request_ms = (time.perf_counter() - request_started) * 1000
        try:
            payload = response.json()
        except ValueError as exc:
            raise RecognitionVisionError("Recognition vision returned invalid JSON") from exc

        telemetry = _telemetry_from_response(payload, request_ms=request_ms)
        logger.info(
            "Recognition vision provider request_ms=%s response_id=%s model=%s "
            "input_tokens=%s output_tokens=%s cached_input_tokens=%s reasoning_tokens=%s",
            telemetry.request_ms,
            telemetry.response_id,
            telemetry.response_model,
            telemetry.input_tokens,
            telemetry.output_tokens,
            telemetry.cached_input_tokens,
            telemetry.reasoning_tokens,
        )

        text = _output_text(payload)
        if not text:
            raise RecognitionVisionError("Recognition vision returned no structured observation")

        telemetry = replace(telemetry, settings=self.settings_snapshot())
        try:
            parsed = json.loads(text)
            if not isinstance(parsed, Mapping):
                raise ValueError("structured observation must be an object")
            return RecognitionVisionResult(
                observation=self.parse_observation(parsed),
                telemetry=telemetry,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            logger.warning(
                "Recognition vision schema validation failed response_id=%s error_type=%s",
                telemetry.response_id,
                exc.__class__.__name__,
            )
            raise RecognitionVisionError(
                "Recognition vision response failed schema validation"
            ) from exc

    async def _post(self, body: dict[str, Any]) -> httpx.Response:
        client = self._http_client or _shared_http_client()
        return await client.post(
            f"{self._base_url}/responses",
            json=body,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            timeout=self._timeout,
        )


# --- Optional faster first pass (task 17c; off unless a fast model is set) ---

# Graded slabs always go to the main model (label, certificate and grade).
FIRST_PASS_SUPPORTED_OBJECTS = ("CARD",)
FIRST_PASS_FIELD_CONFIDENCE = 0.85
# Art treatments that mean "the ordinary printing".
_STANDARD_ART_TREATMENTS = {"", "base", "standard", "regular", "normal", "none", "non-foil art", "base art"}
# Words that can mean a different printing with the same number (parallel,
# alternate art, promo, special rarity...). Any of them in the art treatment,
# rarity, finish, visible markers or notes sends the photo to the main model.
_SPECIAL_PRINTING = re.compile(
    r"\b(?:alt|alternate|alternative|parallel|promo|promotional|manga|sp|sec|special|full[- ]?art|"
    r"secret|illustration|textured|serial(?:ized|ised)?|stamp(?:ed)?|pre-?release|extended|borderless|"
    r"showcase|anniversary|reprint|gold|treasure|winner|judge|championship|tournament|event|"
    r"etched|retro|signature|signed|misprint|error)\b",
    re.IGNORECASE,
)


def first_pass_unsure_reasons(observation: RecognitionObservation) -> list[str]:
    """Why a first-pass reading is not good enough to skip the main model.

    Built only from fields the schema already returns, with cut-offs the
    scanner and the decision rules already use (object routing 0.90, game
    0.90, language 0.85, printed number 0.85; set, rarity, art treatment and
    finish 0.85). An empty list means "sure". Sealed products, books, graded
    slabs, empty or unknown photos, non-English cards and anything that may be
    a parallel, alternate art or promo always go to the main model.
    """
    reasons: list[str] = []
    if observation.object_type not in FIRST_PASS_SUPPORTED_OBJECTS:
        reasons.append("OBJECT_NOT_A_CARD")
    if observation.object_type_confidence < 0.90:
        reasons.append("OBJECT_TYPE_UNSURE")
    if observation.game not in SYSTEM_BY_GAME or observation.game_confidence < 0.90:
        reasons.append("GAME_UNSURE")
    if observation.language == "Unknown" or observation.language_confidence < 0.85:
        reasons.append("LANGUAGE_UNSURE")
    if not observation.name_guess or observation.name_confidence < 0.85:
        reasons.append("NAME_UNSURE")
    if not observation.card_number or observation.card_number_confidence < 0.85:
        reasons.append("CARD_NUMBER_UNSURE")
    if observation.image_quality == "POOR":
        reasons.append("POOR_IMAGE")
    if observation.counterfeit_concerns:
        reasons.append("COUNTERFEIT_CONCERNS_NOTED")
    # Review fix (PR #1209): the printing, not only the card, must be sure.
    if observation.object_type == "GRADED_CARD":
        reasons.append("GRADED_SLAB")
    if observation.language != "English":
        reasons.append("NOT_ENGLISH")
    set_sure = (
        (observation.set_name_guess and observation.set_name_confidence >= FIRST_PASS_FIELD_CONFIDENCE)
        or (observation.set_code and observation.set_code_confidence >= FIRST_PASS_FIELD_CONFIDENCE)
    )
    if not set_sure:
        reasons.append("SET_UNSURE")
    if observation.rarity_confidence < FIRST_PASS_FIELD_CONFIDENCE:
        reasons.append("RARITY_UNSURE")
    if observation.art_treatment_confidence < FIRST_PASS_FIELD_CONFIDENCE:
        reasons.append("ART_TREATMENT_UNSURE")
    if observation.finish_confidence < FIRST_PASS_FIELD_CONFIDENCE:
        reasons.append("FINISH_UNSURE")
    treatment = observation.art_treatment_text.strip().casefold()
    texts = [observation.art_treatment_text, observation.rarity_text, observation.finish_text,
             *observation.visible_markers, *observation.notes]
    if treatment not in _STANDARD_ART_TREATMENTS or any(_SPECIAL_PRINTING.search(text or "") for text in texts):
        reasons.append("POSSIBLE_SPECIAL_PRINTING")
    return reasons


def _with_telemetry(telemetry: Any, **changes: Any) -> Any:
    """Attach settings (and timing) to a reading's telemetry when it supports it.

    Real readings carry ``RecognitionVisionTelemetry``. Stand-ins used by other
    code paths and fixtures may be plain objects: those are returned unchanged
    rather than failing the scan, because the settings record is bookkeeping,
    never part of the decision.
    """
    if is_dataclass(telemetry) and not isinstance(telemetry, type):
        return replace(telemetry, **changes)
    return telemetry


def _snapshot(client: Any) -> dict[str, Any]:
    reader = getattr(client, "settings_snapshot", None)
    if callable(reader):
        return dict(reader())
    return {"model": getattr(client, "model", None)}


async def observe_with_first_pass(
    image_data_url: Any,
    *,
    primary: Any,
    first_pass: Any | None = None,
) -> RecognitionVisionResult:
    """Read the photo, optionally trying a faster model first.

    Without a first-pass client this is exactly ``primary.observe_with_telemetry``
    plus a record of the settings used. With one, the fast reading is used
    only when ``first_pass_unsure_reasons`` is empty; otherwise (or on any
    first-pass error) the main model reads the photo exactly as today. The
    reading stays evidence for the same decision rules; nothing here can mark
    a match exact.
    """
    if first_pass is None:
        result = await primary.observe_with_telemetry(image_data_url)
        return RecognitionVisionResult(
            observation=result.observation,
            telemetry=_with_telemetry(result.telemetry, settings={**_snapshot(primary), "first_pass": None}),
        )

    first_info: dict[str, Any] = {**_snapshot(first_pass), "used": False}
    first_ms = 0.0
    try:
        fast = await first_pass.observe_with_telemetry(image_data_url)
    except RecognitionVisionError as exc:
        first_info.update(unsure_reasons=["FIRST_PASS_ERROR"], http_status=exc.status_code)
    else:
        first_ms = float(getattr(fast.telemetry, "request_ms", None) or 0.0)
        reasons = first_pass_unsure_reasons(fast.observation)
        first_info.update(request_ms=first_ms, response_model=getattr(fast.telemetry, "response_model", None),
                          unsure_reasons=reasons)
        if not reasons:
            first_info["used"] = True
            return RecognitionVisionResult(
                observation=fast.observation,
                telemetry=_with_telemetry(fast.telemetry, settings={**_snapshot(first_pass), "first_pass": first_info}),
            )

    result = await primary.observe_with_telemetry(image_data_url)
    return RecognitionVisionResult(
        observation=result.observation,
        telemetry=_with_telemetry(
            result.telemetry,
            # What the seller waited for: both calls.
            request_ms=round(first_ms + float(getattr(result.telemetry, "request_ms", None) or 0.0), 2),
            settings={**_snapshot(primary), "first_pass": first_info,
                      "main_model_request_ms": getattr(result.telemetry, "request_ms", None)},
        ),
    )


# --- Provider seam (4 Dec): which company's model reads the photo ---

VISION_PROVIDERS = ("openai", "anthropic")
_PROVIDER_LABELS = {"openai": "OpenAI", "anthropic": "Anthropic"}


def vision_provider(settings: Any) -> str:
    """The configured card-reading provider; anything unset means OpenAI (today)."""
    value = getattr(settings, "recognition_vision_provider", None)
    value = value.strip().casefold() if isinstance(value, str) else "openai"
    return value if value in VISION_PROVIDERS else "openai"


def vision_provider_label(settings: Any) -> str:
    return _PROVIDER_LABELS[vision_provider(settings)]


def _provider_key(settings: Any, provider: str) -> str | None:
    key = getattr(settings, "anthropic_api_key" if provider == "anthropic" else "openai_api_key", None)
    if provider == "openai":
        return key or None  # exactly the old truthiness check
    return key if isinstance(key, str) and key.strip() else None


def vision_configured(settings: Any) -> bool:
    """True when the selected provider has its API key."""
    return _provider_key(settings, vision_provider(settings)) is not None


def vision_model(settings: Any) -> str:
    """The model name the selected provider reads with (for runs and status)."""
    if vision_provider(settings) == "anthropic":
        from .recognition_vision_anthropic import DEFAULT_ANTHROPIC_MODEL

        return str(getattr(settings, "recognition_anthropic_model", None) or DEFAULT_ANTHROPIC_MODEL)
    return settings.recognition_model


def anthropic_reader(settings: Any, reader_class: Any | None = None, **extra: Any) -> Any:
    """A Claude reader built from settings (the card reader unless a class is given)."""
    from .recognition_vision_anthropic import (
        DEFAULT_ANTHROPIC_MODEL,
        DEFAULT_MAX_TOKENS,
        AnthropicRecognitionVisionClient,
    )

    cls = reader_class or AnthropicRecognitionVisionClient
    return cls(
        api_key=_provider_key(settings, "anthropic") or "",
        model=str(getattr(settings, "recognition_anthropic_model", None) or DEFAULT_ANTHROPIC_MODEL),
        max_output_tokens=getattr(settings, "recognition_anthropic_max_tokens", DEFAULT_MAX_TOKENS),
        effort=getattr(settings, "recognition_anthropic_effort", None),
        thinking=getattr(settings, "recognition_anthropic_thinking", "default"),
        **extra,
    )


class FailoverVisionClient:
    """Main reader, then the other provider's reader if the main one could not answer.

    Built only when ``TCG_RECOGNITION_VISION_FALLBACK`` is on (default off).
    Only provider trouble fails over: a limit (429), an outage (5xx), a
    timeout or a dropped connection. A rejected photo or an unreadable reply
    is reported as before. A reading made by the fallback reader is marked in
    its telemetry (``provider`` and ``failover``), so these runs can be told
    apart in the database.
    """

    def __init__(self, primary: Any, fallback: Any) -> None:
        self.primary = primary
        self.fallback = fallback

    @property
    def model(self) -> str:
        return self.primary.model

    def settings_snapshot(self) -> dict[str, Any]:
        return {**_snapshot(self.primary), "fallback": _snapshot(self.fallback)}

    async def observe(self, image_data_url: Any) -> Any:
        return (await self.observe_with_telemetry(image_data_url)).observation

    async def observe_with_telemetry(self, image_data_url: Any) -> RecognitionVisionResult:
        try:
            return await self.primary.observe_with_telemetry(image_data_url)
        except RecognitionVisionError as exc:
            if not (exc.retryable or exc.status_code == 429):
                raise
            reason = {
                "from": getattr(self.primary, "provider", None),
                "from_model": getattr(self.primary, "model", None),
                "http_status": exc.status_code,
                "limit_kind": getattr(exc, "limit_kind", None),
            }
        logger.warning(
            "RECOGNITION_VISION_FAILOVER from=%s to=%s status=%s kind=%s",
            reason["from"], getattr(self.fallback, "provider", None), reason["http_status"], reason["limit_kind"],
        )
        result = await self.fallback.observe_with_telemetry(image_data_url)
        return RecognitionVisionResult(
            observation=result.observation,
            telemetry=_with_telemetry(
                result.telemetry,
                provider=getattr(self.fallback, "provider", None),
                failover={**reason, "to": getattr(self.fallback, "provider", None)},
            ),
        )


def with_fallback(primary: Any, settings: Any, *, openai_factory: Any, anthropic_class: Any | None = None,
                  http_client: Any | None = None, **extra: Any) -> Any:
    """Wrap ``primary`` with the other provider's reader when the fallback is on and keyed."""
    # Only an explicit True turns it on (test doubles may answer anything).
    if getattr(settings, "recognition_vision_fallback", False) is not True:
        return primary
    provider = vision_provider(settings)
    other = "openai" if provider == "anthropic" else "anthropic"
    if _provider_key(settings, other) is None:
        return primary
    if other == "anthropic":
        fallback = anthropic_reader(settings, anthropic_class, **extra)
    else:
        kwargs = {"api_key": settings.openai_api_key, "model": settings.recognition_model, **extra}
        if http_client is not None:
            kwargs["http_client"] = http_client
        fallback = openai_factory(**kwargs)
    return FailoverVisionClient(primary, fallback)


def vision_clients_from_settings(
    settings: Any,
    client_factory: Any,
    *,
    http_client: Any | None = None,
) -> tuple[Any, Any | None]:
    """Build the main (and optional fast first-pass) vision clients.

    ``settings`` may lack the task-17c fields (older test doubles); each missing
    field takes today's value. A fast model equal to the main model is ignored.
    With ``TCG_RECOGNITION_VISION_PROVIDER=anthropic`` the main reader is
    Claude and the (OpenAI-model) fast first pass is not used. With the
    fallback on, the main reader is wrapped by ``FailoverVisionClient``.
    """
    if vision_provider(settings) == "anthropic":
        primary = anthropic_reader(settings)
        return with_fallback(primary, settings, openai_factory=client_factory, http_client=http_client,
                             image_detail=getattr(settings, "recognition_image_detail", DEFAULT_IMAGE_DETAIL),
                             max_output_tokens=getattr(settings, "recognition_max_output_tokens",
                                                       DEFAULT_MAX_OUTPUT_TOKENS),
                             reasoning_effort=getattr(settings, "recognition_reasoning_effort", None)), None
    common: dict[str, Any] = {
        "api_key": settings.openai_api_key,
        "image_detail": getattr(settings, "recognition_image_detail", DEFAULT_IMAGE_DETAIL),
        "max_output_tokens": getattr(settings, "recognition_max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS),
        "reasoning_effort": getattr(settings, "recognition_reasoning_effort", None),
    }
    if http_client is not None:
        common["http_client"] = http_client
    primary = with_fallback(client_factory(model=settings.recognition_model, **common), settings,
                            openai_factory=client_factory)
    fast_model = str(getattr(settings, "recognition_fast_model", None) or "").strip()
    if not fast_model or fast_model == settings.recognition_model:
        return primary, None
    first_pass = client_factory(
        model=fast_model,
        timeout_seconds=float(getattr(settings, "recognition_fast_model_timeout_seconds", 20)),
        **common,
    )
    return primary, first_pass
