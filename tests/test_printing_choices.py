"""Plan 28 stage 1 (A1): held One Piece cards waiting for a version pick, with labelled choices. Read only."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import printing_choices as pc
from app.access_control import require_platform_admin_request

ROOT = Path(__file__).resolve().parents[1]


def row(catalogue_id, provider, provider_id, *, language="English", source="catalogue", copies=1):
    return {"catalogue_id": catalogue_id, "name": "Kuzan", "set_name": "Paramount War", "variant": "Normal",
            "card_number": "OP02-121", "language": language, "language_source": source, "copies": copies,
            "provider": provider, "system_code": "ONE_PIECE_CARD_GAME", "printing_language": language,
            "provider_id": provider_id, "image_url": f"https://example.test/{provider_id}.png",
            "printing_set": "PRB-01" if "_" in provider_id else "OP-02"}


LABELS = {
    ("Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP02-121"):
        {"label": "Base", "class": "TEXT", "evidence": ["no suffix"], "same_art_as": []},
    ("Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP02-121_p3"):
        {"label": "Alt art – PRB-01", "class": "PICTURE", "evidence": ["picture differs"], "same_art_as": []},
    ("Punk Records", "ONE_PIECE_CARD_GAME", "English", "OP02-121_r1"):
        {"label": "Same art, different release", "class": "SAME_ART", "evidence": ["same picture"],
         "same_art_as": ["OP02-121"]},
}


def test_several_printings_in_one_source_are_a_choice_and_each_option_is_labelled():
    rows = [row("a", "Punk Records", "OP02-121", copies=2), row("a", "Punk Records", "OP02-121_p3", copies=2),
            row("a", "Punk Records", "OP02-121_r1", copies=2), row("a", "Bandai Official", "OP02-121", copies=2)]
    cards = pc.choices(rows, LABELS)
    assert len(cards) == 1 and len(cards[0]["options"]) == 4
    labels = {o["provider_id"]: (o["label"], o["class"]) for o in cards[0]["options"] if o["provider"] == "Punk Records"}
    assert labels["OP02-121_r1"] == ("Same art, different release", "SAME_ART")
    assert cards[0]["look_alikes"] == 1
    bandai = next(o for o in cards[0]["options"] if o["provider"] == "Bandai Official")
    assert bandai["label"] is None and bandai["evidence"] == []  # no label is shown, never invented
    assert pc.summary(cards) == {"cards": 1, "copies": 2, "language_from_held_copies": 0,
                                 "cards_with_look_alikes": 1,
                                 "options_by_class": {"TEXT": 1, "PICTURE": 1, "SAME_ART": 1, "NO_LABEL": 1}}


def test_one_printing_in_each_of_two_sources_is_not_a_choice():
    rows = [row("b", "Punk Records", "EB04-006"), row("b", "Bandai Official", "EB04-006")]
    assert pc.choices(rows, {}) == []


def test_language_taken_from_held_copies_is_reported_as_such():
    rows = [row("c", "Punk Records", "OP02-121", source="held copies"),
            row("c", "Punk Records", "OP02-121_p3", source="held copies")]
    cards = pc.choices(rows, LABELS)
    assert cards[0]["language_source"] == "held copies"
    assert pc.summary(cards)["language_from_held_copies"] == 1


def test_query_is_read_only_held_unlinked_and_never_a_back_face():
    sql = " ".join(pc.HELD_CHOICES_SQL.split()).lower()
    for word in ("insert", "update", "delete", "truncate", "alter", "drop", "create", "grant"):
        assert not re.search(rf"\b{word}\b", sql), word
    assert "status not in ('withdrawn', 'sold')" in sql
    assert "m.match_status = 'verified'" in sql and "not exists" in sql
    assert "r.language = w.language" in sql  # never another language's printing
    assert "cardinality(h.copy_languages) = 1" in sql  # only one recorded copy language is used
    assert "_b([.]png)?$" in pc.HELD_CHOICES_SQL


def test_route_is_founder_only_get_and_registered():
    assert any(getattr(d, "dependency", None) is require_platform_admin_request for d in pc.router.dependencies)
    assert {(r.path, tuple(r.methods)) for r in pc.router.routes} == {
        ("/api/v1/founder/library/printing-labels/held-choices", ("GET",))}
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "app.include_router(printing_choices_router)" in main
    source = (ROOT / "backend/app/printing_choices.py").read_text(encoding="utf-8")
    assert "readonly_snapshot=True" in source and "await require_platform_admin(connection)" in source


def test_switched_off_answers_404(monkeypatch):
    monkeypatch.delenv("TCG_PRINTING_LABELS_ENABLED", raising=False)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool="pool")), state=SimpleNamespace())
    with pytest.raises(HTTPException) as error:
        asyncio.run(pc.held_choices(request, SimpleNamespace(user_id="founder")))
    assert error.value.status_code == 404
