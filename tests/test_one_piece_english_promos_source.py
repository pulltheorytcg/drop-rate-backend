"""English One Piece promotion cards from Bandai's English card list, for what Punk Records lacks (7 Dec 2026)."""
import asyncio
import json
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
    """here: provider ids already stored (as the card would save them), or {id: stored row}."""
    def __init__(self, punk=(), here=(), cards=()):
        self.punk = set(punk)
        rows = here if isinstance(here, dict) else {i: None for i in here}
        by_id = {c["provider_id"]: c for c in cards}
        self.here = {i: (row if row is not None else stored(by_id[i])) for i, row in rows.items()}

    async def fetch(self, sql, ids):
        if sql is promos.PUNK_SQL:
            return [{"provider_id": i} for i in ids if i in self.punk]
        return [dict(self.here[i], provider_id=i) for i in ids if i in self.here]


def stored(card, **changes):
    """The row save_reference_set would have written for this card."""
    row = {"set_id": "569901", "name": card["name"], "card_number": str(card["card_number"]), "finish": card.get("finish"),
           "rarity": card.get("rarity"), "image_url": card.get("image_url"), "source_url": card["source_url"],
           "evidence": json.dumps(card.get("evidence") or {})}
    row.update(changes)
    return row


def test_printings_punk_records_has_are_never_saved_twice():
    rec, cards = promos.promo_cards(FIXTURE)
    first, second = (c["provider_id"] for c in cards)
    result = asyncio.run(promos.plan(Connection(punk={first}), rec, cards))
    assert (result["read"], result["punk_records_has"], result["to_save"], result["new"]) == (2, 1, 1, 1)
    assert [c["provider_id"] for c in result["keep"]] == [second]
    again = asyncio.run(promos.plan(Connection(punk={first}, here={second}, cards=cards), rec, cards))
    assert (again["already_here"], again["new"]) == (1, 0)


def test_to_save_counts_only_rows_that_would_change():
    rec, cards = promos.promo_cards(FIXTURE)
    first, second = cards
    # Both stored exactly as the checklist would write them: nothing to save.
    same = asyncio.run(promos.plan(Connection(here={first["provider_id"]: stored(first),
                                                    second["provider_id"]: stored(second)}), rec, cards))
    assert same["to_save"] == 0 and same["unchanged"] == 2 and same["keep"] == []
    # A stored image_reference the save keeps by itself is not a change.
    kept_ref = stored(first, evidence=json.dumps({**(first.get("evidence") or {}), "image_reference": {"x": 1}}))
    assert asyncio.run(promos.plan(Connection(here={first["provider_id"]: kept_ref,
                                                    second["provider_id"]: stored(second)}), rec, cards))["to_save"] == 0
    # A real difference is saved.
    renamed = stored(first, name="Old name")
    one = asyncio.run(promos.plan(Connection(here={first["provider_id"]: renamed,
                                                   second["provider_id"]: stored(second)}), rec, cards))
    assert (one["to_save"], one["changed"]) == (1, 1) and [c["provider_id"] for c in one["keep"]] == [first["provider_id"]]


def test_a_stronger_reviewed_row_is_never_saved_over():
    rec, cards = promos.promo_cards(FIXTURE)
    first, second = cards
    reviewed = stored(first, image_url="https://en.onepiece-cardgame.com/images/reviewed.png",
                      evidence=json.dumps({"detail_level": "OFFICIAL_PICTURE_ONLY", "verification_basis": "reviewed"}))
    result = asyncio.run(promos.plan(Connection(here={first["provider_id"]: reviewed}), rec, cards))
    assert result["kept_stronger"] == 1 and first["provider_id"] not in [c["provider_id"] for c in result["keep"]]
    assert [c["provider_id"] for c in result["keep"]] == [second["provider_id"]] and result["new"] == 1


def test_apply_saves_only_what_the_plan_keeps(monkeypatch):
    source = (Path(__file__).resolve().parents[1] / "backend/app/one_piece_english_promos.py").read_text(encoding="utf-8")
    assert 'if before["keep"]:\n            await save_reference_set(connection, before["record"], before["keep"])' in source


def test_founder_only_and_apply_needs_its_own_confirm_word():
    assert any("require_platform_admin_request" in str(d.dependency) for d in promos.router.dependencies)
    with pytest.raises(ValidationError):
        promos.PromosApply(confirm="ADD_ONE_PIECE_JAPANESE")
    promos.PromosApply(confirm="ADD_ONE_PIECE_ENGLISH_PROMOS")
