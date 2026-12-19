"""Football listing sweep (19 Dec 2026): strict title matcher, paging, budget, storage rules."""
import asyncio
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import football_listing_sweep as sweep
from app.catalogue_asking import StopPass
from app.ebay_official_client import EbayApiError, EbayOfficialClient

NOW = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261219140000_football_listing_observations.sql"


def card(checklist_id, athlete, number, team="Arsenal", **changes):
    value = {"checklist_id": checklist_id, "athlete": athlete, "card_number": number, "team": team,
             "print_run": None, "variation": None, "is_rookie": False, "is_autograph": False,
             "is_memorabilia": False, "is_short_print": False, "image_url": None}
    value.update(changes)
    return value


def subset(set_id, name, cards, product="Topps Chrome UEFA Club Competitions", season="2024-25"):
    return {"set_id": set_id, "subset": name, "parallel": name, "kind": "BASE" if name == "Base" else "INSERT",
            "product_line": product, "season": season, "manufacturer": "Topps", "cards": cards}


def line(**changes):
    value = {
        "season": "2024-25", "line_slug": "topps-chrome-uefa-club-competitions", "manufacturer": "Topps",
        "line_name": "2024-25 Topps Chrome UEFA Club Competitions",
        "subsets": [
            subset(100, "Base", [card(1, "Bukayo Saka", "12"), card(2, "Declan Rice", "41"),
                                 card(3, "Arsenal", "99"), card(7, "Gabriel", "6"),
                                 card(8, "Gabriel Martinelli", "11")]),
            subset(101, "Refractor Wave", [card(4, "Bukayo Saka", "12")]),
            subset(102, "Future Stars", [card(5, "Bukayo Saka", "FS-3", is_rookie=True)]),
            subset(103, "Chrome Autographs", [card(6, "Bukayo Saka", "CA-BS", is_autograph=True)]),
        ],
        "parallels": [
            {"name": "Refractor", "set_id": 200, "parent_set_id": 100, "print_run": None, "numbers": None},
            {"name": "Gold Refractor", "set_id": 201, "parent_set_id": 100, "print_run": 50, "numbers": None},
            {"name": "Red Refractor", "set_id": 202, "parent_set_id": 100, "print_run": 5, "numbers": ["41"]},
            {"name": "Gold", "set_id": 203, "parent_set_id": 102, "print_run": 50, "numbers": None},
        ]}
    value.update(changes)
    return value


SISTERS = ["2024-25 Topps Chrome UEFA Club Competitions", "2024-25 Topps Chrome UEFA Club Competitions Sapphire",
           "2024-25 Topps UEFA Club Competitions"]
INDEX = sweep.LineIndex(line(), SISTERS)
LINE = "2024-25 Topps Chrome UEFA Club Competitions"


def listing(title, seller="seller-a", price="6.00", item=None, **changes):
    row = {"itemId": f"v1|{item or abs(hash((title, seller, price))) % 10**11 + 10**11}|0", "title": title,
           "price": {"value": price, "currency": "GBP"}, "buyingOptions": ["FIXED_PRICE"],
           "itemLocation": {"country": "GB"}, "seller": {"username": seller},
           "shippingOptions": [{"shippingCost": {"value": "1.20", "currency": "GBP"}}],
           "condition": "Ungraded", "conditionId": "4000"}
    row.update({{"money": "price", "who": "seller"}.get(key, key): value for key, value in changes.items()})
    return row


def match(title, **changes):
    return sweep.match_listing(listing(title, **changes), INDEX, now=NOW)


# --- switch -------------------------------------------------------------------------------------------

def test_switch_defaults_off_and_is_read_fail_safe():
    from app import settings as settings_module
    defaults = {f.name: f.default for f in fields(settings_module.Settings)}
    assert defaults["football_listing_sweep_enabled"] is False
    assert defaults["football_listing_sweep_daily_calls"] == 300
    source = Path(settings_module.__file__).read_text(encoding="utf-8")
    assert '_failsafe_boolean("TCG_FOOTBALL_LISTING_SWEEP_ENABLED", False)' in source
    assert sweep.enabled(SimpleNamespace()) is False
    assert sweep.enabled(SimpleNamespace(football_listing_sweep_enabled="true")) is False
    assert sweep.daily_calls(SimpleNamespace(football_listing_sweep_daily_calls=99999)) == 0
    assert sweep.daily_calls(SimpleNamespace(football_listing_sweep_daily_calls=True)) == 0


def test_run_once_does_nothing_while_off():
    report = asyncio.run(sweep.run_once(None, "11111111-1111-1111-1111-111111111111", SimpleNamespace()))
    assert report == {"status": "DISABLED"}


# --- matcher: happy paths -----------------------------------------------------------------------------

def test_base_card():
    observation, reason = match(f"{LINE} Bukayo Saka #12 Arsenal")
    assert reason is None
    assert observation["provider_card_id"] == "sportscardchecklist:1"
    assert (observation["subset"], observation["parallel"], observation["print_run"]) == (None, None, None)
    assert (observation["price_gbp_minor"], observation["shipping_gbp_minor"]) == (600, 120)
    assert observation["match_basis"] == "EBAY_UK_TITLE_V1" and len(observation["seller_hash"]) == 64
    assert "seller-a" not in str(observation)


def test_parallel_by_name_and_print_run():
    observation, reason = match(f"{LINE} Bukayo Saka #12 Gold Refractor /50")
    assert reason is None
    assert (observation["checklist_id"], observation["parallel"], observation["parallel_set_id"],
            observation["print_run"]) == (1, "Gold Refractor", 201, 50)
    observation, _ = match(f"{LINE} Bukayo Saka #12 Refractors")
    assert observation["parallel"] == "Refractor" and observation["print_run"] is None


def test_subset_stored_as_its_own_rows_wins_over_the_base_card():
    observation, reason = match(f"{LINE} Bukayo Saka #12 Wave Refractor")
    assert reason is None and (observation["checklist_id"], observation["subset"]) == (4, "Refractor Wave")
    assert observation["parallel"] is None


def test_insert_its_parallel_and_rookie_flag():
    observation, reason = match(f"Bukayo Saka Future Stars #FS-3 Gold 12/50 {LINE} RC")
    assert reason is None
    assert (observation["checklist_id"], observation["subset"], observation["parallel"], observation["print_run"],
            observation["is_rookie"]) == (5, "Future Stars", "Gold", 50, True)


def test_autograph_needs_an_autograph_word():
    observation, reason = match(f"{LINE} Bukayo Saka Auto CA-BS")
    assert reason is None and observation["is_autograph"] is True and observation["checklist_id"] == 6
    assert match(f"{LINE} Bukayo Saka CA-BS")[1] == "SUBSET_NOT_NAMED"


def test_slab_keeps_its_grade_and_an_unclear_slab_is_refused():
    observation, reason = match(f"PSA 10 {LINE} Bukayo Saka #12")
    assert reason is None and (observation["grade_company"], observation["grade"]) == ("PSA", "10")
    assert match(f"Graded {LINE} Bukayo Saka #12")[1] == "GRADED_UNCLEAR"
    assert match(f"PSA 9 BGS 9.5 {LINE} Bukayo Saka #12")[1] == "GRADED_UNCLEAR"


def test_longer_name_wins_and_a_second_player_cannot_make_two_cards():
    observation, reason = match(f"{LINE} Gabriel Martinelli #11")
    assert reason is None and observation["checklist_id"] == 8
    assert match(f"{LINE} Bukayo Saka #12 Declan Rice #41")[1] == "CARD_AMBIGUOUS"


# --- matcher: identity is never guessed ---------------------------------------------------------------

@pytest.mark.parametrize("title,reason", [
    (f"{LINE} Bukayo Saka Arsenal", "CARD_NUMBER_NOT_WRITTEN"),
    (f"{LINE} Bukayo Saka #13", "CARD_NUMBER_MISMATCH"),
    ("Topps Chrome UEFA Club Competitions Bukayo Saka #12", "SEASON_NOT_WRITTEN"),
    ("2023-24 Topps Chrome UEFA Club Competitions Bukayo Saka #12", "SEASON_MISMATCH"),
    ("2024-25 Topps UEFA Club Competitions Bukayo Saka #12", "LINE_NOT_WRITTEN"),
    ("2024-25 Topps Chrome UCC Bukayo Saka #12", "LINE_NOT_WRITTEN"),
    (f"{LINE} Sapphire Bukayo Saka #12", "SISTER_LINE"),
    (f"{LINE} Martin Odegaard #12", "PLAYER_NOT_FOUND"),
    (f"{LINE} Bukayo Saka #12 Orange Refractor", "PARALLEL_MISMATCH"),
    (f"{LINE} Bukayo Saka #12 Red Refractor /5", "PARALLEL_MISMATCH"),   # that parallel is card 41 only
    (f"{LINE} Bukayo Saka #12 Gold Refractor /25", "PARALLEL_MISMATCH"),
    (f"{LINE} Bukayo Saka #12 /99", "PRINT_RUN_MISMATCH"),
    (f"{LINE} Bukayo Saka #12 Auto", "PARALLEL_MISMATCH"),
    (f"{LINE} Bukayo Saka #12 x2", "MULTI_ITEM_OR_NOT_THE_CARD"),
    (f"{LINE} Bukayo Saka #12 sticker", "MULTI_ITEM_OR_NOT_THE_CARD"),
    (f"{LINE} Bukayo Saka #12 job lot", "MULTI_ITEM_OR_NOT_THE_CARD"),
    (f"{LINE} Arsenal Team Badge #99", "PLAYER_NOT_FOUND"),               # club cards are never matched
    ("", "MISSING_TITLE"),
])
def test_refusals(title, reason):
    assert match(title) == (None, reason)


def test_a_base_card_never_takes_a_parallel_listing_or_the_reverse():
    base, _ = match(f"{LINE} Declan Rice #41")
    red, _ = match(f"{LINE} Declan Rice #41 Red Refractor /5")
    assert (base["parallel"], red["parallel"], red["print_run"]) == (None, "Red Refractor", 5)
    assert base["provider_card_id"] == red["provider_card_id"] == "sportscardchecklist:2"


def test_a_parallel_no_word_can_tell_from_the_card_makes_it_ambiguous():
    lines = line()
    lines["parallels"].append({"name": "Chrome", "set_id": 299, "parent_set_id": 100, "print_run": None,
                               "numbers": None})
    index = sweep.LineIndex(lines, SISTERS)
    assert sweep.match_listing(listing(f"{LINE} Bukayo Saka #12"), index, now=NOW) == (None, "PARALLEL_AMBIGUOUS")


@pytest.mark.parametrize("change,reason", [
    ({"buyingOptions": ["AUCTION"]}, "NOT_FIXED_PRICE"),
    ({"itemLocation": {"country": "US"}}, "NON_GB_OR_UNKNOWN_LOCATION"),
    ({"money": {"value": "6.00", "currency": "USD"}}, "INVALID_GBP_PRICE"),
    ({"money": {"value": "nan", "currency": "GBP"}}, "INVALID_GBP_PRICE"),
    ({"shippingOptions": []}, "UNKNOWN_OR_INVALID_SHIPPING"),
    ({"who": {}}, "MISSING_SELLER_ID"),
    ({"itemId": None}, "MISSING_ITEM_ID"),
])
def test_invalid_provider_data_is_refused(change, reason):
    assert match(f"{LINE} Bukayo Saka #12", **change) == (None, reason)


def test_page_counts_an_item_once_and_survives_bad_rows():
    rows = [listing(f"{LINE} Bukayo Saka #12", item=1), listing(f"{LINE} Bukayo Saka #12", item=1),
            "not a row", None, listing(f"{LINE} Declan Rice #41", item=2), {"title": 7}]
    observations, rejected = sweep.match_page(rows, INDEX, now=NOW)
    assert [o["checklist_id"] for o in observations] == [1, 2]
    assert rejected == {"DUPLICATE_ITEM": 1, "INVALID_ROW": 2, "MISSING_TITLE": 1}


def test_checklist_rows_that_are_not_cards_are_left_out_of_the_index():
    bad = line(subsets=[subset(100, "Base", [card(1, "Bukayo Saka (do not use)", "12"), card("x", "A B", "1"),
                                             card(3, "", "2"), card(4, "Declan Rice", " ")])])
    assert sweep.LineIndex(bad, SISTERS).card_count == 0


# --- tiers --------------------------------------------------------------------------------------------

def test_tier_summary_needs_three_sellers_and_leaves_slabs_out():
    rows = [match(f"{LINE} Bukayo Saka #12", seller=f"s{i}", price=price)[0]
            for i, price in enumerate(("1.00", "2.00", "3.00"))]
    rows.append(match(f"PSA 10 {LINE} Bukayo Saka #12", seller="s9", price="90.00")[0])
    rows += [match(f"{LINE} Declan Rice #41 Refractor", seller="s1", price="5.00")[0]]
    summary = sweep.tier_summary(rows)
    assert len(summary) == 1
    assert (summary[0]["listings"], summary[0]["sellers"], summary[0]["median_minor"]) == (3, 3, 320)
    assert summary[0]["parallel"] is None and "not sold" in summary[0]["basis"]


# --- order of work ------------------------------------------------------------------------------------

def test_plan_order_and_rest_after_a_full_sweep():
    keys = [("2024-25", "a"), ("2025-26", "b"), ("2025-26", "c"), ("2023", "d"), ("2024-25", "e"), ("2026", "f")]
    state = {("2024-25", "a"): {"next_offset": 400, "last_completed_at": None},
             ("2025-26", "c"): {"next_offset": 0, "last_completed_at": NOW - timedelta(days=2)},
             ("2023", "d"): {"next_offset": 0, "last_completed_at": NOW - timedelta(days=9)},
             ("2024-25", "e"): {"next_offset": 0, "last_completed_at": NOW - timedelta(days=30)}}
    assert sweep.plan_lines(keys, state, NOW) == [
        ("2024-25", "a"), ("2026", "f"), ("2025-26", "b"), ("2024-25", "e"), ("2023", "d")]
    assert sweep.plan_lines(keys, state, NOW, demand=[("2023", "d")])[0] == ("2023", "d")


# --- paging, budget, failures -------------------------------------------------------------------------

class Session:
    def __init__(self, refuse_after=None, fail_save=False):
        self.reserved, self.pages, self.stored_items = 0, [], set()
        self.refuse_after, self.fail_save = refuse_after, fail_save

    async def reserve(self):
        if self.refuse_after is not None and self.reserved >= self.refuse_after:
            raise StopPass("LEDGER_RESERVATION_REFUSED")
        self.reserved += 1

    async def save_page(self, index, observations, observed, position):
        if self.fail_save:
            raise RuntimeError("database gone")
        new = {o["item_id"] for o in observations} - self.stored_items
        self.stored_items |= new
        self.pages.append((index.line_slug, dict(position)))
        return len(new)


class Client:
    def __init__(self, pages, total=None, fail_at=None):
        self.pages, self.total, self.fail_at, self.calls = pages, total, fail_at, []

    async def search_items(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_at is not None and len(self.calls) > self.fail_at:
            raise EbayApiError("eBay Browse request failed", status_code=500, retryable=True)
        page = self.pages[kwargs["offset"] // sweep.PAGE_SIZE] if kwargs["offset"] // sweep.PAGE_SIZE < len(self.pages) else []
        if not isinstance(page, list):
            return page
        total = self.total if self.total is not None else sum(len(p) for p in self.pages)
        return {"total": total, "itemSummaries": page}


def full_page(start):
    return [listing(f"{LINE} Bukayo Saka #12", seller=f"s{start + i}", item=start + i) for i in range(sweep.PAGE_SIZE)]


def run_pass(session, client, state=None, max_calls=30):
    return asyncio.run(sweep.sweep_pass(session, client, [INDEX], state or {}, max_calls, clock=lambda: NOW))


def test_pages_to_the_end_and_marks_the_line_complete():
    session, client = Session(), Client([full_page(1), full_page(1000), [listing(f"{LINE} Declan Rice #41", item=5000)]])
    report = run_pass(session, client)
    assert (report["status"], report["requests"], report["listings"], report["stored"]) == ("COMPLETE", 3, 401, 401)
    assert [call["offset"] for call in client.calls] == [0, 200, 400]
    assert client.calls[0]["query"] == LINE and client.calls[0]["limit"] == 200
    assert client.calls[0]["fixed_price_only"] is True and client.calls[0]["item_location_country"] == "GB"
    assert session.pages[-1][1]["completed"] is True and session.pages[-1][1]["next_offset"] == 0
    assert session.pages[0][1] == {"next_offset": 200, "completed": False, "total": 401, "truncated": False,
                                   "listings": 200, "matched": 200}


def test_retry_of_the_same_page_stores_nothing_twice():
    session = Session()
    first = run_pass(session, Client([full_page(1)]))
    again = run_pass(session, Client([full_page(1)]))
    assert (first["stored"], again["stored"], again["matched"]) == (200, 0, 200)


def test_stops_at_the_call_limit_and_resumes_from_the_saved_offset():
    session, client = Session(), Client([full_page(1), full_page(1000), full_page(2000)], total=5000)
    report = run_pass(session, client, max_calls=2)
    assert (report["requests"], session.pages[-1][1]["next_offset"]) == (2, 400)
    resumed = Client([full_page(1), full_page(1000), full_page(2000)], total=5000)
    run_pass(Session(), resumed, state={("2024-25", INDEX.line_slug): {"next_offset": 400}}, max_calls=1)
    assert [call["offset"] for call in resumed.calls] == [400]


def test_one_line_cannot_take_more_than_its_share_of_a_pass():
    session = Session()
    report = run_pass(session, Client([full_page(i * 1000) for i in range(20)], total=9000))
    assert report["requests"] == sweep.LINE_MAX_CALLS_PER_PASS


def test_never_asks_past_ebays_ten_thousand_results():
    session, client = Session(), Client([], total=250_000)
    run_pass(session, client, state={("2024-25", INDEX.line_slug): {"next_offset": 9800}})
    assert [call["offset"] for call in client.calls] == [9800]
    assert session.pages[-1][1]["completed"] is True and session.pages[-1][1]["truncated"] is True
    with pytest.raises(ValueError):
        asyncio.run(EbayOfficialClient(client_id="x", client_secret="y").search_items(
            query="q", limit=200, offset=10_000))


def test_provider_failure_keeps_saved_pages_and_stops_with_a_receipt():
    session, client = Session(), Client([full_page(1), full_page(1000)], total=5000, fail_at=1)
    report = run_pass(session, client)
    assert (report["status"], report["stop_reason"], report["provider_status"]) == ("STOPPED", "EBAY_PROVIDER_ERROR", 500)
    assert (report["requests"], report["stored"], len(session.pages)) == (2, 200, 1)
    assert session.pages[0][1]["next_offset"] == 200


@pytest.mark.parametrize("payload", [None, {"itemSummaries": "x", "total": 1}, {"itemSummaries": [], "total": "9"},
                                     {"itemSummaries": [{}] * 201, "total": 201}, {"itemSummaries": []}])
def test_invalid_provider_payload_stores_nothing(payload):
    session = Session()
    report = run_pass(session, Client([payload] if payload is not None else [SimpleNamespace()]))
    if payload == {"itemSummaries": []}:  # no listings at all is a valid, complete answer
        assert report["status"] == "COMPLETE" and session.pages[0][1]["completed"] is True
    else:
        assert (report["status"], report["stop_reason"], session.pages) == ("STOPPED", "INVALID_BROWSE_SUMMARIES", [])


def test_ledger_refusal_fails_closed_before_any_request():
    session, client = Session(refuse_after=0), Client([full_page(1)])
    report = run_pass(session, client)
    assert (report["status"], report["stop_reason"], client.calls) == ("STOPPED", "LEDGER_RESERVATION_REFUSED", [])


def test_storage_failure_is_reported_not_raised():
    report = run_pass(Session(fail_save=True), Client([full_page(1)]))
    assert (report["status"], report["error_class"], report["requests"]) == ("FAILED", "RuntimeError", 1)


# --- migration ----------------------------------------------------------------------------------------

def test_migration_rules():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.count("begin;") >= 1 and sql.rstrip().endswith("commit;")
    for needed in ("FOOTBALL_LISTING_OBSERVATIONS_ARE_APPEND_ONLY", "FOOTBALL_LISTING_ACTIVE_ADMIN_RUN_REQUIRED",
                   "unique(item_id,observed_on)", "force row level security", "price_basis='ASKING'",
                   "references tcg.reference_asking_runs(id)", "match_basis='EBAY_UK_TITLE_V1'",
                   "from public,anon,authenticated,service_role,tcg_api"):
        assert needed in sql, needed
    assert "drop table" not in sql.split("begin;", 2)[-1].lower()  # only the commented rollback drops
    # The app has no table write of its own: one SECURITY DEFINER call, platform admin only.
    assert "grant select on tcg.football_listing_observations,tcg.football_listing_sweep_state to tcg_api" in sql
    assert "insert" not in " ".join(line for line in sql.splitlines() if line.startswith("grant"))
    assert "FOOTBALL_LISTING_ADMIN_REQUIRED" in sql and "on conflict (item_id,observed_on) do nothing" in sql
    assert "grant execute on function tcg.record_football_listing_page(" in sql
    function = sql.split("create or replace function tcg.record_football_listing_page", 1)[1]
    for column in sweep.COLUMNS:
        assert f"x.{column}" in function and f" {column} " in sql, column
    assert sweep.RECORD_SQL.count("$") == 11 and "record_football_listing_page" in sweep.READY_SQL


def test_postgres_session_sends_only_known_columns_and_checks_the_count():
    class Connection:
        def __init__(self, answer):
            self.answer, self.calls = answer, []

        async def fetchval(self, sql, *args):
            self.calls.append((sql, args))
            return self.answer

    class Transaction:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    observation, _ = match(f"{LINE} Bukayo Saka #12")
    position = {"next_offset": 200, "completed": False, "total": 900, "truncated": False, "listings": 200,
                "matched": 1}
    for answer, ok in ((1, True), (0, True), (2, False), (None, False)):
        connection = Connection(answer)
        session = sweep.PgSession(connection, "11111111-1111-1111-1111-111111111111", "run")
        session.store = SimpleNamespace(transaction=Transaction)
        call = session.save_page(INDEX, [dict(observation, extra="x")], NOW, position)
        if ok:
            assert asyncio.run(call) == answer
            sql, args = connection.calls[0]
            assert sql == sweep.RECORD_SQL and args[3:] == ("2024-25", INDEX.line_slug, 200, False, 900, False, 200, 1)
            assert '"extra"' not in args[2] and '"season"' not in args[2]
        else:
            with pytest.raises(StopPass):
                asyncio.run(call)
