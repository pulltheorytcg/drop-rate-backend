"""Every CardSight suggestion that isn't shown records which failure it was (3 Dec 2026)."""
from __future__ import annotations

import logging

import httpx
import pytest

from app import recognition_cardsight as rcs
from app.cardsight import CardSightOutcome, parse_identify
from tests.test_cardsight_stopgap import client_for, config


def test_declined_and_empty_answers_are_told_apart():
    assert parse_identify({"success": False}).reason == "PROVIDER_DECLINED"
    assert parse_identify({"success": True, "detections": "nope"}).reason == "INVALID_RESPONSE"
    empty = parse_identify({"success": True, "detections": []})
    assert (empty.status, empty.reason) == ("NO_CARD", "NO_DETECTIONS")
    assert parse_identify(["not", "a", "dict"]).reason == "INVALID_RESPONSE"


@pytest.mark.parametrize("reason,expected", [
    ("PROVIDER_DECLINED", "PROVIDER_DECLINED"), ("BELOW_MIN_CONFIDENCE", "BELOW_MIN_CONFIDENCE"),
    ("HTTP_503", "HTTP_503"), ("ALLOWANCE_402", "ALLOWANCE_402"),
    ("Charizard ex", None), ("HTTP_5030", None), ("", None)])
def test_only_our_own_fixed_words_are_kept(reason, expected):
    assert rcs.outcome_detail(CardSightOutcome("FAILED", reason)) == expected


@pytest.mark.asyncio
async def test_marker_and_log_carry_the_detail(caplog):
    caplog.set_level(logging.WARNING)
    _, marker = await rcs.build_suggestion(CardSightOutcome("FAILED", "PROVIDER_DECLINED"), object(), [],
                                           owner_id="o", run_id="run-1")
    assert marker["drop_reason"] == rcs.FAILED and marker["outcome_detail"] == "PROVIDER_DECLINED"
    assert any("detail=PROVIDER_DECLINED" in r.getMessage() and "run-1" in r.getMessage()
               for r in caplog.records if r.levelno >= logging.WARNING)


@pytest.mark.asyncio
async def test_client_logs_a_non_ok_answer_without_card_text(caplog):
    caplog.set_level(logging.WARNING)
    outcome = await client_for(lambda request: httpx.Response(200, json={"success": False, "error": "Pikachu"})).identify(
        b"x", "image/jpeg", config())
    assert (outcome.status, outcome.reason) == ("FAILED", "PROVIDER_DECLINED")
    lines = [r.getMessage() for r in caplog.records if "CARDSIGHT_IDENTIFY_RESULT" in r.getMessage()]
    assert lines == ["CARDSIGHT_IDENTIFY_RESULT status=FAILED reason=PROVIDER_DECLINED"]
    assert "Pikachu" not in " ".join(r.getMessage() for r in caplog.records)
