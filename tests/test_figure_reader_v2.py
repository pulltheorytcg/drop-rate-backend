"""Funko Pop! reader v2 (19 Dec 2026): box numbers only from strong evidence.

The titles below are the 81 real UK eBay titles the first real sweep (three runs, box numbers 1-9)
kept as observations under the box number in the first column. Read from production, read only.
No network, no real database.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import figure_identity as identity
from app import figure_market as market
from app.ebay_official_client import EbayApiError
from tests.test_figure_market import (NOW, PriceConnection, FakeEbay, listing, page, price_row, product, run,
                                      sweep, world)

KEPT = None
MULTI = "MULTI_ITEM_OR_NOT_THE_FIGURE"
MISMATCH = "BOX_NUMBER_MISMATCH"
FORMAT = "OTHER_PRODUCT_FORMAT"

# (number it was stored under on 19 Dec, real title, what reader v2 says when searching that number)
REAL = [
    ("1", "Funko POP Racing F1 Lando Norris McLaren Formula 1 Driver Vinyl Figure Collectib", MISMATCH),
    ("1", "Funko Pop Sports Legends 01 Muhammad Ali Black & White Vinyl Figure Boxed", KEPT),
    ("2", "Beetlejuice 2: Beetlejuice w/ Chase Funko POP! Vinyl", MISMATCH),
    ("2", "Child's Play 2: Chucky Funko POP! Vinyl", MISMATCH),
    ("2", "Funko Pop! Ad Icons - MTV Moon Person with Flowers (40th Anniversary Edition) #2", KEPT),
    ("2", "Funko Pop! Animation: Solo Leveling - Beru (Glow in the Dark Special Edition) #2", KEPT),
    ("2", "Funko Pop! Disney Lilo & Stitch Stitch Blue Figurine Set - 2 Boxes", MULTI),
    ("2", "Funko Pop! Disney Zootopia 2 Judy Hopps Vinyl Figure Boxed ", MISMATCH),
    ("2", "Funko Pop! Movies 1989: Robocop 2 Chase Metallic Chase Edition - Rare", MISMATCH),
    ("2", "Funko Pop! Movies: Dune 2 - Feyd Rautha - Dune: Part II - Vinyl-Sammelfigur - Ge", MISMATCH),
    ("2", "Funko Pop! Pixar Incredibles 2 Frozone", MISMATCH),
    ("2", "Funko Pop! Vinyl Robocop 2 Limited Edition (METALLIC CHASE). Brand New. Mint. ", MISMATCH),
    ("2", "Games: Overwatch 2: Sigma Funko Pop! Vinyl", MISMATCH),
    ("3", "Funko Pop Demon Slayer Nezuko Kamado Jumbo 10in Vinyl Figure Anime Collectible 3", MISMATCH),
    ("3", "Funko Pop Garfield Vinyl Figure Collectible Cartoon Cat 3+", MISMATCH),
    ("3", "Funko Pop Harry Potter Voldemort with Nagini Jumbo 10in Vinyl Figure 3+", MISMATCH),
    ("3", "Funko Pop IT Pennywise Jumbo 10in Vinyl Figure Horror Movie Collectible Toy 3+", MISMATCH),
    ("3", "Funko Pop One Piece Kaido Dragon Form Jumbo 12.3in Exclusive Vinyl Figure 3+", MISMATCH),
    ("3", "Funko Pop Pokemon Bulbasaur Jumbo 10in Vinyl Figure Collectible Display Toy 3+", MISMATCH),
    ("3", "Funko POP Pokemon Gengar Jumbo 9.3in 23.6cm Vinyl Figure Collectible 3+", MISMATCH),
    ("3", "Funko Pop! Books ACOTAR Tamlin Metallic Vinyl Figure Collectible 3+", MISMATCH),
    ("3", "Funko Pop! Marvel Avengers Doomsday Thor Vinyl Figure Collectible Toy 3+", MISMATCH),
    ("3", "Funko Pop! Movies Twilight Bella Swan Vinyl Figure Collectible Toy 3+", MISMATCH),
    ("3", "Funko Pop! Television Pingu Meme Vinyl Figure Collectible Penguin Toy 3+", MISMATCH),
    ("4", "Funko Pop Harry Potter Set Number 4 - SNAPE Potter PATIL McGonagall - NEW IN BOX", MULTI),
    ("4", "FUNKO POP JOHN WICK CHAPTER 4", MISMATCH),
    ("4", "Funko Pop! 4 vinyl figures", MULTI),
    ("4", "Marvel Fantastic 4: The Thing (Astronaut) Funko POP! Vinyl", MISMATCH),
    ("4", "Marvel: Fantastic 4: Human Torch (Space Suit) Funko POP! Vinyl", MISMATCH),
    ("5", "\U0001f384Funko Pop! 5 Five Star Figure -Stranger Things- Eleven with Eggo Waffles  ", FORMAT),
    ("5", "Avengers: Doomsday Mystique Funko Pop LE 5,000 Pieces Limited Edition \U0001f525 IN HAND", MISMATCH),
    ("5", "Disney Aladdin  Funko Pop 5 Star Figure - Brand New in Box", FORMAT),
    ("5", "Funko Pop 5 Star Freddy Krueger A Nightmare on Elm Street Action Figure, Used", FORMAT),
    ("5", "Funko Pop PIxer Premium Bullseye (Toy Story 5) Vinyl Figure Exclusive Brand New ", MISMATCH),
    ("5", "FUNKO POP! 5 FIGS SONIC THE HEDGEHOG HELLO KITTY GLOW DEBBIE EAGAN DEKU BRAINS", MULTI),
    ("5", "Funko Pop! 5 Piece Freddy\u2019s Funtastic Voyage 2024", MULTI),
    ("5", "Funko Pop! Harry Potter Severus Snape #5 Collectible Figure", KEPT),
    ("5", "Funko Pop! My Hero Academia: Season 5 - Tenya Iida Glow-in-The-Dark,Black(FUN688", MISMATCH),
    ("5", "Funko POP! Rocky & Bullwinkle #5 Rocky - Near Mint Condition", KEPT),
    ("5", "Labrador Retriever Funko Pop Vinyl Figure #5 VAULTED", KEPT),
    ("5", "NASCAR Funko Pop Jeff Gordon #5 Axalta", KEPT),
    ("6", "Funko Pop Avengers Set (6 Pops) \u2013 Marvel characters never opened", MULTI),
    ("6", "FUNKO POP BIG HERO 6 FRED FIGURE", MISMATCH),
    ("6", "Funko Pop Games GTA 6 Jason & Lucia Vinyl Figure, Grand Theft Auto VI Bonnie ", MISMATCH),
    ("6", "Funko Pop! 6 Marvel Vinyl Boxed Mixed .", MULTI),
    ("6", "Funko Pop! TV Sesame Street 6\" Inch Mr. Snuffleupagus #06", KEPT),
    ("7", "Funko POP 07 Jack Skellington & Jack's House Disney The Night Before Christmas T", KEPT),
    ("7", "Funko Pop Royals Complete 7 Figures Diana Chase Queen Harry Kate William Charles", MULTI),
    ("7", "Funko Pop! - 7 Superman *Glow in the dark* Rare Exclusive ", MISMATCH),
    ("7", "FUNKO POP! 7 MARVEL FIGS BLACK PANTHER VISION RINTRAH EBONY MAW HULK IRON MAN", MULTI),
    ("7", "Funko Pop! Game of Thrones Jon Snow #7 Vinyl Figure", KEPT),
    ("7", "Funko Pop! Heroes Superman Chase - Metallic #7 - Vaulted", KEPT),
    ("7", "Funko Pop! Orphan Black - 7 Boxed Collection Vinyl Figures", MULTI),
    ("7", "Funko Pop! Rugrats 7 differnt ones", MULTI),
    ("7", "Funko POP! Vinyl Harry Potter Rubeus Hagrid with Happee Birthdae Cake  #07", KEPT),
    ("7", "Funko Pop! Vinyl WWE Daniel Bryan (Pattern) #7", KEPT),
    ("7", "Funko Pop! WWE Daniel Bryan (Red Trunks) Funko Pop #7 / Vaulted / 2015", KEPT),
    ("7", "Garbage Pail Kids Ali Gator Funko Pop #7", KEPT),
    ("7", "Red Skull Marvel Funko Pop Grail #7 - Excellent Condition", KEPT),
    ("7", "Stranger Things Funko Pop Collection - 7 Figures Only \u00a349.00", MULTI),
    ("8", "Funko Pop Bubdle (8 Pops)", MULTI),
    ("8", "Funko Pop Kaiju number 8 Aoi Kaguragi 2247 INSTOCK", MISMATCH),
    ("8", "Funko Pop Kaiju number 8 Iharu Furuhashi 2245", MISMATCH),
    ("8", "Funko Pop! 8  figures , Pok\u00e9mon, dragon ball z Deadpool Cubone Joker", MULTI),
    ("8", "Funko POP! Animation 2250: Kaiju No. 8 (Uncontrolled) - Super Size Vinyl Figure", MISMATCH),
    ("8", "Funko Pop! Kaiju No. 8 Wave 2 Set (6 Pops)", MULTI),
    ("8", "Funko Pop! Marvel Collection Figures Of 8", MULTI),
    ("8", "Funko Pop! Movie Posters Disney 100 Pinocchio & Jiminy Cricket Vinyl Box #08", FORMAT),
    ("8", "Funko Pop! Pets French Bulldog Vinyl Figure Boxed #8 Standard 14+", KEPT),
    ("8", "Funko Pop! Stan Lee 8 Infinity Gauntlet 1922-2018 (T71)", MISMATCH),
    ("8", "Hello Kitty (8 Bit) - FUNKO POP", MISMATCH),
    ("8", "POP Funko Animation: Kaiju No. 8-1 in 6 Chance of Rare Chase Standard Size Red", MISMATCH),
    ("8", "Saga Alana #8 Funko Pop ", KEPT),
    ("9", "Funko Hazbin Hotel POP Animation Vinyl Figure Angel Dust 9 cm", MISMATCH),
    ("9", "Funko Pop! Animation Dragon Ball Z Goku Vinyl Figure #9 Exclusive", KEPT),
    ("9", "Funko Pop! Disney the Muppets Sam the Eagle  Most Wanted #09", KEPT),
    ("9", "Funko POP! Star Wars Episode 9, Rise of Skywalker - Lieutenant Connix", MISMATCH),
    ("9", "Funko The Hobbit POP Movies Vinyl Figures Thorin(MT) 9 cm", MISMATCH),
    ("9", "Funko-Legacy POP Myths Vinyl Figures Gryffin 9 cm", MISMATCH),
    ("9", "Funko-Legacy POP Myths Vinyl Figures Unicorn 9 cm", MISMATCH),
    ("9", "Harry Potter Funko Pop Number 9 Very Rare", KEPT),
]


def test_the_table_is_every_kept_title_of_the_first_run():
    assert len(REAL) == 81 and len({title for _, title, _ in REAL}) == 81
    assert sum(1 for *_, outcome in REAL if outcome is KEPT) == 21


@pytest.mark.parametrize("number,title,outcome", REAL)
def test_every_real_title_of_the_first_run(number, title, outcome):
    found, reason = identity.listing_facts({"title": title}, wanted_number=number)
    assert reason == outcome
    if outcome is KEPT:
        assert found["box_number"] == number and identity.box_numbers(title) == {number}


@pytest.mark.parametrize("title", [title for _, title, outcome in REAL if outcome is not KEPT])
def test_no_refused_real_title_reads_any_number_it_was_stored_under(title):
    # Searched for nothing in particular, a refused title gives no box number at all (or not its old one).
    stored = next(number for number, t, _ in REAL if t == title)
    found, _ = identity.listing_facts({"title": title})
    assert found is None or found["box_number"] != stored


@pytest.mark.parametrize("title,number,marks", [
    ("Funko Pop! TV Sesame Street 6\" Inch Mr. Snuffleupagus #06", "6", {"SIZE_6IN"}),
    ("Funko Pop! Heroes Superman Chase - Metallic #7 - Vaulted", "7", {"CHASE", "METALLIC"}),
    ("Funko Pop! Animation Dragon Ball Z Goku Vinyl Figure #9 Exclusive", "9", set()),
    ("Funko POP 07 Jack Skellington & Jack's House Disney", "7", set()),
    ("Funko Pop! Heroes 07 Superman", "7", set()),
    ("Funko Pop No. 7 Superman", "7", set()),
    ("Funko Pop! Number 7 Superman", "7", set()),
    ("Funko POP! Animation 2250: Kaiju No. 8 (Uncontrolled) - Super Size", "2250", {"SIZE_6IN"}),
    ("Funko Pop Sports Legends 01 Muhammad Ali Black & White", "1", {"BLACK_AND_WHITE"}),
])
def test_correct_markers_still_read(title, number, marks):
    found, reason = identity.listing_facts({"title": title}, wanted_number=number)
    assert reason is None and found["box_number"] == number and found["facets"] == frozenset(marks)
    assert identity.listing_facts({"title": title})[0]["box_number"] == number


@pytest.mark.parametrize("title", [
    "Funko Pop Superman 7", "Funko Pop! 7 Superman", "Funko Pop Superman 7 cm", "Funko Pop Superman 7in",
    "Funko Pop Superman 3+", "Funko Pop Superman LE 7,000", "Funko Pop Superman 1 in 7 chase",
    "Funko Pop Superman Kaiju No. 7", "Funko Pop! Movies 2007: Superman", "Funko Pop! Disney 100 Mickey",
    "Funko Pop Star Wars 7 Rey",
])
def test_weak_numbers_are_never_box_numbers(title):
    assert identity.box_numbers(title) == set()


def test_a_title_and_an_item_specific_that_disagree_hold_both_numbers():
    row = listing("1", "s", "Funko Pop! Heroes Superman #7", aspects={"Box Number": "8"})
    for number in ("7", "8"):
        assert identity.listing_facts(row, wanted_number=number) == (None, "BOX_NUMBER_CONFLICT")
    assert identity.listing_facts(row) == (None, "BOX_NUMBER_CONFLICT")
    two = listing("1", "s", "Funko Pop! Heroes Superman", aspects={"Box Number": "7", "Item Number": "8"})
    assert identity.listing_facts(two, wanted_number="7") == (None, "BOX_NUMBER_CONFLICT")


def test_the_item_specific_alone_reads_and_a_placeholder_specific_says_nothing():
    row = listing("1", "s", "Funko Pop! Heroes Superman", aspects={"Item Number": "007"})
    assert identity.listing_facts(row, wanted_number="7")[0]["box_number"] == "7"
    blank = listing("1", "s", "Funko Pop! Heroes Superman", aspects={"Item Number": "Does not apply"})
    assert identity.listing_facts(blank, wanted_number="7") == (None, MISMATCH)
    agree = listing("1", "s", "Funko Pop! Heroes Superman #7", aspects={"Box Number": "07"})
    assert identity.listing_facts(agree, wanted_number="7")[1] is None


def test_a_multi_figure_listing_stays_refused_even_with_a_box_number_specific():
    row = listing("1", "s", "Funko Pop Avengers Set (6 Pops)", aspects={"Box Number": "6"})
    assert identity.listing_facts(row, wanted_number="6") == (None, MULTI)


# --- admission ---------------------------------------------------------------------------------------

def real_detail(item, seller, title, number, character, franchise, *, at=NOW):
    aspects = {"Brand": "Funko", "Character": character, "Franchise": franchise}
    observation, reason = market.observe({**listing(item, seller, title, aspects=aspects),
                                          "_evidence_acquisition": "GET_ITEM"}, number, at)
    assert reason is None, (title, reason)
    return observation


SEVENS = [("Funko Pop! Game of Thrones Jon Snow #7 Vinyl Figure", "Jon Snow", "Game of Thrones"),
          ("Funko Pop! Vinyl WWE Daniel Bryan (Pattern) #7", "Daniel Bryan", "WWE"),
          ("Funko Pop! WWE Daniel Bryan (Red Trunks) Funko Pop #7 / Vaulted / 2015", "Daniel Bryan", "WWE"),
          ("Garbage Pail Kids Ali Gator Funko Pop #7", "Ali Gator", "Garbage Pail Kids"),
          ("Red Skull Marvel Funko Pop Grail #7 - Excellent Condition", "Red Skull", "Marvel"),
          ("Funko POP! Vinyl Harry Potter Rubeus Hagrid with Happee Birthdae Cake  #07", "Rubeus Hagrid",
           "Harry Potter")]


def test_the_real_number_7_listings_admit_nothing():
    rows = [real_detail(str(n), f"seller{n}", title, "7", character, franchise)
            for n, (title, character, franchise) in enumerate(SEVENS)]
    products, held = market.admit(rows)
    assert products == [] and held == {"FEWER_THAN_3_SELLERS_AGREE": 5}


@pytest.mark.parametrize("number", sorted({n for n, _, o in REAL if o is KEPT}))
def test_no_group_of_real_kept_titles_is_admitted(number):
    titles = [title for n, title, outcome in REAL if n == number and outcome is KEPT]
    # Each seller states the character their own title names: distinct figures never agree.
    rows = []
    for index, title in enumerate(titles):
        words = [w for w in identity.name_words(title) if not w.isdigit()]
        rows.append(real_detail(str(index), f"s{index}", title, number, " ".join(sorted(words)[:2]), "Culture"))
    products, held = market.admit(rows)
    assert products == [] and sum(held.values()) >= 1
    assert set(held) <= {"FEWER_THAN_3_SELLERS_AGREE", "AMBIGUOUS_CHARACTER_OR_FRANCHISE"}


def test_three_sellers_must_agree_on_character_and_franchise_not_only_number_and_marks():
    title = "Funko Pop! Heroes Superman #7"
    franchise_split = [real_detail("1", "a", title, "7", "Superman", "DC Comics"),
                       real_detail("2", "b", title, "7", "Superman", "DC Comics"),
                       real_detail("3", "c", title, "7", "Superman", "Smallville Marvel")]
    assert market.admit(franchise_split)[0] == []
    character_split = [real_detail("1", "a", title, "7", "Superman", "DC Comics"),
                       real_detail("2", "b", title, "7", "Superman", "DC Comics"),
                       real_detail("3", "c", "Funko Pop! Heroes Superman Batman #7", "7", "Batman", "DC Comics")]
    assert market.admit(character_split)[0] == []
    agreed = [real_detail(str(n), s, title, "7", "Superman", "DC Comics") for n, s in enumerate("abc")]
    assert len(market.admit(agreed)[0]) == 1


def test_a_specific_naming_a_character_the_title_does_not_is_held():
    rows = [real_detail(str(n), s, "Funko Pop! Heroes Superman #7", "7", "Wonder Woman", "DC Comics")
            for n, s in enumerate("abc")]
    assert market.admit(rows) == ([], {"CHARACTER_SPECIFIC_NOT_IN_TITLE": 3})


# --- the cut-off ---------------------------------------------------------------------------------------

BEFORE = market.READER_CUTOFF - timedelta(minutes=1)


def test_observations_before_the_cut_off_never_admit():
    rows = [real_detail(str(n), s, "Funko Pop! Heroes Superman #7", "7", "Superman", "DC Comics", at=BEFORE)
            for n, s in enumerate("abc")]
    assert market.admit(rows) == ([], {"BEFORE_READER_CUTOFF": 3})
    no_time = [{**row, "observed_at": None} for row in rows]
    assert market.admit(no_time) == ([], {"BEFORE_READER_CUTOFF": 3})


def test_no_price_is_made_from_evidence_before_the_cut_off():
    rows = [listing(str(n), f"s{n}", "Funko Pop! Animation Naruto Uzumaki with Scroll #1963") for n in range(3)]
    early = market.estimate_figure_asking(product(), rows, observed_at=BEFORE, now=BEFORE)
    assert early["status"] == "BEFORE_READER_CUTOFF" and early["estimate_minor"] is None
    at = market.estimate_figure_asking(product(), rows, observed_at=market.READER_CUTOFF,
                                       now=market.READER_CUTOFF)
    assert at["status"] == "READY"


def test_a_price_observed_before_the_cut_off_is_never_shown(monkeypatch):
    on = SimpleNamespace(figure_market_display_enabled=True, figure_market_pictures_enabled=True)
    row = {**price_row("funko-pop:common"), "observed_at": BEFORE}

    class Careless(PriceConnection):  # a store that ignores the SQL filter: the code still refuses
        async def fetch(self, sql, ids, now, cutoff):
            assert "observed_at>=$3" in sql and cutoff == market.READER_CUTOFF
            return list(self.rows)

    monkeypatch.setattr(market, "_table_ready", False)
    assert run(market.attach_prices(Careless([row]), page(), on, now=NOW)) == page()


def test_products_admitted_before_the_cut_off_are_not_read():
    seen = {}

    class Connection:
        def transaction(self):
            class T:
                async def __aenter__(self):
                    return None

                async def __aexit__(self, *exc):
                    return False
            return T()

        async def execute(self, *args):
            return None

        async def fetchval(self, *args):
            return True

        async def fetch(self, sql, *args):
            seen["sql"], seen["args"] = sql, args
            return []

    async def admin(connection):
        return None

    import app.figure_market as module
    original = module.require_platform_admin
    module.require_platform_admin = admin
    try:
        assert run(market.Store(Connection(), "actor").products(["7"])) == []
    finally:
        module.require_platform_admin = original
    assert "admitted_at>=$2" in seen["sql"] and seen["args"] == (["7"], market.READER_CUTOFF)


# --- the sweep on real noise -----------------------------------------------------------------------------

def noise(number):
    return {"itemSummaries": [listing(str(1000 + n), f"seller{n}", title)
                              for n, (num, title, _) in enumerate(REAL) if num == number]}


def test_a_sweep_over_real_titles_admits_and_prices_nothing_and_logs_per_number_counts():
    searches = {identity.search_query(str(n)): noise(str(n)) for n in range(1, 10)}
    state, client = world(), FakeEbay(searches)
    kept = {}
    for number in map(str, range(1, 10)):  # one run per number: each run has its own 8-call cap
        report = sweep(state, client, numbers=[number])
        assert report["status"] == "COMPLETE" and report["admitted"] == 0 and report["priced"] == 0
        assert report["reader_version"] == identity.READER_VERSION
        assert report["query_template"] == identity.SEARCH_QUERY_TEMPLATE
        kept[number] = report["by_number"][number]["kept"]
    assert client.search_calls == [identity.search_query(str(n)) for n in range(1, 10)]
    assert client.search_calls[6] == "Funko Pop #7"
    # The first run kept 81 of these listings; reader v2 keeps 21, all stated with an explicit marker.
    assert kept == {"1": 1, "2": 2, "3": 0, "4": 0, "5": 4, "6": 1, "7": 8, "8": 2, "9": 3}
    assert state["products"] == {} and state["prices"] == {}
    assert all(product_id is None for product_id, _, _ in state["observations"])
    # Retry: the same listings again give the same result and admit nothing.
    again = sweep(state, client, numbers=["7"])
    assert again["by_number"]["7"]["kept"] == 8 and again["admitted"] == 0 and state["products"] == {}


def test_three_kept_listings_of_one_number_cost_item_details_but_still_admit_nothing():
    searches = {identity.search_query("7"): noise("7")}
    details = {}
    for row in noise("7")["itemSummaries"]:
        details[row["itemId"]] = {**row, "localizedAspects": [{"name": "Brand", "value": "Funko"}]}
    state, client = world(), FakeEbay(searches, details=details)
    report = sweep(state, client, numbers=["7"])
    assert report["admitted"] == 0 and state["products"] == {}
    assert report["held"].get("NO_CHARACTER_OR_FRANCHISE_SPECIFIC", 0) == len(client.detail_calls)


def test_a_provider_failure_mid_run_stores_nothing_for_that_number():
    searches = {identity.search_query("7"): noise("7")}
    client = FakeEbay(searches, fail_on=identity.search_query("8"))
    state = world()
    report = sweep(state, client, numbers=["7", "8"])
    assert report["status"] == "STOPPED" and report["stop_reason"] == "EBAY_PROVIDER_ERROR"
    assert report["box_numbers"] == ["7"] and "8" not in report["by_number"]
    assert state["products"] == {} and state["prices"] == {}


def test_a_partial_detail_failure_admits_nothing():
    title = "Funko Pop! Heroes Superman #7"
    aspects = {"Brand": "Funko", "Character": "Superman", "Franchise": "DC Comics"}
    summaries = [listing(str(n), f"s{n}", title) for n in range(3)]
    details = {row["itemId"]: {**row, "localizedAspects": [{"name": k, "value": v} for k, v in aspects.items()]}
               for row in summaries[:2]}  # the third detail call returns nothing usable
    state = world()
    report = sweep(state, FakeEbay({identity.search_query("7"): {"itemSummaries": summaries}}, details=details),
                   numbers=["7"])
    assert report["rejections"]["INVALID_DETAIL"] == 1 and report["admitted"] == 0 and state["products"] == {}
    # With all three details the same listings are admitted: the hold was the missing evidence.
    details[summaries[2]["itemId"]] = {**summaries[2], "localizedAspects": details[summaries[0]["itemId"]]["localizedAspects"]}
    report = sweep(world(), FakeEbay({identity.search_query("7"): {"itemSummaries": summaries}}, details=details),
                   numbers=["7"])
    assert report["admitted"] == 1


def test_switched_off_nothing_changes():
    off = SimpleNamespace(asking_no_cardmarket_feed_enabled=True, figure_market_enabled=False)
    assert not market.enabled(off)
    assert not market.display_enabled(SimpleNamespace(figure_market_display_enabled=False))
    connection = PriceConnection([price_row("funko-pop:common")])
    assert run(market.attach_prices(connection, page(), SimpleNamespace(figure_market_display_enabled=False))) == page()
    assert connection.reads == 0


def test_the_query_is_one_constant():
    assert identity.search_query("1963") == identity.SEARCH_QUERY_TEMPLATE.format(number="1963") == "Funko Pop #1963"
