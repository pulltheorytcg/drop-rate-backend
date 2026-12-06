"""Plan 23 WP-S: one game list. These fail if any copy drifts from the registry."""
from pathlib import Path
import re
import subprocess
import typing

import pytest

from app import recognition_games as games
from app import recognition_vision as vision

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
SCANNER = APP / "static" / "scanner-flow.js"


def test_registry_literal_schema_and_prompt_name_exactly_the_same_games():
    registry = list(games.SYSTEM_BY_GAME)
    literal = list(typing.get_args(vision.RecognitionObservation.model_fields["game"].annotation))
    schema = vision.OBSERVATION_SCHEMA["properties"]["game"]["enum"]
    assert literal == [*registry, "Unknown"]
    assert schema == [*registry, "Unknown"]
    paragraph = games.prompt_game_paragraph()
    assert paragraph in vision.VISION_INSTRUCTIONS
    assert vision.OpenAIRecognitionVisionClient.instructions.count("Supported game lines:") == 1
    listed = paragraph.split("Supported game lines: ", 1)[1].split(". Distinguish", 1)[0]
    names = [name.replace(" (new game)", "") for name in re.split(r", | and ", listed)]
    assert names == registry
    assert "{GAME_PARAGRAPH}" not in vision.VISION_INSTRUCTIONS


def test_a_game_added_to_the_registry_reaches_the_prompt_paragraph(monkeypatch):
    monkeypatch.setitem(games.SYSTEM_BY_GAME, "Fixture Game", "FIXTURE_GAME")
    assert games.prompt_game_paragraph().split(". Distinguish")[0].endswith("and Fixture Game")
    # The already-built Literal and prompt would now differ from the registry:
    # exactly the drift the first test exists to catch.
    literal = typing.get_args(vision.RecognitionObservation.model_fields["game"].annotation)
    assert "Fixture Game" not in literal
    assert games.prompt_game_paragraph() not in vision.VISION_INSTRUCTIONS


def test_no_second_hand_written_game_list_in_the_recognition_path():
    source = (APP / "recognition_vision.py").read_text()
    assert 'Literal["Pokemon"' not in source and '"Disney Lorcana"' not in source
    assert "game: GameName" in source and "GAME_CHOICES = (*SYSTEM_BY_GAME, UNKNOWN_GAME)" in source
    assert "Supported game lines:" not in source  # only the generated paragraph
    engine = (APP / "recognition_engine.py").read_text()
    assert 'observation.game not in {"Pokemon", "One Piece"}' not in engine
    assert "if not exact_allowed(observation.game):" in engine


def test_magic_is_registered_and_every_game_has_a_coverage_note():
    assert games.SYSTEM_BY_GAME["Magic: The Gathering"] == "MAGIC_THE_GATHERING"
    assert set(games.SOURCE_COVERAGE) == set(games.SYSTEM_BY_GAME)
    assert len(set(games.SYSTEM_BY_GAME.values())) == len(games.SYSTEM_BY_GAME)
    from app import r2_first_service
    for system, name in r2_first_service.TCG_GAMES.items():
        assert games.SYSTEM_BY_GAME[name] == system


def test_exact_matches_are_on_only_for_pokemon_and_one_piece():
    assert set(games.EXACT_ALLOWED) == set(games.SYSTEM_BY_GAME)
    assert {game for game, allowed in games.EXACT_ALLOWED.items() if allowed} == {"Pokemon", "One Piece"}
    assert games.exact_allowed("Unknown") is False and games.exact_allowed("Not A Game") is False
    for game in ("Magic: The Gathering", "Yu-Gi-Oh!", "Disney Lorcana", "Riftbound", "Naruto Kayou",
                 "Naruto Bandai Legacy", "Naruto Bandai", "Dragon Ball Super Masters",
                 "Dragon Ball Super Fusion World"):
        assert games.exact_allowed(game) is False, game


def test_scanner_page_has_no_hard_coded_game_list_and_reads_the_registry():
    source = SCANNER.read_text(encoding="utf-8")
    subprocess.run(["node", "--check", str(SCANNER)], check=True)
    for game in games.SYSTEM_BY_GAME:
        assert '"' + game + '"' not in source, game
    assert "let unlistedGames = [];" in source
    assert 'this.request("/api/v1/recognition/status")' in source
    assert "data.manual_entry_games" in source
    assert "unlistedGames.includes(entry.game)" in source  # nothing unlisted can be saved


@pytest.mark.asyncio
async def test_status_endpoint_serves_the_manual_entry_list_from_the_registry(monkeypatch):
    from types import SimpleNamespace
    from app import recognition
    monkeypatch.setattr(recognition, "get_settings", lambda: SimpleNamespace(
        openai_api_key="k", recognition_model="m", recognition_exact_threshold_bps=9400,
        recognition_min_margin_bps=800, recognition_high_value_review_minor=50_000,
        recognition_max_image_bytes=1))
    status = await recognition.recognition_status(SimpleNamespace(), SimpleNamespace())
    assert status["supported_games"] == list(games.SYSTEM_BY_GAME)
    assert status["manual_entry_games"] == list(games.MANUAL_ENTRY_GAMES)
    assert "Magic: The Gathering" in status["manual_entry_games"]
    assert set(status["manual_entry_games"]) <= set(games.SYSTEM_BY_GAME)
    # Unchanged apart from Magic: the three Naruto lines were never offered.
    assert status["manual_entry_games"] == ["Pokemon", "One Piece", "Dragon Ball Super Masters",
        "Dragon Ball Super Fusion World", "Yu-Gi-Oh!", "Riftbound", "Disney Lorcana", "Magic: The Gathering"]


def test_observation_reads_a_printed_set_code_without_changing_older_observations():
    fields = vision.RecognitionObservation.model_fields
    assert fields["set_code"].default == "" and fields["set_code_confidence"].default == 0.0
    properties = vision.OBSERVATION_SCHEMA["properties"]
    assert set(properties) == set(vision.OBSERVATION_SCHEMA["required"])
    assert {"set_code", "set_code_confidence"} <= set(properties)
    assert "never derive it from the set\nname, the artwork or memory" in vision.VISION_INSTRUCTIONS
