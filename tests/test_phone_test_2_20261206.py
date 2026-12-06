"""Test-account phone test, 6 Dec 2026 (19:55): ranking, labels and the free reader.

- "Full-card artwork" is the plain Fusion World / Masters layout: the plain printing comes first
  there (Son Goku : DA FB07-010_p1 was put first); on One Piece it still means a special printing.
- A search answer in another language than the one read never trains (5 Korean Pokémon cards).
- The free reader finds "005/71" for a read "005/071" and snaps it exactly.
- The "Which version?" row is counted on the scan (shown, then picked).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

import plan23_resolver_scenarios as scenario
from app import free_number_reader as reader
from app import recognition_label_policy as policy
from app import recognition_picks
from app import recognition_printing_order as order


def read(game, art, **overrides):
    return scenario.observation(game=game, art_treatment_text=art, visible_markers=[], finish_text="", **overrides)


def bandai(number, provider_id):
    return {"source_kind": "PROVIDER", "hard_rejected": False, "provider_id": provider_id,
            "candidate_snapshot": {"name": "Son Goku : DA", "base_card_id": number}}


def test_full_card_art_is_the_plain_layout_outside_one_piece():
    rows = [bandai("FB07-010", "583007:FB07-010_p1"), bandai("FB07-010", "583007:FB07-010")]
    fw = read("Dragon Ball Super Fusion World", "Full-card artwork behind the rules text",
              name_guess="Son Goku : DA", card_number="FB07-010")
    ordered, flags = order.order_by_description(fw, rows)
    assert ordered[0]["provider_id"] == "583007:FB07-010" and "PRINTING_FROM_DESCRIPTION" in flags
    assert not order.described_special(fw)
    one_piece = read("One Piece", "Full-card artwork with decorative background", name_guess="Lim", card_number="OP09-022")
    assert not order.described_special(one_piece)                 # 21:17 test: not reliable on One Piece either
    marked = read("Dragon Ball Super Fusion World", "Parallel art", name_guess="Son Goku : DA", card_number="FB07-010")
    assert order.described_special(marked)                        # an explicit marker counts everywhere


def test_a_search_answer_in_another_language_never_trains():
    sql = policy.training_label_sql("l", run_column="l.run_id")
    assert "l.outcome='CORRECTED_BY_SEARCH'" in sql
    assert "lower(lm_run.ai_observation->>'language')<>lower(coalesce(lm_card.language,'English'))" in sql
    assert "nullif(lower(lm_run.ai_observation->>'language'),'unknown') is not null" in sql
    assert "and not (" in sql                                     # excluded, not required
    assert "lm_run" not in policy.training_label_sql("l")          # only where the run is known


def test_the_free_reader_tries_each_stored_form_of_a_fraction():
    assert set(reader.fraction_variants("005/071")) == {"005/071", "005/71", "5/071", "5/71"}
    assert "64/83" in reader.fraction_variants("064/083")
    assert reader.fraction_variants("58/102") == ["58/102", "058/102"]
    assert reader.fraction_variants("OP01-001") == ["OP01-001"]
    assert reader.snap_number(["005/071"], ["005/71"]) == ("005/71", 0)          # exact, not one off
    assert reader.snap_number(["OP05-0119"], ["OP05-119"]) == ("OP05-119", 0)

    seen = {}

    class Connection:
        async def fetch(self, sql, params):
            seen["params"] = params
            return [{"card_number": "005/71", "name": "Forretress ex"}]

    found = asyncio.run(reader._candidates(Connection(), ["005/071"]))
    assert "005/71" in seen["params"] and found == {"005/71": {"Forretress ex"}}


def test_the_version_row_is_counted_on_the_scan(monkeypatch):
    owner_id, run_id, seen = uuid4(), uuid4(), {}

    class Connection:
        async def fetchval(self, sql, *args):
            seen["sql"], seen["args"] = sql, args
            return run_id

    class Scope:
        async def __aenter__(self):
            return Connection()

        async def __aexit__(self, *exc):
            return False

    async def owner(connection):
        return {"id": owner_id}

    monkeypatch.setattr(recognition_picks, "user_connection", lambda *a, **k: Scope())
    monkeypatch.setattr(recognition_picks, "_owner", owner)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db_pool=None)), state=SimpleNamespace(request_id="r"))
    choice = recognition_picks.VersionChoice(shown=3, picked=2, label="Reprint")
    assert asyncio.run(recognition_picks.recognition_version_choice(run_id, choice, request,
                                                                    SimpleNamespace(user_id=uuid4()))) == {"kept": True}
    assert "'version_choice'" in seen["sql"] and seen["args"][1:] == (run_id, owner_id)
    for bad in ({"shown": 1}, {"shown": 3, "picked": 5}, {"shown": 2, "extra": 1}):
        with pytest.raises(ValidationError):
            recognition_picks.VersionChoice.model_validate(bad)
    with pytest.raises(Exception):
        asyncio.run(recognition_picks.recognition_version_choice(
            run_id, recognition_picks.VersionChoice(shown=2, picked=3), request, SimpleNamespace(user_id=uuid4())))
