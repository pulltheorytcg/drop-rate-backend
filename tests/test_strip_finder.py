"""Recall step 3 (Plan 25, 6 Dec 2026): the number is also looked for in the card's lower part."""
from __future__ import annotations

from app import free_number_reader as fr

PREFIXES = {"BT18": [3], "OP05": [3]}
F = fr.STRIP_FILL


def reply(strip, lower, name=("Rage Shenron",)):
    return {"reads": {f"strip@{F}": {"lines": list(strip), "ms": 100.0, "px": [860, 40]},
                      f"name@{F}": {"lines": list(name), "ms": 50.0},
                      f"lower@{F}": {"lines": list(lower), "ms": 300.0}}}


def test_the_request_reads_the_strip_the_name_and_the_lower_part():
    cuts = fr.read_request_body(b"jpeg")["cuts"]
    assert [c["name"] for c in cuts] == ["strip", "name", "lower"] and {c["fill"] for c in cuts} == {F}


def test_a_number_the_strip_missed_is_found_in_the_lower_part():
    out = fr.texts_from_reply(reply(["©BIRD STUDIO"], ["BT18-025 SR", "©BIRD STUDIO"]), PREFIXES)
    assert out["strip_text"] == "©BIRD STUDIO | BT18-025 SR"                 # strip first, nothing twice
    assert out["number_from"] == "lower" and out["strip_px"] == [860, 40] and out["ms_ocr"] == 400.0
    assert fr.restricted_numbers(out["strip_text"], PREFIXES) == ["BT18-025"]


def test_the_strip_still_wins_when_it_has_the_number_and_old_replies_still_work():
    assert fr.texts_from_reply(reply(["OP05-119"], ["OP05-119", "x"]), PREFIXES)["number_from"] == "strip"
    old = {"reads": {f"strip@{F}": {"lines": ["OP05-119"], "ms": 90.0}, f"name@{F}": {"lines": ["Luffy"]}}}
    out = fr.texts_from_reply(old, PREFIXES)
    assert out["strip_text"] == "OP05-119" and out["ms_ocr"] == 90.0 and out["strip_px"] is None
    assert fr.texts_from_reply({}, PREFIXES) == {"strip_text": "", "name_text": "", "ms_ocr": None,
                                                 "strip_px": None, "number_from": None,
                                                 "ms_cuts": {"strip": None, "name": None, "lower": None},
                                                 "ms_reader_wait": None, "ms_reader_work": None}
