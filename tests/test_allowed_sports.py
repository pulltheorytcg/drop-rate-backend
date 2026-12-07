"""Football (soccer) only for now (owner decision, 7 Dec 2026): one setting, hide, never delete."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app import allowed_sports as sports
from app import r2_first_service

ROOT = Path(__file__).resolve().parents[1]


def test_default_is_football_and_soccer_is_the_same_sport(monkeypatch):
    monkeypatch.delenv("TCG_ALLOWED_SPORTS", raising=False)
    assert sports.allowed_sports() == {"football"}
    assert sports.sport_allowed("Football") and sports.sport_allowed(" soccer ")
    assert sports.sport_allowed("Association Football")
    for other in ("Baseball", "Basketball", "American Football", "", None):
        assert not sports.sport_allowed(other), other
    monkeypatch.setenv("TCG_ALLOWED_SPORTS", "")
    assert sports.allowed_sports() == {"football"}, "blank means the default, never every sport"
    monkeypatch.setenv("TCG_ALLOWED_SPORTS", "Football, Baseball")
    assert sports.sport_allowed("baseball") and not sports.sport_allowed("Basketball")


def test_reference_publications_other_sports_are_hidden_unknown_sources_fail_closed(monkeypatch):
    monkeypatch.delenv("TCG_ALLOWED_SPORTS", raising=False)
    assert sports.publication_allowed({"provider": "ygoprodeck", "system_code": "YUGIOH"})
    assert sports.publication_allowed({"provider": "reviewed_figures", "system_code": "FIGURES"})
    for provider in ("cardcollectorcapital", "cardcollectorcapital_heritage", "unreviewed_sports"):
        assert not sports.publication_allowed({"provider": provider, "system_code": "SPORTS_CARDS"}), provider
    monkeypatch.setenv("TCG_ALLOWED_SPORTS", "Football,Baseball")
    assert sports.publication_allowed({"provider": "cardcollectorcapital", "system_code": "SPORTS_CARDS"})
    assert not sports.publication_allowed({"provider": "unreviewed_sports", "system_code": "SPORTS_CARDS"})


def test_the_r2_catalogue_entry_point_drops_baseball_for_every_seller_path(monkeypatch):
    """sources() feeds search, sets, match counts, add-by-key (resolve) and scan lookups."""
    monkeypatch.delenv("TCG_ALLOWED_SPORTS", raising=False)
    monkeypatch.setenv("TCG_R2_FIRST_CATALOGUE_ENABLED", "true")
    rows = [{"provider": "ygoprodeck", "system_code": "YUGIOH", "language": "English"},
            {"provider": "cardcollectorcapital", "system_code": "SPORTS_CARDS", "language": "English"},
            {"provider": "cardcollectorcapital_heritage", "system_code": "SPORTS_CARDS", "language": "English"},
            {"provider": "reviewed_figures", "system_code": "FIGURES", "language": "Not applicable"}]
    connection = SimpleNamespace(fetchval=AsyncMock(return_value=True), fetch=AsyncMock(return_value=rows))
    shown = asyncio.run(r2_first_service.sources(connection))
    assert [row["provider"] for row in shown] == ["ygoprodeck", "reviewed_figures"]
    source = (ROOT / "backend/app/r2_first_service.py").read_text(encoding="utf-8")
    for path in ("async def read(", "async def resolve(", "async def prewarm("):
        body = source.split(path, 1)[1].split("\nasync def ", 1)[0].split("\ndef ", 1)[0]
        assert "await sources(connection)" in body, path


def test_adding_a_new_sports_card_of_another_sport_is_refused():
    source = (ROOT / "backend/app/inventory_intake.py").read_text(encoding="utf-8")
    assert "if payload.new_catalogue.sports_card is not None and not sport_allowed(payload.new_catalogue.sports_card.sport):" in source
    collectibles = (ROOT / "backend/app/owner_collectibles.py").read_text(encoding="utf-8")
    assert 'if system == "SPORTS_CARDS" and not sport_allowed(sports.get("sport")):' in collectibles


def test_nothing_is_deleted():
    for name in ("allowed_sports.py",):
        text = (ROOT / "backend/app" / name).read_text(encoding="utf-8").lower()
        assert not re.search(r"\b(delete|update|insert)\b\s+(from|into|tcg\.)", text)
