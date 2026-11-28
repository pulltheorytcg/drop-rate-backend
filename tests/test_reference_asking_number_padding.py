"""Card numbers typed with leading zeros or spaces are the same printed number.

Found 28 Nov 2026 in the live asking-price job: modern Pokémon cards print
"234/091" where the checklist stores 234/91 (and Japanese checklists store
174/086 where sellers type 174/86), and One Piece sellers type "OP05 119" for
OP05-119. Those listings were rejected as a different card. A different number
must still be rejected.
"""
import pytest

from app.reference_asking_estimator import _number_matches, _title_number


@pytest.mark.parametrize("title,expected", [
    ("Charizard ex 234/091 Paldean Fates Pokemon NM", "234/91"),
    ("Pokemon Charizard ex SIR 234/091 Paldean Fates", "234/91"),
    ("Charizard ex 234/91 Paldean Fates", "234/91"),
    ("Zekrom ex 174/86 Black Bolt Japanese", "174/086"),
    ("Zekrom ex 174/086 Black Bolt Japanese", "174/086"),
    ("Pikachu 004/102 Base Set", "4/102"),
    ("Monkey D Luffy OP05 119 Manga Rare", "OP05-119"),
    ("Monkey D Luffy OP05-119 Manga Rare", "OP05-119"),
    ("Monkey D Luffy OP05 - 119 Manga Rare", "OP05-119"),
    ("Son Goku FB01 001 Leader", "FB01-001"),
    ("Entei SL3/95 Call of Legends", "SL3/95"),
])
def test_same_printed_number_with_padding_or_spacing_matches(title, expected):
    assert _number_matches(title, "", expected)
    assert _title_number(title, expected)


@pytest.mark.parametrize("title,expected", [
    ("Charizard ex 234/191 Paldean Fates", "234/91"),     # different set size
    ("Charizard ex 24/91 Paldean Fates", "234/91"),       # different card
    ("Charizard ex 2340/91 Paldean Fates", "234/91"),
    ("Charizard ex 34/091 Paldean Fates", "234/91"),
    ("Zekrom ex 174/087 Black Bolt Japanese", "174/086"),
    ("Monkey D Luffy OP05 118 Manga Rare", "OP05-119"),   # different card
    ("Monkey D Luffy OP05-1190", "OP05-119"),
    ("Monkey D Luffy OP15 119", "OP05-119"),              # different set
    ("Monkey D Luffy OP05-119 OP06-119", "OP05-119"),     # two numbers named
    ("Charizard Base Set Holo Rare WOTC Unlimited", "4/102"),  # no number at all
    ("Entei SL3/96 Call of Legends", "SL3/95"),
    ("Entei SL4/95 Call of Legends", "SL3/95"),
])
def test_a_different_or_missing_number_is_still_rejected(title, expected):
    assert not _number_matches(title, "", expected)


def test_padding_in_the_item_specific_still_needs_the_same_number():
    assert _number_matches("Charizard ex Paldean Fates", "234/091", "234/91")
    assert not _number_matches("Charizard ex Paldean Fates", "234/191", "234/91")
    # A short specific ("234") is accepted only when the title prints the full number.
    assert _number_matches("Charizard ex 234/091 Paldean Fates", "234", "234/91")
    assert not _number_matches("Charizard ex Paldean Fates", "234", "234/91")
