import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest

from app import reference_asking_schedule as schedule
from app.reference_asking_backfill import BackfillStop, MAX_DAILY, normalize_reference_keys

NOW = datetime(2026, 11, 28, 9, 20, tzinfo=timezone.utc)
ACTOR = UUID("00000000-0000-0000-0000-0000000000aa")


def settings(**changes):
    value = dict(ebay_asking_schedule_enabled=True, ebay_client_id="id", ebay_client_secret="secret",
                 ebay_marketplace_id="EBAY_GB", ebay_origin_postcode="AB1 2CD",
                 catalogue_maintenance_actor_user_id=str(ACTOR))
    value.update(changes)
    return SimpleNamespace(**value)


def key(number, *, system="POKEMON_TCG", provider="TCGdex", language="English", guide=0):
    return {"provider": provider, "system_code": system, "language": language,
            "provider_id": f"card-{number:03d}", "guide_minor": guide}


@pytest.mark.parametrize("change", [
    {"ebay_asking_schedule_enabled": False}, {"ebay_client_id": None}, {"ebay_client_secret": ""},
    {"ebay_marketplace_id": "EBAY_US"}, {"ebay_origin_postcode": None},
    {"catalogue_maintenance_actor_user_id": None}])
def test_schedule_needs_the_uk_application_postcode_and_actor(change):
    assert schedule.schedule_enabled(settings()) is True
    assert schedule.schedule_enabled(settings(**change)) is False


def test_one_run_per_quarter_hour_and_none_once_todays_allowance_is_spent():
    slot = NOW.replace(minute=15)  # NOW is 09:20
    assert schedule.schedule_due(None, NOW, 0) is True
    assert schedule.schedule_due(slot - timedelta(seconds=1), NOW, 0) is True
    assert schedule.schedule_due(slot, NOW, 0) is False
    assert schedule.schedule_due(NOW - timedelta(minutes=4), NOW, 0) is False
    assert schedule.schedule_due(NOW - timedelta(minutes=6), NOW, 0) is True
    assert schedule.schedule_due(NOW.replace(minute=59), NOW.replace(hour=10, minute=0), 0) is True
    assert schedule.schedule_due(None, NOW, MAX_DAILY - schedule.DAILY_HEADROOM) is False
    assert schedule.schedule_due(None, NOW, MAX_DAILY - schedule.DAILY_HEADROOM - 1) is True


def test_stock_comes_first_then_highest_guide_and_busy_cards_are_left_out():
    stock = [key(3), key(1), key(2)]
    guide = [key(10, guide=500), key(11, guide=9000), key(1, guide=7000), key(12, guide=9000)]
    busy = [key(2), key(11)]
    keys, held = schedule.candidate_keys(stock, guide, busy)
    assert held == {schedule._key(key(1)), schedule._key(key(3))}
    assert keys == [schedule._key(key(n)) for n in (1, 3, 12, 10)]


def test_stock_is_never_crowded_out_by_the_validation_limit():
    stock = [key(n) for n in range(300)]
    guide = [key(n, guide=n) for n in range(300, 900)]
    keys, held = schedule.candidate_keys(stock, guide, [], limit=200)
    assert len(held) == 300 and len(keys) == 300
    assert set(keys) == held
    keys, _ = schedule.candidate_keys(stock[:50], guide, [], limit=200)
    assert len(keys) == 200 and keys[:50] == sorted(schedule._key(row) for row in stock[:50])


def test_targets_are_stock_by_value_then_catalogue_and_fit_the_collector():
    held = {schedule._key(key(1)), schedule._key(key(2))}
    valid = [key(5, guide=90_000), key(1, guide=100), key(2, guide=4_000), key(6, guide=95_000)]
    queues = schedule.claim_queues(valid, held)
    targets = schedule.target_keys(queues, {"STOCK": 2, "POKEMON": 2})
    assert [target[3] for target in targets] == ["card-002", "card-001", "card-006", "card-005"]
    many = schedule.claim_queues([key(n, guide=n) for n in range(100)], set())
    bounded = schedule.target_keys(many, {"POKEMON": 100})
    assert len(bounded) == schedule.TARGETS_PER_RUN
    # Whatever is chosen must be accepted by the collector's own validation.
    assert normalize_reference_keys(bounded) == sorted(bounded)
    long = schedule.claim_queues(
        [dict(key(n, guide=n), provider_id="x" * 400 + str(n)) for n in range(25)], set())
    assert len(json.dumps(schedule.target_keys(long, {"POKEMON": 25})).encode()) <= 4000


def test_cheap_stock_is_only_a_current_cardmarket_guide_under_three_pounds():
    rows = [dict(key(1), cardmarket_minor=299), dict(key(2), cardmarket_minor=300),
            dict(key(3), cardmarket_minor=None), dict(key(4), cardmarket_minor=0),
            dict(key(5), cardmarket_minor=1), dict(key(6), cardmarket_minor=12_000)]
    assert schedule.MIN_GUIDE_MINOR == 300
    assert schedule.cheap_stock(rows) == {schedule._key(key(1)), schedule._key(key(5))}


def test_stock_guide_sql_counts_only_current_cardmarket_prices():
    sql = " ".join(schedule.STOCK_GUIDE_SQL.split())
    assert sql.count("expires_at>now()") == 2
    assert sql.count("quotes->0->>'source'=any($2::text[])") == 2
    assert "using(provider,system_code,language,provider_id)" in sql


def test_catalogue_pool_covers_every_card_of_three_pounds_or_more():
    sql = " ".join(schedule.TOP_GUIDE_SQL.split())
    assert sql.count("market_value_minor>=$4") == 2 and "market_value_minor>0" not in sql
    assert schedule.CATALOGUE_POOL >= 15000


@pytest.fixture(autouse=True)
def fresh_pool_cache():
    schedule._pool_cache.update(read_at=None, rows=None)
    yield
    schedule._pool_cache.update(read_at=None, rows=None)


class Connection:
    def __init__(self, *, last_started=None, used_today=0, stock=(), guide=(), busy=(), valid=None,
                 stock_guides=(), now=NOW):
        self.state = {"last_started": last_started, "used_today": used_today}
        self.stock, self.guide, self.busy, self.valid = list(stock), list(guide), list(busy), valid
        self.stock_guides = list(stock_guides)
        self.now = now
        self.queries = []
        self.executed = []
        self.timeouts = []

    async def execute(self, sql, *args):
        self.executed.append(sql)

    async def fetchrow(self, sql, *args):
        self.queries.append("state")
        assert sql is schedule.STATE_SQL and args == (ACTOR,)
        return self.state

    async def fetch(self, sql, *args, timeout=None):
        if sql is not schedule.STATE_SQL:
            # Selection reads run with their own longer limit.
            assert self.executed == [schedule.SELECTION_TIMEOUT_SQL]
            self.timeouts.append(timeout)
        if sql is schedule.STOCK_SQL:
            self.queries.append("stock"); return self.stock
        if sql is schedule.STOCK_GUIDE_SQL:
            self.queries.append("stock_guide")
            assert args[1] == sorted(schedule.CARDMARKET_SOURCES)
            wanted = [tuple(item[name] for name in schedule.KEYS) for item in json.loads(args[0])]
            assert wanted == [schedule._key(row) for row in self.stock]
            return [row for row in self.stock_guides if schedule._key(row) in wanted]
        if sql is schedule.TOP_GUIDE_SQL:
            self.queries.append("guide")
            assert args == (schedule.SYSTEMS, schedule.LANGUAGES, schedule.CATALOGUE_POOL,
                            schedule.MIN_GUIDE_MINOR)
            return self.guide
        if sql is schedule.BUSY_SQL:
            self.queries.append("busy")
            assert args == (self.now - schedule.ATTEMPT_MEMORY,)
            return self.busy
        assert sql is schedule.VALID_SQL
        self.queries.append("valid")
        wanted = [tuple(item[name] for name in schedule.KEYS) for item in json.loads(args[0])]
        rows = self.valid if self.valid is not None else self.stock + self.guide
        return [row for row in rows if schedule._key(row) in wanted]


@pytest.fixture
def wired(monkeypatch):
    def wire(connection):
        @asynccontextmanager
        async def user_connection(pool, actor, request_id):
            assert actor == ACTOR and request_id.startswith("asking-schedule-")
            yield connection

        async def admin(found):
            assert found is connection

        monkeypatch.setattr(schedule, "user_connection", user_connection)
        monkeypatch.setattr(schedule, "require_platform_admin", admin)
    return wire


def run(coroutine):
    return asyncio.run(coroutine)


def collector(calls, report=None, error=None):
    async def collect(pool, actor, client, **options):
        calls.append({"actor": actor, "client": client, **options})
        if error:
            raise error
        return report or {"status": "COMPLETE", "run_id": "run", "session_requests": 9,
                          "stats": {"collected": 3, "matched": 2, "written": 2}, "rejections": {}}
    return collect


def test_pass_asks_about_stock_first_with_the_collectors_write_and_scope_options(wired):
    connection = Connection(stock=[key(1), key(2)], guide=[key(9, guide=5000)])
    wired(connection)
    calls = []
    result = run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=NOW, client="client",
                                                collect=collector(calls)))
    assert connection.queries == ["state", "stock", "stock_guide", "guide", "busy", "valid"]
    assert len(calls) == 1
    call = calls[0]
    assert call["actor"] == ACTOR and call["client"] == "client"
    assert call["run"] is True and call["apply"] is True and call["include_priced"] is True
    assert call["max_queries"] == schedule.MAX_QUERIES_PER_RUN and call["postcode"] == "AB1 2CD"
    assert call["observe"] is schedule.log_listing_outcomes
    assert [target[3] for target in call["reference_keys"]] == ["card-001", "card-002", "card-009"]
    assert result == {"status": "COMPLETE", "stop_reason": None, "run_id": "run", "targets": 3,
                      "stock_targets": 2, "slots": {"STOCK": 2, "POKEMON": 1},
                      "requests": 9, "searched": 3, "priced": 2, "written": 2,
                      "by_line": {}, "rejections": {}}


def test_cheap_stock_is_not_asked_about_but_unpriced_and_valuable_stock_is(wired):
    stock = [key(1), key(2), key(3)]
    connection = Connection(stock=stock, guide=[key(9, guide=5000)], stock_guides=[
        dict(key(1), cardmarket_minor=150),      # Cardmarket prices it under GBP 3: skipped
        dict(key(2), cardmarket_minor=None),     # no Cardmarket price: eBay is its only source
        dict(key(3), cardmarket_minor=4500)])    # worth asking about
    wired(connection)
    calls = []
    run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=NOW, client="client",
                                       collect=collector(calls)))
    assert [target[3] for target in calls[0]["reference_keys"]] == ["card-002", "card-003", "card-009"]


def test_the_pool_is_read_once_an_hour_and_reused_in_between(wired):
    guide = [key(9, guide=5000), key(8, guide=4000)]
    first = Connection(guide=guide)
    wired(first)
    calls = []
    run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=NOW, client="client",
                                       collect=collector(calls)))
    assert "guide" in first.queries
    assert set(first.timeouts) == {schedule.SELECTION_TIMEOUT_SECONDS}

    later = NOW + timedelta(minutes=45)
    # The table would now return nothing, but it is not read again within the hour.
    second = Connection(guide=[], now=later, busy=[key(9)], valid=guide)
    wired(second)
    before = len(calls)
    run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=later, client="client",
                                       collect=collector(calls)))
    assert "guide" not in second.queries and len(calls) == before + 1
    # Busy cards are still left out of the cached pool every pass.
    assert [target[3] for target in calls[-1]["reference_keys"]] == ["card-008"]

    after_an_hour = NOW + timedelta(minutes=61)
    third = Connection(guide=[key(7, guide=3000)], now=after_an_hour)
    wired(third)
    before = len(calls)
    run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=after_an_hour, client="client",
                                       collect=collector(calls)))
    assert "guide" in third.queries and len(calls) == before + 1
    assert [target[3] for target in calls[-1]["reference_keys"]] == ["card-007"]


def test_a_clock_going_backwards_rereads_the_pool(wired):
    first = Connection(guide=[key(9, guide=5000)])
    wired(first)
    run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=NOW, client="client",
                                       collect=collector([])))
    earlier = NOW - timedelta(minutes=30)
    second = Connection(guide=[key(9, guide=5000)], now=earlier)
    wired(second)
    run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=earlier, client="client",
                                       collect=collector([])))
    assert "guide" in second.queries


def test_no_stock_means_no_stock_guide_read(wired):
    connection = Connection(guide=[key(9, guide=5000)])
    wired(connection)
    calls = []
    run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=NOW, client="client",
                                       collect=collector(calls)))
    assert connection.queries == ["state", "stock", "guide", "busy", "valid"]
    assert [target[3] for target in calls[0]["reference_keys"]] == ["card-009"]


@pytest.mark.parametrize("connection", [
    Connection(last_started=NOW - timedelta(minutes=4), stock=[key(1)]),
    Connection(used_today=MAX_DAILY, stock=[key(1)]),
    Connection(),
    Connection(stock=[key(1)], busy=[key(1)]),
    Connection(stock=[key(1)], valid=[]),
])
def test_pass_makes_no_ebay_call_when_not_due_or_nothing_to_ask(wired, connection):
    wired(connection)
    calls = []
    assert run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=NOW, client="client",
                                              collect=collector(calls))) is None
    assert calls == []


def test_disabled_schedule_reads_nothing(wired):
    connection = Connection(stock=[key(1)])
    wired(connection)
    calls = []
    assert run(schedule.scheduled_asking_pass("pool", ACTOR, settings(ebay_origin_postcode=None),
                                              now=NOW, client="client", collect=collector(calls))) is None
    assert connection.queries == [] and calls == []


@pytest.mark.parametrize("error,status,reason", [
    (BackfillStop("BACKFILL_ALREADY_RUNNING"), "STOPPED", "BACKFILL_ALREADY_RUNNING"),
    (ValueError("bad"), "STOPPED", "ValueError"),
])
def test_collector_refusal_is_reported_not_raised(wired, error, status, reason):
    wired(Connection(stock=[key(1)]))
    result = run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=NOW, client="client",
                                                collect=collector([], error=error)))
    assert result == {"status": status, "stop_reason": reason, "targets": 1, "stock_targets": 1}


def test_a_slow_collector_is_cut_off(wired, monkeypatch):
    wired(Connection(stock=[key(1)]))
    monkeypatch.setattr(schedule, "RUN_TIMEOUT_SECONDS", 0.01)

    async def slow(*args, **options):
        await asyncio.sleep(1)

    result = run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=NOW, client="client",
                                                collect=slow))
    assert result == {"status": "TIMEOUT", "targets": 1, "stock_targets": 1}


def test_listing_outcomes_are_logged_without_the_seller(caplog):
    reference = {"provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "English",
                 "provider_id": "base1-4", "set_id": "base1", "set_name": "Base Set", "name": "Charizard",
                 "card_number": "4/102", "finish": "Holo", "rarity": "Rare", "evidence": {},
                 "reference_group_count": 1}

    def listing(index, title):
        return {"itemId": f"v1|{100000000000 + index}|0", "seller": {"username": f"secret-seller-{index}"},
                "title": title, "price": {"currency": "GBP", "value": "100.00"},
                "buyingOptions": ["FIXED_PRICE"], "itemLocation": {"country": "GB"},
                "shippingOptions": [{"shippingCost": {"currency": "GBP", "value": "0.00"}}],
                "condition": "Near Mint or Better",
                "localizedAspects": [{"name": "Set", "value": "Base Set"}]}

    details = (listing(1, "Pokemon Charizard 4/102 Base Set Holo Near Mint"),
               listing(2, "Pokemon Charizard 4/102 Base Set Holo Near Mint PSA 9"))
    estimate = schedule.estimate_reference_asking_price(reference, list(details), observed_at=NOW, now=NOW)
    with caplog.at_level("WARNING", logger=schedule.log.name):
        schedule.log_listing_outcomes(reference, details, estimate, NOW)
    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 3
    first, second = (json.loads(line.split(" ", 1)[1]) for line in lines[:2])
    assert first["decision"] == "ACCEPTED" and second["decision"] == "GRADED_OR_SLAB"
    assert first["card"] == "POKEMON_TCG/English/base1-4" and first["price"] == "100.00"
    assert first["specifics"] == {"set": "base set"}
    card = json.loads(lines[2].split(" ", 1)[1])
    assert lines[2].startswith("EBAY_ASKING_CARD ")
    assert card["status"] == "INSUFFICIENT_COMPARABLES" and card["listings_read"] == 2
    assert "secret-seller" not in "".join(lines)


def test_selection_sql_reads_only_and_keeps_the_collectors_cursor_order():
    for sql in (schedule.STATE_SQL, schedule.STOCK_SQL, schedule.STOCK_GUIDE_SQL, schedule.TOP_GUIDE_SQL,
                schedule.BUSY_SQL, schedule.VALID_SQL):
        lowered = " " + " ".join(sql.lower().split()) + " "
        assert not any(word in lowered for word in (" insert ", " update ", " delete ", " truncate "))
    assert "i.status='APPROVED'" in schedule.STOCK_SQL
    assert "(k->>0,k->>1,k->>2,k->>3)<=" in schedule.BUSY_SQL
    assert "expires_at>now()" in schedule.BUSY_SQL
    assert "release_date<=current_date" in schedule.VALID_SQL


# The owner's sharing rule (plan 23 WP-B1): stock, asked-for, then the claims.

OP, DBM, FW = "ONE_PIECE_CARD_GAME", "DRAGON_BALL_SUPER_MASTERS", "DRAGON_BALL_SUPER_FUSION_WORLD"
# Today's own figures say one call a card, so pacing leaves all 25 slots open.
OPEN = {"paced_requests": 100, "paced_targets": 100}


def bandai(number, system=OP, guide=0):
    return key(number, system=system, provider="Bandai Official", guide=guide)


def previous_targets(stock, guide, busy, valid):
    """The selection as it was before the sharing rule (main at c1ee956)."""
    busy_keys = {schedule._key(row) for row in busy}
    held = {schedule._key(row) for row in stock} - busy_keys
    ordered, seen = sorted(held), set(held)
    for row in sorted(guide, key=lambda row: (-row["guide_minor"], schedule._key(row))):
        if schedule._key(row) not in busy_keys and schedule._key(row) not in seen:
            seen.add(schedule._key(row))
            ordered.append(schedule._key(row))
    wanted = set(ordered[:max(schedule.VALIDATE_LIMIT, len(held))])
    ranked = sorted((row for row in valid if schedule._key(row) in wanted),
                    key=lambda row: (schedule._key(row) not in held, -row["guide_minor"], schedule._key(row)))
    return [list(schedule._key(row)) for row in ranked], held


def chosen(wired, connection, **options):
    wired(connection)
    calls = []
    summary = run(schedule.scheduled_asking_pass("pool", ACTOR, settings(), now=connection.now, client="client",
                                                 collect=collector(calls), **options))
    return (calls[0] if calls else None), summary


def test_every_scheduled_game_belongs_to_a_claim():
    assert all(schedule.claim_of(system) for system in schedule.SYSTEMS)
    assert schedule.TARGETS_PER_RUN == schedule.SLOTS_PER_RUN == 25


def test_one_game_alone_is_chosen_exactly_as_before(wired):
    stock = [key(n) for n in range(4)]
    guide = [key(n, guide=10_000 - n) for n in range(4, 300)]
    busy = [key(2), key(7)]
    connection = Connection(stock=stock, guide=guide, busy=busy)
    connection.state.update(OPEN)
    call, _ = chosen(wired, connection)
    before, _ = previous_targets(stock, guide, busy, stock + guide)
    assert call["reference_keys"] == before[:schedule.TARGETS_PER_RUN]


def test_four_games_match_the_previous_choice_apart_from_the_split_between_claims(wired):
    stock = [key(1), bandai(2), bandai(3, system=FW)]
    guide = ([key(n, guide=50_000 - 7 * n) for n in range(10, 150)]
             + [bandai(n, guide=49_000 - 11 * n) for n in range(200, 260)]
             + [bandai(n, system=DBM, guide=48_500 - 13 * n) for n in range(300, 340)]
             + [bandai(n, system=FW, guide=48_800 - 17 * n) for n in range(400, 440)])
    busy = [key(10), bandai(200), bandai(301, system=DBM)]
    connection = Connection(stock=stock, guide=guide, busy=busy)
    connection.state.update(OPEN)
    call, summary = chosen(wired, connection)
    targets = call["reference_keys"]
    before, held = previous_targets(stock, guide, busy, stock + guide)
    assert len(targets) == 25 and summary["stock_targets"] == 3

    # Stock: the same cards in the same order, ahead of everything else.
    assert targets[:3] == before[:3] and {tuple(target) for target in targets[:3]} == held
    # Each claim takes the next cards of its own lines in the previous order.
    rest = before[3:]
    pokemon = [target for target in rest if target[1] == "POKEMON_TCG"]
    others = [target for target in rest if target[1] in (OP, DBM, FW)]
    slots = summary["slots"]
    # 15% of 25 is 3.75 slots: three or four, by the run's place in the day (four at 09:15).
    assert slots == {"STOCK": 3, "POKEMON": 18, "ONE_PIECE_DRAGON_BALL": 4}
    assert targets[3:21] == pokemon[:18] and targets[21:] == others[:4]
    # One Piece and Dragon Ball share one claim, highest guide first across all three.
    assert {target[1] for target in targets[21:]} <= {OP, DBM, FW}
    # Nothing new is chosen: every target was a candidate before, and no busy card is.
    assert all(target in before for target in targets)
    assert not {tuple(target) for target in targets} & {schedule._key(row) for row in busy}


def test_a_line_keeps_its_share_when_another_line_holds_every_high_value(wired):
    # Before the rule, 300 Pokemon cards above every One Piece card meant no One Piece at all.
    guide = [key(n, guide=90_000 - n) for n in range(300)] + [bandai(n, guide=400 + n) for n in range(500, 540)]
    connection = Connection(guide=guide)
    connection.state.update(OPEN)
    call, summary = chosen(wired, connection)
    before, _ = previous_targets([], guide, [], guide)
    assert all(target[1] == "POKEMON_TCG" for target in before[:25])
    assert summary["slots"] == {"POKEMON": 21, "ONE_PIECE_DRAGON_BALL": 4}
    assert [target[3] for target in call["reference_keys"][21:]] == [
        "card-539", "card-538", "card-537", "card-536"]


@pytest.mark.parametrize("held_count", [1, 12, 25, 60])
def test_stock_is_never_displaced_by_asked_for_or_rotation_cards(wired, held_count):
    stock = [key(n) for n in range(held_count)]
    guide = [key(n, guide=99_000) for n in range(100, 400)] + [bandai(n, guide=99_000) for n in range(500, 800)]
    asked = [key(n) for n in range(900, 930)]

    async def asked_for(connection, now):
        return asked, 0

    connection = Connection(stock=stock, guide=guide, valid=stock + guide + asked)
    call, summary = chosen(wired, connection, asked_for=asked_for)
    targets = [tuple(target) for target in call["reference_keys"]]
    expected = min(held_count, 25)
    assert summary["stock_targets"] == summary["slots"]["STOCK"] == expected
    assert targets[:expected] == [schedule._key(row) for row in stock[:expected]]
    assert len(targets) <= 25
    if held_count < 25:
        # Asked-for cards follow stock, in the order their list gave.
        after = targets[expected:expected + summary["slots"]["ASKED_FOR"]]
        assert after == [schedule._key(row) for row in asked[:len(after)]] and after


def test_stock_is_served_even_when_pacing_leaves_no_room_for_rotation(wired):
    stock = [key(n) for n in range(20)]
    connection = Connection(stock=stock, guide=[key(n, guide=9_000) for n in range(100, 200)])
    connection.state.update(paced_requests=700, paced_targets=100)   # seven calls a card today
    call, summary = chosen(wired, connection)
    assert summary["slots"] == {"STOCK": 20} and len(call["reference_keys"]) == 20


def test_calls_per_card_comes_from_todays_own_runs():
    assert schedule.calls_per_slot(None, None) == schedule.DEFAULT_CALLS_PER_SLOT
    assert schedule.calls_per_slot(0, 50) == schedule.calls_per_slot(90, 0) == schedule.DEFAULT_CALLS_PER_SLOT
    assert schedule.calls_per_slot(300, 100) == 3
    sql = " ".join(schedule.STATE_SQL.split())
    assert "as paced_requests" in sql and "as paced_targets" in sql and "requests>0" in sql


def test_pacing_takes_fewer_rotation_cards_when_cards_cost_more_calls(wired):
    guide = [key(n, guide=9_000 - n) for n in range(100)]
    cheap = Connection(guide=guide)
    cheap.state.update(paced_requests=200, paced_targets=100)
    dear = Connection(guide=guide)
    dear.state.update(paced_requests=600, paced_targets=100)
    few = chosen(wired, dear)[0]["reference_keys"]
    schedule._pool_cache.update(read_at=None, rows=None)
    many = chosen(wired, cheap)[0]["reference_keys"]
    assert len(many) == 25 and 0 < len(few) < len(many) and few == many[:len(few)]


BEFORE_RELEASE = NOW.replace(hour=19, minute=45)
AFTER_RELEASE = NOW.replace(hour=20, minute=0)
HELD_ONLY = MAX_DAILY - schedule.DAILY_HEADROOM - 900


def test_the_held_back_calls_are_not_spent_on_stock_or_rotation_before_20_utc(wired):
    connection = Connection(used_today=HELD_ONLY, stock=[key(1)], guide=[key(9, guide=5000)], now=BEFORE_RELEASE)
    call, summary = chosen(wired, connection)
    assert call is None and summary is None
    # No slot was possible, so the selection reads were skipped too.
    assert connection.queries == ["state"]


def test_the_held_back_calls_serve_asked_for_cards_before_20_utc(wired):
    asked = [key(40), key(41)]

    async def asked_for(connection, now):
        return asked, 0

    connection = Connection(used_today=HELD_ONLY, stock=[key(1)], guide=[key(9, guide=5000)],
                            valid=asked + [key(1), key(9, guide=5000)], now=BEFORE_RELEASE)
    call, summary = chosen(wired, connection, asked_for=asked_for)
    assert [target[3] for target in call["reference_keys"]] == ["card-040", "card-041"]
    assert summary["slots"] == {"ASKED_FOR": 2} and summary["stock_targets"] == 0
    assert call["max_queries"] == schedule.MAX_QUERIES_PER_RUN


def test_the_held_back_calls_are_released_to_everyone_at_20_utc(wired):
    connection = Connection(used_today=HELD_ONLY, stock=[key(1)], guide=[key(9, guide=5000)], now=AFTER_RELEASE)
    call, summary = chosen(wired, connection)
    assert [target[3] for target in call["reference_keys"]] == ["card-001", "card-009"]
    assert summary["slots"] == {"STOCK": 1, "POKEMON": 1}


def test_a_run_may_not_reserve_calls_it_is_not_allowed_to_spend(wired):
    # 40 calls above the hold-back: stock and rotation cards may use those 40 only.
    connection = Connection(used_today=HELD_ONLY - 40, stock=[key(n) for n in range(8)], now=BEFORE_RELEASE)
    call, _ = chosen(wired, connection)
    assert call["max_queries"] == 40
    assert schedule.run_call_limit({"STOCK": 5}, 0, NOW) == schedule.MAX_QUERIES_PER_RUN
    assert schedule.run_call_limit({"ASKED_FOR": 1}, HELD_ONLY, BEFORE_RELEASE) == schedule.MAX_QUERIES_PER_RUN
    assert schedule.run_call_limit({"ASKED_FOR": 1}, HELD_ONLY + 890, BEFORE_RELEASE) == 10
    assert schedule.run_call_limit({"STOCK": 1}, HELD_ONLY + 500, AFTER_RELEASE) == schedule.MAX_QUERIES_PER_RUN


def test_asked_for_cards_that_are_busy_or_already_stock_are_not_asked_twice(wired):
    asked = [key(1), key(40), key(41)]

    async def asked_for(connection, now):
        return asked, 0

    connection = Connection(stock=[key(1)], busy=[key(41)], valid=asked)
    call, summary = chosen(wired, connection, asked_for=asked_for)
    assert [target[3] for target in call["reference_keys"]] == ["card-001", "card-040"]
    assert summary["slots"] == {"STOCK": 1, "ASKED_FOR": 1}


def test_the_asked_for_list_is_empty_until_a_later_package_fills_it():
    assert run(schedule.no_asked_for(None, NOW)) == ([], 0)


def test_the_summary_carries_the_receipt_per_line():
    by_line = {"POKEMON_TCG": {"targets": 2, "requests": 7, "searched": 2, "priced": 1, "insufficient": 1}}
    report = {"status": "COMPLETE", "run_id": "run", "session_requests": 7, "by_line": by_line,
              "stats": {"collected": 2, "matched": 1, "written": 1}, "rejections": {"X": 1}}
    summary = schedule.run_summary(report, 2, 1, {"STOCK": 1, "POKEMON": 1, "ASKED_FOR": 0})
    assert summary["by_line"] == by_line and summary["slots"] == {"STOCK": 1, "POKEMON": 1}
    assert schedule.run_summary({}, 0, 0)["by_line"] == {} and schedule.run_summary({}, 0, 0)["slots"] == {}
