"""Which items need a postage profile before they may be listed (3 Dec 2026)."""

from uuid import uuid4

import pytest

from app import listing_shipping as ls
from app import quick_sell
from app.shopify_completeness import shipping_profile_key

OWNER = uuid4()


class Connection:
    def __init__(self, profiles=()):
        self.profiles = set(profiles)
        self.asked = []
        self.inactive = set()

    async def fetchval(self, sql, *args):
        assert "from tcg.shopify_shipping_profiles" in sql and "active" in sql
        assert args[0] == OWNER
        if "not active" in sql:
            return args[1] in self.inactive
        self.asked.append(args[1])
        return args[1] in self.profiles


@pytest.mark.asyncio
@pytest.mark.parametrize("item", [
    {"product_type": "CARD"},
    {"product_type": "CARD", "grading_company": "PSA", "grade": "10"},
])
async def test_cards_never_block_because_drop_rate_supplies_their_default(item):
    connection = Connection()
    assert await ls.missing_shipping_profile(connection, OWNER, item) is None
    assert connection.asked == []


def test_card_default_keys_match_the_one_tap_defaults():
    assert ls.DEFAULT_PROFILE_KEYS == set(quick_sell.DEFAULT_SHIPPING_PROFILES)


@pytest.mark.asyncio
@pytest.mark.parametrize("item, key, words", [
    ({"product_type": "COMIC", "game": "Comics"}, "COMIC_BOOK", "postage for comics on Shopify yet"),
    ({"product_type": "COMIC", "game": "Manga"}, "MANGA_BOOK", "postage for manga on Shopify yet"),
    ({"product_type": "COMIC", "game": "Comics", "grading_company": "CGC", "grade": "9.8"},
     "GRADED_COMIC", "postage for graded comics on Shopify yet"),
    ({"product_type": "COMIC", "game": "Manga", "grading_company": "CGC", "grade": "9.6"},
     "GRADED_COMIC", "postage for graded comics on Shopify yet"),
    ({"product_type": "FIGURE", "figure_details": {"manufacturer": "funko", "product_line": "POP! Movies"}},
     "FUNKO_POP_BOX", "postage for Funko Pops on Shopify yet"),
    ({"product_type": "SEALED", "catalogue_id": uuid4()}, None, "sealed product"),
    ({"product_type": "COLLECTION", "catalogue_id": uuid4()}, None, "sealed product"),
])
async def test_books_and_sealed_need_their_own_profile(item, key, words):
    key = key or shipping_profile_key(item)
    missing = await ls.missing_shipping_profile(Connection({"RAW_CARD", "GRADED_CARD"}), OWNER, item)
    assert missing is not None and missing[0] == key and words in missing[1]
    assert "still saved" in missing[1]
    assert await ls.missing_shipping_profile(Connection({key}), OWNER, item) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("item, key", [
    ({"product_type": "FIGURE"}, "UNSUPPORTED_FIGURE"),
    ({"product_type": "SEALED", "catalogue_id": "not-a-uuid"}, "UNSUPPORTED_SEALED_PRODUCT_ID"),
    ({"product_type": None}, "UNSUPPORTED_PRODUCT"),
])
async def test_types_with_no_possible_profile_are_refused_without_a_lookup(item, key):
    connection = Connection({key})  # even a stray row with that key does not count
    missing = await ls.missing_shipping_profile(connection, OWNER, item)
    assert missing is not None and missing[0] == key and connection.asked == []


@pytest.mark.asyncio
async def test_a_profile_for_another_book_type_does_not_count():
    connection = Connection({"COMIC_BOOK"})
    missing = await ls.missing_shipping_profile(connection, OWNER, {"product_type": "COMIC", "game": "manga"})
    assert missing[0] == "MANGA_BOOK" and connection.asked == ["MANGA_BOOK"]


# 4 Dec 2026: Drop Rate's packaging standards (postage_profiles.py).

from app import postage_profiles as pp  # noqa: E402
from app import shopify_pipeline  # noqa: E402

SPORTS = {"product_type": "CARD", "game": "Sports Cards",
          "sports_card": {"system_code": "SPORTS_CARDS", "sport": "Football", "parallel": "Base"}}
TCG = {"product_type": "CARD", "game": "One Piece"}
FORMS = [{}, {"condition": "Near Mint", "protection": "toploader"}, {"grading_company": "PSA", "grade": "10"}]


def test_trading_card_postage_is_exactly_what_it_was():
    assert {key: {name: quick_sell.DEFAULT_SHIPPING_PROFILES[key][name]
                  for name in ("label", "weight", "length", "width", "height", "empty")}
            for key in quick_sell.DEFAULT_SHIPPING_PROFILES} == {
        "RAW_CARD": {"label": "Raw card - Royal Mail Tracked 48 Large Letter",
                     "weight": "40.000", "length": "110.00", "width": "145.00", "height": "21.00", "empty": "27.000"},
        "GRADED_CARD": {"label": "Graded slab - Royal Mail Tracked 48 Large Letter",
                        "weight": "120.000", "length": "116.00", "width": "164.00", "height": "25.00", "empty": "33.000"},
    }
    assert quick_sell.DEFAULT_SHIPPING_PROFILES is pp.DEFAULT_SHIPPING_PROFILES


@pytest.mark.asyncio
@pytest.mark.parametrize("graded, key", [(False, "RAW_CARD"), (True, "GRADED_CARD")])
async def test_the_card_default_writes_the_same_row_as_before(monkeypatch, graded, key):
    monkeypatch.delenv(pp.SHOPIFY_READY_ENV, raising=False)  # cards never wait for the switch
    written = []

    class Writer:
        async def fetchval(self, sql, *args):
            return False

        async def execute(self, sql, *args):
            written.append((" ".join(sql.split()), args))

    user = uuid4()
    await quick_sell.ensure_default_shipping_profile(Writer(), OWNER, user, graded=graded)
    ((sql, args),) = written
    spec = pp.PACKAGING_STANDARDS[key]
    assert "'GRAMS',true" in sql and "'Royal Mail'" in sql and "on conflict do nothing" in sql
    assert args == (OWNER, key, spec["label"], spec["weight"], user, spec["length"], spec["width"],
                    spec["height"], spec["empty"],
                    "Default copied from Drop Rate's approved packaging standard by one-tap selling.",
                    "Tracked 48")


@pytest.mark.asyncio
@pytest.mark.parametrize("form", FORMS)
async def test_a_sports_card_gets_the_same_postage_as_a_trading_card(form):
    sports, tcg = {**SPORTS, **form}, {**TCG, **form}
    key = shipping_profile_key(tcg)
    assert shipping_profile_key(sports) == key and key in ls.DEFAULT_PROFILE_KEYS
    assert pp.seller_postage(shipping_profile_key(sports)) == pp.seller_postage(key)
    assert pp.seller_postage(key)["ready"] is True
    connection = Connection()
    assert await ls.missing_shipping_profile(connection, OWNER, sports) is None and connection.asked == []
    # One-tap selling treats it as any other card.
    assert quick_sell._graded(sports) == quick_sell._graded(tcg)
    assert (quick_sell.sell_blockers({**sports, "language": "English"}, condition="Near Mint", price_minor=500)
            == quick_sell.sell_blockers({**tcg, "language": "English"}, condition="Near Mint", price_minor=500))


@pytest.mark.parametrize("item, key", [
    ({"product_type": "COMIC", "game": "Marvel Comics"}, "COMIC_BOOK"),
    ({"product_type": "COMIC", "game": "manga"}, "MANGA_BOOK"),
    ({"product_type": "COMIC", "game": "Comics", "grading_company": "CBCS", "grade": "9.4"}, "GRADED_COMIC"),
    ({"product_type": "COMIC", "game": "Comics", "grading_company": "CGC"}, "COMIC_BOOK"),  # no grade: not a slab
    ({"product_type": "FIGURE", "figure_details": {"manufacturer": "Funko", "product_line": "Pop!"}}, "FUNKO_POP_BOX"),
    ({"product_type": "FIGURE", "figure_details": '{"manufacturer":"Funko","product_line":"Pop! Games"}'}, "FUNKO_POP_BOX"),
    ({"product_type": "FIGURE", "figure_details": {"manufacturer": "Funko", "product_line": "Pop! Super"}}, "UNSUPPORTED_FIGURE"),
    ({"product_type": "FIGURE"}, "UNSUPPORTED_FIGURE"),
])
def test_each_kind_resolves_to_its_profile(item, key):
    assert shipping_profile_key(item) == key
    if not key.startswith("UNSUPPORTED_"):
        assert key in pp.PACKAGING_STANDARDS and shopify_pipeline._supported_shipping_profile_key(key)


def test_every_standard_is_complete_and_fits_its_royal_mail_format():
    limits = {"Large Letter": (353, 250, 25, 1000), "Small Parcel": (450, 350, 160, 2000)}
    for key, spec in pp.PACKAGING_STANDARDS.items():
        longest, middle, shortest = sorted((float(spec[name]) for name in ("length", "width", "height")), reverse=True)
        max_long, max_mid, max_short, max_weight = limits[spec["format"]]
        assert longest <= max_long and middle <= max_mid and shortest <= max_short, key
        assert float(spec["empty"]) < float(spec["weight"]) <= max_weight, key
        assert spec["format"] in spec["label"] and spec["service"] in spec["label"], key
        assert len(spec["packaging"]) > 30 and key not in spec["packaging"], key
        assert len(spec["label"]) <= 120


def test_only_named_gated_kinds_are_offered(monkeypatch):
    monkeypatch.delenv(pp.SHOPIFY_READY_ENV, raising=False)
    assert pp.shopify_ready_keys() == frozenset()
    assert pp.standard_offered("RAW_CARD") and not pp.standard_offered("COMIC_BOOK")
    assert pp.seller_postage("COMIC_BOOK")["ready"] is False and pp.seller_postage("SEALED_X") is None
    monkeypatch.setenv(pp.SHOPIFY_READY_ENV, " comic_book ,RAW_CARD,SEALED_ABC,nonsense,;drop")
    assert pp.shopify_ready_keys() == {"COMIC_BOOK"}
    assert pp.standard_offered("COMIC_BOOK") and not pp.standard_offered("MANGA_BOOK")


@pytest.mark.asyncio
async def test_a_standard_that_is_not_offered_is_never_written(monkeypatch):
    monkeypatch.delenv(pp.SHOPIFY_READY_ENV, raising=False)

    class Untouched:
        async def fetchval(self, *args):
            raise AssertionError("no lookup")

        async def execute(self, *args):
            raise AssertionError("no write")

    assert await pp.ensure_standard_profile(Untouched(), OWNER, uuid4(), "COMIC_BOOK") is False
    assert await pp.ensure_standard_profile(Untouched(), OWNER, uuid4(), "SEALED_ABC") is False


@pytest.mark.asyncio
async def test_ready_kind_passes_and_a_switched_off_profile_refuses(monkeypatch):
    monkeypatch.setenv(pp.SHOPIFY_READY_ENV, "MANGA_BOOK")
    manga = {"product_type": "COMIC", "game": "Manga"}
    assert await ls.missing_shipping_profile(Connection(), OWNER, manga) is None
    connection = Connection()
    connection.inactive.add("MANGA_BOOK")
    missing = await ls.missing_shipping_profile(connection, OWNER, manga)
    assert missing[0] == "MANGA_BOOK" and "switched off" in missing[1]
    # A sealed product has no standard, whatever the switch says.
    monkeypatch.setenv(pp.SHOPIFY_READY_ENV, "SEALED_" + "A" * 32)
    sealed = {"product_type": "SEALED", "catalogue_id": "a" * 32}
    assert (await ls.missing_shipping_profile(Connection(), OWNER, sealed))[0] == "SEALED_" + "A" * 32
