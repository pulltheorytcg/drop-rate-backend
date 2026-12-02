"""The owner's sharing rule for the daily eBay allowance: pure arithmetic."""
from datetime import datetime, timedelta, timezone

import pytest

from app import ebay_budget as budget
from app.ebay_budget import (
    ASKED_FOR, NO_CARDMARKET, ONE_PIECE_DRAGON_BALL, OTHER_CARD_GAMES, POKEMON, STOCK,
)

DAY = datetime(2026, 12, 2, tzinfo=timezone.utc)
MAX = 4490
PLENTY = 1000


def at(hour, minute=0):
    return DAY.replace(hour=hour, minute=minute)


def due(**counts):
    names = {"stock": STOCK, "asked": ASKED_FOR, "none": NO_CARDMARKET, "pokemon": POKEMON,
             "bandai": ONE_PIECE_DRAGON_BALL, "other": OTHER_CARD_GAMES}
    return {names[name]: count for name, count in counts.items()}


ALL_DUE = due(stock=0, asked=0, none=PLENTY, pokemon=PLENTY, bandai=PLENTY, other=PLENTY)


def test_the_claims_are_the_owners_rule_in_the_owners_order():
    assert [claim.name for claim in budget.CLAIMS] == [
        STOCK, ASKED_FOR, NO_CARDMARKET, POKEMON, ONE_PIECE_DRAGON_BALL, OTHER_CARD_GAMES]
    assert {claim.name: claim.share_bp for claim in budget.CLAIMS} == {
        STOCK: None, ASKED_FOR: None, NO_CARDMARKET: 1500, POKEMON: 3000,
        ONE_PIECE_DRAGON_BALL: 1500, OTHER_CARD_GAMES: 1500}
    assert budget.SLOTS_PER_RUN == 25
    assert (budget.ASKED_FOR_HOLD_BACK, budget.HOLD_BACK_UNTIL_HOUR) == (900, 20)
    assert budget.LEFTOVER_CLAIM == POKEMON
    assert budget.claim_of("POKEMON_TCG") == POKEMON
    assert {budget.claim_of(code) for code in ("ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_MASTERS",
                                               "DRAGON_BALL_SUPER_FUSION_WORLD")} == {ONE_PIECE_DRAGON_BALL}
    assert {budget.claim_of(code) for code in ("MAGIC_THE_GATHERING", "YUGIOH", "DISNEY_LORCANA",
                                               "RIFTBOUND")} == {OTHER_CARD_GAMES}
    assert {budget.claim_of(code) for code in ("NARUTO_KAYOU", "NARUTO_BANDAI_LEGACY", "SPORTS_CARDS",
                                               "FIGURES")} == {NO_CARDMARKET}
    assert budget.claim_of("UNKNOWN_LINE") is None
    systems = [system for claim in budget.CLAIMS for system in claim.systems]
    assert len(systems) == len(set(systems)), "a line belongs to one claim only"


# A full run: plenty of calls and a low cost per card, so all 25 slots are open.
FULL = dict(used_today=0, now=at(0), max_daily=100_000, calls_per_slot=1)


@pytest.mark.parametrize("case,counts,expected", [
    # 15/30/15/15 of 25 slots is 3.75/7.5/3.75/3.75; the first run of the day
    # rounds each down and rule 7 gives the rest to Pokemon.
    ("all rotation claims due", ALL_DUE,
     {NO_CARDMARKET: 3, POKEMON: 16, ONE_PIECE_DRAGON_BALL: 3, OTHER_CARD_GAMES: 3}),
    ("only today's four games", due(pokemon=PLENTY, bandai=PLENTY),
     {POKEMON: 22, ONE_PIECE_DRAGON_BALL: 3}),
    # Pokemon's 7 pass down to the next claim; the unshared 9 would be
    # Pokemon's too, so they go to the first claim that still has cards.
    ("an empty claim passes its slots down in order", due(none=PLENTY, bandai=PLENTY, other=PLENTY),
     {NO_CARDMARKET: 12, ONE_PIECE_DRAGON_BALL: 10, OTHER_CARD_GAMES: 3}),
    ("a short claim passes only what it cannot use", due(none=1, pokemon=PLENTY, bandai=PLENTY, other=PLENTY),
     {NO_CARDMARKET: 1, POKEMON: 18, ONE_PIECE_DRAGON_BALL: 3, OTHER_CARD_GAMES: 3}),
    ("leftover goes to other lines when Pokemon has no more", due(none=PLENTY, pokemon=2, bandai=PLENTY, other=PLENTY),
     {NO_CARDMARKET: 12, POKEMON: 2, ONE_PIECE_DRAGON_BALL: 8, OTHER_CARD_GAMES: 3}),
    ("stock takes the whole run", dict(ALL_DUE, **due(stock=40)), {STOCK: 25}),
    ("stock first, the rest shared in proportion", dict(ALL_DUE, **due(stock=20)),
     {STOCK: 20, NO_CARDMARKET: 1, POKEMON: 2, ONE_PIECE_DRAGON_BALL: 1, OTHER_CARD_GAMES: 1}),
    ("asked-for comes straight after stock", dict(ALL_DUE, **due(stock=5, asked=4)),
     {STOCK: 5, ASKED_FOR: 4, NO_CARDMARKET: 3, POKEMON: 7, ONE_PIECE_DRAGON_BALL: 3, OTHER_CARD_GAMES: 3}),
    ("nothing due", due(), {}),
])
def test_slots_for_a_full_run(case, counts, expected):
    slots = budget.slots_for_run(counts, **FULL)
    assert {name: count for name, count in slots.items() if count} == expected, case
    assert sum(slots.values()) <= budget.SLOTS_PER_RUN
    assert all(slots[name] <= counts.get(name, 0) for name in slots)


def test_shares_add_up_over_a_day_of_full_runs():
    totals = dict.fromkeys((claim.name for claim in budget.CLAIMS), 0)
    for run in range(budget.RUNS_PER_DAY):
        slots = budget.slots_for_run(ALL_DUE, 0, DAY + timedelta(minutes=15 * run), 100_000, calls_per_slot=1)
        assert sum(slots.values()) == 25
        for name, count in slots.items():
            totals[name] += count
    # 96 runs of 25 slots: 15% each for three claims, 30% plus the unused 25% for Pokemon.
    assert totals == {STOCK: 0, ASKED_FOR: 0, NO_CARDMARKET: 360, POKEMON: 1320,
                      ONE_PIECE_DRAGON_BALL: 360, OTHER_CARD_GAMES: 360}


@pytest.mark.parametrize("stock", range(0, 26))
@pytest.mark.parametrize("asked", [0, 3, 30])
@pytest.mark.parametrize("run", [0, 1, 37, 79, 80, 95])
def test_never_more_than_25_slots_and_stock_always_served_first(stock, asked, run):
    now = DAY + timedelta(minutes=15 * run)
    counts = dict(ALL_DUE, **due(stock=stock, asked=asked))
    slots = budget.slots_for_run(counts, 0, now, 100_000, calls_per_slot=1)
    assert sum(slots.values()) <= 25 and min(slots.values()) >= 0
    assert slots[STOCK] == stock, "stock is never displaced"
    assert slots[ASKED_FOR] == min(asked, 25 - stock)


@pytest.mark.parametrize("case,used,now,counts,expected", [
    ("day spent", MAX, at(12), dict(ALL_DUE, **due(stock=9, asked=9)), {}),
    ("over the limit", MAX + 50, at(23), dict(ALL_DUE, **due(stock=9)), {}),
    # 40 calls left at 23:45 and four calls a card: ten cards, stock first.
    ("allowance nearly gone", MAX - 40, at(23, 45), dict(ALL_DUE, **due(stock=4)),
     {STOCK: 4, NO_CARDMARKET: 1, POKEMON: 3, ONE_PIECE_DRAGON_BALL: 1, OTHER_CARD_GAMES: 1}),
    ("three calls left still asks about one card", MAX - 3, at(23, 45), due(stock=5), {STOCK: 1}),
    # Before 20:00 the last 900 calls are for asked-for cards only.
    ("held back before 20:00", MAX - 900, at(19, 45), dict(ALL_DUE, **due(stock=9)), {}),
    ("held-back calls serve asked-for cards", MAX - 900, at(19, 45), dict(ALL_DUE, **due(stock=9, asked=6)),
     {ASKED_FOR: 6}),
    ("released at 20:00", MAX - 900, at(20), dict(ALL_DUE, **due(stock=9)),
     {STOCK: 9, NO_CARDMARKET: 1, POKEMON: 2, ONE_PIECE_DRAGON_BALL: 1, OTHER_CARD_GAMES: 1}),
    ("just above the hold-back", MAX - 908, at(19, 45), dict(ALL_DUE, **due(stock=9)), {STOCK: 2}),
])
def test_allowance_and_hold_back(case, used, now, counts, expected):
    slots = budget.slots_for_run(counts, used, now, MAX, calls_per_slot=4)
    assert {name: count for name, count in slots.items() if count} == expected, case


def test_hold_back_shrinks_as_asked_for_uses_it_and_ends_at_20_utc():
    assert budget.held_back(4490, at(0)) == 900
    assert budget.held_back(4490, at(19, 59)) == 900
    assert budget.held_back(4490, at(20)) == 0
    assert budget.held_back(4490, at(10), asked_used_today=250) == 650
    assert budget.held_back(4490, at(10), asked_used_today=5000) == 0
    assert budget.held_back(300, at(10)) == 300
    # Local clocks do not move the release hour.
    assert budget.held_back(4490, at(19, 30).astimezone(timezone(timedelta(hours=5)))) == 900


def test_run_counting():
    assert (budget.run_index(at(0)), budget.run_index(at(0, 14)), budget.run_index(at(0, 15))) == (0, 0, 1)
    assert budget.run_index(at(23, 59)) == 95
    assert (budget.runs_left_today(at(0)), budget.runs_left_today(at(23, 45))) == (96, 1)
    assert (budget.runs_until_release(at(0)), budget.runs_until_release(at(19, 45))) == (80, 1)
    assert budget.runs_until_release(at(20)) == 0


def test_pacing_keeps_calls_per_run_level_and_lasts_past_20_utc():
    """Each run spends exactly its paced budget: the day never runs dry early."""
    used, spent_by_run = 0, []
    for run in range(budget.RUNS_PER_DAY):
        now = DAY + timedelta(minutes=15 * run)
        calls = budget.paced_calls(used, now, MAX)
        assert 0 <= calls <= MAX - used
        if run < 80:
            assert MAX - used - calls >= 900, "held-back calls are untouched before 20:00"
        spent_by_run.append(calls)
        used += calls
    assert used == MAX, "the whole allowance is usable"
    assert min(spent_by_run) >= 40 and max(spent_by_run) <= 60, (min(spent_by_run), max(spent_by_run))
    assert sum(spent_by_run[80:]) >= 900, "calls remain for every run after 20:00"


def test_pacing_recovers_from_runs_that_spend_more_or_less_than_planned():
    for factor in (0.5, 2.0):
        used, dry_at = 0, None
        for run in range(budget.RUNS_PER_DAY):
            now = DAY + timedelta(minutes=15 * run)
            spend = min(MAX - used, int(budget.paced_calls(used, now, MAX) * factor))
            if dry_at is None and run < 80 and MAX - used - 900 <= 0:
                dry_at = run
            used += spend
        assert used <= MAX
        # Overspending runs get smaller budgets, so the open calls last to the evening.
        assert dry_at is None or dry_at >= 72, (factor, dry_at)


def test_pacing_sets_how_many_rotation_cards_a_run_takes():
    # 00:00 with nothing used: about 45 calls for the run, 4 calls a card.
    slots = budget.slots_for_run(ALL_DUE, 0, at(0), MAX, calls_per_slot=4)
    assert sum(slots.values()) == budget.paced_calls(0, at(0), MAX) // 4 == 11
    # Cheaper cards today means more of them fit the same calls.
    assert sum(budget.slots_for_run(ALL_DUE, 0, at(0), MAX, calls_per_slot=2).values()) == 22
    # Stock is not slowed by pacing; rotation waits when stock has used the run.
    heavy = budget.slots_for_run(dict(ALL_DUE, **due(stock=25)), 0, at(0), MAX, calls_per_slot=4)
    assert heavy[STOCK] == 25 and sum(heavy.values()) == 25
    some = budget.slots_for_run(dict(ALL_DUE, **due(stock=6)), 0, at(0), MAX, calls_per_slot=4)
    assert some[STOCK] == 6 and sum(some.values()) == 11


@pytest.mark.parametrize("value", [None, 0, -3, True, "4", float("nan")])
def test_an_unusable_calls_per_card_figure_falls_back_to_the_default(value):
    expected = budget.slots_for_run(ALL_DUE, 0, at(0), MAX)
    assert budget.slots_for_run(ALL_DUE, 0, at(0), MAX, calls_per_slot=value) == expected


def test_calls_per_card_is_kept_within_what_a_card_can_cost():
    assert (budget.slots_for_run(ALL_DUE, 0, at(0), MAX, calls_per_slot=50)
            == budget.slots_for_run(ALL_DUE, 0, at(0), MAX, calls_per_slot=7))
    assert (budget.slots_for_run(ALL_DUE, 0, at(0), MAX, calls_per_slot=0.2)
            == budget.slots_for_run(ALL_DUE, 0, at(0), MAX, calls_per_slot=1))


def test_bad_due_counts_are_treated_as_nothing_due():
    slots = budget.slots_for_run({STOCK: -4, POKEMON: None, "SOMETHING_ELSE": 9}, **FULL)
    assert set(slots) == {claim.name for claim in budget.CLAIMS} and not any(slots.values())
