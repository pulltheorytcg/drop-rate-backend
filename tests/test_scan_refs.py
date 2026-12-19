"""Recipe "scan references" (Plan 25 D2 addendum, 8 Dec 2026): the owner's confirmed dev scans as extra reference
pictures, leave-one-card-out, test cards never used, gains split by seen-before / not-seen-before."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "picture_benchmark_readonly"))
import scan_refs  # noqa: E402


def card_key(row):
    return row["card"]


def same_number(a, b):
    return str(a or "").upper() == str(b or "").upper()


def names_match(a, b):
    return None if not a or not b else str(a).lower() == str(b).lower()


def unit(*values):
    v = np.array(values, dtype=float)
    return v / np.linalg.norm(v)


def row(run, card, number, name, vec, base, ids=("p-" + "x",), split="dev_fold_0", kind="standard", stock=None, sha=None,
        owner="o1", kept_at=None):
    return {"run": run, "card": card, "truth_number": number, "truth_name": name, "truth_ids": list(ids),
            "split": split, "card_kind": kind, "game": "ONE_PIECE_CARD_GAME",
            "_scanref": {"vec": vec, "text": "", "urls": [], "stock_sim": stock, "base": base, "sha": sha or f"sha-{run}",
                         "owner": owner, "kept_at": kept_at}}


STOCK_WRONG = {"number": "OP01-002", "name": "Someone", "provider_id": "p-wrong", "image_url": "stock-wrong"}


def test_leave_one_card_out_and_seen_before_gain():
    # Two physical cards (two printings) of OP01-001 Zoro, one card of another number. The scored scan's stock
    # gallery holds only a wrong card; its true card is reachable only through the OTHER printing's scan.
    a1 = row("a1", "zoro-base", "OP01-001", "Zoro", unit(1, 0, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",))
    a2 = row("a2", "zoro-base", "OP01-001", "Zoro", unit(1, 0.01, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",))
    b1 = row("b1", "zoro-alt", "OP01-001", "Zoro", unit(0.99, 0.1, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro-alt",))
    c1 = row("c1", "nami", "OP01-016", "Nami", unit(0, 0, 1), [(0.5, STOCK_WRONG)], ids=("p-nami",))
    scored = {s["run"]: s for s in scan_refs.score_rows([a1, a2, b1, c1], card_key, same_number, names_match)}
    # a1's own card's other scan (a2) is out; the alt printing's scan (b1) is in: card found, printing not.
    assert scored["a1"]["references"] == 2 and scored["a1"]["seen_before"] is True
    assert scored["a1"]["without_card_1"] is False and scored["a1"]["with_card_1"] is True
    assert scored["a1"]["with_printing_20"] is False, "its own printing's scans never help it (leave-one-card-out)"
    assert scored["c1"]["seen_before"] is False and scored["c1"]["with_card_20"] is False


def test_test_cards_never_contribute_and_report_shape():
    dev = row("d1", "zoro-base", "OP01-001", "Zoro", unit(1, 0, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",), stock=0.4)
    test = row("t1", "zoro-alt", "OP01-001", "Zoro", unit(1, 0, 0), [], ids=("p-zoro-alt",), split="test")
    assert [r["image_url"] for r in scan_refs.references([dev, test], card_key)] == ["scan:d1"]
    out = scan_refs.report([dev], card_key, same_number, names_match)
    assert out["scans"] == 1 and out["test_cards_contribute"] is False
    assert out["leave_one_card_out"]["all"]["card_top1"] == {"without": 0, "with": 0, "gained": 0, "lost": 0}
    assert set(out["side_by_side"]["printing_top20"]) == {"card", "scan", "session", "day"}
    assert out["worst_stock_pictures"][0]["mean_sim"] == 0.4 and "card" not in out["worst_stock_pictures"][0]


def test_card_only_label_never_counts_as_a_printing():
    # A "printing unsure" label (no provider ids) can only help at card level.
    unsure = row("u1", "zoro-unsure", "OP01-001", "Zoro", unit(1, 0, 0), [], ids=())
    other = row("o1", "zoro-base", "OP01-001", "Zoro", unit(1, 0, 0), [(0.1, STOCK_WRONG)], ids=("p-zoro",))
    scored = {s["run"]: s for s in scan_refs.score_rows([unsure, other], card_key, same_number, names_match)}
    assert scored["o1"]["with_card_1"] is True and scored["o1"]["with_printing_20"] is False


def test_r2_effect_compares_the_same_point_with_and_without():
    def decide(shortlist, k):
        return shortlist[0] if shortlist[:k] else None

    def right(r, chosen):
        return same_number(chosen.get("number"), r["truth_number"])
    a = row("a", "zoro-base", "OP01-001", "Zoro", unit(1, 0, 0), [], ids=("p-zoro",))
    a["r2"] = {"cands": [{"number": "OP01-002", "name": "Someone", "sim": 0.3, "agreement": {"score": 0}}]}
    b = row("b", "zoro-alt", "OP01-001", "Zoro", unit(1, 0, 0), [], ids=("p-zoro-alt",))
    out = scan_refs.r2_effect([a, b], card_key, (1,), decide, lambda text, ref: {"score": 0}, right)
    assert out["without"] == {"wrong": 1} and out["with"]["right"] >= 1
    assert scan_refs.r2_effect([a], card_key, None, decide, None, right) is None


def test_leave_one_scan_out_keeps_earlier_rescans_but_never_the_same_photo():
    # Three scans of one physical card (one printing): a1 and a2 are rescans; a3 re-used a1's photo (same hash).
    a1 = row("a1", "zoro-base", "OP01-001", "Zoro", unit(1, 0, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",), sha="h1")
    a2 = row("a2", "zoro-base", "OP01-001", "Zoro", unit(1, 0.02, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",), sha="h2")
    a3 = row("a3", "zoro-base", "OP01-001", "Zoro", unit(1, 0, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",), sha="h1")
    rows = [a1, a2, a3]
    card = {s["run"]: s for s in scan_refs.score_rows(rows, card_key, same_number, names_match, "card")}
    scan = {s["run"]: s for s in scan_refs.score_rows(rows, card_key, same_number, names_match, "scan")}
    assert card["a1"]["references"] == 0 and card["a1"]["with_printing_1"] is False, "unseen: no help from its own card"
    assert scan["a1"]["references"] == 1, "the same photo (a3) leaves with a1; the rescan a2 stays"
    assert scan["a1"]["with_printing_1"] is True and scan["a1"]["without_printing_1"] is False
    out = scan_refs.report(rows, card_key, same_number, names_match)
    side = out["side_by_side"]["printing_top1"]
    assert side["card"]["gained"] == 0 and side["scan"]["gained"] == 3


def test_test_cards_never_contribute_in_either_mode():
    dev = row("d1", "zoro-base", "OP01-001", "Zoro", unit(1, 0, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",))
    test = row("t1", "zoro-base", "OP01-001", "Zoro", unit(1, 0, 0), [], ids=("p-zoro",), split="test")
    for mode in scan_refs.MODES:
        scored = scan_refs.score_rows([dev, test], card_key, same_number, names_match, mode)
        assert {s["run"]: s["references"] for s in scored}["d1"] == 0, mode


def test_leave_one_session_out_drops_same_session_rescans_only():
    # a1 scored; a2 rescanned 10 minutes later by the same account (same session); a3 the next day.
    a1 = row("a1", "zoro-base", "OP01-001", "Zoro", unit(1, 0, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",),
             kept_at="2026-12-08T10:00:00+00:00")
    a2 = row("a2", "zoro-base", "OP01-001", "Zoro", unit(1, 0.01, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",),
             kept_at="2026-12-08T10:10:00+00:00")
    a3 = row("a3", "zoro-base", "OP01-001", "Zoro", unit(1, 0.02, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",),
             kept_at="2026-12-09 11:00:00+00")
    other = row("b1", "zoro-base", "OP01-001", "Zoro", unit(1, 0.03, 0), [], ids=("p-zoro",), owner="o2",
                kept_at="2026-12-08T10:05:00+00:00")
    scored = {s["run"]: s for s in scan_refs.score_rows([a1, a2, a3, other], card_key, same_number, names_match, "session")}
    assert scored["a1"]["references"] == 2, "a2 (same account, 10 min) leaves; a3 (next day) and b1 (other account) stay"
    assert scored["a3"]["references"] == 3
    scan = {s["run"]: s for s in scan_refs.score_rows([a1, a2, a3, other], card_key, same_number, names_match, "scan")}
    assert scan["a1"]["references"] == 3


def test_leave_one_day_out_drops_the_same_cards_scans_that_day_from_any_account():
    a1 = row("a1", "zoro-base", "OP01-001", "Zoro", unit(1, 0, 0), [(0.5, STOCK_WRONG)], ids=("p-zoro",),
             kept_at="2026-12-08T10:00:00+00:00")
    same_day_other_account = row("b1", "zoro-base", "OP01-001", "Zoro", unit(1, 0.01, 0), [], ids=("p-zoro",), owner="o2",
                                 kept_at="2026-12-08T21:00:00+00:00")
    next_day = row("a2", "zoro-base", "OP01-001", "Zoro", unit(1, 0.02, 0), [], ids=("p-zoro",),
                   kept_at="2026-12-09T09:00:00+00:00")
    scored = {s["run"]: s for s in scan_refs.score_rows([a1, same_day_other_account, next_day], card_key, same_number,
                                                        names_match, "day")}
    assert scored["a1"]["references"] == 1, "the same card that day leaves (any account); the next day's stays"


def test_outline_space_uses_the_cut_vectors_and_falls_back_to_the_photo_when_no_outline():
    # Whole photos: the two cards' scans look alike (same desk); cut to the card, A's scans look like each other.
    desk = unit(1, 0, 0)
    a1 = row("a1", "A", "OP01-001", "Luffy", desk, [(0.5, STOCK_WRONG)], ids=("p-a",))
    a2 = row("a2", "A", "OP01-001", "Luffy", desk, [(0.5, STOCK_WRONG)], ids=("p-a",))
    b1 = row("b1", "B", "OP01-002", "Someone", desk, [(0.5, STOCK_WRONG)], ids=("p-b",))
    a1["_scanref"].update(vec_outline=unit(0, 1, 0), base_outline=[(0.4, STOCK_WRONG)])
    a2["_scanref"].update(vec_outline=unit(0, 1, 0.1), base_outline=[(0.4, STOCK_WRONG)])
    b1["_scanref"].update(vec_outline=None)     # no outline found: keeps its photo vector
    rows = [a1, a2, b1]
    outline = scan_refs.report(rows, card_key, same_number, names_match, space="outline")
    photo = scan_refs.report(rows, card_key, same_number, names_match, space="photo")
    assert outline["space"] == "outline" and photo["space"] == "photo"
    assert outline["leave_one_scan_out"]["outline_found"] == 2
    scored = {s["run"]: s for s in scan_refs.score_rows(rows, card_key, same_number, names_match, "scan", "outline")}
    assert scored["a1"]["with_card_1"], "cut to the card, A's other scan is its nearest reference"
    assert scored["b1"]["outline_found"] is False and scored["b1"]["references"] == 2
