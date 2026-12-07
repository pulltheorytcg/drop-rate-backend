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


def test_a_set_code_run_into_its_number_is_read_but_words_are_not():
    assert fr.restricted_numbers("P040 | Kaido", PREFIXES) == ["P-040"]
    assert fr.restricted_numbers("OP05119", PREFIXES) == ["OP05-119"]
    assert fr.restricted_numbers("PIZZA PLAYS POSO", PREFIXES) == []          # letters that look like digits
    assert fr.restricted_numbers("FP045", PREFIXES) == ["FP-045"]


# Overnight 6-7 Dec, step 1: the four correct reads lost at 19:55, each with the forms the library keeps.
LOST_AT_1955 = [
    ("Latias", "019/064", {"019/64": {"ラティアスex", "サマヨール"}, "19/64": {"Flareon", "Kingdra"}}, "ラティアスex"),
    ("Forretress", "005/071", {"005/71": {"フォレトス"}}, "フォレトス"),
    ("Goomy", "064/083", {"064/083": {"Goomy"}, "64/83": {"Maintenance"}}, "Goomy"),
    ("Tauros", "067/083", {"067/83": {"ケンタロス"}, "67/83": {"Poké Ball"}}, "ケンタロス"),
]


def test_the_four_correct_reads_lost_at_1955_now_give_a_valid_number():
    for card, read, library, printed_name in LOST_AT_1955:
        assert fr.restricted_numbers(read, PREFIXES) == [read], card
        snapped, distance = fr.snap_number([read], library)
        assert snapped is not None and distance == 0 and fr.bare(snapped) == fr.bare(read), card
        record = fr.shadow_record(strip_text=read, name_text=printed_name, prefixes=PREFIXES, candidates=library,
                                  paid_number=None, ms_ocr=1.0, ms_total=2.0)
        assert record["silence_cause"] != "NOT_VALID_NUMBER", card
        assert record["would_accept"], card


def test_a_near_miss_with_two_valid_numbers_equally_close_is_not_snapped():
    assert fr.snap_number(["019/065"], {"019/64", "019/66"}) == (None, 1)



def test_replay_7_dec_misses():
    """The baseline replay on main (7 Dec 2026): correct reads lost to a glued rarity or one wrong letter."""
    prefixes = {"BT18": [3], "FB07": [3], "FB05": [3], "OP08": [3], "OP09": [3], "OP10": [3], "OP01": [3]}
    assert fr.restricted_numbers("BT18-043UC", prefixes) == ["BT18-043"]
    assert fr.restricted_numbers("Bulma | BT18-025R", prefixes) == ["BT18-025"]
    assert fr.restricted_numbers("F007-010", prefixes) == ["FB07-010"]               # one real code that close
    assert fr.restricted_numbers("F007-010", {**prefixes, "FS07": [3]}) == []          # FB07 and FS07: no guess
    assert fr.restricted_numbers("OPC9-118EE", prefixes) == []                        # OP08 / OP09 / OP01...: not unique
    assert fr.restricted_numbers("P10-060", prefixes) == []                           # never a guess at OP10
    assert fr.restricted_numbers("OP08-118", prefixes) == ["OP08-118"]                 # unchanged


def test_short_or_digit_led_set_codes_are_never_filled_in():
    """Step 1 replay 7 Dec: three snaps onto a real set code but the wrong card."""
    prefixes = {"OR": [3], "OP06": [3], "FB05": [3], "BT8": [3], "BT18": [3], "FB07": [3]}
    assert fr.restricted_numbers("06-007302", prefixes) == []           # not OR-007 (truth OP06-007)
    assert fr.restricted_numbers("##05-039", prefixes) == []            # not OR-039 (truth FB05-039)
    assert fr.restricted_numbers("B78-01BUC", prefixes) == []           # not BT8-018 (truth BT18-018)
    assert fr.restricted_numbers("F007-010", prefixes) == ["FB07-010"]  # a long, letter-led code one letter off
    assert fr.restricted_numbers("OP06-007", prefixes) == ["OP06-007"]  # exact codes unchanged


def test_power_values_in_effect_text_are_never_numbers():
    """Step 1 replay 7 Dec: Silvers Rayleigh OP08-118 snapped to R-200 from "...3000 / 2000 power" effect text."""
    prefixes = {"R": [3], "P": [3], "OP08": [3]}
    assert fr.restricted_numbers("Former Roger Pirates | OP08-118 | CHARACTER -2000 power", prefixes) == ["OP08-118"]
    assert fr.restricted_numbers("power or less-3000 | R -2000", prefixes) == []
    assert fr.restricted_numbers("ON PLAY: K.O. up to 2 R 300 power", prefixes) == []      # one letter, not alone
    assert fr.restricted_numbers("Kaido | P040", prefixes) == ["P-040"]                   # alone on its line
    assert fr.restricted_numbers("Kaido | P-040", prefixes) == ["P-040"]
    assert fr.restricted_numbers("OP08-118B", prefixes) == ["OP08-118"]                   # a letter after: still cut


def test_the_longest_real_set_code_wins_and_a_doubled_digit_after_it_is_kept():
    """Replay 7 Dec (after #1426): "PRB02-0088" (truth PRB02-008) was read as PR-802."""
    prefixes = {"PR": [3], "PRB02": [3], "R": [3], "OP08": [3]}
    assert fr.restricted_numbers("Luffy | PRB02-0088", prefixes) == ["PRB02-008"]
    assert fr.restricted_numbers("PRB02 008", prefixes) == ["PRB02-008"]
    assert fr.restricted_numbers("CHARACTER -2000 power", prefixes) == []          # short codes still keep every digit
    assert fr.restricted_numbers("PR802", prefixes) == ["PR-802"]                  # a joined word that is not a code
