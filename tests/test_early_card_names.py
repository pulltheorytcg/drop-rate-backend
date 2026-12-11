"""The early card's name follows what was read, not the picture's language (owner's live scan 11 Dec 2026, run 2a3ee555).

Kyros OP10-046: the strip read "Kyros", the picture picked the Japanese printing (same art), and the early card was named
"キュロス". The phone then called the same card "not in this scan's list" (its names were in two scripts), showed the
right card as "another possibility" and cleared the choice.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app import free_first

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "backend" / "app" / "static" / "scanner-flow.js").read_text(encoding="utf-8")

ROWS = [{"provider": "Punk Records", "provider_id": "OP10-046", "name": "Kyros", "card_number": "OP10-046",
         "language": "English", "set_id": "OP10", "rarity": "SR", "image_url": "https://x/en.png"},
        {"provider": "Punk Records", "provider_id": "OP10-046_jp", "name": "キュロス", "card_number": "OP10-046",
         "language": "Japanese", "set_id": "OP10", "rarity": "SR", "image_url": "https://x/jp.png"}]


class FakeConnection:
    async def fetch(self, sql, *args):
        if "reference_cards" in sql and "image_url like" in sql and "limit 40" in sql:
            return ROWS
        return []


def _with_names(monkeypatch, names):
    async def candidates(connection, reads):
        return {"OP10-046": set(names)}
    monkeypatch.setattr("app.free_number_reader._candidates", candidates)


def test_the_read_name_beats_the_pictures_language(monkeypatch):
    _with_names(monkeypatch, {"Kyros", "キュロス"})
    record = {"would_accept": True, "accepted_by": "NUMBER_NAME", "snapped_number": "OP10-046",
              "strip_text": "CHARACTER | Kyros | Dressrosa | OP10-046", "name_text": "9000 | 7",
              "picture_pick": {"provider_id": "OP10-046_jp", "name": "キュロス", "language": "Japanese"}}
    out = asyncio.run(free_first.early_card(FakeConnection(), record))
    assert out["card"]["name"] == "Kyros"
    assert [p["provider_id"] for p in out["printings"]] == ["OP10-046"]       # the English printings only


def test_the_pictures_name_stands_when_the_read_agrees_or_reads_no_name(monkeypatch):
    _with_names(monkeypatch, {"Kyros", "キュロス"})
    garbled = {"would_accept": True, "accepted_by": "PICTURE", "snapped_number": "OP10-046", "strip_text": "OP10-046",
               "name_text": "~~", "picture_pick": {"provider_id": "OP10-046_jp", "name": "キュロス", "language": "Japanese"}}
    assert asyncio.run(free_first.early_card(FakeConnection(), garbled))["card"]["name"] == "キュロス"
    english = {**garbled, "strip_text": "Kyros OP10-046",
               "picture_pick": {"provider_id": "OP10-046", "name": "Kyros", "language": "English"}}
    assert asyncio.run(free_first.early_card(FakeConnection(), english))["card"]["name"] == "Kyros"


def _same_card(candidate: dict, card: dict) -> bool:
    start = JS.index("  const earlyNumberKey = ")
    helpers = JS[start:JS.index("\n", JS.index("  const earlyNameKey = ")) + 1]
    same = JS[JS.index("  const latinOnly = "):JS.index("  };\n", JS.index("  const earlySameCard = ")) + len("  };\n")]
    script = ("const snapshot = c => (c && c.candidate_snapshot) || c || {};\n" + helpers + same
              + f"\nprocess.stdout.write(JSON.stringify(earlySameCard({json.dumps(candidate)}, {json.dumps(card)})));")
    return json.loads(subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True).stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_the_phone_takes_the_same_number_in_another_script_as_the_same_card():
    kyros = {"candidate_snapshot": {"name": "Kyros", "card_number": "OP10-046"}}
    assert _same_card(kyros, {"number": "OP10-046", "name": "キュロス"}) is True
    assert _same_card(kyros, {"number": "OP10-046", "name": "Kyros"}) is True
    assert _same_card(kyros, {"number": "OP10-045", "name": "キュロス"}) is False              # another number: never
    assert _same_card(kyros, {"number": "OP10-046", "name": "Rebecca"}) is False               # same script, other name
