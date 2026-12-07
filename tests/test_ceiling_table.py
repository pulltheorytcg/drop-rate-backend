"""The ceiling table (overnight part 2, section A, 7 Dec 2026): pure parts and the read-only guarantee."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "tools" / "picture_benchmark_readonly"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, FOLDER / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ceiling = _load("ceiling")
job = _load("picture_benchmark_readonly")


def test_the_gallery_query_only_reads_and_the_replay_prints_the_table():
    assert job.statements_are_reads([ceiling.GALLERY_SQL])
    source = (FOLDER / "recall_replay.py").read_text(encoding="utf-8")
    assert '"ceiling_table": ceiling_table' in source and "ceiling.GALLERY_SQL" in source


def test_partial_numbers_are_the_set_code_or_the_digits():
    assert ceiling.partial_number("OP08-118", "Rayleigh | OPC9-118EE")          # the digits
    assert ceiling.partial_number("BT18-043", "BT18-O4 | C")                     # the set code
    assert not ceiling.partial_number("OP08-118", "Rayleigh | Former Roger")
    assert ceiling.partial_number("019/64", "HP 210 | 019/064 SAR")              # the left part, padding ignored
    assert not ceiling.partial_number("19/64", "119/064")
    assert not ceiling.partial_number("", "anything")


def test_rank_counts_gallery_pictures_closer_than_the_truth():
    photo = np.array([1.0, 0.0]); truth = np.array([0.9, 0.436])
    gallery = [np.array([0.95, 0.31]), np.array([0.0, 1.0]), np.array([0.5, 0.87])]
    assert ceiling.rank(photo, truth, gallery) == 2


def row(held, **kw):
    return {"held_out": held, "accepted": False, "right": False, "name_ok": False, **kw}


def test_signals_and_branch_ceilings():
    agrees = lambda text, names: any(n.lower() in text.lower() for n in names)  # noqa: E731
    r = row(True, number_read_right=True, truth_number="OP08-118", truth_name="Silvers Rayleigh",
            strip_text="OP08-118", name_text="Silvers Rayleigh", truth_among_references=True)
    s = ceiling.signals(r, agrees)
    assert s == {"N": True, "Np": True, "M": True, "Pn": True}
    rows = [
        {**r, "signals": {**s, "P1": True, "P5": True, "P20": True, "G": True}, "name_ok": True, "accepted": True, "right": True},
        row(True, signals={"N": False, "Np": True, "M": True, "Pn": False, "P1": False, "P5": True, "P20": True, "G": True}),
        row(False, signals={"N": True, "Np": True, "M": False, "Pn": True}, accepted=True, right=False, accepted_by="PICTURE"),
        row(False, signals={"N": False, "Np": False, "M": False, "Pn": False}),
    ]
    out = ceiling.table(rows)
    held, everything = out["held_out"], out["all"]
    assert held["scans"] == 2 and held["signals"] == {"N": 1, "Np": 2, "M": 2, "Pn": 1}
    assert held["picture_known"] == 2 and held["picture"] == {"P1": 1, "P5": 2, "P20": 2, "G": 2}
    assert held["branches"]["4_partial_number_name"]["ceiling"] == 2
    assert held["branches"]["2_number_name"] == {"ceiling": 1, "signals": "N+M", "accepted": 1, "right": 1, "wrong": 0}
    assert everything["branches"]["1_number_picture"] == {"ceiling": 2, "signals": "N+Pn", "accepted": 1, "right": 0, "wrong": 1}
    assert everything["any_two_signals"] == 3
    assert out["build_order"] == []                                                # nothing reaches 3 in 4 scans
