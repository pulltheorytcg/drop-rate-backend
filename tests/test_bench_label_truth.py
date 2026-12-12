"""The founders' bench labels as a second truth source (tools/picture_benchmark_readonly/label_truth.py, 11 Dec 2026)."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools", "picture_benchmark_readonly"))

import label_truth as lt  # noqa: E402
import recall_replay as rr  # noqa: E402
import scan_bench as sb  # noqa: E402
import picture_benchmark_readonly as bench  # noqa: E402

CAT = "11111111-1111-1111-1111-111111111111"
CAT2 = "22222222-2222-2222-2222-222222222222"


def kept(run, number="OP01-001", name="Luffy", cat=CAT, outcome="CONFIRMED_TOP"):
    return {"run_id": run, "outcome": outcome, "label_provenance": "OUR_MODEL_SUGGESTION", "selected_catalogue_id": cat,
            "truth_number": number, "truth_name": name, "truth_system": "ONE_PIECE_CARD_GAME", "truth_language": "English",
            "truth_provider_ids": ["p1"], "truth_image_urls": []}


def label(lid, run, level="PRINTING", trusted=True, by="f1", number="OP01-001", name="Luffy", pid="p1", cat=None,
          game="ONE_PIECE_CARD_GAME", queue="UNLABELLED"):
    return {"id": lid, "run_id": run, "level": level, "trusted": trusted, "labelled_by": by, "card_number": number,
            "card_name": name, "provider": "CardTrader", "provider_id": pid, "catalogue_id": cat, "game": game,
            "queue_reason": queue}


def resolved_for(labels, mapping=None, catalogue=None, candidates=None):
    out = {}
    for l in labels:
        if l["trusted"] and l["level"] in lt.TRUTH_LEVELS:
            out[l["id"]] = lt.resolve(l, (candidates or {}).get(l["run_id"], []), catalogue or {}, mapping or {}, {},
                                      rr.number_key)
    return out


def run_merge(kept_answers, labels, reasons=None, feedback=None, resolved=None):
    reasons = reasons if reasons is not None else {r: None for r in kept_answers}
    return lt.merge(kept_answers, reasons, labels, resolved if resolved is not None else resolved_for(labels),
                    feedback or {}, pane_uploads=[], rank_bug=sb.RANK_BUG, printing_unknown=sb.PRINTING_UNKNOWN,
                    tier_a_outcomes=sb.TIER_A_OUTCOMES, same_number=rr.same_number, names_match=sb.names_match,
                    number_key=rr.number_key)


def test_sql_are_reads():
    assert bench.statements_are_reads(lt.SQL)
    assert "recognition_bench_label_trusted(l.id)" in lt.LABELS_SQL
    assert "recognition_bench_label_current" in lt.LABELS_SQL


def test_label_only_scan_becomes_truth_and_kept_stays():
    m = run_merge({"a": kept("a")}, [label("L1", "b", number="OP02-010", name="Zoro", pid="p9")])
    assert set(m["truths"]) == {"a", "b"}
    assert m["truths"]["a"]["truth_source"] == "KEPT"
    assert m["truths"]["b"]["truth_source"] == "LABEL" and m["truths"]["b"]["truth_level"] == "PRINTING"
    assert m["counts"]["tier_a_before"] == 1 and m["counts"]["tier_a_after"] == 2


def test_kept_and_label_disagree_on_card_is_disputed():
    m = run_merge({"a": kept("a")}, [label("L1", "a", number="OP01-002", name="Nami")])
    assert m["truths"] == {} and m["exclusions"]["DISPUTED_KEPT_VS_LABEL"] == 1 and m["disputed_runs"] == ["a"]


def test_printing_compared_only_when_label_printing_is_known():
    # label printing maps to a different catalogue printing: disputed
    m = run_merge({"a": kept("a")}, [label("L1", "a", pid="p7")],
                  resolved=resolved_for([label("L1", "a", pid="p7")], mapping={("CardTrader", "p7"): CAT2}))
    assert m["exclusions"]["DISPUTED_KEPT_VS_LABEL"] == 1
    # unmapped provider id: same card, printing not comparable, the kept answer stands
    m = run_merge({"a": kept("a")}, [label("L1", "a", pid="p7")])
    assert m["truths"]["a"]["truth_source"] == "BOTH" and m["counts"]["kept_vs_label_agree_card_only"] == 1


def test_card_level_label_counts_for_card_only():
    m = run_merge({}, [label("L1", "b", level="CARD", pid=None, cat=CAT)])
    t = m["truths"]["b"]
    assert t["truth_level"] == "CARD" and t["selected_catalogue_id"] is None and t["truth_provider_ids"] == []
    assert t["card_id"] == CAT and sb.card_key(t) == CAT
    first = {"number": "OP01-001", "name": "Luffy", "catalogue_id": CAT2}
    assert sb.classify(first, t, rr.same_number) == "RIGHT_CARD_PRINTING_OPEN"
    assert sb.classify({"number": "OP01-009", "name": "X"}, t, rr.same_number) == "WRONG"


def test_untrusted_label_never_truth_and_never_disputes():
    m = run_merge({"a": kept("a")}, [label("L1", "a", trusted=False, number="OP09-001", name="Other"),
                                     label("L2", "b", trusted=False)])
    assert set(m["truths"]) == {"a"}
    assert m["exclusions"]["LABEL_SUSPECT_NOT_AGREED"] == 1


def test_two_founders_different_cards_disputed():
    labels = [label("L1", "b", by="f1"), label("L2", "b", by="f2", number="OP03-003", name="Usopp")]
    m = run_merge({}, labels)
    assert m["truths"] == {} and m["exclusions"]["DISPUTED_FOUNDERS"] == 1


def test_shared_exclusions_apply_to_labels():
    in_window = dict(label("L1", "b"), labelled_at="2026-12-08 13:05:00+00")
    assert run_merge({}, [in_window])["exclusions"]["RANK_BUG_WINDOW"] == 1
    assist = {"b": {"created_at": "2026-12-09", "assist_provider": "CARDSIGHT"}}
    assert run_merge({}, [label("L1", "b")], feedback=assist)["exclusions"]["CARDSIGHT_ASSISTED"] == 1
    unknown = run_merge({}, [label("L1", "b", number="OP10-046")])       # Fable, 11 Dec: counts, card level only
    assert unknown["exclusions"] == {} and unknown["truths"]["b"]["truth_level"] == "CARD"
    assert unknown["truths"]["b"]["printing_unknown"] is True and unknown["counts"]["printing_unknown_card_level"] == 1
    kept_unknown = run_merge({"a": kept("a", number="op10-111", name="Luffy")}, [])
    assert kept_unknown["truths"]["a"]["truth_level"] == "CARD"
    m = lt.merge({}, {}, [label("L1", "b")], resolved_for([label("L1", "b")]), {}, pane_uploads=["B"],
                 rank_bug=sb.RANK_BUG, printing_unknown=(), tier_a_outcomes=sb.TIER_A_OUTCOMES,
                 same_number=rr.same_number, names_match=sb.names_match)
    assert m["exclusions"]["PANE_TEST_UPLOAD"] == 1
    cs = {"b": [{"provider": "CardSight", "provider_id": "p1", "source_kind": "CARDSIGHT"}]}
    picked = dict(label("L1", "b"), provider="CardSight")
    m = run_merge({}, [picked], resolved=resolved_for([picked], candidates=cs))
    assert m["exclusions"]["CARDSIGHT_ASSISTED"] == 1


def test_label_can_replace_a_kept_answer_excluded_by_policy():
    m = run_merge({"a": kept("a")}, [label("L1", "a")], reasons={"a": "LABEL_POLICY"})
    assert m["truths"]["a"]["truth_source"] == "LABEL"
    assert m["counts"]["label_replaces_kept_label_policy"] == 1


def test_not_a_card_labels_are_not_truth():
    m = run_merge({}, [label("L1", "b", level="CANT_TELL", pid=None, number=None, name=None)])
    assert m["truths"] == {} and m["exclusions"]["LABEL_NOT_A_CARD"] == 1


def test_display_game_names_and_catalogue_resolution():
    assert lt.system_of("One Piece") == "ONE_PIECE_CARD_GAME"
    assert lt.system_of("DRAGON_BALL_SUPER_MASTERS") == "DRAGON_BALL_SUPER_MASTERS"
    cat = {CAT: {"system_code": "ONE_PIECE_CARD_GAME", "language": "Japanese", "provider_ids": ["x1", "x2"]}}
    t = lt.resolve(label("L1", "b", game="One Piece", pid=None, cat=CAT), [], cat, {}, {}, rr.number_key)
    assert t["truth_system"] == "ONE_PIECE_CARD_GAME" and t["truth_language"] == "Japanese"
    assert t["selected_catalogue_id"] == CAT and t["truth_provider_ids"] == ["x1", "x2"]


def test_label_card_without_catalogue_joins_the_catalogue_card_of_its_number():
    rows = [{"game": "ONE_PIECE_CARD_GAME", "truth_number": "OP01-001", "truth_name": "Luffy", "selected_catalogue_id": CAT},
            {"game": "ONE_PIECE_CARD_GAME", "truth_number": "op01-1", "truth_name": "Luffy"},
            {"game": "POKEMON_TCG", "truth_number": "OP01-001", "truth_name": "Luffy"}]
    aliases = lt.aliased_card_keys(rows, sb.card_key, rr.number_key)
    assert aliases == {"op01-1|Luffy": CAT}


def test_frozen_card_keeps_its_side_with_new_label_scans():
    frozen = {sb.hashed_key(CAT): "test"}
    rows = [{"selected_catalogue_id": CAT, "game": "g", "card_kind": "standard"},
            {"card_id": CAT, "game": "g", "card_kind": "standard", "truth_level": "CARD"},
            {"selected_catalogue_id": CAT2, "game": "g", "card_kind": "standard"}]
    splits = sb.apply_frozen(rows, frozen)
    assert splits["assignment"][CAT] == "test" and splits["test_scans"] == 2
    assert splits["assignment"][CAT2].startswith("dev")


def test_sides_report_counts_only():
    rows = [{"split": "test", "game": "g", "language": "English", "selected_catalogue_id": CAT, "truth_source": "BOTH"},
            {"split": "dev_fold_1", "game": "g", "language": "Japanese", "card_id": CAT2, "truth_source": "LABEL",
             "truth_level": "CARD"}]
    rep = lt.sides_report(rows, sb.card_key)
    assert rep["test"]["scans"] == 1 and rep["dev"]["by_language"] == {"Japanese": 1}
    assert rep["dev"]["card_level_only"] == 1
    assert "truth_number" not in str(rep)


def test_label_on_a_rank_bug_scan_is_the_remedy():
    rank = {"a": {"created_at": "2026-12-08 13:05:00+00", "assist_provider": None}}
    fixed = dict(label("L1", "a", number="OP01-002", name="Nami", queue="RANK_BUG_8DEC"), labelled_at="2026-12-11 19:00")
    m = run_merge({"a": kept("a")}, [fixed], reasons={"a": "RANK_BUG_WINDOW"}, feedback=rank)
    assert m["truths"]["a"]["truth_source"] == "LABEL" and m["truths"]["a"]["truth_number"] == "OP01-002"
    assert m["exclusions"] == {} and m["counts"]["label_replaces_kept_rank_bug_window"] == 1


def test_korean_ninja_spinner_cards_are_card_level_korean():
    """Sunny, 11 Dec: the /083 cards are the Korean printing; a Japanese printing answer is never right there."""
    kakuna = "9ab4c57d-f21d-4ce5-ad4f-d7bb46986af6"
    k = {**kept("a", number="002/083", name="Kakuna", cat=kakuna), "truth_system": "POKEMON_TCG", "truth_language": None}
    m = run_merge({"a": k}, [])
    t = m["truths"]["a"]
    assert (t["truth_level"], t["truth_language"], t["korean"]) == ("CARD", "Korean", True)
    assert m["counts"]["korean_card_level"] == 1
    japanese = {"number": "002/083", "name": "Kakuna", "catalogue_id": kakuna}
    assert sb.classify(japanese, t, rr.same_number) == "RIGHT_CARD_PRINTING_OPEN"
    lab = run_merge({}, [label("L1", "b", level="CARD", number="002/083", name="Kakuna", pid=None, cat=kakuna,
                               game="Pokemon")])
    assert lab["truths"]["b"]["korean"] is True and lab["truths"]["b"]["truth_language"] == "Korean"


def test_look_alike_groups_score_at_card_level_and_never_dispute_on_printing():
    """Fable, 11 Dec: Sunny's look-alike groups are scored at card level; a printing inside them is neither right nor
    wrong, so a label naming another printing of the same card does not dispute the seller's answer."""
    k = kept("a", number="OP13-042", name="Luffy")
    other = label("L1", "a", number="OP13-042", name="Luffy", pid="p7")
    m = run_merge({"a": k}, [other], resolved=resolved_for([other], mapping={("CardTrader", "p7"): CAT2}))
    t = m["truths"]["a"]
    assert t["truth_level"] == "CARD" and t["look_alike"] is True and m["counts"]["look_alike_card_level"] == 1
    assert m["exclusions"] == {} and m["counts"]["kept_vs_label_agree_card_only"] == 1
    first = {"number": "OP13-042", "name": "Luffy", "catalogue_id": CAT2}
    assert sb.classify(first, t, rr.same_number) == "RIGHT_CARD_PRINTING_OPEN"
    # Outside a group, the same disagreement is still a dispute; the group is matched by game too.
    assert lt.look_alike({"truth_system": "POKEMON_TCG", "truth_number": "OP13-042"}, rr.number_key) is False
    assert lt.look_alike({"truth_system": "DRAGON_BALL_SUPER_MASTERS", "truth_number": "BT23-048"}, rr.number_key)
    assert lt.look_alike({"truth_system": "ONE_PIECE_CARD_GAME", "truth_number": "P-040"}, rr.number_key)


def test_dev_review_lists_wrongs_and_precision_by_branch_dev_only():
    """12 Dec (Fable): today's and R7c's dev wrongs, each with what decides label noise; never a test row."""
    def row(run, split, outcome, branch, level="PRINTING", flags=()):
        return {"run": run, "split": split, "game": "ONE_PIECE_CARD_GAME", "truth_number": "OP13-042", "truth_name": "X",
                "truth_level": level, "truth_source": "LABEL", "truth_flags": list(flags), "today_branch": branch,
                "outcomes": {"free_reader/fr1-today": outcome},
                "firsts": {"free_reader/fr1-today": {"number": "OP13-042", "name": "X"}}}
    rows = [row("a", "dev_fold_0", "CORRECT", "NUMBER_NAME"), row("b", "dev_fold_1", "WRONG", "NUMBER_NAME"),
            row("c", "dev_fold_2", "RIGHT_CARD_WRONG_PRINTING", "NUMBER_PICTURE", "CARD", ["look_alike"]),
            row("d", "dev_fold_0", "SILENT", None), row("t", "test", "WRONG", "NUMBER_NAME")]
    vector = {"variants": {"R7_k60_rules": {"R7c_per_run": {"a": ["RIGHT", "today"], "d": ["WRONG", "OP01-001"],
                                                            "t": ["WRONG", "OP01-001"]}}}}
    out = sb.review_dev_wrongs(rows, vector, sb.wilson)
    assert out["dev_scans"] == 4 and [w["run"] for w in out["today_wrongs"]] == ["b", "c"]
    assert out["today_wrongs"][1]["truth"]["flags"] == ["look_alike"] and out["today_wrongs"][1]["branch"] == "NUMBER_PICTURE"
    nn = out["today_precision_by_branch"]["NUMBER_NAME"]
    assert (nn["answered"], nn["card_wrong"], nn["card_precision"]) == (2, 1, 0.5)
    assert [w["run"] for w in out["r7c_wrongs"]] == ["d"]                        # the test row never appears
    assert "t" not in {w["run"] for w in out["today_wrongs"] + out["r7c_wrongs"]}


def test_catalogue_first_reranking_is_dev_only_and_reported():
    """12 Dec 2026 (Garp OP12-056): the paid answer re-ranked so a catalogue card outranks library rows."""
    import scan_bench as sb
    lib = lambda n, name, number="": {"catalogue_id": None, "name": name, "number": number, "provider_id": n}  # noqa: E731
    cat = lambda i, name, number="OP12-056": {"catalogue_id": i, "name": name, "number": number}  # noqa: E731
    cands = [lib("OP11-095_p1", "モンキー・D・ガープ"), lib("OP06-055", "モンキー・D・ガープ"),
             cat("f1bd836d", "Monkey.D.Garp (Haki SP Ver.)"), cat("9cf9633c", "モンキー・Ｄ・ガープ")]
    assert sb.catalogue_first(cands, "any")["catalogue_id"] == "f1bd836d"       # no number read: first catalogue card
    assert sb.catalogue_first(cands, "name")["catalogue_id"] is None            # full-width Ｄ: not the same base name
    same = [lib("x", "Monkey D. Garp"), cat("c1", "Monkey D. Garp (Promo)")]
    assert sb.catalogue_first(same, "name")["catalogue_id"] == "c1"
    read = [lib("x", "Garp", number="OP11-095"), cat("c1", "Garp")]
    assert sb.catalogue_first(read, "any") is read[0]                           # a number was read: left alone
    rows = [{"outcomes": {"paid_stored/v1": "WRONG", "paid_catalogue_first_name/v1": "WRONG",
                          "paid_catalogue_first_any/v1": "CORRECT"},
             "rerank_changed": {"paid_catalogue_first_any/v1": True}}]
    out = sb.rerank_report(rows)["paid_catalogue_first_any/v1"]
    assert out["changed"] == 1 and out["card_wrong_to_right"] == 1 and out.get("new_wrong", 0) == 0
    assert "paid_catalogue_first_any/v1" in sb.METHODS


def test_a_label_on_an_unlinked_supplier_printing_is_judged_at_card_level():
    """Scoring-2 precondition (12 Dec 2026): CardTrader 334687 (ST26-003 Robin) is linked to no library printing."""
    import label_truth as lt
    robin = {"run_id": "3261c9b2", "truth_level": "PRINTING", "truth_provider_ids": ["334687"], "label_provider": "CardTrader"}
    other = {"run_id": "x", "truth_level": "PRINTING", "truth_provider_ids": ["334687"], "label_provider": "Punk Records"}
    assert lt.unlinked_label_printing(robin) and not lt.unlinked_label_printing(other)
    assert lt.UNLINKED_LABEL_PRINTINGS == frozenset({("CardTrader", "334687")}), "frozen before scoring 2"


def test_the_exact_number_method_is_listed_and_dev_only():
    """#1593 priced on the bench: today's reader with picture answers on a snapped number withheld (dev only)."""
    import scan_bench as sb
    from pathlib import Path
    assert "free_reader/fr1-exact-number" in sb.METHODS
    src = Path(sb.__file__).read_text(encoding="utf-8")
    assert 'firsts["free_reader/fr1-exact-number"] = None if (dev_side and inexact_picture) else firsts["free_reader/fr1-today"]' in src
    assert "record: dict[str, Any] = {}" in src


def test_the_neighbour_method_mirrors_the_live_rule():
    """#1594 priced on dev: the bench's neighbour list is the live one (BT13-125 -> BT13-126 ...), dev only."""
    import scan_bench as sb
    from pathlib import Path
    n = sb.confusable_neighbours("BT13-125")
    assert "BT13-126" in n and all(x.startswith("BT13-") for x in n) and "BT13-125" not in n
    assert all(x.endswith("/102") for x in sb.confusable_neighbours("058/102"))
    assert "free_reader/fr1-neighbours" in sb.METHODS
    src = Path(sb.__file__).read_text(encoding="utf-8")
    assert 'firsts["free_reader/fr1-neighbours"] = None if neighbour_kept is False else firsts["free_reader/fr1-today"]' in src
    assert 'if str(frozen_sides.get(hashed_key(card_key(truth)), "")).startswith("dev"):' in src
