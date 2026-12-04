"""Legacy catalogue cards linked to exactly one card-library printing (video review 4 Dec, item B)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import catalogue_library_links as links

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 4, 14, 0, tzinfo=timezone.utc)
SET = "BOOSTER PACK -500 YEARS IN THE FUTURE- [OP-07]"


def ref(provider_id, language="English", *, name="Basil Hawkins", set_name=SET, quotes=()):
    return {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": language,
            "provider_id": provider_id, "set_id": "569107", "name": name, "card_number": "OP07-029",
            "rarity": "SuperRare", "image_url": None, "source_url": "https://example.test/op07",
            "evidence": {}, "set_name": set_name, "quotes": list(quotes), "catalogue_quotes": []}


def product(pid, *, language="English", name="Basil Hawkins", blocked=False, game="One Piece"):
    return {"id": pid, "product_type": "CARD", "game": game, "name": name, "set_name": "500 Years in the Future",
            "card_number": "OP07-029", "rarity": "SR", "variant": "Foil", "language": language,
            "blocked": blocked, "profile_system_code": None}


def guide_quote():
    return {"source": "CARDMARKET_BULK_SINGLES", "reference_identity": {"name": "Basil Hawkins", "set_id": "569107",
            "card_number": "OP07-029", "set_name": SET}, "reference_printing_id": "OP07-029",
            "reference_rarity": "SuperRare", "price_gbp_minor": 15, "original_minor": 18,
            "observed_at": (NOW - timedelta(days=2)).isoformat(), "fx_rate_to_gbp": "0.8333",
            "original_currency": "EUR", "fx_source": "ECB_EURO_REFERENCE_RATES"}


REFS = [ref("OP07-029"), ref("OP07-029_p1"), ref("OP07-029_r1", set_name="PREMIUM BOOSTER -ONE PIECE CARD THE BEST vol.2- [PRB-02]")]


def plan(products, refs=REFS, linked=None):
    return links.plan_links(products, {p["id"]: refs for p in products}, linked or {}, now=NOW)


def test_a_legacy_row_links_to_exactly_its_base_printing_never_the_parallel():
    [entry] = plan([product("a")])
    assert entry["status"] == "EXACTLY_ONE"
    assert entry["target"]["provider_id"] == "OP07-029" and entry["target"]["language"] == "English"


def test_a_parallel_row_never_takes_the_base_printing():
    [entry] = plan([product("p", name="Basil Hawkins (Parallel)")])
    assert entry["status"] == "NONE" and entry["target"] is None


def test_a_row_without_a_language_is_listed_for_a_person():
    [entry] = plan([product("n", language=None)])
    assert entry["status"] == "LANGUAGE_UNKNOWN" and entry["target"] is None
    assert entry["matches_by_language"] == {"English": 1}


def test_two_rows_for_one_printing_are_duplicates_and_neither_is_linked():
    entries = plan([product("a"), product("b")])
    assert [e["status"] for e in entries] == ["DUPLICATE_OF_ANOTHER_ROW"] * 2
    assert entries[0]["duplicates"] == ["b"]


def test_a_printing_already_linked_elsewhere_is_not_linked_again():
    [entry] = plan([product("a")], linked={("Punk Records", "OP07-029", "English"): "other-row"})
    assert entry["status"] == "PRINTING_LINKED_TO_ANOTHER_ROW" and entry["linked_row"] == "other-row"
    [same] = plan([product("a")], linked={("Punk Records", "OP07-029", "English"): "a"})
    assert same["status"] == "EXACTLY_ONE"


def test_blocked_and_unsupported_rows_are_reported_not_linked():
    assert plan([product("x", blocked=True)])[0]["status"] == "BLOCKED_BY_REVIEW_MAPPING"
    assert plan([product("y", game="Sports Cards")])[0]["status"] == "GAME_NOT_SUPPORTED"


def test_price_is_reported_never_used_to_choose():
    priced = [ref("OP07-029", quotes=[guide_quote()]), ref("OP07-029_p1")]
    [with_guide] = plan([product("a")], refs=priced)
    [without] = plan([product("a")], refs=[ref("OP07-029"), ref("OP07-029_p1")])
    assert with_guide["target"] == without["target"]
    assert (with_guide["gains_current_value"], without["gains_current_value"]) == (True, False)


def test_summary_counts_per_game():
    entries = plan([product("a"), product("n", language=None), product("p", name="Basil Hawkins (Parallel)")])
    assert links.summarise(entries) == {"One Piece": {"EXACTLY_ONE": 1, "LANGUAGE_UNKNOWN": 1, "NONE": 1}}


def test_apply_needs_the_confirm_word_and_named_bounded_rows():
    with pytest.raises(ValidationError):
        links.LinkApply(confirm="YES", catalogue_ids=["00000000-0000-4000-8000-000000000001"])
    with pytest.raises(ValidationError):
        links.LinkApply(confirm="LINK_LIBRARY_PRINTINGS", catalogue_ids=[])
    with pytest.raises(ValidationError):
        links.LinkApply(confirm="LINK_LIBRARY_PRINTINGS", catalogue_ids=["00000000-0000-4000-8000-000000000001"] * 51)


def test_apply_inserts_only_verified_deterministic_links_and_deletes_nothing():
    source = (ROOT / "backend/app/catalogue_library_links.py").read_text(encoding="utf8")
    assert "'VERIFIED','DETERMINISTIC_EXACT',1" in source and "on conflict" in source
    assert "delete from" not in source.lower() and "update tcg." not in source.lower()
    assert 'if entry["status"] != "EXACTLY_ONE":' in source
    from app.access_control import require_platform_admin_request
    assert any(dep.dependency is require_platform_admin_request for dep in links.router.dependencies)
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf8")
    assert "app.include_router(catalogue_library_links_router)" in main
