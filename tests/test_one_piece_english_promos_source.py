"""English One Piece promotion cards from Bandai's English card list, for what Punk Records lacks (7 Dec 2026)."""
import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import one_piece_english_promos as promos
from app.reference_feeds import ReferenceFeedError

FIXTURE = (Path(__file__).parent / "fixtures/one_piece_op17_zoro.html").read_text()


def test_the_promotion_page_is_read_with_the_booster_checks_as_english_bandai_official():
    rec, cards = promos.promo_cards(FIXTURE)
    assert (rec["provider"], rec["language"], rec["set_id"], rec["declared_card_count"]) == (
        "Bandai Official", "English", "569901", 2)
    assert rec["source_url"] == "https://en.onepiece-cardgame.com/cardlist/?series=569901"
    assert len(cards) == 2 and all(c["image_url"].startswith("https://en.onepiece-cardgame.com/") for c in cards)


@pytest.mark.parametrize("label", ["3 results", "Results", "2 cards"])
def test_a_count_that_is_missing_or_wrong_is_refused(label):
    with pytest.raises(ReferenceFeedError):
        promos.promo_cards(FIXTURE.replace("2 results", label))


class Connection:
    def __init__(self, punk=(), here=()):
        self.punk, self.here = set(punk), set(here)

    async def fetch(self, sql, ids):
        held = self.punk if sql is promos.PUNK_SQL else self.here
        return [{"provider_id": i} for i in ids if i in held]


def test_printings_punk_records_has_are_never_saved_twice():
    rec, cards = promos.promo_cards(FIXTURE)
    first, second = (c["provider_id"] for c in cards)
    result = asyncio.run(promos.plan(Connection(punk={first}), rec, cards))
    assert (result["read"], result["punk_records_has"], result["to_save"], result["new"]) == (2, 1, 1, 1)
    assert [c["provider_id"] for c in result["keep"]] == [second]
    again = asyncio.run(promos.plan(Connection(punk={first}, here={second}), rec, cards))
    assert (again["already_here"], again["new"]) == (1, 0)


def test_founder_only_and_apply_needs_its_own_confirm_word():
    assert any("require_platform_admin_request" in str(d.dependency) for d in promos.router.dependencies)
    with pytest.raises(ValidationError):
        promos.PromosApply(confirm="ADD_ONE_PIECE_JAPANESE")
    promos.PromosApply(confirm="ADD_ONE_PIECE_ENGLISH_PROMOS")
