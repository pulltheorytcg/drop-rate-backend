"""One Piece linker: Bandai Official English base printings where Punk Records has no English row (12 Dec 2026)."""
from app.inventory_catalogue_reference import reference_candidates

OP17 = "BOOSTER PACK -THE WORLD\u2019S STRONGEST WARRIORS- [OP-17]"
OP07 = "BOOSTER PACK -500 YEARS IN THE FUTURE- [OP-07]"


def product(number="OP17-084", *, name="Tony Tony.Chopper", set_name="The World's Strongest Warriors",
            rarity="UC", variant="Normal"):
    return {"id": "a", "product_type": "CARD", "game": "One Piece", "name": name, "set_name": set_name,
            "card_number": number, "rarity": rarity, "variant": variant, "language": None,
            "blocked": False, "profile_system_code": "ONE_PIECE_CARD_GAME"}


def row(provider, provider_id="OP17-084", *, number="OP17-084", name="Tony Tony.Chopper", set_name=OP17,
        rarity="UC", language="English"):
    return {"provider": provider, "system_code": "ONE_PIECE_CARD_GAME", "language": language,
            "provider_id": provider_id, "card_number": number, "name": name, "set_name": set_name,
            "rarity": rarity, "quotes": [], "catalogue_quotes": []}


def test_bandai_official_base_links_where_punk_records_has_no_english_row():
    rows = [row("Bandai Official"), row("Bandai Official", language="Japanese")]
    [chosen] = reference_candidates(product(), rows, "English")
    assert (chosen["provider"], chosen["provider_id"]) == ("Bandai Official", "OP17-084")


def test_a_bandai_parallel_never_links():
    rows = [row("Bandai Official", "OP17-084_p1")]
    assert reference_candidates(product(), rows, "English") == []


def test_two_bandai_base_rows_are_ambiguous_and_never_link():
    rows = [row("Bandai Official"), row("Bandai Official")]       # one number, two identical base rows
    assert reference_candidates(product(), rows, "English") == []


def test_exact_rules_still_apply_to_bandai_rows():
    rows = [row("Bandai Official")]
    assert reference_candidates(product(rarity="R"), rows, "English") == []            # rarity
    assert reference_candidates(product(variant="Foil"), rows, "English") == []        # UC is Normal
    assert reference_candidates(product(name="Usopp"), rows, "English") == []          # name
    assert reference_candidates(product(set_name="Kami's Island"), rows, "English") == []  # set title


def test_where_punk_records_has_the_number_bandai_official_is_never_used():
    punk = row("Punk Records", "OP07-029", number="OP07-029", name="Basil Hawkins", set_name=OP07, rarity="SR")
    bandai = dict(punk, provider="Bandai Official")
    item = product("OP07-029", name="Basil Hawkins", set_name="500 Years in the Future", rarity="SR", variant="Foil")
    [chosen] = reference_candidates(item, [punk, bandai], "English")
    assert chosen["provider"] == "Punk Records"
    # Punk Records' row present but not matching (another name): Bandai is still not used for this number.
    assert reference_candidates(item, [dict(punk, name="Someone Else"), bandai], "English") == []
