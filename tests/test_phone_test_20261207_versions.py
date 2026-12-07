"""Phone test 7 Dec 2026: the wrong version or the wrong card shown first (stored candidates, no photos).

- Bonney OP12-118, Shanks OP06-007, Kuzan OP02-121: catalogue rows made from the card library carry
  the library id as their variant ("OP12-118_p2") and no provider id; the parallel counted as the
  plain printing and came first. The variant's suffix now counts.
- Mega Zygarde ex (Japanese 046/80) read as 044/080 at 0.62: refused for the number, so number-less
  library rows came first. Zero padding is ignored when judging a misread.
- Kaido P-040 read at 0.40, name at 0.99: number-less ST04-003 library rows came first. A less clear
  number counts when the same row carries the clearly read name.
"""
from __future__ import annotations

import plan23_resolver_scenarios as scenario
from app import recognition_engine as engine
from app import recognition_printing_order as order


def made_from_library(name, number, variant):
    return {"source_kind": "CATALOGUE", "hard_rejected": False, "provider_id": None, "score": 1.0,
            "candidate_snapshot": {"name": name, "card_number": number, "variant": variant}}


def plain(name, number, provider_id):
    return {"source_kind": "CATALOGUE", "hard_rejected": False, "provider_id": provider_id, "score": 1.0,
            "candidate_snapshot": {"name": name, "card_number": number, "variant": "Foil"}}


def test_a_library_id_variant_is_the_printing_it_names():
    assert order.printing_kind(made_from_library("Jewelry Bonney", "OP12-118", "OP12-118_p2")) == "PARALLEL"
    assert order.printing_kind(made_from_library("Kuzan", "OP02-121", "OP02-121_r1")) == "REPRINT"
    assert order.printing_kind(made_from_library("Kuzan", "OP02-121", "OP02-121")) == "BASE"
    assert order.printing_kind(plain("Shanks", "OP06-007", "569106/OP06-007")) == "BASE"


def test_bonney_shanks_and_kuzan_show_the_plain_printing_first():
    plain_read = scenario.observation(art_treatment_text="Full-card illustration with an ornate gold-colored border.",
                                      finish_text="", visible_markers=["COUNTER +1000"], language="English")
    for rows in (
        [made_from_library("Jewelry Bonney", "OP12-118", "OP12-118_p2"),
         plain("Jewelry Bonney (118)", "OP12-118", "OP12-118"),
         made_from_library("Jewelry Bonney", "OP12-118", "OP12-118_p1")],
        [made_from_library("Shanks", "OP06-007", "OP06-007_p1"),
         made_from_library("Shanks", "OP06-007", "OP06-007_r1"),
         plain("Shanks", "OP06-007", "569106/OP06-007")],
        [made_from_library("Kuzan", "OP02-121", "OP02-121_p3"),
         made_from_library("Kuzan", "OP02-121", "OP02-121_r1"),
         made_from_library("Kuzan", "OP02-121", "OP02-121")],
    ):
        ordered, flags = order.order_by_description(plain_read, rows)
        assert order.printing_kind(ordered[0]) == "BASE" and "PRINTING_FROM_DESCRIPTION" in flags


def test_a_padded_misread_is_a_slip_not_another_number():
    assert engine._number_slip("044/080", "046/80")
    assert engine._number_slip("OP05-007", "OP05-9")
    assert not engine._number_slip("044/080", "44/80")          # the same number: not a slip
    assert not engine._number_slip("044/080", "112/80")


def test_mega_zygarde_read_as_044_shows_the_046_card_first():
    observation = scenario.observation(game="Pokemon", language="Japanese", name_guess="メガジガルデex",
                                       name_english_guess="Mega Zygarde ex", name_confidence=0.96,
                                       card_number="044/080", card_number_confidence=0.62)
    def row(name, number, score, rejected=False):
        return {"candidate_key": f"{name}{number}{score}", "score": score, "printing_score": 0.0,
                "hard_rejected": rejected, "rejection_reasons": ["collector number mismatch"] if rejected else [],
                "candidate_snapshot": {"name": name, "card_number": number}}
    ranked = [row("メガジガルデex", None, 0.419), row("メガジガルデex", None, 0.411),
              row("Mega Zygarde ex", "046/080", 0.204), row("メガジガルデex", "046/80", 0.581, rejected=True)]
    out = engine.lift_number_slips(observation, ranked)
    assert out[0]["candidate_snapshot"]["card_number"] == "046/80" and out[0]["number_name_conflict"]


def kaido(confidence, name_confidence=0.99):
    return scenario.observation(language="English", name_guess="Kaido", name_english_guess="Kaido",
                                name_confidence=name_confidence, card_number="P-040",
                                card_number_confidence=confidence)


def kaido_rows():
    def row(name, number, score):
        return {"candidate_key": f"{name}{number}{score}", "score": score, "printing_score": 0.0,
                "hard_rejected": False, "rejection_reasons": [],
                "candidate_snapshot": {"name": name, "card_number": number}}
    return [row("Kaido", None, 0.720), row("Kaido", None, 0.719), row("Kaido", "P-010", 0.690),
            row("Kaido (Event Pack Vol. 9)", "P-040", 0.614), row("Queen", "P-040", 0.65)]


def test_kaido_p040_read_unclearly_but_named_clearly_comes_first():
    shown = sorted(engine.prefer_read_number(kaido(0.40), kaido_rows()), key=engine.candidate_display_order)
    assert shown[0]["candidate_snapshot"] == {"name": "Kaido (Event Pack Vol. 9)", "card_number": "P-040"}
    queen = next(r for r in shown if r["candidate_snapshot"]["name"] == "Queen")
    assert queen["read_number_match"] is False                 # the number alone, read unclearly, is not enough


def test_an_unclear_number_without_a_clear_name_changes_nothing():
    for observation in (kaido(0.20), kaido(0.40, name_confidence=0.90)):
        out = engine.prefer_read_number(observation, kaido_rows())
        assert all("read_number_match" not in r for r in out)
