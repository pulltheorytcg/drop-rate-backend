"""Owner's phone test, 3 Dec 2026 16:38-16:40 UTC: slabs, partial numbers, missing pictures.

Replays the stored observations / label reads through OUR code only (no
CardSight output is stored, used or measured here). See BUILD_STATUS.md.
"""

from __future__ import annotations

import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app import catalogue_browser as browser
from app import recognition
from app import recognition_cardsight as rcs
from app import recognition_engine as engine
from app.cardsight import CardSightCard
from app.recognition_engine import (
    _provider_identity_fingerprint,
    _provider_only_candidates,
    resolve_candidates,
    score_candidate,
)
from app.recognition_games import partial_number_credit, set_number_prefix
from app.recognition_vision import RecognitionObservation
from app.reference_library import reference_candidates
from app.slab_evidence import (
    candidate_set_codes,
    slab_candidate_rank,
    slab_candidate_supported,
    slab_label_set_codes,
    slab_label_set_words,
)

APP = Path(__file__).parents[1] / "backend" / "app"


# --- 1. slabs ----------------------------------------------------------------

def ref(provider_id, name, number, set_id, set_name, language="English"):
    return dict(key="r:" + provider_id + language, product_type="CARD", provider_id=provider_id, name=name,
                card_number=number, set_id=set_id, set_name=set_name, language=language)


EEVEE = ref("SV5a-078", "イーブイ", "078/66", "SV5a", "クリムゾンヘイズ", "Japanese")
ROBIN = [
    ref("OP01-017", "Nico Robin", "OP01-017", "569101", "BOOSTER PACK -ROMANCE DAWN- [OP-01]"),
    ref("OP01-017", "ニコ・ロビン", "OP01-017", "550101", "ブースターパック ROMANCE DAWN【OP-01】", "Japanese"),
    ref("OP01-017_p1", "Nico Robin", "OP01-017", "569801", "Other Product Card"),
    ref("OP01-017_p1", "ニコ・ロビン", "OP01-017", "550901", "プロモーションカード", "Japanese"),
    ref("OP01-017_p2", "Nico Robin", "OP01-017", "569801", "Other Product Card"),
]
EEVEE_LABEL = dict(card_name="EEVEE", card_number="078", set_name="POKEMON SV5a JP")
ROBIN_LABEL = dict(card_name="NICO ROBIN", card_number="OP01-017",
                   set_name="ONE PIECE FILM RED PREMIUM CARD COLLECTION")


def test_label_set_line_is_reduced_to_its_set_code_and_words():
    assert slab_label_set_codes("POKEMON SV5a JP") == {"SV5A"}
    assert slab_label_set_codes("ONE PIECE OP-01 ROMANCE DAWN") == {"OP01"}
    assert slab_label_set_codes("DRAGON BALL SUPER FUSION WORLD FB05") == {"FB05"}
    assert slab_label_set_codes("ONE PIECE FILM RED PREMIUM CARD COLLECTION") == set()
    assert slab_label_set_codes("2023 POKEMON JAPANESE 151") == set()  # a bare number is not a code
    assert slab_label_set_words("ONE PIECE JAPANESE ROMANCE DAWN") == "ROMANCE DAWN"
    assert candidate_set_codes(ROBIN[0]) == {"OP01"}
    assert candidate_set_codes(EEVEE) == {"SV5A"}
    assert candidate_set_codes(ref("x", "Kid & Killer", "EB01-003", "569114",
                                   "BOOSTER PACK -THE AZURE SEA’S SEVEN- [OP14-EB04]")) == {"OP14", "EB04"}
    assert candidate_set_codes(ref("x", "Kid & Killer", "EB01-003", "569901", "Promotion card")) == set()


def test_eevee_slab_label_finds_the_japanese_sv5a_card_by_set_code():
    # Before: EEVEE vs イーブイ (no name match) and "pokemonsv5ajp" != "sv5a" -> nothing.
    assert slab_candidate_rank(EEVEE, **EEVEE_LABEL) == 2
    # The same number in another set, cross-script, is still not a match.
    other = ref("SV8-078", "イーブイ", "078/106", "SV8", "超電ブレイカー", "Japanese")
    assert not slab_candidate_supported(other, **EEVEE_LABEL)


def test_nico_robin_film_red_slab_suggests_the_same_name_printings_for_review():
    # Before: the label's set wording matched no set -> every row rejected.
    supported = [row["provider_id"] + " " + row["language"] for row in ROBIN
                 if slab_candidate_supported(row, **ROBIN_LABEL)]
    assert supported == ["OP01-017 English", "OP01-017_p1 English", "OP01-017_p2 English"]
    # Japanese rows (cross-script name, no set evidence) are not suggested.


def test_never_a_bare_shared_number():
    row = ref("OP01-017", "Nico Robin", "OP01-017", "569101", "BOOSTER PACK -ROMANCE DAWN- [OP-01]")
    assert not slab_candidate_supported(row, card_name="", card_number="OP01-017", set_name="FILM RED")
    assert not slab_candidate_supported(row, card_name="Zoro", card_number="OP01-017", set_name="ONE PIECE OP-01")
    assert not slab_candidate_supported(row, card_name="Nico Robin", card_number="OP01-018", set_name="")
    assert not slab_candidate_supported(row, card_name="ニコ・ロビン", card_number="OP01-017", set_name="FILM RED")


def test_set_corroborated_suggestions_come_first():
    label = dict(card_name="NICO ROBIN", card_number="OP01-017", set_name="ONE PIECE ROMANCE DAWN OP-01")
    rows = list(reversed(ROBIN))
    out = browser.corroborated_slab_suggestions([], rows, limit=10, **label)
    assert out[0]["provider_id"] == "OP01-017" and out[0]["language"] == "English"
    assert {row["provider_id"] for row in out[1:]} == {"OP01-017_p1", "OP01-017_p2", "OP01-017"}
    # Cross-script Japanese base card corroborated by the [OP-01] code.
    assert any(row["language"] == "Japanese" for row in out)


def test_slab_with_no_suggestion_opens_search_prefilled_with_the_label():
    js = (APP / "static" / "scanner-flow.js").read_text(encoding="utf-8")
    subprocess.run(["node", "--check", str(APP / "static" / "scanner-flow.js")], check=True)
    assert "No catalogue suggestion agrees with the label." in js
    # 24-G kept this for slabs and added the same for a card with no suggestion.
    assert r': graded(edit.item) ? String(edit.item.searchSeed || "").replace(/^#\s*/, "").slice(0, 160)' in js
    assert ": scanSearchSeed(edit.item);" in js
    assert "edit.searchState ||= {query: seed," in js


# --- 2. partial prefixed numbers (Vegeta FB05-0) --------------------------------

BASE = {
    "set_name_guess": "", "set_name_confidence": 0.0, "power": None, "power_confidence": 0.0,
    "attributes": [], "attributes_confidence": 0.0, "visible_markers": [], "counterfeit_concerns": [],
    "notes": [], "rarity_text": "", "rarity_confidence": 0.0, "card_type_text": "",
    "card_type_confidence": 0.0, "finish_text": "", "finish_confidence": 0.0, "image_quality": "FAIR",
}


def vegeta(**overrides) -> RecognitionObservation:
    """Run d946541b's stored reading (effect text abridged)."""
    values = {**BASE, "game": "Dragon Ball Super Fusion World", "game_confidence": 0.96,
              "language": "English", "language_confidence": 0.99, "name_guess": "Vegeta",
              "name_confidence": 0.98, "card_number": "FB05-0", "card_number_confidence": 0.25,
              "set_code": "", "set_code_confidence": 0.0, "cost": 2, "cost_confidence": 0.98,
              "colors": ["Blue"], "colors_confidence": 0.91, "traits": ["Saiyan", "Another World"],
              "traits_confidence": 0.92, "ocr_lines": ["Vegeta", "Saiyan/Another World", "FB05-0"],
              "effect_text": "[When Attacking] Add up to 1 card from your life to your hand.",
              "effect_confidence": 0.93,
              "art_treatment_text": "Full-art illustration extending behind the rules text",
              "art_treatment_confidence": 0.9}
    values.update(overrides)
    return RecognitionObservation.model_validate(values)


@pytest.mark.parametrize("observed,prefix", [
    ("FB05-0", "FB05-"), ("FB05-", "FB05-"), ("FB05", "FB05-"), ("OP10-04", "OP10-"), ("P-0", "P-"),
    ("OP10-043", ""), ("FB05-038", ""), ("078/66", ""), ("", ""), ("Vegeta", ""),
])
def test_set_number_prefix(observed, prefix):
    assert set_number_prefix(observed) == prefix


@pytest.mark.parametrize("observed,candidate,credit", [
    ("FB05-0", "FB05-038", 0.60), ("FB05-0", "FB05-112", 0.45), ("FB05-0", "FB01-096", None),
    ("OP10-043", "OP10-046", None), ("FB05-038", "FB05-038", None), ("EB01-", "EB01-003", 0.60),
])
def test_partial_number_credit_is_never_a_full_match(observed, candidate, credit):
    assert partial_number_credit(observed, candidate) == credit


def bandai(provider_id, number, visual):
    item = {"provider": "Bandai Official", "provider_id": provider_id, "name": "Vegeta",
            "base_card_id": number, "language": "English", "visual_similarity": visual,
            "library_reference": True}
    return item


# Stored run: FB01/FB02 Vegetas had visual 0.59-0.66; no FB05 row was retrieved at all.
VEGETA_POOL = [("583001:FB01-096", "FB01-096", 0.656), ("583001:FB01-058", "FB01-058", 0.65),
               ("583002:FB02-024", "FB02-024", 0.65), ("583005:FB05-038", "FB05-038", 0.60),
               ("583005:FB05-039", "FB05-039", 0.60), ("583005:FB05-063", "FB05-063", 0.60),
               ("583005:FB05-112", "FB05-112", 0.60)]


def vegeta_order(observation):
    items = [bandai(*row) for row in VEGETA_POOL]
    for item in items:
        item.update(_provider_identity_fingerprint(observation, item))
    return [row["provider_id"].split(":")[1] for row in _provider_only_candidates(observation, items)]


def test_vegeta_replay_same_prefix_printings_lead(monkeypatch):
    after = vegeta_order(vegeta())
    assert after[:4] == ["FB05-038", "FB05-039", "FB05-063", "FB05-112"]
    assert all(number.startswith("FB0") for number in after)
    monkeypatch.setattr(engine, "partial_number_credit", lambda *_: None)
    before = vegeta_order(vegeta())
    assert before[0] == "FB01-096"  # what the phone showed


def test_partial_number_candidate_is_offered_never_exact():
    observation = vegeta()
    row = {"catalogue_id": uuid4(), "system_code": "DRAGON_BALL_SUPER_FUSION_WORLD",
           "game": "Dragon Ball Super Fusion World", "name": "Vegeta", "set_name": "FB05",
           "card_number": "FB05-038", "language": "English", "provider_mappings": [], "taxonomy": []}
    other = {**row, "catalogue_id": uuid4(), "card_number": "FB01-096"}
    same = score_candidate(observation, row)
    elsewhere = score_candidate(observation, other)
    assert "collector number mismatch" not in same["rejection_reasons"]
    assert same["signals"]["card_number"]["source"] == "partial_number"
    assert 0 < same["signals"]["card_number"]["match"] < 1
    assert "collector number mismatch" in elsewhere["rejection_reasons"]
    resolved = resolve_candidates(observation, [row, other], provider_evidence=[], exact_threshold=0.82,
                                  min_margin=0.10, high_value_review_minor=50_000)
    assert resolved["decision"] == "NEEDS_REVIEW"
    assert resolved["top"]["catalogue_id"] == row["catalogue_id"]


def test_a_full_misread_number_is_unchanged():
    observation = vegeta(card_number="FB05-083", card_number_confidence=0.6)
    item = bandai("583005:FB05-038", "FB05-038", 0.6)
    assert _provider_identity_fingerprint(observation, item)["identity_matches"]["card_number"] == 0.0


class FetchOnly:
    def __init__(self):
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []


@pytest.mark.asyncio
async def test_library_lookup_puts_the_read_set_prefix_first():
    connection = FetchOnly()
    await reference_candidates(connection, vegeta())
    sql, args = connection.calls[0]
    assert args[6] == "FB05-" and args[7] == ""          # $7 partial-read prefix, $8 full-number prefix
    order = sql[sql.index("order by"):]
    assert order.index("like $7||'%'") < order.index("lower(c.name)=lower($4)")
    await reference_candidates(connection, vegeta(card_number="FB05-038", card_number_confidence=0.9))
    # A full number keeps its set's printings of the read name next (4 Dec: FB05-030 read for FB05-039).
    assert connection.calls[1][1][6] == "" and connection.calls[1][1][7] == "FB05-"


# --- 3. candidate picture 404 (Kid & Killer) ----------------------------------

@pytest.mark.asyncio
async def test_candidate_picture_falls_back_to_the_picked_library_printing(monkeypatch):
    seen = {}

    class Connection:
        async def fetchval(self, sql, *args):
            seen["sql"] = sql
            return "https://en.onepiece-cardgame.com/images/cardlist/card/EB01-003_p2.png"

    @asynccontextmanager
    async def connection(*args, **kwargs):
        yield Connection()

    async def owner(_):
        return {"id": uuid4()}

    async def image_bytes(url):
        seen["url"] = url
        return SimpleNamespace(data=b"png", content_type="image/png")

    monkeypatch.setattr(recognition, "user_connection", connection)
    monkeypatch.setattr(recognition, "_owner", owner)
    monkeypatch.setattr(recognition, "reference_image_bytes", image_bytes)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=object())),
                              state=SimpleNamespace(request_id="t"))
    response = await recognition.recognition_candidate_image(uuid4(), uuid4(), request,
                                                             SimpleNamespace(user_id=uuid4()))
    assert response.status_code == 200 and seen["url"].endswith("EB01-003_p2.png")
    sql = " ".join(seen["sql"].split())
    assert "pr.attributes->>'source'='HUMAN_SELECTED_REFERENCE'" in sql
    assert "ref.provider_id=pr.attributes->>'provider_id'" in sql
    assert "ref.language=pr.attributes->>'provider_language'" in sql
    assert "rr.owner_id=$2" in sql  # still the owner's own run only


def test_scanner_never_asks_again_for_a_picture_that_answered_404():
    js = (APP / "static" / "scanner-flow.js").read_text(encoding="utf-8")
    assert "if (response.status === 404) this.missingImages.add(key);" in js
    assert 'if (this.missingImages.has(key)) { scannedFallback("No reference picture"); return; }' in js
    # Re-opening the card clears the timed retry list, not the 404 list.
    assert "this.missingImages.clear()" not in js


# --- 5. CardSight mapping: One Piece number spelling ----------------------------

def op_card(**changes):
    values = dict(card_id="cs-1", name="Kyros", number="OP10-046", set_name="Royal Blood",
                  release_name="Royal Blood", language_iso="en", confidence="High")
    values.update(changes)
    return CardSightCard(**values)


ONE_PIECE = SimpleNamespace(game="One Piece", language="English", object_type="CARD")


def test_digits_only_one_piece_number_is_completed_only_from_a_named_set_code():
    assert rcs.comparable_card(op_card(number="046", release_name="OP-10 Royal Blood"), ONE_PIECE).number == "OP10-046"
    assert rcs.comparable_card(op_card(number="046", set_name="[OP10]"), ONE_PIECE).number == "OP10-046"
    assert rcs.comparable_card(op_card(number="003", set_name="EB-01 Memorial"), ONE_PIECE).number == "EB01-003"
    # No code, or two codes: unchanged (no match), never guessed.
    assert rcs.comparable_card(op_card(number="046"), ONE_PIECE).number == "046"
    assert rcs.comparable_card(op_card(number="046", set_name="OP10", release_name="OP11"), ONE_PIECE).number == "046"
    pokemon = SimpleNamespace(game="Pokemon", language="English", object_type="CARD")
    assert rcs.comparable_card(op_card(number="046", set_name="OP10"), pokemon).number == "046"
    card = op_card()
    assert rcs.comparable_card(card, ONE_PIECE) is card


def test_completed_number_maps_onto_our_kyros_row():
    rows = [{"catalogue_id": "kyros", "name": "Kyros", "card_number": "OP10-046", "language": "English",
             "variant": "Foil", "provider_id": "569110/OP10-046"}]
    match, reason = rcs.map_candidates_with_reason(op_card(number="046", release_name="OP10"), ONE_PIECE, rows)
    assert reason is None and match["catalogue_id"] == "kyros"
    match, reason = rcs.map_candidates_with_reason(op_card(number="046"), ONE_PIECE, rows)
    assert match is None and reason == "NO_NUMBER_MATCH"
