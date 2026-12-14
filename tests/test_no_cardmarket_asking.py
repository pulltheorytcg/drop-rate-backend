"""The NO_CARDMARKET asking claim is fed (14 Dec 2026), only behind its setting."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import no_cardmarket_asking as nocm
from app import reference_asking_schedule as schedule
from app.ebay_budget import ASKED_FOR, NO_CARDMARKET, POKEMON, STOCK, slots_for_run
from app.reference_asking_backfill import CANDIDATES_SQL, MAX_DAILY, normalize_reference_keys, search_query
from app.reference_asking_estimator import estimate_reference_asking_price, reference_asking_eligibility

NOW = datetime(2026, 12, 14, 9, 20, tzinfo=timezone.utc)
PROVIDER = "Naruto Card Game Archive"


def ref_key(number, *, system="NARUTO_KAYOU", language="Unknown", provider=PROVIDER, guide=0):
    return {"provider": provider, "system_code": system, "language": language,
            "provider_id": f"card-{number:04d}", "guide_minor": guide}


def poke(number, guide=5000):
    return ref_key(number, system="POKEMON_TCG", language="English", provider="TCGdex", guide=guide)


@pytest.fixture(autouse=True)
def fresh_caches():
    for cache in (schedule._pool_cache, nocm._pool_cache):
        cache.update(read_at=None, rows=None)
    yield
    for cache in (schedule._pool_cache, nocm._pool_cache):
        cache.update(read_at=None, rows=None)


class Connection:
    """Answers the selection reads; VALID_SQL applies the real language rule to its $2/$3 lists."""

    def __init__(self, *, stock=(), guide=(), busy=(), naruto_stock=(), naruto_pool=(), catalogue=()):
        self.stock, self.guide, self.busy = list(stock), list(guide), list(busy)
        self.naruto_stock, self.naruto_pool, self.catalogue = list(naruto_stock), list(naruto_pool), list(catalogue)
        self.queries, self.valid_args = [], []

    async def execute(self, sql, *args):
        pass

    async def fetch(self, sql, *args, timeout=None):
        if sql is schedule.STOCK_SQL:
            self.queries.append("stock"); return self.stock
        if sql is schedule.STOCK_GUIDE_SQL:
            self.queries.append("stock_guide"); return []
        if sql is schedule.TOP_GUIDE_SQL:
            self.queries.append("guide"); return self.guide
        if sql is schedule.BUSY_SQL:
            self.queries.append("busy"); return self.busy
        if sql is nocm.NARUTO_STOCK_SQL:
            self.queries.append("naruto_stock")
            assert args == (nocm.UNKNOWN_LANGUAGE_SYSTEMS,)
            return self.naruto_stock
        if sql is nocm.NARUTO_POOL_SQL:
            self.queries.append("naruto_pool")
            assert args == (list(nocm.ROTATION_ORDER), nocm.POOL_LIMIT)
            return self.naruto_pool
        if sql is nocm.CATALOGUE_STOCK_SQL:
            self.queries.append("catalogue_stock")
            assert args == (list(nocm.CATALOGUE_SYSTEMS),)
            return self.catalogue
        assert sql is schedule.VALID_SQL
        self.queries.append("valid")
        self.valid_args.append(args[1:])
        wanted = {tuple(item[name] for name in schedule.KEYS) for item in json.loads(args[0])}
        languages, unknown_ok = args[1], args[2]
        rows = self.stock + self.guide + self.naruto_stock + self.naruto_pool
        return [row for row in rows if schedule._key(row) in wanted
                and (row["language"] in languages
                     or (row["language"] == "Unknown" and row["system_code"] in unknown_ok))]


def choose(connection, *, on, used_today=0, backoff=False, now=NOW):
    return asyncio.run(schedule.choose_targets(connection, now, used_today=used_today, no_cardmarket=on,
                                               backoff=backoff))


# --- the claim gets candidates only with the setting on -------------------------------------------

def test_setting_defaults_off_and_reads_only_a_true_boolean():
    assert nocm.feed_enabled(SimpleNamespace()) is False
    assert nocm.feed_enabled(SimpleNamespace(asking_no_cardmarket_feed_enabled="true")) is False
    assert nocm.feed_enabled(SimpleNamespace(asking_no_cardmarket_feed_enabled=True)) is True


def test_setting_defaults_off_and_reads_its_environment_variable(monkeypatch):
    from dataclasses import fields
    from pathlib import Path

    from app import settings as settings_module
    assert {f.name: f.default for f in fields(settings_module.Settings)}["asking_no_cardmarket_feed_enabled"] is False
    source = Path(settings_module.__file__).read_text(encoding="utf-8")
    assert ('asking_no_cardmarket_feed_enabled=_failsafe_boolean("TCG_ASKING_NO_CARDMARKET_FEED_ENABLED", False)'
            in source)
    monkeypatch.setenv("TCG_ASKING_NO_CARDMARKET_FEED_ENABLED", "true")
    assert settings_module._failsafe_boolean("TCG_ASKING_NO_CARDMARKET_FEED_ENABLED", False) is True
    monkeypatch.setenv("TCG_ASKING_NO_CARDMARKET_FEED_ENABLED", "maybe")
    assert settings_module._failsafe_boolean("TCG_ASKING_NO_CARDMARKET_FEED_ENABLED", False) is False


def test_off_names_no_naruto_card_and_reads_nothing_new():
    connection = Connection(guide=[poke(1)], naruto_stock=[ref_key(1)], naruto_pool=[ref_key(2)])
    targets, _, plan = choose(connection, on=False)
    assert targets == [list(schedule._key(poke(1)))]
    assert connection.queries == ["stock", "guide", "busy", "valid"]
    assert connection.valid_args == [(schedule.LANGUAGES, [])]
    assert plan["slots"][NO_CARDMARKET] == 0 and "no_cardmarket" not in plan


def test_on_feeds_the_claim_stock_first_then_the_rotation():
    pool = [ref_key(n) for n in range(10, 40)]
    connection = Connection(guide=[poke(n) for n in range(1, 60)], naruto_stock=[ref_key(500)],
                            naruto_pool=pool)
    targets, held, plan = choose(connection, on=True)
    naruto = [key for key in targets if key[1] == "NARUTO_KAYOU"]
    assert plan["slots"][NO_CARDMARKET] == len(naruto) > 1
    assert naruto[0] == list(schedule._key(ref_key(500)))  # held stock first
    assert naruto[1:] == [list(schedule._key(row)) for row in pool[:len(naruto) - 1]]  # rotation order
    assert held == 0  # Naruto stock spends the claim's share, never the stock claim's calls
    assert connection.valid_args == [(schedule.LANGUAGES, nocm.UNKNOWN_LANGUAGE_SYSTEMS)]
    assert plan["no_cardmarket"]["stock_targets"] == 1 and plan["no_cardmarket"]["pool"] == 30


def test_on_with_nothing_held_still_rotates_and_never_crowds_out_stock_or_asked_for():
    stock = [poke(n, guide=900) for n in range(100, 105)]
    connection = Connection(stock=stock, guide=[poke(n) for n in range(1, 60)],
                            naruto_pool=[ref_key(n) for n in range(10, 400)])
    targets, held, plan = choose(connection, on=True)
    assert held == 5 and targets[:5] == [list(schedule._key(row)) for row in stock]
    assert plan["slots"][STOCK] == 5 and 0 < plan["slots"][NO_CARDMARKET] < plan["slots"][POKEMON]


def test_budget_shares_are_unchanged_the_claim_only_fills_its_own_15_percent():
    due = {STOCK: 25, ASKED_FOR: 0, NO_CARDMARKET: 10_000, POKEMON: 10_000}
    for used in (0, 2000, MAX_DAILY - 50):
        slots = slots_for_run(due, used, NOW, MAX_DAILY)
        without = slots_for_run({**due, NO_CARDMARKET: 0}, used, NOW, MAX_DAILY)
        assert slots[STOCK] == without[STOCK]
        assert sum(slots.values()) <= sum(without.values())
    assert slots_for_run(due, MAX_DAILY, NOW, MAX_DAILY)[NO_CARDMARKET] == 0  # cap reached: nothing


def test_spent_day_asks_about_nothing_even_with_the_setting_on():
    connection = Connection(naruto_pool=[ref_key(1)])
    targets, _, plan = choose(connection, on=True, used_today=MAX_DAILY)
    assert targets == [] and plan["skip"] == "NO_CALLS_OUTSIDE_HOLD_BACK" and connection.queries == []


def test_busy_cards_are_skipped_and_a_rerun_is_idempotent():
    pool = [ref_key(n) for n in range(1, 6)]
    connection = Connection(naruto_pool=pool, busy=[ref_key(1), ref_key(2)])
    first, _, _ = choose(connection, on=True)
    second, _, _ = choose(connection, on=True)
    assert first == second == [list(schedule._key(row)) for row in pool[2:]]


def test_dead_ends_rest_in_the_rotation_but_held_naruto_stock_never_rests():
    resting = [ref_key(1), ref_key(500)]
    keys, held = schedule.candidate_keys([], [], [], dead_end_rows=resting,
                                         no_cardmarket_stock=[ref_key(500)],
                                         no_cardmarket_rows=[ref_key(1), ref_key(2)])
    assert keys == [schedule._key(ref_key(500)), schedule._key(ref_key(2))] and held == set()


def test_pool_is_read_at_most_once_an_hour():
    connection = Connection(naruto_pool=[ref_key(1)])
    asyncio.run(nocm.naruto_pool(connection, NOW))
    asyncio.run(nocm.naruto_pool(connection, NOW + timedelta(minutes=59)))
    asyncio.run(nocm.naruto_pool(connection, NOW + timedelta(minutes=61)))
    assert connection.queries.count("naruto_pool") == 2


def test_selection_sql_reads_only_naruto_and_the_four_games_stay_as_they_were():
    stock_sql = " ".join(nocm.NARUTO_STOCK_SQL.split())
    assert "m.match_status='VERIFIED'" in stock_sql and "m.system_code=any($1::text[])" in stock_sql
    assert nocm.UNKNOWN_LANGUAGE_SYSTEMS == ["NARUTO_BANDAI_LEGACY", "NARUTO_KAYOU"]
    assert schedule.SYSTEMS == ["POKEMON_TCG", "ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_MASTERS",
                                "DRAGON_BALL_SUPER_FUSION_WORLD"]
    assert schedule.LANGUAGES == ["English", "Japanese"]


# --- "Unknown" language only for the Naruto codes ------------------------------------------------

def test_valid_sql_allows_unknown_only_for_the_systems_it_is_given():
    sql = " ".join(schedule.VALID_SQL.split())
    assert "(r.language=any($2::text[]) or (r.language='Unknown' and r.system_code=any($3::text[])))" in sql


def test_collector_allows_unknown_only_for_naruto_and_only_for_named_cards():
    sql = " ".join(CANDIDATES_SQL.split())
    assert ("(r.language<>'Unknown' or ($9::jsonb is not null and r.system_code in "
            "('NARUTO_BANDAI_LEGACY','NARUTO_KAYOU')))") in sql
    assert normalize_reference_keys([["Naruto Card Game Archive", "NARUTO_KAYOU", "Unknown", "x"]])


def reference(**changes):
    value = {"provider": PROVIDER, "system_code": "NARUTO_KAYOU", "language": "Unknown",
             "provider_id": "kayou-t3-w1:tr-010-neji-hyuga", "set_id": "kayou-t3-w1", "name": "Neji Hyuga",
             "card_number": "TR-010", "set_name": "Kayou T3 W1", "rarity": "TR", "finish": None,
             "reference_group_count": 1, "line_number_count": 1,
             "evidence": {"tier": "T3", "wave": "W1", "box_code": "T3W1", "provider_variant": None}}
    value.update(changes)
    return value


@pytest.mark.parametrize("system", ["POKEMON_TCG", "ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_MASTERS"])
def test_unknown_language_is_refused_for_every_other_game(system):
    assert reference_asking_eligibility(reference(system_code=system)) == "UNSUPPORTED_GAME_OR_LANGUAGE"


@pytest.mark.parametrize("system", ["NARUTO_KAYOU", "NARUTO_BANDAI_LEGACY"])
def test_unknown_language_is_accepted_for_naruto(system):
    assert reference_asking_eligibility(reference(system_code=system)) is None


def listing(title, seller, price="5.00", **aspects):
    return {"itemId": f"v1|{abs(hash((title, seller))) % 10**9}|0", "title": title,
            "price": {"value": price, "currency": "GBP"}, "buyingOptions": ["FIXED_PRICE"],
            "itemLocation": {"country": "GB"}, "seller": {"username": seller},
            "shippingOptions": [{"shippingCost": {"value": "1.00", "currency": "GBP"}}],
            "condition": "Ungraded", "conditionId": "4000",
            "localizedAspects": [{"name": name.replace("_", " ").title(), "value": value}
                                 for name, value in {"card_condition": "Near Mint or Better", **aspects}.items()]}


def estimate(ref, rows):
    return estimate_reference_asking_price(ref, rows, observed_at=NOW, now=NOW)


def test_kayou_prices_from_three_sellers_with_the_number_naming_the_box():
    rows = [listing("Naruto Kayou Neji Hyuga TR-010 card", f"s{n}") for n in range(3)]
    result = estimate(reference(), rows)
    assert result["status"] == "READY" and result["seller_count"] == 3
    assert result["evidence"]["finish"] == "Normal"


def test_kayou_tier_wave_words_name_the_box_when_the_number_is_shared():
    ref = reference(line_number_count=2)
    named = [listing(f"Naruto Kayou Tier 3 Wave 1 Neji Hyuga TR-010", f"s{n}") for n in range(3)]
    bare = [listing("Naruto Kayou Neji Hyuga TR-010", f"t{n}") for n in range(3)]
    assert estimate(ref, named)["status"] == "READY"
    assert estimate(ref, bare)["rejection_counts"] == {"SET_MISMATCH": 3}


def test_unknown_language_listing_rules():
    ref = reference()
    ok = [listing("Naruto Kayou Neji Hyuga TR-010 Chinese", "a"), listing("Naruto Kayou Neji Hyuga TR-010", "b")]
    bad = [listing("Naruto Kayou Neji Hyuga TR-010 English", "c"),
           listing("Naruto Kayou Neji Hyuga TR-010 Japanese", "d")]
    result = estimate(ref, ok + bad)
    assert result["funnel"]["comparable_rows_accepted"] == 2
    assert result["rejection_counts"]["LANGUAGE_MISMATCH_OR_UNKNOWN"] == 2


def test_a_kayou_ccg_title_is_still_kayou_and_bandai_titles_need_ccg_or_bandai():
    kayou = estimate(reference(), [listing("Naruto Kayou CCG Neji Hyuga TR-010", f"s{n}") for n in range(3)])
    assert kayou["status"] == "READY"
    bandai = reference(system_code="NARUTO_BANDAI_LEGACY", provider_id="broken-promise:m592-tears",
                       set_id="broken-promise", set_name="Broken Promise", name="Tears of Determination",
                       card_number="m592", rarity=None, evidence={})
    good = [listing("Naruto CCG Tears of Determination M592 Broken Promise", f"s{n}") for n in range(3)]
    assert estimate(bandai, good)["status"] == "READY"
    foil = [listing("Naruto CCG Tears of Determination M592 Broken Promise Foil", f"f{n}") for n in range(3)]
    assert estimate(bandai, foil)["rejection_counts"] == {"FINISH_MISMATCH_OR_UNKNOWN": 3}
    kayou_titled = [listing("Naruto Kayou Tears of Determination M592 Broken Promise", f"k{n}") for n in range(3)]
    assert estimate(bandai, kayou_titled)["rejection_counts"] == {"GAME_MISMATCH": 3}


def test_fewer_than_three_sellers_is_not_a_price():
    rows = [listing("Naruto Kayou Neji Hyuga TR-010", "same", price=p) for p in ("5.00", "5.10", "5.20")]
    assert estimate(reference(), rows)["status"] == "INSUFFICIENT_COMPARABLES"


def test_naruto_search_queries():
    assert search_query(reference()) == "Naruto Kayou Neji Hyuga TR-010"
    bandai = reference(system_code="NARUTO_BANDAI_LEGACY", name="Tears of Determination", card_number="m592",
                       set_name="Broken Promise")
    assert search_query(bandai) == "Naruto Tears of Determination m592"
    assert search_query({**bandai, "line_number_count": 2}) == "Naruto Tears of Determination m592 Broken Promise"
    assert search_query({**bandai, "line_number_count": 2, "set_name": "x" * 80}) == \
        "Naruto Tears of Determination m592"


# --- sports cards and figures ---------------------------------------------------------------------

def sports(**changes):
    card = {"team": "Arsenal", "sport": "Football", "league": "Premier League", "season": "2025/26",
            "parallel": "Base", "set_name": "Premier League 2025/26", "print_run": None, "card_number": "12",
            "system_code": "SPORTS_CARDS", "manufacturer": "Topps", "release_year": 2025,
            "subject_name": "Bukayo Saka"}
    card.update(changes)
    return {"sports_card": card}


def test_sports_query_for_a_base_card():
    assert nocm.sports_card_query(sports()) == ("Topps Premier League 2025/26 Bukayo Saka 12", None)


def test_sports_query_adds_the_parallel_and_print_run():
    query, reason = nocm.sports_card_query(sports(parallel="Gold Refractor", print_run=50))
    assert reason is None and query == "Topps Premier League 2025/26 Bukayo Saka 12 Gold Refractor /50"


def test_sports_query_adds_a_season_the_set_does_not_name_and_keeps_a_maker_named_in_the_set():
    query, _ = nocm.sports_card_query(sports(set_name="Topps Chrome UEFA", season="2024/25"))
    assert query == "Topps Chrome UEFA 2024/25 Bukayo Saka 12"


@pytest.mark.parametrize("change,reason", [
    ({"subject_name": None}, "IDENTITY_TOO_THIN:subject_name"),
    ({"card_number": ""}, "IDENTITY_TOO_THIN:card_number"),
    ({"manufacturer": None, "set_name": None}, "IDENTITY_TOO_THIN:manufacturer,set_name"),
    ({"season": None, "release_year": None}, "IDENTITY_TOO_THIN:season"),
    ({"parallel": None}, "IDENTITY_TOO_THIN:parallel"),
    ({"print_run": 0}, "INVALID_PRINT_RUN"),
    ({"print_run": "50"}, "INVALID_PRINT_RUN"),
    ({"print_run": 99}, "BASE_WITH_PRINT_RUN"),
    ({"sport": "Baseball"}, "SPORT_NOT_ALLOWED"),
    ({"subject_name": "x" * 120}, "QUERY_EXCEEDS_BROWSE_LIMIT"),
])
def test_sports_query_refuses_thin_or_ambiguous_identity(change, reason):
    assert nocm.sports_card_query(sports(**change)) == (None, reason)


def test_sports_query_follows_the_allowed_sports_setting(monkeypatch):
    monkeypatch.setenv("TCG_ALLOWED_SPORTS", "Football,Baseball")
    assert nocm.sports_card_query(sports(sport="Baseball"))[1] is None
    assert nocm.sports_card_query({"figure_details": {}}) == (None, "NOT_A_SPORTS_CARD")


def test_figure_query_and_refusal():
    figure = {"figure_details": {"manufacturer": "Good Smile Company", "product_line": "Nendoroid",
                                 "character": "Hatsune Miku", "edition": "3.0 [Basic]"}}
    assert nocm.figure_query(figure) == ("Good Smile Company Nendoroid Hatsune Miku 3.0 [Basic]", None)
    assert nocm.figure_query({"figure_details": {"manufacturer": "Good Smile Company"}}) == (
        None, "IDENTITY_TOO_THIN:product_line,character")


def test_held_catalogue_items_are_counted_with_refusal_reasons():
    rows = [{"catalogue_id": "a", "system_code": "SPORTS_CARDS", "attributes": json.dumps(sports())},
            {"catalogue_id": "b", "system_code": "SPORTS_CARDS", "attributes": sports(parallel=None)},
            {"catalogue_id": "c", "system_code": "SPORTS_CARDS", "attributes": sports(sport="Basketball")},
            {"catalogue_id": "d", "system_code": "FIGURES", "attributes": "not json"}]
    result = nocm.catalogue_targets(rows)
    assert [row["catalogue_id"] for row in result["ready"]] == ["a"]
    assert result["refused"] == {"IDENTITY_TOO_THIN": 1, "SPORT_NOT_ALLOWED": 1, "NOT_A_FIGURE": 1}


def test_held_catalogue_items_appear_in_the_plan_but_are_not_asked_about():
    connection = Connection(naruto_pool=[ref_key(1)], catalogue=[
        {"catalogue_id": "a", "system_code": "SPORTS_CARDS", "attributes": sports()}])
    targets, _, plan = choose(connection, on=True)
    assert all(key[1] != "SPORTS_CARDS" for key in targets)
    assert plan["no_cardmarket_catalogue"] == {"held_ready": 1, "refused": {}}
