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


def row(run, card, number, name, vec, base, ids=("p-" + "x",), split="dev_fold_0", kind="standard", stock=None):
    return {"run": run, "card": card, "truth_number": number, "truth_name": name, "truth_ids": list(ids),
            "split": split, "card_kind": kind, "game": "ONE_PIECE_CARD_GAME",
            "_scanref": {"vec": vec, "text": "", "urls": [], "stock_sim": stock, "base": base}}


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
    assert out["scans"] == 1 and out["test_cards_contribute"] is False and out["leave_one_card_out"] is True
    assert out["all"]["card_top1"] == {"without": 0, "with": 0, "gained": 0, "lost": 0}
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
