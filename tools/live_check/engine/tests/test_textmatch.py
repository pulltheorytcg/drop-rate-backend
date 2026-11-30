import pytest

from engine import textmatch as tm


@pytest.mark.parametrize("line,expected", [
    ("014/162", {"14/162"}),
    ("HP 120  4 / 102", {"4/102"}),
    ("GG47/GG70", {"GG47/GG70"}),
    ("TG05/TG30", {"TG5/TG30"}),
    ("RC21/83", {"RC21/83"}),
    ("op05-119", {"OP05-119"}),
    ("ST01 - 001", {"ST01-001"}),
    ("EB01-006 SR", {"EB01-006"}),
    ("PRB01-001", {"PRB01-001"}),
    ("P-112", {"P-112"}),
    ("SWSH 123", {"SWSH123"}),
    ("SV-P 045", {"SVP45"}),
    ("１１５／１９０", {"115/190"}),          # full-width digits from a Japanese text reader
    ("no number here", set()),
])
def test_numbers_in(line, expected):
    assert tm.numbers_in([line]) == expected


def test_normalise_number_matches_reads():
    assert tm.normalise_number("014/162") == "14/162"
    assert tm.normalise_number("OP05-119") == "OP05-119"
    assert tm.normalise_number("100") == "100"   # bare promo numbers stay as they are


def test_name_agrees_like_with_like():
    assert tm.name_agrees(["Mega Charizard X ex", "HP 360"], "Mega Charizard X ex")
    assert tm.name_agrees(["リザードンex", "115/190"], "リザードンex [115/190 SV4a]")
    assert tm.name_agrees(["Monkey D Luffy"], "Monkey.D.Luffy")
    assert not tm.name_agrees(["Charizard"], "Blastoise")
    assert not tm.name_agrees(["Charizard"], "")


def test_check_hits_and_clashes():
    cands = [{"ref_key": "r:1", "number": "014/162", "name": "Rapidash"},
             {"ref_key": "r:2", "number": "015/162", "name": "Ponyta"}]
    ev = tm.check(["Rapidash", "014/162"], cands)
    assert ev.number_hits == ["r:1"] and ev.proves_one == "r:1" and ev.name_hits == ["r:1"]
    ev = tm.check(["099/162"], cands)
    assert ev.number_read and ev.number_clash and ev.proves_one is None
    ev = tm.check(["Charizard"], cands, large_sharp=True)
    assert ev.name_clash
    assert not tm.check(["Charizard"], cands, large_sharp=False).name_clash
    assert not tm.check(["ab"], cands, large_sharp=True).name_clash      # too little text to call a clash
    empty = tm.check(None, cands)
    assert not (empty.number_read or empty.number_clash or empty.name_clash) and empty.proves_one is None
