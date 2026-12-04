"""CardSight: why a suggestion was not shown (our reason code only), and plain foil words.

Fix 4 and fix 6 of docs/CARDSIGHT_STOPGAP_20261203.md (3 Dec 2026 video review).
No network, no CardSight call: fakes only.
"""
from __future__ import annotations

import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app import cardsight as cs
from app import recognition_cardsight as rcs
from app import recognition_label_policy as policy
from app import recognition_learning

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
SCRIPTS = ROOT / "backend" / "scripts"

POKEMON = SimpleNamespace(object_type="CARD", game="Pokemon", language="English")
POKEMON_JA = SimpleNamespace(object_type="CARD", game="Pokemon", language="Japanese")
ONE_PIECE = SimpleNamespace(object_type="CARD", game="One Piece", language="English")
MAGIC = SimpleNamespace(object_type="CARD", game="Magic", language="English")


def config():
    return cs.CardSightConfig(enabled=True, api_key="k" * 32)


def card(**overrides):
    values = dict(card_id="cs-zz-9", name="Kyros", number="OP10-046", set_name="Royal Blood",
                  release_name="Royal Blood", language_iso="en", confidence="High")
    values.update(overrides)
    return cs.CardSightCard(**values)


def catalogue(cid, name, number, variant="", language="English", provider_id=None):
    row = {"candidate_key": f"catalogue:{cid}", "source_kind": "CATALOGUE", "catalogue_id": cid,
           "hard_rejected": False, "candidate_snapshot": {"name": name, "card_number": number,
                                                          "language": language, "variant": variant}}
    if provider_id:
        row["provider"], row["provider_id"] = "Punk Records", provider_id
    return row


def live_provider(pid, name, art=None, provider="Punk Records"):
    """A live provider candidate as stored on 3 Dec: no number in its snapshot."""
    return {"candidate_key": f"provider:{provider}:{pid}:", "source_kind": "PROVIDER", "catalogue_id": None,
            "provider": provider, "provider_id": pid, "provider_language": "English", "hard_rejected": False,
            "candidate_snapshot": {"name": name, "art_treatment": art, "language": "English"}}


def kyros_candidates():
    """Our candidates for the real Kyros OP10-046 scan (run 3d144434, 3 Dec 12:18 UTC)."""
    return [catalogue("kyros", "Kyros", "OP10-046", variant="Foil", provider_id="569110/OP10-046"),
            live_provider("OP10-046_r1", "Kyros", "Reprint"),
            live_provider("OP10-046", "Kyros", "Base"),
            live_provider("OP10-046_p1", "Kyros", "Parallel"),
            live_provider("258846", "Kyros", None, "CardTrader"),
            live_provider("258847", "Kyros", "Alternate Art", "CardTrader")]


# ---------------------------------------------------------------- fix 6: plain finish words
@pytest.mark.parametrize("label", ["", "Foil", "Holo", "Holofoil", "holo foil", "Normal", "Non-Foil"])
def test_kyros_foil_maps_to_our_card_whatever_plain_finish_cardsight_names(label):
    answer = card(parallel_name=label, parallel_confidence="High" if label else "")
    match, reason = rcs.map_candidates_with_reason(answer, ONE_PIECE, kyros_candidates())
    assert reason is None and match["catalogue_id"] == "kyros"


def test_kyros_a_specific_parallel_is_still_refused_on_our_foil_row():
    for name in ("Alternate Art", "Parallel", "Manga", "SP", "Special Art"):
        answer = card(parallel_name=name, parallel_confidence="High")
        match, reason = rcs.map_candidates_with_reason(answer, ONE_PIECE, kyros_candidates())
        assert match is None and reason == "PARALLEL", name


def test_foil_and_holofoil_are_ordinary_in_one_piece_and_pokemon_only():
    assert rcs._is_base(["Foil"], "One Piece") and rcs._is_base(["Holofoil"], "Pokemon")
    assert rcs._is_base(["Normal"], "Pokemon") and rcs._is_base([], "Pokemon")
    assert not rcs._is_base(["Reverse Holofoil"], "Pokemon")      # its own printing
    assert not rcs._is_base(["Foil"], "Magic")                    # foil and non-foil share a number
    assert rcs._is_base(["Non-foil"], "Magic")
    assert not rcs._is_base(["Parallel"], "One Piece") and not rcs._is_base(["Alternate Art"], "One Piece")
    assert not rcs._is_base(["Foil"], "One Piece", "OP10-046_p1")  # a parallel id wins over the text
    assert not rcs._is_base([], "One Piece", "OP10-046_r1")        # a reprint is its own printing
    assert not rcs._is_base(["OP12-020_p3"], "One Piece")          # catalogue variant holding a parallel id
    assert rcs.card_parallel(card(parallel_name="Holofoil"), "Pokemon") == ""
    assert rcs.card_parallel(card(parallel_name="Foil"), "Magic") == "foil"
    assert rcs.card_parallel(card(parallel_name="Reverse Holo"), "Pokemon") == "reverse holo"


def test_reverse_holo_is_never_swapped_for_the_ordinary_holo():
    rows = [catalogue("holo", "Eiscue ex", "020/108", variant="Holofoil", language="Japanese"),
            catalogue("rev", "Eiscue ex", "020/108", variant="Reverse Holofoil", language="Japanese")]
    eiscue = card(name="Eiscue ex", number="020/108", language_iso="ja", set_name="", release_name="")
    assert rcs.map_to_candidates(eiscue, POKEMON_JA, rows)["catalogue_id"] == "holo"
    assert rcs.map_to_candidates(eiscue, POKEMON_JA, rows[:1])["catalogue_id"] == "holo"   # the real Eiscue row
    assert rcs.map_to_candidates(card(name="Eiscue ex", number="020/108", language_iso="ja",
                                      parallel_name="Holo"), POKEMON_JA, rows)["catalogue_id"] == "holo"
    reverse = card(name="Eiscue ex", number="020/108", language_iso="ja", parallel_name="Reverse Holo")
    assert rcs.map_to_candidates(reverse, POKEMON_JA, rows)["catalogue_id"] == "rev"
    # Sure of reverse holo, we only hold the ordinary holo: refuse.
    match, reason = rcs.map_candidates_with_reason(
        card(name="Eiscue ex", number="020/108", language_iso="ja", parallel_name="Reverse Holo",
             parallel_confidence="High"), POKEMON_JA, rows[:1])
    assert match is None and reason == "PARALLEL"
    # CardSight names the ordinary holo, we only hold the reverse: refuse (it used to pass,
    # "holo" being a substring of "reverse holofoil").
    match, reason = rcs.map_candidates_with_reason(
        card(name="Eiscue ex", number="020/108", language_iso="ja", parallel_name="Holo"), POKEMON_JA, rows[1:])
    assert match is None and reason == "PARALLEL"


def test_magic_foil_needs_our_foil_printing():
    rows = [catalogue("nf", "Sol Ring", "1", variant="Normal"), catalogue("f", "Sol Ring", "1", variant="Foil")]
    sol = card(name="Sol Ring", number="1", set_name="", release_name="")
    assert rcs.map_to_candidates(sol, MAGIC, rows)["catalogue_id"] == "nf"
    assert rcs.map_to_candidates(card(name="Sol Ring", number="1", parallel_name="Foil"), MAGIC,
                                 rows)["catalogue_id"] == "f"


def test_punk_records_parallel_rows_without_words_are_not_ordinary():
    rows = [{"provider": "Punk Records", "provider_id": "OP10-046", "name": "Kyros", "base_card_id": "OP10-046",
             "language": "English", "set_name": "Royal Blood", "finish": None},
            {"provider": "Punk Records", "provider_id": "OP10-046_p1", "name": "Kyros",
             "base_card_id": "OP10-046", "language": "English", "set_name": "Royal Blood", "finish": None}]
    rows = [dict(r, hard_rejected=False, source_kind="PROVIDER") for r in rows]
    assert rcs.map_to_candidates(card(), ONE_PIECE, rows)["provider_id"] == "OP10-046"
    assert rcs.map_to_candidates(card(parallel_name="Foil"), ONE_PIECE, rows)["provider_id"] == "OP10-046"


# ---------------------------------------------------------------- fix 4: our reason codes
def test_each_mapping_step_gives_its_own_reason():
    def reason(answer, rows, obs=ONE_PIECE):
        return rcs.map_candidates_with_reason(answer, obs, rows)[1]

    kyros = catalogue("kyros", "Kyros", "OP10-046", variant="Foil")
    assert reason(card(number="OP10-047"), [kyros]) == "NO_NUMBER_MATCH"
    assert reason(card(name="Kid & Killer"), [kyros]) == "NAME_MISMATCH"
    assert reason(card(language_iso="ja"), [kyros]) == "LANGUAGE"
    assert reason(card(parallel_name="Alternate Art", parallel_confidence="High"), [kyros]) == "PARALLEL"
    twins = [kyros, catalogue("kyros2", "Kyros", "OP10-046", variant="Normal")]
    assert reason(card(), twins) == "AMBIGUOUS"
    assert reason(card(), []) == "NO_NUMBER_MATCH"
    assert reason(card(), [kyros]) is None


def test_outcome_reasons():
    assert rcs.outcome_drop_reason(cs.CardSightOutcome("NO_CARD", "NO_IDENTIFIED_CARD")) == "NO_CARD"
    assert rcs.outcome_drop_reason(cs.CardSightOutcome("NO_CARD", "INCOMPLETE_CARD")) == "INCOMPLETE"
    assert rcs.outcome_drop_reason(cs.CardSightOutcome("LOW_CONFIDENCE", "BELOW_MIN_CONFIDENCE")) == "LOW_CONFIDENCE"
    assert rcs.outcome_drop_reason(cs.CardSightOutcome("FAILED", "SCAN_BUDGET")) == "FAILED"
    assert rcs.outcome_drop_reason(cs.CardSightOutcome("SKIPPED", "BREAKER_OPEN")) == "NOT_ASKED"
    assert rcs.outcome_drop_reason(cs.CardSightOutcome("WHATEVER")) == "FAILED"


@pytest.mark.asyncio
async def test_reference_step_reasons_and_not_covered():
    @asynccontextmanager
    async def connection():
        yield object()

    async def empty(conn, query):
        return []

    answer = card(name="Kid & Killer", number="EB01-003")
    _, marker = await rcs.build_suggestion(cs.CardSightOutcome("OK", card=answer), ONE_PIECE, [],
                                           owner_id="o", connection_factory=connection, config=config(),
                                           lookup=empty, run_id="run-1")
    assert marker["drop_reason"] == "NOT_COVERED" and marker["candidates_drop_reason"] == "NO_NUMBER_MATCH"

    def reference(name):
        async def lookup(conn, query):
            return [{"provider": "Punk Records", "provider_id": "EB01-003", "system_code": "ONE_PIECE_CARD_GAME",
                     "name": name, "base_card_id": "EB01-003", "language": "English",
                     "set_name": "Memorial Collection", "finish": None}]
        return lookup

    # The "&amp;" catalogue damage seen on 3 Dec no longer blocks the match:
    # names are decoded before comparing (fix 5, html_text.decode_entities).
    _, marker = await rcs.build_suggestion(cs.CardSightOutcome("OK", card=answer), ONE_PIECE, [],
                                           owner_id="o", connection_factory=connection, config=config(),
                                           lookup=reference("Kid &amp; Killer"), run_id="run-1")
    assert marker["suggestion_shown"] is True and "drop_reason" not in marker
    # A genuinely different name is still refused.
    _, marker = await rcs.build_suggestion(cs.CardSightOutcome("OK", card=answer), ONE_PIECE, [],
                                           owner_id="o", connection_factory=connection, config=config(),
                                           lookup=reference("Chaka &amp; Pell"), run_id="run-1")
    assert marker["drop_reason"] == "NAME_MISMATCH" and marker["suggestion_shown"] is False


# ---------------------------------------------------------------- never CardSight's content
SAID = ("Kyros", "OP10-046", "OP10", "046", "cs-zz-9", "Royal Blood", "Medium", "Low", "Ultra Holo Zeta")


def _no_cardsight_text(text: str):
    for word in SAID:
        assert word not in text, word


@pytest.mark.asyncio
async def test_marker_and_log_carry_only_our_code_and_the_scan_id(caplog):
    @asynccontextmanager
    async def connection():
        yield object()

    async def lookup(conn, query):
        return []

    caplog.set_level(logging.DEBUG)
    # A fixed scan id with no digits: a random uuid4 contains "046" (the
    # fixture card's number) about once in 140 runs, which made this guard
    # fail by chance. The guard itself stays exactly as strict.
    run_id = UUID("abcdefab-cdef-4abc-adef-abcdefabcdef")
    for word in SAID:
        assert word not in str(run_id)
    answers = [cs.CardSightOutcome("OK", card=card(confidence="Medium", parallel_name="Ultra Holo Zeta",
                                                   parallel_confidence="Low")),
               cs.CardSightOutcome("OK", card=card(confidence="Medium")),
               cs.CardSightOutcome("LOW_CONFIDENCE", "BELOW_MIN_CONFIDENCE"),
               cs.CardSightOutcome("NO_CARD", "INCOMPLETE_CARD")]
    candidates = [catalogue("x", "Someone Else", "ST01-001")]
    for outcome in answers:
        suggestion, marker = await rcs.build_suggestion(outcome, ONE_PIECE, candidates, owner_id="o",
                                                        connection_factory=connection, config=config(),
                                                        lookup=lookup, run_id=run_id)
        assert suggestion is None
        assert set(marker) <= {"provider", "consulted", "suggestion_shown", "drop_reason", "candidates_drop_reason",
                               "outcome_detail"}
        assert marker.get("outcome_detail") is None or marker["outcome_detail"] in rcs.OUTCOME_DETAILS
        assert marker["drop_reason"] in rcs.DROP_REASONS
        assert marker.get("candidates_drop_reason", "NO_NUMBER_MATCH") in rcs.DROP_REASONS
        _no_cardsight_text(json.dumps(marker))
    lines = [r.getMessage() for r in caplog.records if "CARDSIGHT_SUGGESTION_NOT_SHOWN" in r.getMessage()]
    assert len(lines) == len(answers)
    for line in lines:
        _no_cardsight_text(line)
        assert re.fullmatch(r"CARDSIGHT_SUGGESTION_NOT_SHOWN run_id=\S+ reason=[A-Z_]+ candidates_reason=[A-Z_]+ detail=[A-Z0-9_]+",
                            line), line
        assert str(run_id) in line


def test_drop_reason_codes_are_fixed_words_not_cardsight_fields():
    assert all(re.fullmatch(r"[A-Z_]+", code) for code in rcs.DROP_REASONS)
    # An unexpected value is never written through.
    marker = rcs._dropped({"provider": "CARDSIGHT"}, "Kyros OP10-046", "r")
    assert marker["drop_reason"] == "MAPPING_ERROR"


# ---------------------------------------------------------------- excluded from every export
def test_export_copy_drops_the_assist_marker_in_either_form():
    evidence = {"items": [1], "timings_ms": {"a": 1},
                "assist": {"provider": "CARDSIGHT", "consulted": True, "suggestion_shown": False,
                           "drop_reason": "PARALLEL"}}
    assert policy.export_provider_evidence(evidence) == {"items": [1], "timings_ms": {"a": 1}}
    text = policy.export_provider_evidence(json.dumps(evidence))
    assert json.loads(text) == {"items": [1], "timings_ms": {"a": 1}}
    assert policy.export_provider_evidence(None) is None
    assert policy.export_provider_evidence("{broken") is None


@pytest.mark.asyncio
async def test_learning_examples_never_copy_the_cardsight_marker():
    stored = []

    class Conn:
        async def fetchrow(self, sql, *args):
            if "from tcg.recognition_feedback f" in sql:
                return {"feedback_id": uuid4(), "owner_id": uuid4(), "outcome": "CORRECTED_BY_SEARCH",
                        "selected_catalogue_id": uuid4(), "supersedes_feedback_id": None, "actor_user_id": uuid4(),
                        "system_code": "ONE_PIECE_CARD_GAME", "ai_model": "m", "source_image_sha256": "ab" * 32,
                        "source_width": 1, "source_height": 1, "source_fingerprints": {}, "ai_observation": {},
                        "provider_evidence": {"items": [], "assist": {"provider": "CARDSIGHT", "consulted": True,
                                                                      "suggestion_shown": False,
                                                                      "drop_reason": "NAME_MISMATCH"}},
                        "top_score": None, "runner_up_score": None, "score_margin": None}
            if "insert into tcg.recognition_learning_examples" in sql:
                stored.append(args)
                raise _Stop()
            return None

        async def fetchval(self, sql, *args):
            return None

    class _Stop(Exception):
        pass

    async def system(connection, row):
        return "ONE_PIECE_CARD_GAME"

    import app.recognition_learning as rl
    original = rl.resolve_learning_system_code
    rl.resolve_learning_system_code = system
    try:
        with pytest.raises(_Stop):
            await recognition_learning.materialize_learning_example(
                Conn(), run_id=uuid4(), feedback_id=uuid4(), engine_version="v", label_provenance="OUR_SEARCH")
    finally:
        rl.resolve_learning_system_code = original
    evidence = stored[0][13]
    assert "assist" not in json.dumps(evidence, default=str) and "drop_reason" not in json.dumps(evidence, default=str)


def test_no_report_dashboard_or_export_reads_the_drop_reason():
    """CardSight's terms forbid measuring it: the code is read nowhere but where it is written."""
    allowed = {"recognition_cardsight.py"}
    for path in [*APP.rglob("*.py"), *SCRIPTS.glob("*.py")]:
        text = path.read_text(encoding="utf-8")
        if "drop_reason" in text and path.name not in allowed:
            pytest.fail(f"{path.name} reads the CardSight drop reason; it must stay a per-scan debug note")
    for name in ("recognition_benchmark_api.py", "recognition_evaluation.py", "recognition_shadow_report.py"):
        assert "'assist'" not in (APP / name).read_text(encoding="utf-8")
