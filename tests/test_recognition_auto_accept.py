"""Strict scan auto-accept (owner phone test 4 Dec 2026, part C)."""
import asyncio
from dataclasses import replace
from pathlib import Path

from app import recognition_label_policy as policy
from app import recognition_auto_accept as auto
from app.recognition_auto_accept import Thresholds, assess, payload_decision, replay

ROOT = Path(__file__).resolve().parents[1]
T = Thresholds()


def top(**extra):
    signals = {"card_number": {"match": 1, "source": "vision", "confidence": 0.97, "ocr_conflict": False},
               "name": {"match": 1}, "language": {"match": 1},
               "visual": {"available": True, "match": 0.95}, "provider": {"provider_id": "OP11-092"}}
    signals.update(extra.pop("signals", {}))
    row = {"id": "c1", "rank": 1, "source_kind": "CATALOGUE", "catalogue_id": "card-1", "hard_rejected": False,
           "market_value_minor": 35, "signals": signals,
           "candidate_snapshot": {"card_number": "OP11-092", "product_type": "CARD", "language": "English"}}
    row.update(extra)
    return row


def run(**extra):
    row = {"status": "NEEDS_REVIEW", "risk_flags": [],
           "ai_observation": {"object_type": "CARD", "name_confidence": 0.99, "language": "English",
                              "card_number": "OP11-092", "card_number_confidence": 0.84,
                              "language_confidence": 0.99, "image_quality": "GOOD", "counterfeit_concerns": []}}
    observation = extra.pop("observation", {})
    row.update(extra)
    row["ai_observation"] = {**row["ai_observation"], **observation}
    return row


def blockers(**kw):
    return assess(run=kw.pop("run_row", run()), candidates=kw.pop("candidates", [top()]), thresholds=kw.pop("t", T),
                  assist=kw.pop("assist", None))["blockers"]


def test_a_clear_cheap_exact_scan_is_accepted():
    decision = assess(run=run(), candidates=[top()], thresholds=T)
    assert decision == {"eligible": True, "candidate_id": "c1", "catalogue_id": "card-1", "library_printing": None,
                        "value_minor": 35, "blockers": []}


def test_every_condition_blocks_on_its_own():
    # The number read from the card must be this printing's own number, at >= 0.80.
    assert "NUMBER_NOT_READ_CLEARLY" in blockers(run_row=run(observation={"card_number_confidence": 0.65}))
    assert "NUMBER_NOT_READ_CLEARLY" in blockers(run_row=run(observation={"card_number": "OP11-093"}))
    assert "NUMBER_NOT_READ_CLEARLY" in blockers(run_row=run(observation={"card_number": ""}))
    assert "NUMBER_NOT_READ_CLEARLY" in blockers(candidates=[top(signals={"card_number": {"match": 1, "ocr_conflict": True}})])
    assert "NUMBER_NOT_READ_CLEARLY" in blockers(run_row=run(risk_flags=["OCR_CARD_NUMBER_CONFLICT"]))
    # A misread set total is not the card's number ("076/094" for 076/84).
    pokemon = top(candidate_snapshot={"card_number": "076/84", "product_type": "CARD"})
    assert blockers(run_row=run(observation={"card_number": "076/094"}), candidates=[pokemon]) == []
    assert "NAME_NOT_CERTAIN" in blockers(candidates=[top(signals={"name": {"match": 0.8}})])
    assert "NAME_NOT_CERTAIN" in blockers(run_row=run(observation={"name_confidence": 0.7}))
    assert "LANGUAGE_NOT_CERTAIN" in blockers(candidates=[top(signals={"language": {"match": 0}})])
    assert "LANGUAGE_NOT_CERTAIN" in blockers(run_row=run(observation={"language": "Unknown"}))
    assert "POOR_IMAGE_QUALITY" in blockers(run_row=run(observation={"image_quality": "POOR"}))
    assert "POTENTIAL_COUNTERFEIT" in blockers(run_row=run(observation={"counterfeit_concerns": ["font"]}))
    assert "RISK_FLAG:ART_TREATMENT_CONFLICT" in blockers(run_row=run(risk_flags=["ART_TREATMENT_CONFLICT"]))
    assert "OVER_VALUE_CEILING" in blockers(candidates=[top(market_value_minor=2_000)])
    assert "OVER_VALUE_CEILING" in blockers(candidates=[top(market_value_minor=5, candidate_snapshot={
        "card_number": "OP11-092", "max_known_value_minor": 9_000})])
    assert "VALUE_UNKNOWN" in blockers(candidates=[top(market_value_minor=None)])
    assert "NOT_A_PRINTING" in blockers(candidates=[top(source_kind="PROVIDER", catalogue_id=None)])
    assert "NOT_A_RAW_CARD" in blockers(run_row=run(observation={"object_type": "GRADED_CARD"}))
    assert "SCAN_NOT_ANSWERED" in blockers(run_row=run(status="FAILED"))
    assert blockers(candidates=[]) == ["NO_SUGGESTION"]


def test_never_an_outside_answer():
    assert "OUTSIDE_SUGGESTION_DIFFERS" in blockers(assist={"candidate_id": "c2"})
    assert blockers(assist={"candidate_id": "c1"}) == []


def test_a_parallel_is_never_taken_for_the_base_unless_the_pictures_separate_them():
    parallel = top(id="c2", rank=2, catalogue_id="card-2-parallel", signals={"visual": {"available": True, "match": 0.90}})
    assert "PRINTING_TIE" in blockers(candidates=[top(), parallel])          # 0.95 vs 0.90: gap 0.05 < 0.08
    # A tie the engine flags is never auto-accepted, however good the picture.
    assert "PRINTING_TIE" in blockers(run_row=run(risk_flags=["AMBIGUOUS_PRINTING"]),
                                      candidates=[top(signals={"visual": {"available": True, "match": 0.99}})])
    clear = top(signals={"visual": {"available": True, "match": 0.99}})
    assert blockers(candidates=[clear, parallel]) == []                      # gap 0.09
    assert "PRINTING_TIE" in blockers(run_row=run(risk_flags=["PROVIDER_PRINTING_AMBIGUITY"]),
                                      candidates=[top(signals={"visual": {"available": False, "match": 0.99}})])
    same_printing = top(id="c3", rank=2, source_kind="PROVIDER", catalogue_id=None, provider_id="OP11-092",
                        signals={"visual": {"available": True, "match": 0.95}})
    assert blockers(candidates=[top(), same_printing]) == []                 # the same printing via the library
    other_card = top(id="c4", rank=2, catalogue_id="card-9", candidate_snapshot={"card_number": "OP11-093"})
    assert blockers(candidates=[top(), other_card]) == []


def test_thresholds_are_settings():
    assert blockers(candidates=[top(market_value_minor=1_500)], t=replace(T, max_value_minor=1_000)) == ["OVER_VALUE_CEILING"]
    relaxed = replace(T, min_number_confidence=0.6)
    assert blockers(candidates=[top(signals={"card_number": {"match": 1, "source": "vision", "confidence": 0.65}})], t=relaxed) == []


class Constraint:
    def __init__(self, definition):
        self.definition, self.queries = definition, 0

    async def fetchval(self, *_):
        self.queries += 1
        return self.definition


class Settings:
    recognition_auto_accept_enabled = False
    recognition_auto_accept_max_value_minor = 2_000
    recognition_auto_accept_min_number_confidence_bps = 8000
    recognition_auto_accept_min_name_confidence_bps = 9500
    recognition_auto_accept_min_language_confidence_bps = 9500
    recognition_auto_accept_min_visual_bps = 9000
    recognition_auto_accept_min_visual_gap_bps = 800


def decide(enabled, definition):
    auto._ready = None
    settings = Settings(); settings.recognition_auto_accept_enabled = enabled
    connection = Constraint(definition)
    result = asyncio.run(payload_decision(connection, run=run(), candidates=[top()], assist=None, settings=settings))
    return result, connection.queries


def test_off_by_default_and_never_before_its_migration():
    from app.settings import Settings as Real
    assert Real.__dataclass_fields__["recognition_auto_accept_enabled"].default is False
    off, queries = decide(False, None)
    assert (off["eligible"], off["apply"], queries) == (True, False, 0)
    pending, _ = decide(True, "CHECK (label_provenance IN ('OUR_SEARCH'))")
    assert pending["apply"] is False
    on, _ = decide(True, "CHECK (label_provenance IN ('OUR_SEARCH','OUR_AUTO_ACCEPT'))")
    assert on["apply"] is True
    auto._ready = None


def test_auto_accepted_answers_never_train_or_measure_the_engine():
    assert policy.OUR_AUTO_ACCEPT == auto.AUTO_ACCEPT == "OUR_AUTO_ACCEPT"
    assert policy.training_allowed("OUR_AUTO_ACCEPT", "CONFIRMED_TOP") is False
    assert policy.label_source("OUR_AUTO_ACCEPT", "CONFIRMED_TOP") not in policy.SHADOW_REPORT_LABEL_SOURCES
    assert "OUR_AUTO_ACCEPT" not in policy.training_label_sql("f")


def test_the_feedback_route_checks_the_rule_again():
    source = (ROOT / "backend/app/recognition.py").read_text(encoding="utf8")
    assert "auto_accepted: bool = False" in source
    assert 'payload.outcome not in {"CONFIRMED_TOP", "CORRECTED_BY_SEARCH"}' in source
    check = source[source.index("if payload.auto_accepted:\n                # Never trust the browser"):]
    assert 'same_card = kept_is_printing(' in check[:900] and 'if not (decision["apply"] and same_card):' in check[:900]
    assert "label_provenance = AUTO_ACCEPT" in source
    assert 'result["auto_accept"] = await auto_accept_decision(' in source


def test_replay_counts_against_the_sellers_kept_card_only():
    runs = [dict(run(), id="r1", labelled=True, kept_catalogue_id="card-1"),
            dict(run(), id="r2", labelled=True, kept_catalogue_id="card-other"),
            dict(run(risk_flags=["ART_TREATMENT_CONFLICT"]), id="r3", labelled=True, kept_catalogue_id="card-1"),
            dict(run(), id="r4", labelled=False, kept_catalogue_id=None)]
    candidates = [dict(top(), run_id=r) for r in ("r1", "r2", "r3", "r4")]
    report = replay(runs, candidates, {}, T)
    assert report["labelled"]["scans"] == 3 and report["labelled"]["would_auto_accept"] == 2
    assert (report["labelled"]["correct"], report["labelled"]["wrong"]) == (1, 1)
    assert report["labelled"]["error_rate"] == 0.5
    assert report["unlabelled_recent"] == {"scans": 1, "would_auto_accept": 1}
    assert report["blockers"] == {"RISK_FLAG:ART_TREATMENT_CONFLICT": 1}


def test_replay_reads_truth_only_through_the_label_policy():
    source = (ROOT / "backend/app/recognition_auto_accept.py").read_text(encoding="utf8")
    assert 'REPLAY_RUNS_SQL.replace("{label_filter}", training_label_sql("l", run_column="l.run_id"))' in source
    assert "require_platform_admin_request" in source
    migration = (ROOT / "database/migrations/20261204190000_recognition_auto_accept_provenance.sql").read_text()
    assert "'OUR_AUTO_ACCEPT'" in migration and "drop table" not in migration.lower()


def library(**extra):
    row = top(source_kind="PROVIDER", catalogue_id=None, provider="Punk Records", system_code="ONE_PIECE_CARD_GAME",
              provider_language="English", provider_id="OP11-092",
              signals={"name": {"match": 0}, "visual": {"available": True, "match": 0.6}},
              candidate_snapshot={"name": "Helmeppo", "base_card_id": "OP11-092", "art_treatment": "Base",
                                  "identity_matches": {"name": 1, "card_number": 1}})
    signals = extra.pop("signals", None)
    row.update(extra)
    if signals:
        row["signals"] = {**row["signals"], **signals}
    return row


def test_a_card_library_printing_is_accepted_and_linked_on_add():
    decision = assess(run=run(risk_flags=["UNMAPPED_PROVIDER_CANDIDATE", "UNMAPPED_PROVIDER_CHALLENGER"]),
                      candidates=[library()], thresholds=T)
    assert decision["eligible"] and decision["catalogue_id"] is None
    assert decision["library_printing"] == {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME",
                                            "language": "English", "provider_id": "OP11-092"}
    unsure = library(candidate_snapshot={"base_card_id": "OP11-092", "identity_matches": {"name": 0.5}})
    assert "NAME_NOT_CERTAIN" in blockers(candidates=[unsure])


def test_a_parallel_needs_the_picture_to_confirm_it():
    # Both wrong accepts on the 4 Dec replay: a library parallel, the seller kept the base.
    parallel = library(provider_id="OP11-092_p1")
    assert "SPECIAL_PRINTING_NOT_CONFIRMED" in blockers(candidates=[parallel])
    confirmed = library(provider_id="OP11-092_p1", signals={"visual": {"available": True, "match": 0.93}})
    assert blockers(candidates=[confirmed]) == []
    named = top(candidate_snapshot={"name": "Sabo (Parallel)", "card_number": "OP11-092", "product_type": "CARD"},
                signals={"visual": {"available": True, "match": 0.7}})
    assert "SPECIAL_PRINTING_NOT_CONFIRMED" in blockers(candidates=[named])


def test_an_unpriced_common_is_not_a_costly_mistake_but_an_unpriced_rare_asks():
    common = top(market_value_minor=None, candidate_snapshot={"card_number": "OP11-092", "rarity": "Common"})
    assert blockers(candidates=[common]) == []
    rare = top(market_value_minor=None, candidate_snapshot={"card_number": "OP11-092", "rarity": "SR"})
    assert blockers(candidates=[rare]) == ["VALUE_UNKNOWN"]


def test_real_doubts_still_block():
    for flag in ("ART_TREATMENT_CONFLICT", "INSUFFICIENT_INDEPENDENT_EVIDENCE", "FINISH_UNRESOLVED",
                 "GAME_PRINTING_VALIDATION_REQUIRED", "PROVIDER_CONFLICT", "SET_CONFLICT"):
        assert "RISK_FLAG:" + flag in blockers(run_row=run(risk_flags=[flag]))


def test_replay_counts_a_library_printing_kept_by_the_seller_as_correct():
    runs = [dict(run(), id="r1", labelled=True, kept_catalogue_id="made-on-add"),
            dict(run(), id="r2", labelled=True, kept_catalogue_id="other")]
    candidates = [dict(library(), run_id="r1"), dict(library(), run_id="r2")]
    kept = {"made-on-add": {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME",
                            "provider_language": "English", "provider_id": "OP11-092"},
            "other": {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME",
                      "provider_language": "English", "provider_id": "OP11-092_p1"}}
    report = replay(runs, candidates, kept, T)
    assert (report["labelled"]["correct"], report["labelled"]["wrong"]) == (1, 1)
