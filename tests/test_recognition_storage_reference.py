"""Plan 23 WP-S: storage-file printings as review-only scan candidates.

Covers the exact gate per game, the CLAUDE.md §9 near-misses, the finish
question, and that Pokémon and One Piece resolve exactly as on unchanged main.
"""
import asyncio
import json
from pathlib import Path

import pytest
import pytest_asyncio

from app import r2_first_catalogue as codec
from app import r2_first_service as service
from app import recognition_images
from app import recognition_r2_reference as scan
from app.recognition_engine import resolve_candidates

import plan23_resolver_scenarios as before
from plan23_storage_fixtures import (
    LORCANA, MAGIC, SCRYFALL, YUGIOH, build, lorcana_rows, magic_catalogue, magic_rows, yugioh_rows,
)

FIXTURE = Path(__file__).parent / "fixtures" / "plan23_resolver_pokemon_one_piece_before.json"


def magic_observation(**overrides):
    return before.observation(**{
        "game": "Magic: The Gathering", "language": "English", "name_guess": "Lightning Bolt",
        "set_name_guess": "", "set_name_confidence": 0.0, "set_code": "MH2", "set_code_confidence": 0.95,
        "card_number": "401", "cost": None, "cost_confidence": 0.0, "power": None, "power_confidence": 0.0,
        "colors": [], "attributes": [], "traits": [], "rarity_text": "", "rarity_confidence": 0.0,
        "card_type_text": "", "card_type_confidence": 0.0, "art_treatment_text": "",
        "art_treatment_confidence": 0.0, "finish_text": "", "finish_confidence": 0.0,
        "ocr_lines": ["401", "MH2 EN"], **overrides})


def resolve(observation, catalogue=(), printings=(), **options):
    return resolve_candidates(
        observation, list(catalogue), provider_evidence=options.pop("provider_evidence", []),
        exact_threshold=0.82, min_margin=0.10, high_value_review_minor=50_000,
        inventory_context=options.pop("inventory_context", None), reference_candidates=list(printings))


@pytest_asyncio.fixture
async def indexes():
    opened = {}
    for name, rows, scope in (("magic", magic_catalogue(), MAGIC), ("yugioh", yugioh_rows(), YUGIOH),
                              ("lorcana", lorcana_rows(), LORCANA)):
        opened[name] = await build(rows, scope)
    yield opened
    for snapshot in opened.values():
        snapshot.close()


def views(rows):
    """Rows as the service returns them, with their real exact-identity key."""
    return [service._view({**row, "key": codec.stable_key(
        row["provider"], row["system_code"], row["language"], row["provider_id"])}, "d" * 64) for row in rows]


def printings(snapshot, observation):
    rows = [service._view(row, snapshot.manifest_digest) for row in snapshot.lookup(
        numbers=service.lookup_numbers(observation.card_number), set_id=observation.set_code,
        name=observation.name_guess)]
    return scan.group_printings(rows)


# --- the exact gate -------------------------------------------------------

def test_pokemon_and_one_piece_resolve_exactly_as_on_unchanged_main():
    captured = json.loads(FIXTURE.read_text())
    now = before.capture()
    assert set(now) == set(captured) and len(captured) >= 15
    assert {captured[name]["decision"] for name in captured} == {"EXACT_CANDIDATE", "NEEDS_REVIEW", "NO_MATCH"}
    for name, expected in captured.items():
        actual = dict(now[name])
        # The one addition: an always-empty question list for these games.
        assert actual.pop("needs_choice") == [], name
        if name == "one_piece_language_mismatch":
            # 6 Dec 2026 (evening video review): a printing hidden only by its language is offered
            # for review (language_conflict), never exact; before, the scan said no match.
            assert expected["decision"] == "NO_MATCH" and actual["decision"] == "NEEDS_REVIEW"
            assert actual["top"]["language_conflict"] is True and actual["top"]["hard_rejected"] is False
            continue
        assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True), name


@pytest.mark.parametrize("game,system", [
    ("Magic: The Gathering", "MAGIC_THE_GATHERING"), ("Yu-Gi-Oh!", "YUGIOH"),
    ("Disney Lorcana", "DISNEY_LORCANA"), ("Riftbound", "RIFTBOUND"),
    ("Naruto Kayou", "NARUTO_KAYOU"), ("Naruto Bandai Legacy", "NARUTO_BANDAI_LEGACY"),
    ("Naruto Bandai", "NARUTO_BANDAI"), ("Dragon Ball Super Masters", "DRAGON_BALL_SUPER_MASTERS"),
    ("Dragon Ball Super Fusion World", "DRAGON_BALL_SUPER_FUSION_WORLD")])
def test_a_perfect_catalogue_match_is_still_review_for_every_other_game(game, system):
    perfect = before.candidate(game=game, system_code=system)
    result = resolve(before.observation(game=game), [perfect])
    assert result["decision"] == "NEEDS_REVIEW"
    assert result["risk_flags"] == ["GAME_PRINTING_VALIDATION_REQUIRED"]
    assert result["top"]["catalogue_id"] == perfect["catalogue_id"] and not result["top"]["hard_rejected"]
    # The very same evidence is exact for a validated game: only the gate differs.
    twin = resolve(before.observation(), [before.candidate()])
    assert twin["decision"] == "EXACT_CANDIDATE" and twin["top"]["score"] == result["top"]["score"]


def test_switching_a_game_on_is_the_only_thing_that_opens_the_gate(monkeypatch):
    from app import recognition_games
    perfect = before.candidate(game="Yu-Gi-Oh!", system_code="YUGIOH")
    assert resolve(before.observation(game="Yu-Gi-Oh!"), [perfect])["decision"] == "NEEDS_REVIEW"
    monkeypatch.setitem(recognition_games.EXACT_ALLOWED, "Yu-Gi-Oh!", True)
    assert resolve(before.observation(game="Yu-Gi-Oh!"), [perfect])["decision"] == "EXACT_CANDIDATE"


# --- storage-file candidates ---------------------------------------------

@pytest.mark.asyncio
async def test_magic_set_code_and_number_give_the_right_printing_first_with_finish_asked(indexes):
    observation = magic_observation()
    result = resolve(observation, [], printings(indexes["magic"], observation))
    assert result["decision"] == "NEEDS_REVIEW"
    top = result["top"]
    card = top["candidate_snapshot"]
    assert (card["name"], card["set_id"], card["card_number"]) == ("Lightning Bolt", "MH2", "401")
    assert top["source_kind"] == "PROVIDER" and top["catalogue_id"] is None and not top["hard_rejected"]
    assert top["candidate_key"].startswith("r2:x:") and top["provider"] == "mtgjson"
    assert result["needs_choice"] == ["finish"] == card["needs_choice"]
    assert [option["value"] for option in card["choices"]["finish"]] == ["etched", "foil", "nonfoil"]
    assert [option["reference_key"] for option in card["choices"]["finish"]] == [
        codec.stable_key("mtgjson", "MAGIC_THE_GATHERING", "English", f"mtgjson:bolt-mh2:{finish}")
        for finish in ("etched", "foil", "nonfoil")]
    assert card["variant"] is None and card["reference_key"] is None, "no finish is preselected"
    assert set(result["risk_flags"]) == {"STORAGE_REFERENCE_CANDIDATE", "GAME_PRINTING_VALIDATION_REQUIRED",
                                         "FINISH_CHOICE_REQUIRED"}
    assert top["signals"]["card_number"]["match"] == 1.0 and top["signals"]["set_code"]["match"] == 1.0
    assert card["image_url"] == f"https://cards.scryfall.io/normal/front/1/1/{SCRYFALL['bolt-mh2']}.jpg"
    assert card["image_source"] == "SCRYFALL"


@pytest.mark.asyncio
async def test_foil_or_non_foil_is_asked_even_when_vision_claims_to_see_the_finish(indexes):
    for claimed in ("Foil", "foil", "Etched", "Non-foil"):
        observation = magic_observation(finish_text=claimed, finish_confidence=0.99)
        result = resolve(observation, [], printings(indexes["magic"], observation))
        card = result["top"]["candidate_snapshot"]
        assert result["needs_choice"] == ["finish"] and card["variant"] is None
        assert "FINISH_CHOICE_REQUIRED" in result["risk_flags"]
        assert result["top"]["signals"]["finish"]["candidate_values"] == [], "the finish is not scored"
    # Only that printing's own finishes are offered: 2X2 has no etched copy.
    observation = magic_observation(set_code="2X2", card_number="117")
    card = resolve(observation, [], printings(indexes["magic"], observation))["top"]["candidate_snapshot"]
    assert (card["set_id"], [option["value"] for option in card["choices"]["finish"]]) == ("2X2", ["foil", "nonfoil"])


@pytest.mark.asyncio
async def test_a_single_finish_printing_asks_nothing_and_names_its_exact_key(indexes):
    observation = magic_observation(name_guess="Thraben Watcher", card_number="045/303")
    result = resolve(observation, [], printings(indexes["magic"], observation))
    card = result["top"]["candidate_snapshot"]
    assert result["decision"] == "NEEDS_REVIEW" and result["needs_choice"] == [] and card["choices"] == {}
    assert card["variant"] == "nonfoil" and card["card_number"] == "45"
    assert card["reference_key"] == codec.stable_key("mtgjson", "MAGIC_THE_GATHERING", "English", "mtgjson:other-mh2:nonfoil")
    assert "FINISH_CHOICE_REQUIRED" not in result["risk_flags"]
    assert result["top"]["signals"]["card_number"]["match"] == 1.0, "045/303 is collector number 45"


@pytest.mark.asyncio
async def test_same_name_in_a_different_set_is_never_substituted(indexes):
    # The printed code names MH2: the 2X2 Lightning Bolt is not even offered.
    observation = magic_observation()
    found = printings(indexes["magic"], observation)
    assert [p["set_id"] for p in found] == ["MH2"]
    # No set code was legible: the other set's Lightning Bolt is retrieved by
    # name, then hard-rejected because its collector number is different.
    observation = magic_observation(set_code="", set_code_confidence=0.0)
    result = resolve(observation, [], printings(indexes["magic"], observation))
    by_set = {(c["candidate_snapshot"]["set_id"], c["candidate_snapshot"]["name"]): c for c in result["candidates"]}
    other = by_set[("2X2", "Lightning Bolt")]
    assert other["hard_rejected"] and other["rejection_reasons"] == ["collector number mismatch"]
    assert result["top"]["candidate_snapshot"]["set_id"] == "MH2"
    # The seller's card really is the other set's printing: it wins there.
    observation = magic_observation(set_code="2X2", card_number="117")
    assert resolve(observation, [], printings(indexes["magic"], observation))["top"]["candidate_snapshot"]["set_id"] == "2X2"


@pytest.mark.asyncio
async def test_same_number_in_a_different_set_is_never_substituted(indexes):
    # No legible set code: #401 exists in MH2 (Lightning Bolt) and 2X2 (Counterspell).
    observation = magic_observation(set_code="", set_code_confidence=0.0)
    result = resolve(observation, [], printings(indexes["magic"], observation))
    viable = [c for c in result["candidates"] if not c["hard_rejected"]]
    # 3 Dec 2026: a confidently read name that differs rules the other card
    # out (it used to stay as a lower-ranked viable candidate).
    assert [c["candidate_snapshot"]["name"] for c in viable] == ["Lightning Bolt"]
    other = [c for c in result["candidates"] if c["candidate_snapshot"]["name"] == "Counterspell"]
    assert other and other[0]["rejection_reasons"] == ["name mismatch"]
    assert result["decision"] == "NEEDS_REVIEW"
    # A confidently read set code rejects the other set outright...
    wrong_set = scan.group_printings(views(magic_rows(
        "other-401", "Counterspell", "2X2", "Double Masters 2022", "401", ["foil"])))
    result = resolve(magic_observation(name_guess="", name_confidence=0.0), [], wrong_set)
    assert result["decision"] == "NO_MATCH" and result["top"] is None
    assert result["candidates"][0]["rejection_reasons"] == ["set code mismatch"]
    # ...while an uncertain one keeps it for the reviewer, flagged, never exact.
    result = resolve(magic_observation(name_guess="", name_confidence=0.0, set_code_confidence=0.5), [], wrong_set)
    assert result["decision"] == "NEEDS_REVIEW" and result["top"]["signals"]["set_code"]["match"] == 0.0
    # Two printings sharing a number with nothing printed to separate them.
    twins = scan.group_printings(views([
        *magic_rows("a", "Island", "AAA", "Set A", "401", ["nonfoil"]),
        *magic_rows("b", "Island", "BBB", "Set B", "401", ["nonfoil"])]))
    result = resolve(magic_observation(name_guess="Island", set_code="", set_code_confidence=0.0), [], twins)
    assert "STORAGE_REFERENCE_AMBIGUOUS_PRINTING" in result["risk_flags"]


@pytest.mark.asyncio
async def test_a_non_english_card_is_rejected_against_an_english_only_list(indexes):
    for language in ("Japanese", "French", "German"):
        observation = magic_observation(language=language)
        result = resolve(observation, [], printings(indexes["magic"], observation))
        assert result["decision"] == "NO_MATCH" and result["top"] is None and result["needs_choice"] == []
        assert result["candidates"] and all(c["hard_rejected"] for c in result["candidates"])
        assert all("language mismatch" in c["rejection_reasons"] for c in result["candidates"])
    observation = before.observation(game="Disney Lorcana", language="French", name_guess="Elsa - Snow Queen",
                                     card_number="41/204", set_name_guess="", set_name_confidence=0.0)
    result = resolve(observation, [], printings(indexes["lorcana"], observation))
    assert result["decision"] == "NO_MATCH"
    assert result["candidates"][0]["rejection_reasons"] == ["language mismatch"]
    # An unreadable language is handled by score_candidate's existing hard
    # reject, exactly as for catalogue candidates: it is never assumed English.
    observation = magic_observation(language="Unknown", language_confidence=0.2)
    result = resolve(observation, [], printings(indexes["magic"], observation))
    assert result["decision"] == "NO_MATCH" and result["candidates"][0]["rejection_reasons"] == ["language mismatch"]


@pytest.mark.asyncio
async def test_the_wrong_game_is_rejected_and_yugioh_and_lorcana_stay_review_only(indexes):
    observation = before.observation(game="Yu-Gi-Oh!", language="English", name_guess="Blue-Eyes White Dragon",
        card_number="LOB-EN001", set_name_guess="", set_name_confidence=0.0, rarity_text="", rarity_confidence=0.0)
    found = printings(indexes["yugioh"], observation)
    result = resolve(observation, [], found)
    card = result["top"]["candidate_snapshot"]
    assert result["decision"] == "NEEDS_REVIEW" and card["card_number"] == "LOB-EN001"
    assert card["image_url"] is None and card["image_source"] is None, "no approved Yu-Gi-Oh! picture source"
    assert "GAME_PRINTING_VALIDATION_REQUIRED" in result["risk_flags"] and result["needs_choice"] == []
    # The other printing of the same name has another printed code.
    assert [c["hard_rejected"] for c in result["candidates"]] == [False, True]
    # A printed ID that starts with the set code is the same set, not a conflict.
    coded = observation.model_copy(update={"set_code": "LOB-EN001", "set_code_confidence": 0.95})
    assert not resolve(coded, [], found)["top"]["hard_rejected"]
    # The same rows offered to a scan of another game are refused.
    result = resolve(magic_observation(card_number="LOB-EN001", set_code=""), [], found)
    assert result["decision"] == "NO_MATCH"
    assert all("game mismatch" in c["rejection_reasons"] for c in result["candidates"])

    observation = before.observation(game="Disney Lorcana", language="English", name_guess="Elsa - Snow Queen",
        card_number="41/204", set_name_guess="The First Chapter", rarity_text="Uncommon")
    result = resolve(observation, [], printings(indexes["lorcana"], observation))
    assert result["decision"] == "NEEDS_REVIEW" and result["top"]["candidate_snapshot"]["image_url"] is None


@pytest.mark.asyncio
async def test_a_storage_printing_can_never_be_exact_and_stops_a_silent_catalogue_pick(indexes):
    observation = magic_observation()
    found = printings(indexes["magic"], observation)
    # Even with Magic switched on, an unconfirmed reference printing is review.
    from app import recognition_games
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(recognition_games.EXACT_ALLOWED, "Magic: The Gathering", True)
        result = resolve(observation, [], found)
        assert result["decision"] == "NEEDS_REVIEW"
        assert "STORAGE_REFERENCE_CANDIDATE" in result["risk_flags"]
        assert "GAME_PRINTING_VALIDATION_REQUIRED" not in result["risk_flags"]
        # A local catalogue copy of the same card must not be picked silently
        # while an unconfirmed printing competes with it.
        local = before.candidate(game="Magic: The Gathering", system_code="MAGIC_THE_GATHERING",
            name="Lightning Bolt", set_name="Modern Horizons 2", card_number="401", variant="foil",
            rarity="uncommon", language="English", inventory_languages=["English"], taxonomy=[])
        result = resolve(observation, [local], found)
        assert result["decision"] == "NEEDS_REVIEW"
        assert "STORAGE_REFERENCE_CHALLENGER" in result["risk_flags"]
    assert len(result["candidates"]) == 2


def test_printings_group_only_proven_siblings_and_drop_a_possibly_cut_group():
    rows = views([
        *magic_rows("one", "Card One", "AAA", "Set A", "1", ["nonfoil", "foil"]),
        *magic_rows("two", "Card Two", "AAA", "Set A", "2", ["nonfoil", "foil", "etched"])])
    grouped = scan.group_printings(rows)
    assert [(p["name"], p["finishes"], p["needs_choice"]) for p in grouped] == [
        ("Card One", ["foil", "nonfoil"], ["finish"]), ("Card Two", ["etched", "foil", "nonfoil"], ["finish"])]
    assert len({p["candidate_key"] for p in grouped}) == 2
    # The cap may have cut the last printing's finishes: it is left out
    # rather than shown with a finish missing.
    assert [p["name"] for p in scan.group_printings(rows, limit=len(rows))] == ["Card One"]
    # No shared source ID, no grouping: two Yu-Gi-Oh! rarities stay separate.
    separate = scan.group_printings(views(yugioh_rows()))
    assert len(separate) == 2 and all(p["needs_choice"] == [] and len(p["options"]) == 1 for p in separate)
    assert scan.CHOICE_KINDS == ("finish", "edition", "parallel")


# --- pictures -------------------------------------------------------------

def test_only_the_scryfall_card_image_host_was_added():
    trusted = recognition_images._trusted_reference_url
    assert "cards.scryfall.io" in recognition_images.TRUSTED_REFERENCE_HOSTS
    assert trusted(f"https://cards.scryfall.io/normal/front/1/1/{SCRYFALL['bolt-mh2']}.jpg")
    for refused in ("https://api.scryfall.com/cards/x", "https://scryfall.com/card/x", "https://scryfall.io/x.jpg",
                    "http://cards.scryfall.io/x.jpg", "https://cards.scryfall.io.evil.example/x.jpg",
                    "https://images.ygoprodeck.com/images/cards/1.jpg", "https://api.lorcast.com/x.jpg",
                    "https://cards.lorcast.io/x.jpg", "https://lorcana-api.com/x.jpg"):
        assert not trusted(refused), refused
    assert not {host for host in recognition_images.TRUSTED_REFERENCE_HOSTS
                if "ygo" in host or "lorca" in host or "yugioh" in host}


@pytest.mark.asyncio
async def test_pictures_are_compared_for_at_most_eight_candidates_and_failures_keep_the_text(monkeypatch):
    rows = []
    for index in range(12):
        rows += magic_rows(f"p{index}", "Island", f"S{index:02d}", f"Set {index}", "1", ["nonfoil"],
                           scryfall=f"{index:08d}-1111-4111-8111-111111111111")
    found = scan.group_printings(views(rows))
    found.append({**found[0], "image_url": None, "candidate_key": "r2:none"})
    fetched = []

    async def hashes(url):
        fetched.append(url)
        return (1, 2, 3)
    monkeypatch.setattr(scan, "reference_image_hashes", hashes)
    monkeypatch.setattr(scan, "hash_similarity", lambda source, reference: 0.9)
    await scan.attach_reference_visual_evidence((1, 2, 3), found)
    assert scan.MAX_VISUAL_PRINTINGS == 8 == len(fetched) == len(set(fetched))
    assert all(url.startswith("https://cards.scryfall.io/normal/front/") for url in fetched)
    assert [p["visual_similarity"] for p in found] == [0.9] * 8 + [None] * 5
    assert not hasattr(scan, "rebuild") and "fingerprint" not in " ".join(dir(scan)).lower()

    # The picture host is down, slow or refuses: text candidates are untouched.
    for failure in (None, RuntimeError("host down"), asyncio.TimeoutError()):
        async def broken(url, failure=failure):
            if failure is None:
                return None
            raise failure
        monkeypatch.setattr(scan, "reference_image_hashes", broken)
        errors = []
        await scan.attach_reference_visual_evidence((1, 2, 3), found, errors=errors)
        assert all(p["visual_similarity"] is None for p in found) and len(found) == 13
        assert errors == [{"provider": "Scryfall", "reason": "REFERENCE_IMAGE_UNAVAILABLE",
                           "retryable": True, "count": 8}]
        result = resolve(magic_observation(name_guess="Island", card_number="1", set_code="S03"), [], found)
        assert result["decision"] == "NEEDS_REVIEW"
        assert result["top"]["candidate_snapshot"]["set_id"] == "S03"
