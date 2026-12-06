"""Recall step 1 (Plan 25, 6 Dec 2026): valid-number rules of the free reader.

Numbers are compared normalised (zero padding, case, spaces, hyphens); valid numbers are the card
library plus our catalogue in every language; a read is snapped one character at most, and only
onto the one valid number that close.
"""
from __future__ import annotations

import asyncio

from app import free_number_reader as fr

PREFIXES = {"OP05": [3], "OP10": [3], "BT18": [3], "FP": [3], "P": [3]}


def test_exact_reads_win_whatever_the_padding_or_spacing():
    assert fr.snap_number(["019/064"], {"019/64", "19/64"}) == ("019/64", 0)       # one number, two forms
    assert fr.snap_number(["005/071"], {"005/71"}) == ("005/71", 0)
    assert fr.snap_number(["OP05-119"], {"OP05-119", "OP05-118"}) == ("OP05-119", 0)


def test_one_character_away_snaps_only_when_one_number_is_that_close():
    assert fr.snap_number(["OP05-118"], {"OP05-119", "OP05-060"}) == ("OP05-119", 1)
    assert fr.snap_number(["OP05-118"], {"OP05-119", "OP05-117"})[0] is None       # two are one away


def test_two_characters_away_is_never_snapped():
    """Night test 6 Dec: OP08-118 was read OP08-183; a distance-2 snap could land on another card."""
    assert fr.snap_number(["OP08-183"], {"OP08-118"}) == (None, None)
    assert fr.snap_number(["046/003"], {"046/083", "46/83"})[0] == "046/083"        # one away, one number


def test_a_set_code_and_number_with_only_a_space_between_are_read():
    assert fr.restricted_numbers("BT18 025 | C", PREFIXES) == ["BT18-025"]
    assert fr.restricted_numbers("Leader OP05 119 SEC", PREFIXES) == ["OP05-119"]
    assert fr.restricted_numbers("SR 2023 BANDAI", PREFIXES) == []                    # not a real set code
    assert fr.restricted_numbers("OP05 1190", PREFIXES) == []                         # wrong length
    assert fr.restricted_numbers("OP05-119", PREFIXES) == ["OP05-119"]                # unchanged


def test_a_space_alone_never_turns_a_silence_into_not_valid_number():
    assert fr.silence_cause("SR 2023 BANDAI", [], None, False) == "UNREADABLE"


def test_valid_numbers_come_from_the_card_library_and_the_catalogue():
    for sql in (fr.PREFIXES_SQL, fr.CANDIDATES_SQL, fr.FRACTION_SQL):
        assert "tcg.reference_cards" in sql and "tcg.catalogue_products" in sql and "product_type = 'CARD'" in sql
        assert not any(word in sql.lower() for word in ("insert", "update", "delete"))

    class Connection:
        def __init__(self):
            self.calls = []

        async def fetch(self, sql, arg):
            self.calls.append(arg)
            if sql is fr.FRACTION_SQL:      # the catalogue holds the Korean-print form only
                return [{"card_number": "064/083", "name": "Goomy"}]
            return []
    connection = Connection()
    out = asyncio.run(fr._candidates(connection, ["064/083"]))
    assert out == {"064/083": {"Goomy"}}
    assert "064/083" in connection.calls[0] and "64/83" in connection.calls[0]
    record = fr.shadow_record(strip_text="064/083", name_text="Goomy", prefixes=PREFIXES, candidates=out,
                              paid_number=None, ms_ocr=1.0, ms_total=2.0)
    assert record["would_accept"] and record["snapped_number"] == "064/083"
