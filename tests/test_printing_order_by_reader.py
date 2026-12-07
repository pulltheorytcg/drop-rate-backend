"""The printing offered first follows what the reader described (scan test 4 Dec 2026).

Fixtures are tonight's four cards: candidate names and the reader's own words
(runs b888d3e5, 63d2cfb9, c86d34a3, 3990a3e6). No photos.
"""
from __future__ import annotations

from pathlib import Path

import plan23_resolver_scenarios as scenario
from app import recognition_printing_order as order

ROOT = Path(__file__).resolve().parents[1]


def catalogue(name, number, variant="Foil"):
    return {"source_kind": "CATALOGUE", "hard_rejected": False, "provider_id": None,
            "candidate_snapshot": {"name": name, "card_number": number, "variant": variant}}


def library(name, number, provider_id):
    return {"source_kind": "PROVIDER", "hard_rejected": False, "provider_id": provider_id,
            "candidate_snapshot": {"name": name, "base_card_id": number}}


def read(art, markers, **overrides):
    return scenario.observation(**{"art_treatment_text": art, "visible_markers": markers, "finish_text": "", **overrides})


ACE = [catalogue("Portgas.D.Ace - OP07-119 (Reprint)", "OP07-119"),
       catalogue("Portgas.D.Ace (119) (Parallel)", "OP07-119"),
       library("Portgas.D.Ace", "OP07-119", "OP07-119"),
       library("Portgas.D.Ace", "OP07-119", "OP07-119_p1"),
       library("Sabo", "OP07-118", "OP07-118")]
ACE_READ = read("Full-card artwork with decorative gold-colored border and gold-colored name lettering.",
                ["特 / SPECIAL attribute icon", "Circled 2 at bottom right", "Black circular sticker marked 33 over the artwork"],
                name_guess="Portgas.D.Ace", card_number="OP07-119")
SHANKS = [catalogue("Shanks (OP01-120) (Reprint)", "OP01-120"), library("Shanks", "OP01-120", "OP01-120"),
          library("Shanks", "OP01-120", "OP01-120_p1")]
SHANKS_READ = read("Full-card artwork with a gold-colored decorative border.",
                   ['Large black handwritten inscription appearing to read "Minato." across the center'],
                   name_guess="Shanks", card_number="OP01-120")
LIM = [catalogue("Lim (022) (Parallel)", "OP09-022"), library("Lim", "OP09-022", "OP09-022")]
LIM_READ = read("Full-card character portrait with map-like background",
                ["4 LIFE", "Large black signature-like marking across the portrait"], name_guess="Lim", card_number="OP09-022")
VIVI = [catalogue("Nefeltari Vivi - 001 (Alternate Art)", "EB03-001"), library("Nefeltari Vivi", "EB03-001", "EB03-001")]
VIVI_READ = read("Full-card character artwork with decorative background",
                 ['Black handwritten marking reading approximately "Minato." across the artwork'],
                 name_guess="Nefeltari Vivi", card_number="EB03-001")


def names(rows):
    return [(r["candidate_snapshot"]["name"], r.get("provider_id")) for r in rows]


def test_described_special_art_puts_the_parallel_first_and_the_other_sets_reprint_after_it():
    # An explicit marker read on the card ("Parallel", "alt art", "SP", "manga") puts the special printing first.
    marked = read("Parallel artwork", ["Circled 2 at bottom right"], name_guess="Portgas.D.Ace", card_number="OP07-119")
    ordered, flags = order.order_by_description(marked, ACE)
    assert [order.printing_kind(r) for r in ordered[:4]] == ["PARALLEL", "PARALLEL", "REPRINT", "BASE"]
    assert ordered[4]["candidate_snapshot"]["name"] == "Sabo"                       # other cards keep their place
    assert flags == ["PRINTING_FROM_DESCRIPTION"]


def test_gold_border_or_full_card_art_alone_no_longer_decides():
    """Test 6 Dec 2026 (21:17): these descriptions put the parallel first for Kyros, Kuzan and Silvers
    Rayleigh, but the cards were plain printings (4 of 5). The plain printing comes first."""
    ordered, _ = order.order_by_description(ACE_READ, ACE)
    assert order.printing_kind(ordered[0]) == "BASE"
    assert not order.described_special(ACE_READ) and not order.described_special(SHANKS_READ)


def test_signed_cards_are_flagged_signed_and_shown_plain_first_without_a_marker():
    # 6 Dec 2026: without an explicit marker the plain printing comes first; the signature is still flagged.
    ordered, flags = order.order_by_description(SHANKS_READ, SHANKS)
    assert order.printing_kind(ordered[0]) == "BASE" and flags[0] == "SIGNED_MARKER"
    for reading, rows in ((LIM_READ, LIM), (VIVI_READ, VIVI)):
        ordered, flags = order.order_by_description(reading, rows)
        assert order.printing_kind(ordered[0]) == "BASE" and flags == ["SIGNED_MARKER", "PRINTING_FROM_DESCRIPTION"]


def test_a_plain_frame_puts_the_base_printing_first():
    plain = read("Standard frame; artwork inside the art box", ["Circled 2 at bottom right"],
                 name_guess="Portgas.D.Ace", card_number="OP07-119")
    ordered, flags = order.order_by_description(plain, ACE)
    assert order.printing_kind(ordered[0]) == "BASE" and ordered[0]["provider_id"] == "OP07-119"
    assert flags == ["PRINTING_FROM_DESCRIPTION"]


def test_nothing_changes_when_the_first_suggestion_has_a_single_kind_of_printing():
    rows = [library("Sabo", "OP07-118", "OP07-118"), library("Sanji", "OP07-064", "OP07-064")]
    ordered, flags = order.order_by_description(ACE_READ, rows)
    assert ordered is rows and flags == []


def test_a_description_that_agrees_with_the_first_suggestion_changes_nothing():
    plain = read("Standard frame", [], name_guess="Portgas.D.Ace", card_number="OP07-119")
    rows = [ACE[2], ACE[0], ACE[1]]                                                  # base already first
    ordered, flags = order.order_by_description(plain, rows)
    assert ordered is rows and flags == []


def test_rejected_candidates_and_other_numbers_never_move():
    rows = [dict(ACE[0], hard_rejected=True), *ACE[1:]]
    ordered, _ = order.order_by_description(ACE_READ, rows)
    assert ordered[0]["hard_rejected"] is True


def test_the_path_is_never_auto_accepted():
    source = (ROOT / "backend" / "app" / "recognition_auto_accept.py").read_text(encoding="utf-8")
    assert '"PRINTING_FROM_DESCRIPTION" in flags' in source
    recognition = (ROOT / "backend" / "app" / "recognition.py").read_text(encoding="utf-8")
    assert "combined, printing_flags = order_by_description(observation, combined)" in recognition


# --- Video review 4 Dec: Dragon Ball "Pre-Release Cards" rows first --------------------
# Rage Shenron (19d4ea86), Vegeta Lone Saiyan Warrior, Omega Shenron, Mijorin, Sarta and
# Trunks: the catalogue's pre-release row came first, the booster printing second, and no
# pre-release stamp was read.

def dbs(set_name, number, kind="CATALOGUE", provider_id=None, name="Rage Shenron, Impenetrable Evil"):
    snapshot = {"name": name, "set_name": set_name, "card_number" if kind == "CATALOGUE" else "base_card_id": number}
    return {"source_kind": kind, "hard_rejected": False, "provider_id": provider_id, "candidate_snapshot": snapshot}


RAGE = [dbs("Dawn of the Z-Legends Pre-Release Cards", "BT18-025"),
        dbs("Z01 Booster -DAWN OF THE Z-LEGENDS-", "BT18-025", "PROVIDER", "428018:BT18-025.png")]


def test_a_pre_release_row_without_a_read_stamp_goes_after_the_booster_printing():
    reading = read("Artwork extends across the card behind the rules text.", ["Combo cost 0", "EN"],
                   game="Dragon Ball Super Masters", name_guess="Rage Shenron, Impenetrable Evil", card_number="BT18-025")
    ordered, flags = order.order_by_description(reading, RAGE)
    assert order.printing_kind(RAGE[0]) == "PRERELEASE" and order.printing_kind(ordered[0]) == "BASE"
    assert flags == ["PRINTING_FROM_DESCRIPTION"]


def test_full_card_leader_art_does_not_make_a_pre_release_first():
    omega = [dbs("Dawn of the Z-Legends Pre-Release Cards", "BT18-004", name="Omega Shenron, Merciless Negativity"),
             dbs("Z01 Booster -DAWN OF THE Z-LEGENDS-", "BT18-004", "PROVIDER", "428018:BT18-004.png",
                 name="Omega Shenron, Merciless Negativity")]
    reading = read("Full-card character artwork extending behind the name and text area", ["Z-LEADER at upper right"],
                   game="Dragon Ball Super Masters", name_guess="Omega Shenron, Merciless Negativity", card_number="BT18-004")
    ordered, _ = order.order_by_description(reading, omega)
    assert order.printing_kind(ordered[0]) == "BASE"


def test_a_read_pre_release_stamp_keeps_the_pre_release_row_first():
    reading = read("", ["PRE-RELEASE stamp at lower left", "EN"], game="Dragon Ball Super Masters",
                   name_guess="Rage Shenron, Impenetrable Evil", card_number="BT18-025")
    ordered, flags = order.order_by_description(reading, RAGE)
    assert ordered is RAGE and flags == []
    assert order.printing_kind(dbs("x", "BT24-007", "PROVIDER", "428024:BT24-007_PR02.png")) == "PRERELEASE"
    assert order.printing_kind(dbs("x", "BT18-025", "PROVIDER", "428018:BT18-025.png")) == "BASE"


# 5 Dec 2026, run 1f452254: Kid & Killer EB01-003, the Regionals participation card. The reader read
# "REGIONALS" and no winner text; a generic "Promotion card" row tied at 1.00 with the named
# participation row and was shown first.
def scored(candidate, score, set_name=None):
    candidate = {**candidate, "score": score}
    if set_name is not None:
        candidate["candidate_snapshot"] = {**candidate["candidate_snapshot"], "set_name": set_name}
    return candidate


KID_GENERIC = scored(catalogue("Kid & Killer", "EB01-003", "EB01-003_p2"), 1.0, "Promotion card")
KID_PARTICIPATION = scored(catalogue("Kid & Killer (Offline Regional Participation Pack 2025 Vol.2)", "EB01-003"),
                           1.0, "One Piece Promotion Cards")
KID = [scored(library("Kid & Killer", "EB01-003", "EB01-003_p1"), 0.9793),
       scored(library("Kid & Killer", "EB01-003", "EB01-003_p3"), 0.9787),
       KID_GENERIC, KID_PARTICIPATION,
       scored(library("Kid & Killer", "EB01-003", "EB01-003"), 0.9795)]
KID_READ = read("Full-card artwork with REGIONALS event logo",
                ["REGIONALS", "ONE PIECE CARD GAME", "Circled 2 at bottom right"],
                name_guess="Kid & Killer", card_number="EB01-003",
                ocr_lines=["4", "5000", "REGIONALS", "ONE PIECE CARD GAME", "Kid & Killer", "EB01-003"])


def test_a_regionals_card_without_winner_text_offers_the_participation_printing_first():
    ordered, flags = order.order_by_description(KID_READ, KID)
    names = [c["candidate_snapshot"]["name"] for c in ordered]
    assert names[0] == "Kid & Killer (Offline Regional Participation Pack 2025 Vol.2)"
    assert ordered.index(KID_PARTICIPATION) < ordered.index(KID_GENERIC)
    assert order.PRINTING_FROM_DESCRIPTION in flags


def test_winner_text_puts_the_winner_printing_first_and_participation_last():
    winner = scored(catalogue("Kid & Killer (Regional Winner Pack)", "EB01-003"), 1.0, "One Piece Promotion Cards")
    read_winner = read("Full-card artwork with REGIONALS event logo", ["REGIONALS", "WINNER"],
                       name_guess="Kid & Killer", card_number="EB01-003", ocr_lines=["REGIONALS", "WINNER", "EB01-003"])
    ordered, _ = order.order_by_description(read_winner, [KID_PARTICIPATION, KID_GENERIC, winner])
    assert ordered[0] is winner and ordered[-1] is KID_PARTICIPATION


def test_championship_is_an_event_not_a_winner_and_a_generic_row_never_wins_an_exact_tie():
    assert order.described_event(read("", ["STORE CHAMPIONSHIP"])) == (True, False)
    assert order.described_event(read("", ["TREASURE CUP", "TOP 8"])) == (True, True)
    assert order.generic_printing(KID_GENERIC) and not order.generic_printing(KID_PARTICIPATION)
    # No event read: only an exact tie moves, and the named row goes ahead of the generic one.
    plain = read("Standard artwork", [], name_guess="Kid & Killer", card_number="EB01-003")
    ordered, _ = order.order_by_description(plain, [KID_GENERIC, KID_PARTICIPATION])
    assert ordered == [KID_PARTICIPATION, KID_GENERIC]
    lower = scored(KID_PARTICIPATION, 0.95)
    assert order.order_event_printings(plain, [KID_GENERIC, lower]) == ([KID_GENERIC, lower], False)
    # 7 Dec 2026: the generic row's variant is the library's EB01-003_p2, a parallel; a plain read puts
    # the plain printing first by its art (not by the event), as for Bonney, Shanks and Kuzan.
    assert order.order_by_description(plain, [KID_GENERIC, lower])[0] == [lower, KID_GENERIC]
