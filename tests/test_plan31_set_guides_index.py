"""Plan 31: set guides, price marks and the monthly UK price index (made-up numbers only)."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import card_pages as cp
from app import price_index as pi
from app import price_marks as pm
from app import set_guides as sg

NOW = datetime(2026, 12, 20, 3, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261214001000_card_price_marks.sql"


def _card(number, price=None, *, rarity="Common", stock=(), source="CARDMARKET", sellers=None, name=None):
    card = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
            "provider_id": number, "set_id": "1", "name": name or f"Card {number}", "name_en": name or f"Card {number}",
            "card_number": number, "number": number, "rarity": rarity,
            "set_name": "BOOSTER PACK -TEST SET- [OP-99]", "set_name_en": "BOOSTER PACK -TEST SET- [OP-99]",
            "release_date": date(2026, 3, 7), "stock": list(stock)}
    card["key"] = "|".join((card["provider"], card["system_code"], "English", number))
    card["price"] = ({"market_value_minor": price, "source": source, "seller_count": sellers,
                      "label": "Cardmarket"} if price else None)
    return card


def _set(cards):
    return {"system_code": "ONE_PIECE_CARD_GAME", "language": "English", "name_en": cards[0]["set_name_en"],
            "release_date": date(2026, 3, 7), "cards": cards}


CARDS = [
    _card("OP99-001", 120), _card("OP99-002", 80), _card("OP99-003", 2500, rarity="SecretRare", source="EBAY_ASKING",
                                                          sellers=4, stock=["gid://shopify/Product/7"]),
    _card("OP99-004", None), _card("OP99-005", 300, rarity="Rare"), _card("OP99-006", 1200, rarity="SuperRare"),
]


def test_guide_is_plain_facts_from_our_data() -> None:
    handles = {c["key"]: cp.card_handle(c) for c in CARDS if c["price"]}
    guide = sg.build_guide(_set(CARDS), CARDS, handles=handles, now=NOW)
    text = " ".join(guide["paragraphs"])
    assert "Test Set (OP-99) is an English One Piece Card Game set, released 7 March 2026" in text
    assert "6 printings from it, 5 with a current UK price" in text
    assert "The middle price is £3.00" in text  # 80, 120, 300, 1200, 2500
    assert "about £42.00" in text and "2 cards are worth £10 or more" in text
    assert "Card OP99-003 OP99-003 at £25.00" in text
    assert "1 of the prices is the middle of UK eBay asking prices" in text and "4 are the Cardmarket guide" in text
    assert "We have 1 card from this set in stock." in text
    assert [row["n"] for row in guide["cheapest"]] == ["OP99-002", "OP99-001", "OP99-005", "OP99-006", "OP99-003"]
    assert guide["cheapest"][0]["p"] == 0.8 and guide["cheapest"][0]["h"] == "card-op99-002-op99-002-english"
    assert guide["rarities"][0] == {"r": "Secret Rare", "n": 1, "priced": 1, "avg": 25.0}
    assert guide["risers"] == [] and guide["fallers"] == [] and guide["has_week"] is False
    assert "7 days" not in text  # no movers sentence before a week of marks exists


def test_guide_without_any_price_says_so() -> None:
    cards = [_card("OP99-010")]
    guide = sg.build_guide(_set(cards), cards, handles={}, now=NOW)
    assert "We don't have enough UK price evidence for any card in this set yet." in guide["paragraphs"]
    assert guide["cheapest"] == [] and guide["total"] is None and guide["rarities"] == []


def test_movers_need_five_percent_and_25p() -> None:
    before = {CARDS[0]["key"]: 100,   # 100 -> 120: +20%, but only 20p: not a move
              CARDS[2]["key"]: 2000,  # 2000 -> 2500: +25%
              CARDS[5]["key"]: 1500,  # 1500 -> 1200: -20%
              CARDS[4]["key"]: 290}   # 290 -> 300: +3%
    risers, fallers = sg.movers(CARDS, before, {})
    assert [(m["n"], m["pct"], m["from"]) for m in risers] == [("OP99-003", 25.0, 20.0)]
    assert [(m["n"], m["pct"]) for m in fallers] == [("OP99-006", -20.0)]
    guide = sg.build_guide(_set(CARDS), CARDS, handles={}, before=before, has_week=True, now=NOW)
    assert "Over the last 7 days 1 card rose and 1 fell by 5% or more." in guide["paragraphs"]


def test_guide_date_alone_never_forces_a_rewrite() -> None:
    fields = cp.set_fields(_set(CARDS), CARDS, {}, now=NOW)
    one = sg.with_guide(fields, sg.build_guide(_set(CARDS), CARDS, handles={}, now=NOW), now=NOW)
    later = NOW + timedelta(days=1)
    two = sg.with_guide(cp.set_fields(_set(CARDS), CARDS, {}, now=later),
                        sg.build_guide(_set(CARDS), CARDS, handles={}, now=later), now=later)
    assert one["data_digest"] == two["data_digest"]
    assert json.loads(one["guide"])["updated"] == "2026-12-20"
    changed = [dict(c) for c in CARDS]
    changed[0] = _card("OP99-001", 150)
    three = sg.with_guide(cp.set_fields(_set(changed), changed, {}, now=NOW),
                          sg.build_guide(_set(changed), changed, handles={}, now=NOW), now=NOW)
    assert three["data_digest"] != one["data_digest"]


def test_marks_carry_price_and_names() -> None:
    marks = pm.marks_from_cards(CARDS[2:4], {CARDS[2]["key"]: "h3"}, {CARDS[2]["key"]: "Card OP99-003 English"},
                                {CARDS[2]["key"]: "Test Set (OP-99)"})
    assert marks[0]["price_minor"] == 2500 and marks[0]["sellers"] == 4 and marks[0]["source"] == "EBAY_ASKING"
    assert marks[0]["card_handle"] == "h3" and marks[0]["set_name"] == "Test Set (OP-99)"
    assert marks[1]["price_minor"] is None and marks[1]["card_handle"] == ""


def test_week_ago_only_counts_marks_at_least_seven_days_old() -> None:
    today = date(2026, 12, 20)
    rows = [{"card_key": "a", "start_minor": 100, "start_on": date(2026, 12, 13)},
            {"card_key": "b", "start_minor": 100, "start_on": date(2026, 12, 15)},
            {"card_key": "c", "start_minor": None, "start_on": None}]
    assert pm.week_ago(rows, today) == {"a": 100}


# --- Monthly index -------------------------------------------------------------

def test_month_addresses_and_titles() -> None:
    first = date(2026, 12, 1)
    assert pi.handle("ONE_PIECE_CARD_GAME", first) == "one-piece-uk-price-index-december-2026"
    assert pi.title("ONE_PIECE_CARD_GAME", first) == "One Piece UK price index, December 2026"
    assert pi.handle("POKEMON_TCG", date(2027, 1, 1)) == "pokemon-uk-price-index-january-2027"
    assert pi.months(date(2026, 12, 13), date(2027, 2, 1)) == [date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1)]
    assert pi.month_end(date(2027, 2, 1)) == date(2027, 2, 28)


def _row(i, start, end, start_on=date(2026, 12, 13), set_name="Test Set (OP-99)"):
    return {"card_key": f"k{i}", "card_title": f"Card {i} English", "set_name": set_name, "card_handle": f"card-{i}",
            "start_minor": start, "start_on": start_on if start else None, "end_minor": end, "end_on": date(2026, 12, 31)}


def test_month_in_progress_is_hidden_from_search_until_it_has_enough() -> None:
    rows = [_row(1, 1000, 1500), _row(2, 1000, 700), _row(3, 500, 510), _row(4, None, 300)]
    fields = pi.build_month("ONE_PIECE_CARD_GAME", date(2026, 12, 1), rows, today=date(2026, 12, 15))
    summary = json.loads(fields["summary"])
    assert summary["tracked"] == 3 and summary["up"] == 1 and summary["down"] == 1 and summary["new"] == 1
    assert summary["basket_pct"] == 8.4  # 2500 -> 2710
    assert fields["status"] == "in progress" and fields["noindex"] == "true"
    assert "compares the UK price of 3 One Piece cards on 13 Dec 2026 with 15 Dec 2026" in fields["intro"]
    assert "rose 8.4%" in fields["intro"] and "fixed on 1 Jan 2027" in fields["intro"]
    assert "Our price records start on 13 Dec 2026" in fields["intro"]
    risers = json.loads(fields["risers"])
    assert risers == [{"t": "Card 1 English", "s": "Test Set (OP-99)", "h": "card-1", "from": 10.0, "to": 15.0,
                       "pct": 50.0}]
    assert json.loads(fields["fallers"])[0]["pct"] == -30.0
    assert json.loads(fields["set_averages"]) == [{"s": "Test Set (OP-99)", "n": 3, "from": 8.33, "to": 9.03,
                                                   "pct": 8.4, "covered": True}]


def test_finished_month_is_final_searchable_and_linked() -> None:
    rows = [_row(i, 1000, 1000 + i * 10) for i in range(1, 25)]
    fields = pi.build_month("ONE_PIECE_CARD_GAME", date(2026, 12, 1), rows, today=date(2027, 1, 1),
                            previous="", following="one-piece-uk-price-index-january-2027")
    assert fields["status"] == "final" and fields["noindex"] == "false"
    assert fields["period_end"] == "2026-12-31" and fields["next_handle"] == "one-piece-uk-price-index-january-2027"
    assert "still running" not in fields["intro"]
    assert len(fields["seo_title"]) <= 70


def test_month_with_no_comparison_explains_itself() -> None:
    fields = pi.build_month("ONE_PIECE_CARD_GAME", date(2026, 12, 1), [_row(1, None, 500)], today=date(2026, 12, 13))
    assert "first comparison appears here once we have a week of prices" in fields["intro"]
    assert fields["noindex"] == "true" and json.loads(fields["risers"]) == []


class FakeClient:
    def __init__(self):
        self.writes = []

    async def graphql(self, *, query, variables=None):
        if "metaobjects(type" in query:
            return {"metaobjects": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
        meta = variables["metaobject"]
        self.writes.append((variables["handle"]["handle"], {f["key"]: f["value"] for f in meta["fields"]}))
        return {"metaobjectUpsert": {"metaobject": {"id": f"gid://shopify/Metaobject/{len(self.writes)}",
                                                    "fields": meta["fields"]}, "userErrors": []}}


@pytest.mark.asyncio
async def test_index_pass_writes_every_month_with_links(monkeypatch) -> None:
    async def ranges(pool, actor):
        return {"ONE_PIECE_CARD_GAME": (date(2026, 12, 13), date(2027, 1, 3))}

    async def between(pool, actor, system, start, end):
        return [_row(1, 1000, 1200)]

    monkeypatch.setattr(pm, "ranges", ranges)
    monkeypatch.setattr(pm, "between", between)
    client, counts = FakeClient(), {}
    now = datetime(2027, 1, 3, 3, 0, tzinfo=timezone.utc)
    await pi.run_pass(None, client, None, now=now, counts=counts)
    handles = [h for h, _ in client.writes]
    assert handles == ["one-piece-uk-price-index-december-2026", "one-piece-uk-price-index-january-2027"]
    assert client.writes[0][1]["next_handle"] == "one-piece-uk-price-index-january-2027"
    assert client.writes[0][1]["status"] == "final"
    assert client.writes[1][1]["previous_handle"] == "one-piece-uk-price-index-december-2026"
    assert counts["index_written"] == 2 and counts["index_errors"] == 0


def test_migration_keeps_the_table_private_and_only_records_changes() -> None:
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "revoke all on tcg.card_price_marks from public, anon, authenticated, service_role, tcg_api" in sql
    assert "force row level security" in sql
    assert "p.price_minor is distinct from i.price_minor" in sql
    for name in ("record_card_price_marks(jsonb, date)", "card_price_marks_between(text, date, date)",
                 "card_price_mark_range()"):
        assert f"grant execute on function tcg_private.{name} to tcg_api" in sql
    assert "delete" not in sql.lower().replace("deleted", "")


def test_first_day_says_records_start_instead_of_unchanged() -> None:
    rows = [_row(i, 1000, 1000, start_on=date(2026, 12, 13)) for i in range(1, 30)]
    fields = pi.build_month("ONE_PIECE_CARD_GAME", date(2026, 12, 1), rows, today=date(2026, 12, 13))
    assert "start on 13 Dec 2026, with 29 cards priced" in fields["intro"]
    assert "unchanged" not in fields["intro"] and "compares" not in fields["intro"]
    assert json.loads(fields["set_averages"]) == [] and json.loads(fields["summary"])["tracked"] == 0
    assert fields["noindex"] == "true"


def test_price_basis_sentence_reads_naturally() -> None:
    cm = [_card("OP99-001", 120), _card("OP99-002", 80)]
    text = " ".join(sg.build_guide(_set(cm), cm, handles={}, now=NOW)["paragraphs"])
    assert "All 2 prices are the Cardmarket guide in pounds; no card has three or more UK eBay sellers yet." in text
    eb = [_card("OP99-001", 120, source="EBAY_ASKING", sellers=3), _card("OP99-002", 80, source="EBAY_ASKING", sellers=4)]
    text = " ".join(sg.build_guide(_set(eb), eb, handles={}, now=NOW)["paragraphs"])
    assert "All 2 prices are the middle of UK eBay asking prices" in text and "0 of" not in text


def test_guide_labels_figures_when_rarer_cards_have_no_price() -> None:
    cards = [_card(f"OP99-0{i:02d}", 10) for i in range(10)] + [_card(f"OP99-1{i:02d}", None, rarity="SuperRare")
                                                               for i in range(5)]
    cover = sg.coverage(cards)
    assert cover == {"cards": 15, "priced": 10, "rare": 5, "rare_priced": 0, "covered": False, "pct": 67}
    guide = sg.build_guide(_set(cards), cards, handles={}, now=NOW)
    text = " ".join(guide["paragraphs"])
    assert "Among the cards with a price (10 of 15, 67% of the set)" in text
    assert "5 of the set's 5 rarer cards have no UK price yet" in text and guide["covered"] is False
    full = sg.build_guide(_set(CARDS), CARDS, handles={}, now=NOW)  # its rarer cards are priced
    assert full["covered"] is True and "The middle price is" in " ".join(full["paragraphs"])


def test_index_labels_set_average_that_misses_rarer_cards() -> None:
    rows = [_row(i, 100, 100, start_on=date(2026, 12, 1)) for i in range(1, 5)]
    cover = {"Test Set (OP-99)": {"cards": 20, "covered": False, "rare": 6, "rare_priced": 2}}
    fields = pi.build_month("ONE_PIECE_CARD_GAME", date(2026, 12, 1), rows, today=date(2026, 12, 20), coverage=cover)
    row = json.loads(fields["set_averages"])[0]
    assert row["s"] == "Test Set (OP-99) · average of the 4 cards with a price (of 20; 4 of 6 rarer cards unpriced)"
    assert row["covered"] is False
    plain = json.loads(pi.build_month("ONE_PIECE_CARD_GAME", date(2026, 12, 1), rows,
                                      today=date(2026, 12, 20))["set_averages"])[0]
    assert plain["s"] == "Test Set (OP-99)" and plain["covered"] is True


def test_counts_agree_with_their_verbs() -> None:
    cards = [_card(f"OP99-0{i:02d}", 10) for i in range(10)] + [_card("OP99-100", None, rarity="SuperRare")] + \
            [_card(f"OP99-1{i:02d}", 50, rarity="SuperRare") for i in range(1, 3)]
    cover = sg.coverage(cards)
    assert cover["covered"] is False  # 2 of 3 rarer cards priced
    text = " ".join(sg.build_guide(_set(cards), cards, handles={}, now=NOW)["paragraphs"])
    assert "1 of the set's 3 rarer cards has no UK price yet" in text
    mixed = [_card("OP99-001", 100, source="EBAY_ASKING", sellers=3), _card("OP99-002", 80)]
    text = " ".join(sg.build_guide(_set(mixed), mixed, handles={}, now=NOW)["paragraphs"])
    assert "1 of the prices is the middle of UK eBay asking prices from three or more sellers; 1 is the Cardmarket" in text
