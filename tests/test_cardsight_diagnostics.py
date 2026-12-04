"""Plan 24-E: why CardSight suggests nothing. Counts only, never a card; the game is named."""
from __future__ import annotations

import json

import httpx
import pytest

from app import cardsight as cs
from app.recognition_cardsight_coverage import compare_sets
from test_cardsight_stopgap import client_for, config

ANSWER = {"success": True, "processingTime": 812, "messages": [{"type": "warning", "message": "Image is blurry"}],
          "detections": [{"confidence": "Low", "card": {
              "id": "c1", "name": "Secret Name", "number": "046", "setName": "Royal Blood", "releaseName": "Royal Blood",
              "fields": [{"key": "CARD_LANGUAGE", "value": "en"}],
              "suggestions": [{"id": "c2"}, {"id": "c3"}, {"id": "c4"}]}}]}
SEGMENTS = {"segments": [{"id": "11111111-1111-4111-8111-111111111111", "name": "One Piece",
                          "shortname": "one-piece", "is_identifiable": True},
                         {"id": "22222222-2222-4222-8222-222222222222", "name": "Baseball",
                          "shortname": "baseball", "is_identifiable": True}]}


@pytest.fixture(autouse=True)
def fresh():
    cs.DIAGNOSTICS.reset()
    yield
    cs.DIAGNOSTICS.reset()


def handler_recording(paths):
    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/v1/catalog/segments":
            return httpx.Response(200, json=SEGMENTS)
        return httpx.Response(200, json=ANSWER)
    return handler


@pytest.mark.asyncio
async def test_the_game_is_named_and_only_category_words_are_counted():
    paths = []
    client = client_for(handler_recording(paths))
    outcome = await client.identify(b"\xff\xd8jpeg", "image/jpeg", config(), game="One Piece")
    assert outcome.status == "LOW_CONFIDENCE"
    assert "/v1/identify/card/one-piece" in paths
    counts = cs.DIAGNOSTICS.snapshot()["games"]["One Piece"]["counts"]
    assert counts["endpoint:SEGMENT"] == 1 and counts["tier:Low"] == 1
    assert counts["number_shape:DIGITS_ONLY"] == 1 and counts["set_text_code:NONE"] == 1
    assert counts["alternatives:3+"] == 1 and counts["message:warning/IMAGE_QUALITY"] == 1
    timings = cs.DIAGNOSTICS.snapshot()["games"]["One Piece"]["timings"]
    assert timings["their_processing"]["average_ms"] == 812 and timings["our_call"]["count"] == 1
    # Never the card itself, its number, set or any CardSight text.
    text = json.dumps(cs.DIAGNOSTICS.snapshot())
    for secret in ("Secret Name", "046", "Royal Blood", "blurry", "c1"):
        assert secret not in text


@pytest.mark.asyncio
async def test_an_unknown_game_or_unlisted_segment_uses_automatic_detection():
    paths = []
    client = client_for(handler_recording(paths))
    await client.identify(b"\xff\xd8jpeg", "image/jpeg", config(), game="Pokemon")
    assert "/v1/identify/card" in paths and not any(p.startswith("/v1/identify/card/") for p in paths)
    assert cs.DIAGNOSTICS.snapshot()["games"]["Pokemon"]["counts"]["endpoint:AUTO"] == 1


@pytest.mark.asyncio
async def test_a_decline_counts_its_code_and_message_category_only():
    def handler(request):
        if request.url.path == "/v1/catalog/segments":
            return httpx.Response(200, json=SEGMENTS)
        return httpx.Response(200, json={"success": False, "code": "NO_CARD_FOUND",
                                         "messages": [{"type": "info", "message": "No card detected in image"}]})
    await client_for(handler).identify(b"\xff\xd8jpeg", "image/jpeg", config(), game="One Piece")
    counts = cs.DIAGNOSTICS.snapshot()["games"]["One Piece"]["counts"]
    assert counts["answer:DECLINED"] == 1 and counts["decline_code:NO_CARD_FOUND"] == 1
    assert counts["message:info/NO_CARD"] == 1


def test_number_shapes():
    assert cs.number_shape("046") == "DIGITS_ONLY"
    assert cs.number_shape("OP10-046") == "SET_PREFIXED"
    assert cs.number_shape("19/113") == "WITH_TOTAL"
    assert cs.number_shape("") == "NONE"


def test_owner_sets_are_compared_with_cardsight_releases_by_code_or_name():
    releases = [{"name": "One Piece OP10 Royal Blood", "is_identifiable": True},
                {"name": "Japanese OP-11 Fist of Divine Speed", "is_identifiable": False}]
    ours = [{"set_code": "OP10", "set_name": "Royal Blood", "scans": 12},
            {"set_code": "OP11", "set_name": "A Fist of Divine Speed", "scans": 5},
            {"set_code": "EB02", "set_name": "Anime 25th Collection", "scans": 3}]
    result = compare_sets(releases, ours)
    assert [row["cardsight"] for row in result["sets"]] == ["IDENTIFIABLE", "LISTED_NOT_IDENTIFIABLE", "NOT_LISTED"]
    assert result["scans_by_status"] == {"IDENTIFIABLE": 12, "LISTED_NOT_IDENTIFIABLE": 5, "NOT_LISTED": 3}
