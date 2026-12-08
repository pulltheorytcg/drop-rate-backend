"""Printing labels worked out on read (Fable approved 8 Dec 2026): rules, honesty, scoring."""
from __future__ import annotations

import random

import pytest

from app import printing_labels as pl

random.seed(7)
A = "".join(random.choice("01") for _ in range(256))


def near(bits: str, flips: int) -> str:
    out = list(bits)
    for i in range(flips):
        out[i * 7 % 256] = "1" if out[i * 7 % 256] == "0" else "0"
    return "".join(out)


FAR = "".join("1" if c == "0" else "0" for c in A)   # 256 bits apart


def row(pid, set_id, set_name, rarity="SR", fingerprint=None, finish=None):
    return {"provider_id": pid, "set_id": set_id, "set_name": set_name, "rarity": rarity, "finish": finish,
            "fingerprint": fingerprint}


def test_kinds_from_suffixes():
    assert pl.kind("OP06-007") == ("base", 0)
    assert pl.kind("OP06-007_p2") == ("p", 2)
    assert pl.kind("OP06-007_r1") == ("r", 1)
    assert pl.kind("428001:BT1-001_b.png") == ("b", 0)
    assert pl.kind("583905:FB01-101_p3") == ("p", 3)


def test_a_one_piece_group_gets_true_specific_labels():
    labels = pl.label_group([
        row("OP05-067", "OP05", "BOOSTER PACK [OP-05]", "R", A),
        row("OP05-067_p1", "OP05", "BOOSTER PACK [OP-05]", "R", FAR),
        row("OP05-067_p2", "PROMO", "Promotion card", "R", near(A, 40)),
        row("OP05-067_p5", "PROMO", "Promotion card", "R", near(near(A, 40), 3)),
        row("OP05-067_p4", "OP09", "BOOSTER PACK [OP-09]", "SP", near(A, 90)),
        row("OP05-067_r1", "ST18", "STARTER DECK [ST-18]", "R", near(A, 10)),
        row("OP05-067_b", "OP05", "BOOSTER PACK [OP-05]", "R", A),   # a back face is not a printing
    ])
    assert "OP05-067_b" not in labels
    assert labels["OP05-067"]["label"] == "Base" and labels["OP05-067"]["class"] == "PICTURE"
    assert labels["OP05-067_p1"]["label"] == "Parallel (alt art)" and labels["OP05-067_p1"]["class"] == "PICTURE"
    assert labels["OP05-067_r1"]["label"] == "Reprint – STARTER DECK [ST-18]"
    assert labels["OP05-067_r1"]["class"] == "TEXT"
    assert labels["OP05-067_p4"]["label"] == "Alt art – BOOSTER PACK [OP-09]"
    # two promo copies of one art: the honest label, never a guess
    for pid in ("OP05-067_p2", "OP05-067_p5"):
        assert labels[pid]["label"] == pl.SAME_ART_LABEL and labels[pid]["class"] == "SAME_ART"
    assert labels["OP05-067_p2"]["same_art_as"] == ["OP05-067_p5"]


def test_same_text_with_different_pictures_is_numbered_and_unclear_says_so():
    labels = pl.label_group([
        row("OP12-118", "OP12", "BOOSTER PACK [OP-12]", "SEC", A),
        row("OP12-118_p1", "OP12", "BOOSTER PACK [OP-12]", "SEC", FAR),
        row("OP12-118_p2", "OP12", "BOOSTER PACK [OP-12]", "SEC", near(FAR, 120)),
    ])
    assert labels["OP12-118_p1"]["label"] == "Parallel (alt art) 1"
    assert labels["OP12-118_p2"]["label"] == "Parallel (alt art) 2"
    unclear = pl.label_group([row("X-1", "S", "Set", "R", A), row("X-1_p1", "S", "Set", "R", near(A, 45)),
                              row("X-1_p2", "S", "Set", "R", None)])
    assert {v["class"] for v in unclear.values()} == {"UNCLEAR"}
    assert all("needs a glance" in " ".join(v["evidence"]) for v in unclear.values())


def test_promo_product_and_pre_release_sets():
    labels = pl.label_group([
        row("FB01-101", "583001", "BOOSTER PACK [FB01]", "C", A),
        row("FB01-101_p1", "583905", "Release Event Pack [SB01/SB02]", None, FAR),
        row("FB01-101_p2", "583201", "Other Product Card", None, FAR),
        row("FB01-101_p3", "583801", "Pre-Release Cards", None, FAR),
    ])
    assert labels["FB01-101_p1"]["label"] == "Promo – Release Event Pack [SB01/SB02] (stamp not known)"
    assert labels["FB01-101_p2"]["label"] == "Product exclusive – Other Product Card"
    assert labels["FB01-101_p3"]["label"] == "Pre-release – Pre-Release Cards"


def test_pokemon_style_groups_are_named_by_set_and_finish_is_never_inferred():
    labels = pl.label_group([row("sm10-99", "sm10", "Unbroken Bonds", "Uncommon", A),
                             row("sm8-99", "sm8", "Lost Thunder", "Uncommon", A)])
    assert labels["sm10-99"]["label"] == "Unbroken Bonds" and labels["sm10-99"]["class"] == "TEXT"
    text = str(labels).lower()
    for finish in ("holo", "reverse", "foil", "1st"):
        assert finish not in text


def test_printing_level_scoring():
    labels = pl.label_group([row("P-1", "PROMO", "Promotion card", "P", A),
                             row("P-1_p1", "PROMO", "Promotion card", "P", near(A, 5)),
                             row("P-1_p2", "OP01", "BOOSTER PACK [OP-01]", "P", FAR)])
    assert pl.printing_outcome("P-1", "P-1", labels) == "RIGHT"
    assert pl.printing_outcome("P-1", "P-1_p1", labels) == "NOT_SEPARABLE"
    assert pl.printing_outcome("P-1", "P-1_p2", labels) == "WRONG_PRINTING"
    assert pl.printing_outcome(None, "P-1", labels) == "UNKNOWN"


def test_distance_and_switch(monkeypatch):
    assert pl.distance(A, A) == 0 and pl.distance(A, FAR) == 256
    assert pl.distance(A, None) is None and pl.distance("01", "011") is None
    monkeypatch.delenv(pl.SWITCH, raising=False)
    assert pl.enabled() is False
    monkeypatch.setenv(pl.SWITCH, "true")
    assert pl.enabled() is True


@pytest.mark.asyncio
async def test_labels_for_reads_whole_groups_and_stores_nothing():
    calls = []

    class Db:
        async def fetch(self, sql, *args):
            calls.append((sql, args))
            return [{"provider": "Punk Records", "system_code": "OP", "language": "English", "number_key": "OP:5:67",
                     **row("OP05-067", "OP05", "BOOSTER", "R", A)},
                    {"provider": "Punk Records", "system_code": "OP", "language": "English", "number_key": "OP:5:67",
                     **row("OP05-067_r1", "ST18", "STARTER", "R", near(A, 4))}]
    out = await pl.labels_for(Db(), [("Punk Records", "OP", "English", "OP05-067"), ("x", None, "y", "z")])
    assert out[("Punk Records", "OP", "English", "OP05-067_r1")]["label"] == "Reprint – STARTER"
    assert len(calls) == 1 and calls[0][1][3] == ["OP05-067"]
    sql = pl.GROUP_SQL.lower()
    assert "insert" not in sql and "update" not in sql
    assert await pl.labels_for(Db(), []) == {}
