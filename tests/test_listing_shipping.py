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

    async def fetchval(self, sql, *args):
        assert "from tcg.shopify_shipping_profiles" in sql and "active" in sql
        assert args[0] == OWNER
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
    ({"product_type": "COMIC", "game": "Comics"}, "COMIC_BOOK", "postage for comics"),
    ({"product_type": "COMIC", "game": "Manga"}, "MANGA_BOOK", "postage for manga"),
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
