"""R7c with the VOTED game (Fable, 11 Dec 2026): the scanner's own game vote, no truth; dev report only."""
from __future__ import annotations

import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "picture_benchmark_readonly"
sys.path.insert(0, str(TOOLS))
import recipes  # noqa: E402
import vector_recipe as vr  # noqa: E402

OP, PK = "ONE_PIECE_CARD_GAME", "POKEMON_TCG"


def near(*sims):
    return [{"url": f"u{i}", "sim": s} for i, s in enumerate(sims)]


def test_a_clean_number_in_one_game_decides_then_a_name_then_the_picture():
    per_game = {OP: near(0.80, 0.79), PK: near(0.82, 0.81)}
    assert vr.vote_game(per_game, [OP], [])["voted"] == OP
    assert vr.vote_game(per_game, [OP], [])["by"] == "number"
    assert vr.vote_game(per_game, [], [OP])["by"] == "name"
    picture = vr.vote_game(per_game, [OP, PK], [])
    assert picture["by"] == "picture" and picture["voted"] == PK and picture["margin"] > 0
    assert picture["top2"] == [PK, OP]


def test_uncertain_only_for_a_picture_vote_under_the_threshold():
    vote = vr.vote_game({OP: near(0.80), PK: near(0.81)}, [], [])
    assert vr.uncertain(vote, 0.02) and not vr.uncertain(vote, 0.0)
    assert not vr.uncertain(vr.vote_game({OP: near(0.80), PK: near(0.81)}, [OP], []), 0.5)


def cand(number, score, vrank=0):
    return {"number": number, "name": "N", "sim": 0.9 - vrank * 0.01, "vrank": vrank, "source": "vector",
            "agreement": {"score": score, "number": 1.0 if score > 0.5 else 0.0, "name": 1.0, "set": 0.0}}


def row(run, game, today, truth, voted_game, margin, by="picture"):
    right = [cand(truth, 0.9), cand("OP01-299", 0.1, 1)]
    wrong = [cand("SV1-001", 0.2), cand("SV1-002", 0.1, 1)]
    return {"run": run, "split": "dev_fold_0", "game": game, "truth_number": truth, "truth_name": "N",
            "outcomes": {"free_reader/fr1-today": today},
            "_vector": {"cands": right, "text": truth, "union_computed": True, "union": 0,
                        "voted": {"vote": {"voted": voted_game, "by": by, "margin": margin, "picture_game": voted_game,
                                           "top2": [voted_game, game]},
                                  "cands": right if voted_game == game else wrong, "cands_top2": right,
                                  "ms": {"all_games_calls_sequential": 900.0}}}}


def right_card(r, c):
    return c.get("number") == r["truth_number"]


def card_of(o):
    return o == "CORRECT"


def today(r):
    return r["outcomes"]["free_reader/fr1-today"]


def test_voted_report_counts_wrong_votes_and_what_they_became():
    rows = [row("a", OP, "SILENT", "OP01-001", OP, 0.10),
            row("b", OP, "SILENT", "OP01-002", PK, 0.005),      # wrong, uncertain at 0.01+
            row("c", OP, "CORRECT", "OP01-003", PK, 0.20)]      # wrong vote, today answers
    out = vr.voted_report(rows, recipes, right_card, today, card_of)
    assert out["vote"]["wrong_game"] == 2 and out["with_vote"] == 3
    t0 = out["variants"]["t0.0_abstain"]
    assert t0["right"] == 2 and t0["wrong"] == 0                 # c keeps today's answer; b's wrong-game list stays silent
    assert t0["on_wrong_vote_scans"] == {"SILENT": 1, "TODAY": 1}
    t1 = out["variants"]["t0.01_top2"]
    assert t1["uncertain_scans"] == 1 and t1["right"] == 3       # b searched with both games
    assert out["R7c_true_game_reference"]["right"] == 3
    assert out["ms"]["all_games_calls_sequential"]["n"] == 3


def test_bench_reads_every_library_game_and_never_the_truth_in_the_voted_block():
    text = (TOOLS / "scan_bench.py").read_text(encoding="utf-8")
    block = text[text.index("# R7c, VOTED GAME"):text.index('vector_data[run_id]["voted"] = {')]
    assert "truth" not in block.replace("# R7c, VOTED GAME (Fable, 11 Dec): nothing the scanner would not have", "")
    assert "VOTE_GAMES_SQL" in text and "for game in vote_games:" in block


FW, MASTERS = "DRAGON_BALL_SUPER_FUSION_WORLD", "DRAGON_BALL_SUPER_MASTERS"


def test_prefix_vote_decides_even_when_the_number_is_not_clean():
    per_game = {FW: near(0.80), MASTERS: near(0.81), OP: near(0.70), PK: near(0.69)}
    vote = vr.vote_game(per_game, [], [], text="FB05-03 | Son Goku")        # a partial number, Masters' picture ahead
    assert (vote["voted"], vote["by"]) == (FW, "prefix")
    assert vr.vote_game(per_game, [], [], text="0P06-04 | Luffy")["voted"] == OP          # 0 read for O
    assert vr.vote_game(per_game, [], [], text="046/O83 Baltoy")["voted"] == PK
    mixed = vr.vote_game(per_game, [], [], text="FB05-03 BT23-04")                        # two games: no prefix vote
    assert mixed["by"] != "prefix"


def test_game_words_decide_or_narrow_the_picture_vote():
    per_game = {FW: near(0.80), MASTERS: near(0.81), OP: near(0.70), PK: near(0.82)}
    assert vr.vote_game(per_game, [], [], text="DRAGON BALL SUPER CARD GAME FUSION WORLD")["by"] == "words"
    narrowed = vr.vote_game(per_game, [], [], text="DRAGON BALL SUPER")                     # Pokemon's picture is best
    assert narrowed["by"] == "picture_within_words" and narrowed["voted"] == MASTERS
    assert narrowed["top2"] == [MASTERS, FW] and vr.uncertain(narrowed, 0.02)
    assert vr.word_games("©BANDAI ©Nintendo") is None                                         # contradicts itself
    assert vr.vote_game(per_game, [], [], text="")["by"] == "picture"                         # says nothing: as before


def test_a_clean_number_still_comes_first():
    per_game = {FW: near(0.80), MASTERS: near(0.81)}
    assert vr.vote_game(per_game, [MASTERS], [], text="FB05-039")["voted"] == MASTERS


def name_only(number):
    c = cand(number, 0.9)
    c["agreement"] = {"score": 0.9, "number": 0.0, "name": 1.0, "set": 0.0}
    return c


def test_uncertain_vote_needs_a_number_not_a_name():
    """Fable, 11 Dec: Dragon Ball names recur across the two games; while the game is uncertain, only a number may
    confirm. top2 takes a same-name card from the other game; top2_number withdraws it."""
    r = row("b", MASTERS, "SILENT", "FB05-039", MASTERS, 0.004)
    r["game"] = FW
    r["_vector"]["text"] = "Son Goku"                   # no clean number read: rule 1 cannot catch it
    r["_vector"]["voted"]["cands_top2"] = [name_only("BT23-099"), cand("OP01-299", 0.1, 1)]
    out = vr.voted_report([r], recipes, right_card, today, card_of)
    assert out["variants"]["t0.01_top2"]["wrong"] == 1
    assert out["variants"]["t0.01_top2"]["wrongs"][0]["confirmed_by"] == "name"
    assert out["variants"]["t0.01_top2_number"]["wrong"] == 0
    assert out["variants"]["t0.01_top2_number"]["on_wrong_vote_scans"] == {"SILENT": 1}


def test_prior_breaks_an_uncertain_tie_only():
    r = row("c", FW, "SILENT", "FB05-001", MASTERS, 0.004)
    r["_vector"]["voted"]["vote"].update(prior=FW, top2=[MASTERS, FW])
    r["_vector"]["voted"]["cands_prior"] = [cand("FB05-001", 0.9)]
    out = vr.voted_report([r], recipes, right_card, today, card_of)
    assert out["variants"]["t0.01_prior"]["right"] == 1 and out["session_prior"]["scans_with_prior"] == 1
    sure = row("d", FW, "SILENT", "FB05-001", MASTERS, 0.5)                 # not uncertain: the prior is not used
    sure["_vector"]["voted"]["vote"].update(prior=FW, top2=[MASTERS, FW])
    sure["_vector"]["voted"]["cands_prior"] = [cand("FB05-001", 0.9)]
    assert vr.voted_report([sure], recipes, right_card, today, card_of)["variants"]["t0.01_prior"]["right"] == 0


def test_session_prior_uses_only_earlier_confirmations_of_the_same_seller():
    scans = [{"run": "a", "owner": "o1", "kept_at": 1000, "confirmed_at": 1100, "confirmed_game": FW},
             {"run": "b", "owner": "o1", "kept_at": 1200, "confirmed_at": None, "confirmed_game": None},
             {"run": "c", "owner": "o2", "kept_at": 1200, "confirmed_at": None, "confirmed_game": None},
             {"run": "d", "owner": "o1", "kept_at": 1100 + 1801, "confirmed_at": None, "confirmed_game": None},
             {"run": "e", "owner": "o1", "kept_at": 1050, "confirmed_at": 5000, "confirmed_game": MASTERS}]
    prior = vr.session_prior(scans)
    assert prior == {"b": FW}            # not another seller's, not out of the window, never a later confirmation


def test_number_required_rules_veto_a_name_only_answer():
    """12 Dec (lead, after 7249026: R7c's 4 dev wrongs were all name-confirmed). Rule 5: a number (last digits or better)
    must confirm; rule 6: the set prefix is enough; the name alone never is."""
    def chosen(number_score):
        return {"number": "OP13-042", "name": "Luffy", "sim": 0.9, "name_numbers": 1,
                "agreement": {"score": 0.8, "number": number_score, "name": 1.0, "set": 0.0}}
    row = {"_vector": {"text": "Luffy"}}
    assert vr.rules_of("R7_k60_rules_numreq") == {1, 2, 4, 5}
    assert vr.rules_of("R7_k60_rules_prefixreq") == {1, 2, 4, 6}
    assert "R7_k60_rules_numreq" in vr.variants() and "R7_k200_rules_prefixreq" in vr.variants()
    assert vr.rule_veto(row, chosen(0.0), [], 0.05, {5}) == "no_number"
    assert vr.rule_veto(row, chosen(0.25), [], 0.05, {5}) == "no_number"          # a prefix is not a number
    assert vr.rule_veto(row, chosen(0.5), [], 0.05, {5}) is None
    assert vr.rule_veto(row, chosen(0.25), [], 0.05, {6}) is None                  # rule 6: the prefix is enough
    assert vr.rule_veto(row, chosen(0.0), [], 0.05, {6}) == "no_number"
    assert vr.rule_veto(row, chosen(0.0), [], 0.05, {3}) is None                   # rule 3 lets a unique name stand


def test_voted_number_always_withdraws_name_only_answers_on_every_scan():
    r = row("e", FW, "SILENT", "FB05-001", FW, 0.5, by="number")
    r["_vector"]["text"] = "Son Goku"
    named = name_only("FB05-001")
    r["_vector"]["voted"]["cands"] = [named, cand("OP01-299", 0.1, 1)]
    out = vr.voted_report([r], recipes, right_card, today, card_of)
    assert out["variants"]["t0.01_abstain"]["right"] == 1                          # the name alone confirmed it
    assert out["variants"]["t0.01_number_always"]["right"] == 0                    # withdrawn: no number agreed


def test_r7c_registrations_name_their_own_list_and_variant(monkeypatch):
    """12 Dec 2026 (b05e769): the dev/test path check compares the test path with the dev report's variant; each
    registration's list must be the one its variant builds, or the paths cannot agree."""
    for name, reg in vr.R7C_REGISTRATIONS.items():
        assert vr.rules_of(reg["variant"]) == set(reg["rules"]), name
        assert vr._list_name(reg["variant"]) == reg["list"], name
        assert reg["variant"].startswith(f"R7_k{reg['point'][0]}_"), name
    monkeypatch.delenv("BENCH_R7C_REGISTRATION", raising=False)
    assert vr.r7c_registration() == "v1"                        # unchanged until Fable agrees
    monkeypatch.setenv("BENCH_R7C_REGISTRATION", "v2")
    assert vr.r7c_registration() == "v2"
    monkeypatch.setenv("BENCH_R7C_REGISTRATION", "nonsense")
    assert vr.r7c_registration() == "v1"


def test_the_v2_bar_counts_new_wrongs_vs_today_v1_all_wrongs(monkeypatch):
    """Fable, 12 Dec 2026: scoring 2 passes on 0 NEW wrongs vs today's reader; R7c answers today first, so today's own
    wrongs are not R7c's. v1's bar is unchanged."""
    rows = [{"run": "a"}, {"run": "b"}, {"run": "c"}]
    per = {"a": ("WRONG", {"today": True}), "b": ("RIGHT", {}), "c": ("WRONG", {})}
    today = {"a": "WRONG", "b": "SILENT", "c": "SILENT"}
    counts = vr.r7c_counts(rows, per, lambda r: today[r["run"]], lambda o: o not in ("WRONG", "SILENT"), lambda *a: None)
    assert counts["R7c"]["wrong"] == 2 and counts["R7c"]["new_wrong_vs_today"] == 1
    assert vr.R7C_REGISTRATIONS["v2"]["bar"] == "new_wrong" and vr.R7C_REGISTRATIONS["v1"]["bar"] == "wrong"
    monkeypatch.setattr(vr, "R7C_BAR", "new_wrong")
    assert vr.bar_wrongs(counts) == 1
    monkeypatch.setattr(vr, "R7C_BAR", "wrong")
    assert vr.bar_wrongs(counts) == 2


def test_top_scored_only_blanks_agreement_beyond_the_top_60_vector_candidates(monkeypatch):
    """v2 is k200: the precondition runs the test path on dev as live scores it (agreement for the top 60 only)."""
    monkeypatch.setattr(vr, "R7C_LIST", "L")
    seen = {}

    def lists(rows, *a):
        for r in rows:
            r["_vlists"] = {"L": [{"source": "vector", "vrank": 3, "agreement": {"score": 1}},
                                  {"source": "vector", "vrank": 70, "agreement": {"score": 1}},
                                  {"source": "text", "vrank": None, "agreement": {"score": 1}}]}
    monkeypatch.setattr(vr, "variant_lists", lists)

    def fixed(rows, *a):
        seen["L"] = [c["agreement"]["score"] for c in rows[0]["_vlists"]["L"]]
        return {}
    monkeypatch.setattr(vr, "r7c_fixed", fixed)
    rows = [{"run": "a", "_vector": {"union_computed": True}}]
    vr.side_path(rows, None, None, None, None, top_scored_only=True)
    assert seen["L"] == [1, 0.0, 1]
    vr.side_path(rows, None, None, None, None)
    assert seen["L"] == [1, 1, 1]
