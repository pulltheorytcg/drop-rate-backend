import pytest

from engine.decide import (ARTWORK, EXACT, NO_CARD, NOT_IN_CATALOGUE, UNSURE, WAIT, Candidate, Decider, Look,
                           Thresholds)

T = Thresholds(accept=0.70, gap=0.05, reject=0.40, sure=0.92)

# One artwork group with two printings (normal and reverse share art), and a different card.
RAPIDASH = [Candidate("r:a1", 0.86, "g:rapidash", "014/162", "Rapidash"),
            Candidate("r:a2", 0.85, "g:rapidash", "014/162", "Rapidash"),
            Candidate("r:b1", 0.70, "g:ponyta", "013/162", "Ponyta")]


def look(cands=RAPIDASH, **kw):
    return Look(finder=kw.pop("finder", "card_front"), candidates=list(cands), **kw)


def test_thresholds_have_no_defaults_and_are_checked():
    with pytest.raises(TypeError):
        Thresholds()  # values must come from the tuning split
    with pytest.raises(ValueError):
        Thresholds(accept=0.9, gap=0.05, reject=0.95, sure=0.99)
    with pytest.raises(ValueError):
        Thresholds(accept=0.7, gap=-1, reject=0.4, sure=0.9)


def test_two_looks_must_agree_before_an_answer():
    d = Decider(T)
    first = d.decide(look())
    assert first.decision == WAIT and first.group == "g:rapidash"
    second = d.decide(look())
    assert second.decision == ARTWORK
    assert second.ref_keys == ("r:a1", "r:a2")  # every printing in the group, best first


def test_a_different_card_on_the_next_look_waits_again():
    d = Decider(T)
    d.decide(look())
    other = [Candidate("r:b1", 0.88, "g:ponyta"), Candidate("r:a1", 0.70, "g:rapidash")]
    assert d.decide(look(other)).decision == WAIT
    assert d.decide(look(other)).decision == ARTWORK


def test_one_look_is_enough_above_t_sure():
    d = Decider(T)
    strong = [Candidate("r:a1", 0.95, "g:rapidash"), Candidate("r:b1", 0.60, "g:ponyta")]
    assert d.decide(look(strong)).decision == ARTWORK


def test_low_score_and_small_gap_are_unsure():
    d = Decider(T)
    weak = [Candidate("r:a1", 0.65, "g:rapidash"), Candidate("r:b1", 0.50, "g:ponyta")]
    assert d.decide(look(weak)).decision == UNSURE
    close = [Candidate("r:a1", 0.80, "g:rapidash"), Candidate("r:b1", 0.78, "g:ponyta")]
    assert d.decide(look(close)).decision == UNSURE


def test_gap_is_measured_against_a_different_group_not_another_printing():
    d = Decider(T)
    # the two printings are 0.001 apart, but the nearest other card is far behind
    same_art = [Candidate("r:a1", 0.950, "g:x"), Candidate("r:a2", 0.949, "g:x"), Candidate("r:c", 0.6, "g:y")]
    assert d.decide(look(same_art)).decision == ARTWORK


def test_an_unsure_look_breaks_the_two_look_chain():
    d = Decider(T)
    d.decide(look())
    d.decide(look([Candidate("r:a1", 0.5, "g:rapidash")]))  # unsure in between
    assert d.decide(look()).decision == WAIT


def test_not_in_catalogue_after_three_low_looks_in_a_row():
    d = Decider(T)
    low = [Candidate("r:a1", 0.30, "g:rapidash")]
    assert d.decide(look(low)).decision == UNSURE
    assert d.decide(look(low)).decision == UNSURE
    assert d.decide(look(low)).decision == NOT_IN_CATALOGUE
    # a good look resets the count
    d.decide(look())
    assert d.decide(look(low)).decision == UNSURE


def test_no_candidates_counts_as_low():
    d = Decider(Thresholds(accept=0.7, gap=0.05, reject=0.4, sure=0.9, reject_looks=1))
    assert d.decide(look([])).decision == NOT_IN_CATALOGUE


@pytest.mark.parametrize("finder", ["card_back", "none", "nothing"])
def test_card_back_and_empty_frame_give_no_card(finder):
    d = Decider(T)
    assert d.decide(look(finder=finder)).decision == NO_CARD


def test_nothing_new_gives_no_card_and_breaks_the_chain():
    d = Decider(T)
    d.decide(look())
    assert d.decide(look(new_card=False)).decision == NO_CARD
    assert d.decide(look()).decision == WAIT


def test_slab_is_treated_like_a_card():
    d = Decider(T)
    d.decide(look(finder="slab"))
    assert d.decide(look(finder="slab")).decision == ARTWORK


def test_a_read_number_that_picks_one_printing_proves_it():
    d = Decider(T)
    cands = [Candidate("r:a1", 0.86, "g:x", "014/162", "Rapidash"),
             Candidate("r:a2", 0.85, "g:x", "014/162 ", "Rapidash"),
             Candidate("r:j1", 0.84, "g:x", "005/066", "ギャロップ"),
             Candidate("r:b1", 0.70, "g:y", "013/162", "Ponyta")]
    d.decide(look(cands, ocr_lines=["Rapidash", "005/066"]))
    res = d.decide(look(cands, ocr_lines=["Rapidash", "005/066"]))
    assert res.decision == EXACT and res.ref_keys == ("r:j1",)


def test_a_number_shared_by_two_printings_proves_nothing():
    d = Decider(T)
    d.decide(look(ocr_lines=["014/162"]))
    assert d.decide(look(ocr_lines=["014/162"])).decision == ARTWORK


def test_a_number_matching_no_candidate_lowers_to_unsure():
    d = Decider(T)
    assert d.decide(look(ocr_lines=["099/162"])).decision == UNSURE


def test_a_number_pointing_at_another_card_is_unsure():
    d = Decider(T)
    assert d.decide(look(ocr_lines=["013/162"])).decision == UNSURE


def test_name_clash_matters_only_on_a_large_sharp_crop():
    d = Decider(T)
    assert d.decide(look(ocr_lines=["Charizard"], large_sharp=True)).decision == UNSURE
    d2 = Decider(T)
    d2.decide(look(ocr_lines=["Charizard"]))
    assert d2.decide(look(ocr_lines=["Charizard"])).decision == ARTWORK


def test_the_engine_works_with_no_text_at_all():
    d = Decider(T)
    d.decide(look(ocr_lines=None))
    assert d.decide(look(ocr_lines=[])).decision == ARTWORK


def test_reset_clears_the_session():
    d = Decider(T)
    d.decide(look())
    d.reset()
    assert d.decide(look()).decision == WAIT
