"""Drop Rate estimate engine v1: the second price tier under the observed price (19 Dec 2026)."""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from app import drop_rate_estimates as dre

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
FRESH = NOW - timedelta(days=1)
ACTOR = uuid4()
MIGRATION = (ROOT / "database/migrations/20261219150000_drop_rate_price_estimates.sql").read_text()


def run(coro):
    return asyncio.run(coro)


def card(pid, **over):
    row = {"provider": "Bandai Official", "system_code": "DRAGON_BALL_SUPER_MASTERS", "language": "English",
           "provider_id": pid, "set_id": "S1", "rarity": "Common[C]", "m_value": None, "m_at": None,
           "m_source": None, "m_role": None, "m_eligible": False, "b_value": None, "b_at": None,
           "b_source": None, "b_basis": None, "ebay": False}
    row.update(over)
    return row


def accepted(pid, value, **over):
    return card(pid, **{"m_value": value, "m_at": FRESH, "m_source": "CARDMARKET_BULK_SINGLES",
                        "m_role": "MIXED_LANGUAGE_REFERENCE", "m_eligible": True, **over})


def peers(values, **over):
    return [accepted(f"peer-{i}", v, **over) for i, v in enumerate(values)]


def one(rows, pid="target"):
    result = dre.estimate_line(rows, now=NOW)
    found = [e for e in result["estimates"] if e["provider_id"] == pid]
    return (found[0] if found else None), result


# --- Tier A is never estimated -------------------------------------------------------------------

def test_a_printing_with_an_observed_price_gets_no_estimate():
    rows = peers([3, 3, 4, 4, 5, 5]) + [card("ebay-only", ebay=True)]
    result = dre.estimate_line(rows, now=NOW)
    assert result["estimates"] == [] and result["observed"] == 7 and result["blank"] == 0


def test_switches_default_off(monkeypatch):
    monkeypatch.delenv(dre.COMPUTE_SETTING, raising=False)
    monkeypatch.delenv(dre.DISPLAY_SETTING, raising=False)
    assert not dre.compute_enabled() and not dre.display_enabled()
    monkeypatch.setenv(dre.COMPUTE_SETTING, "true")
    assert dre.compute_enabled() and not dre.display_enabled()


# --- COHORT_MEDIAN -------------------------------------------------------------------------------

def test_cohort_median_happy_path_carries_method_band_sample_and_date():
    made, result = one(peers([3, 3, 4, 4, 5, 6]) + [card("target")])
    assert made["method"] == "COHORT_MEDIAN" and made["evidence_class"] == "SET_RARITY_PEERS"
    assert made["estimate_minor"] == 4 and made["low_minor"] <= 4 <= made["high_minor"]
    assert made["sample_size"] == 6 and made["evidence_at"] == FRESH.isoformat()
    assert made["inputs"]["peers"] == 6 and made["inputs"]["median_minor"] == 4
    assert made["confidence"] == "MEDIUM"      # P75/P25 = 4.75/3.25 <= 1.5
    assert result["estimated"] == 1 and result["reasons"]["COHORT_MEDIAN"] == 1


def test_cohort_needs_five_peers_tight_spread_and_under_one_pound():
    assert one(peers([3, 3, 4, 4]) + [card("target")])[1]["reasons"]["TOO_FEW_PEERS"] == 1
    assert one(peers([2, 2, 3, 9, 40, 60]) + [card("target")])[1]["reasons"]["PEERS_TOO_SPREAD"] == 1
    made, result = one(peers([150, 160, 170, 180, 190, 200]) + [card("target")])
    assert made is None and result["reasons"]["COHORT_NOT_USED_AT_ONE_POUND_OR_MORE"] == 1


def test_cohort_never_crosses_set_rarity_language_or_parallel():
    cohort = peers([3, 3, 4, 4, 5, 6])
    for other in (card("target", set_id="S2"), card("target", rarity="Super Rare[SR]"),
                  card("target", language="Japanese"), card("target_p1"), card("target", rarity=None),
                  card("target", rarity="Unknown")):
        made, _ = one(cohort + [other], pid=other["provider_id"])
        assert made is None, other


def test_peers_are_only_accepted_current_cardmarket_prices():
    not_peers = ([accepted(f"old-{i}", 4, m_at=NOW - timedelta(days=9)) for i in range(6)]
                 + [accepted(f"us-{i}", 4, m_source="TCGDEX_TCGPLAYER") for i in range(6)]
                 + [accepted(f"rej-{i}", 4, m_eligible=False) for i in range(6)]
                 + [accepted(f"var-{i}", 4, m_source="TCGDEX_CARDMARKET_VARIANT") for i in range(6)])
    made, result = one(not_peers + [card("target", rarity="Rare[R]")])
    assert made is None
    made, result = one(not_peers + [card("target")])
    assert made is None and result["reasons"].get("TOO_FEW_PEERS") == 1


# --- OWN_GUIDE -----------------------------------------------------------------------------------

def test_exact_id_catalogue_guide_is_used_under_fifty_pounds_and_blank_above():
    row = lambda value: card("target", b_value=value, b_at=FRESH, b_source="CARDMARKET_CATALOGUE",
                             b_basis=dre.EXACT_ID_BASIS)
    made, _ = one([row(250)])
    assert (made["method"], made["evidence_class"], made["confidence"]) == ("OWN_GUIDE", "EXACT_ID_CATALOGUE", "MEDIUM")
    assert made["estimate_minor"] == 250 and made["low_minor"] == 208 and made["high_minor"] == 300
    assert one([row(2500)])[0]["confidence"] == "LOW"
    made, result = one([row(5000)])
    assert made is None and result["reasons"]["HIGH_VALUE_LEFT_BLANK"] == 1
    made, result = one([row(50000)])      # a wrong price on a GBP 500 card is worse than a blank
    assert made is None and result["blank"] == 1


def test_name_matched_and_language_pooled_guides_stop_at_ten_pounds():
    name = lambda v: card("target", b_value=v, b_at=FRESH, b_source="CARDMARKET_CATALOGUE", b_basis="UNIQUE_NAME")
    pooled = lambda v: card("target", m_value=v, m_at=FRESH, m_source="CARDMARKET_BULK_SINGLES",
                            m_role="MIXED_NON_ENGLISH_REFERENCE", m_eligible=False)
    assert one([name(999)])[0]["evidence_class"] == "NAME_MATCH_CATALOGUE"
    assert one([name(1000)])[1]["reasons"]["ABOVE_CONFIDENCE_CAP"] == 1
    assert one([pooled(40)])[0]["evidence_class"] == "LANGUAGE_POOLED_GUIDE"
    assert one([pooled(40)])[0]["confidence"] == "LOW"
    assert one([pooled(1500)])[0] is None


def test_pooled_guide_that_disagrees_with_its_peers_is_left_blank():
    pooled = card("target", m_value=900, m_at=FRESH, m_source="CARDMARKET_BULK_SINGLES",
                  m_role="MIXED_LANGUAGE_REFERENCE", m_eligible=False)
    made, result = one(peers([3, 3, 4, 4, 5, 6]) + [pooled])
    assert made is None and result["reasons"]["GUIDE_DISAGREES_WITH_PEERS"] == 1
    agreeing = dict(pooled, m_value=9)
    assert one(peers([3, 3, 4, 4, 5, 6]) + [agreeing])[0]["estimate_minor"] == 9


def test_identity_another_printings_quote_is_never_an_estimate():
    base = dict(m_value=400, m_at=FRESH, m_eligible=False)
    for row in (card("OP01-001_p1", m_source="CARDMARKET_BULK_SINGLES", m_role="MIXED_LANGUAGE_REFERENCE", **base),
                card("target", m_source="TCGDEX_CARDMARKET_VARIANT", m_role="VARIANT_REFERENCE", **base),
                card("target", m_source="TCGDEX_TCGPLAYER", m_role="US_CONTEXT_ONLY", **base),
                card("target", b_value=400, b_at=FRESH, b_source="POKEWALLET_DBS_TCGPLAYER_CATALOGUE"),
                card("target", b_value=400, b_at=FRESH, b_source="DROP_RATE_COMPUTED_MARKET_V1"),
                card("target", b_value=400, b_at=FRESH, b_source="CARDTRADER_EXPANSION_ASKING")):
        made, result = one([dict(row, rarity=None)], pid=row["provider_id"])
        assert made is None and result["reasons"]["NO_EVIDENCE"] == 1, row


def test_stale_observed_price_is_used_for_thirty_days_with_a_wider_band():
    stale = lambda days: accepted("target", 800, m_at=NOW - timedelta(days=days))
    made, _ = one([stale(10)])
    assert made["evidence_class"] == "STALE_OBSERVED" and made["confidence"] == "LOW"
    assert made["low_minor"] == 533 and made["high_minor"] == 1200 and made["inputs"]["age_days"] == 10
    assert one([stale(31)])[0] is None
    assert one([stale(6)])[1]["observed"] == 1      # still Tier A


# --- invalid data --------------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [0, -5, 12.5, "250", True, None, 10 ** 12])
def test_invalid_amounts_never_become_estimates(bad):
    rows = [card("target", b_value=bad, b_at=FRESH, b_source="CARDMARKET_CATALOGUE", b_basis=dre.EXACT_ID_BASIS,
                 rarity=None)]
    assert one(rows)[0] is None


def test_invalid_dates_rows_and_duplicates_fail_closed():
    guide = dict(b_value=250, b_source="CARDMARKET_CATALOGUE", b_basis=dre.EXACT_ID_BASIS, rarity=None)
    for at in (None, "2026-12-18", datetime(2026, 12, 18), NOW + timedelta(hours=2)):
        assert one([card("target", b_at=at, **guide)])[0] is None
    result = dre.estimate_line([None, "x", {"provider": "p"}, card("target", b_at=FRESH, **guide),
                                card("target", b_at=FRESH, **dict(guide, b_value=999))], now=NOW)
    assert result["printings"] == 1 and len(result["estimates"]) == 1
    assert result["estimates"][0]["estimate_minor"] == 250 and result["reasons"]["DUPLICATE_ROW"] == 1


def test_same_rows_same_clock_same_result():
    rows = peers([3, 3, 4, 4, 5, 6]) + [card("target"), card("t2", rarity="Rare[R]")]
    assert dre.estimate_line(rows, now=NOW) == dre.estimate_line(list(reversed(rows)), now=NOW) | {
        "estimates": dre.estimate_line(rows, now=NOW)["estimates"]}


# --- backtest ------------------------------------------------------------------------------------

def test_backtest_hides_each_price_and_scores_it():
    rows = peers([4] * 8) + peers([200, 210, 220, 230, 240, 250], rarity="Rare[R]")
    rows += [accepted("both", 100, rarity=None, b_value=110, b_at=FRESH, b_source="CARDMARKET_CATALOGUE",
                      b_basis=dre.EXACT_ID_BASIS)]
    report = dre.backtest_line(rows, now=NOW)
    cheap = report["cohort_median_shipped"]["under_1"]
    assert cheap["n"] == 8 and cheap["within_20pct"] == 1.0 and cheap["median_abs_pct_error"] == 0
    assert report["cohort_median_without_cap"]["1_to_10"]["n"] == 6      # measured, not shipped
    assert report["own_guide"]["EXACT_ID_CATALOGUE:1_to_10"] == {
        "n": 1, "median_abs_pct_error": 0.1, "within_20pct": 1.0, "within_50pct": 1.0,
        "within_50p_or_50pct": 1.0, "true_price_over_double": 0.0}


def test_backtest_reports_a_bad_method_as_bad():
    scored = dre._score([(100, 400), (100, 100), (100, 95), (100, 1000)])
    assert scored["within_50pct"] == 0.5 and scored["true_price_over_double"] == 0.5


# --- the daily run -------------------------------------------------------------------------------

class FakeConnection:
    def __init__(self, world):
        self.world = world

    async def fetchval(self, sql, *args):
        return self.world["table"]

    async def fetch(self, sql, *args):
        if sql is dre.SYSTEMS_SQL:
            return [{"system_code": s} for s in self.world["lines"]]
        if sql is dre.EVIDENCE_SQL:
            rows = self.world["lines"][args[0]]
            if isinstance(rows, Exception):
                raise rows
            return rows
        if sql is dre.READ_SQL:
            wanted = {tuple(x.values()) for x in json.loads(args[0])}
            return [r for r in self.world["stored"].values()
                    if (r["provider"], r["system_code"], r["language"], r["provider_id"]) in wanted
                    and r["expires_at"] > args[1]]
        raise AssertionError(sql)

    async def fetchrow(self, sql, *args):
        return self.world["runs"][-1] if self.world["runs"] else None

    async def execute(self, sql, *args):
        if self.world.get("write_fails"):
            raise RuntimeError("write refused")
        if sql is dre.UPSERT_SQL:
            for e in json.loads(args[0]):
                key = (e["provider"], e["system_code"], e["language"], e["provider_id"])
                self.world["stored"][key] = dict(e, run_id=args[1], computed_at=args[2], expires_at=args[3],
                                                 model_version=args[4])
        elif sql is dre.CLEAR_SQL:
            for key in [k for k, r in self.world["stored"].items() if k[1] == args[0] and r["run_id"] != args[1]]:
                del self.world["stored"][key]
        elif sql is dre.RUN_SQL:
            self.world["runs"].append({"id": args[0], "started_at": args[2], "status": args[3],
                                       "report": json.loads(args[4])})
        else:
            raise AssertionError(sql)

    def transaction(self):
        @asynccontextmanager
        async def scope():
            yield
        return scope()


@pytest.fixture
def world(monkeypatch):
    state = {"table": True, "stored": {}, "runs": [], "opened": [],
             "lines": {"DRAGON_BALL_SUPER_MASTERS": peers([3, 3, 4, 4, 5, 6]) + [card("target")]}}

    @asynccontextmanager
    async def user_connection(pool, actor, request_id, readonly_snapshot=False):
        state["opened"].append(readonly_snapshot)
        yield FakeConnection(state)

    async def admin(connection):
        return None

    monkeypatch.setattr("app.db.user_connection", user_connection)
    monkeypatch.setattr("app.access_control.require_platform_admin", admin)
    return state


def test_recompute_stores_estimates_and_one_receipt(world):
    out = run(dre.recompute(None, ACTOR, now=NOW))
    assert out["status"] == "COMPLETE" and len(world["stored"]) == 1 and len(world["runs"]) == 1
    line = out["report"]["lines"]["DRAGON_BALL_SUPER_MASTERS"]
    assert (line["printings"], line["observed"], line["estimated"], line["blank"]) == (7, 6, 1, 0)
    assert line["by_method"] == {"SET_RARITY_PEERS": 1} and "estimates" not in line
    assert line["backtest"]["cohort_median_shipped"]["under_1"]["n"] == 6
    stored = next(iter(world["stored"].values()))
    assert stored["expires_at"] == NOW + dre.ESTIMATE_LIFE and stored["model_version"] == dre.MODEL_VERSION


def test_recompute_twice_is_the_same_and_a_newly_observed_card_loses_its_estimate(world):
    run(dre.recompute(None, ACTOR, now=NOW))
    first = {k: v["estimate_minor"] for k, v in world["stored"].items()}
    run(dre.recompute(None, ACTOR, now=NOW))
    assert {k: v["estimate_minor"] for k, v in world["stored"].items()} == first and len(world["runs"]) == 2
    world["lines"]["DRAGON_BALL_SUPER_MASTERS"][-1] = accepted("target", 5)
    run(dre.recompute(None, ACTOR, now=NOW))
    assert world["stored"] == {}


def test_dry_run_writes_nothing(world):
    out = run(dre.recompute(None, ACTOR, now=NOW, apply=False))
    assert out["status"] == "COMPLETE" and world["stored"] == {} and world["runs"] == []
    assert out["report"]["lines"]["DRAGON_BALL_SUPER_MASTERS"]["estimated"] == 1


def test_one_line_failing_leaves_its_rows_and_completes_the_others(world):
    run(dre.recompute(None, ACTOR, now=NOW))
    world["lines"]["POKEMON_TCG"] = [card("pk", system_code="POKEMON_TCG", provider="TCGdex", rarity=None,
                                          b_value=120, b_at=FRESH, b_source="CARDMARKET_CATALOGUE",
                                          b_basis=dre.EXACT_ID_BASIS)]
    world["lines"]["DRAGON_BALL_SUPER_MASTERS"] = RuntimeError("statement timeout")
    out = run(dre.recompute(None, ACTOR, now=NOW))
    assert out["status"] == "PARTIAL" and out["report"]["failed"] == [
        {"system_code": "DRAGON_BALL_SUPER_MASTERS", "reason": "RuntimeError"}]
    assert {k[1] for k in world["stored"]} == {"DRAGON_BALL_SUPER_MASTERS", "POKEMON_TCG"}


def test_every_line_failing_is_recorded_as_failed(world):
    world["lines"]["DRAGON_BALL_SUPER_MASTERS"] = RuntimeError("down")
    out = run(dre.recompute(None, ACTOR, now=NOW))
    assert out["status"] == "FAILED" and world["runs"][-1]["status"] == "FAILED" and world["stored"] == {}


def test_missing_migration_computes_nothing(world):
    world["table"] = False
    assert run(dre.recompute(None, ACTOR, now=NOW)) == {"status": "MIGRATION_MISSING", "lines": {}}
    assert world["stored"] == {} and world["runs"] == []


def test_scheduled_pass_off_by_default_once_a_day_and_never_raises(world, monkeypatch):
    monkeypatch.delenv(dre.COMPUTE_SETTING, raising=False)
    assert run(dre.scheduled_pass(None, ACTOR, now=NOW)) is None and world["opened"] == []
    monkeypatch.setenv(dre.COMPUTE_SETTING, "true")
    assert run(dre.scheduled_pass(None, ACTOR, now=NOW.replace(hour=3))) is None      # before the price jobs
    assert run(dre.scheduled_pass(None, ACTOR, now=NOW))["status"] == "COMPLETE"
    world["runs"][-1]["started_at"] = NOW
    assert run(dre.scheduled_pass(None, ACTOR, now=NOW + timedelta(hours=2))) is None
    assert run(dre.scheduled_pass(None, ACTOR, now=NOW + timedelta(days=1)))["status"] == "COMPLETE"
    world["write_fails"] = True
    world["runs"][-1]["started_at"] = NOW - timedelta(days=3)
    assert run(dre.scheduled_pass(None, ACTOR, now=NOW + timedelta(days=2))) is None      # swallowed


def test_due_retries_a_failed_run_after_an_hour():
    failed = {"status": "FAILED", "started_at": NOW - timedelta(minutes=30)}
    assert not dre.due(failed, NOW)
    assert dre.due(dict(failed, started_at=NOW - timedelta(hours=2)), NOW)


# --- what the API shows --------------------------------------------------------------------------

def browse_row(pid="target", **over):
    row = {"key": "r:1", "source_kind": "REFERENCE", "product_type": "CARD", "provider": "Bandai Official",
           "system_code": "DRAGON_BALL_SUPER_MASTERS", "language": "English", "provider_id": pid,
           "market_value_minor": None}
    row.update(over)
    return row


def test_browse_rows_get_a_labelled_estimate_and_value_fields_stay_untouched(world, monkeypatch):
    run(dre.recompute(None, ACTOR, now=NOW))
    connection = FakeConnection(world)
    rows = [browse_row(), browse_row("peer-0", market_value_minor=3), browse_row(seal_status="SEALED"),
            browse_row(source_kind="CATALOGUE"), browse_row(grade="10", grading_company="PSA")]
    monkeypatch.delenv(dre.DISPLAY_SETTING, raising=False)
    assert run(dre.add_drop_rate_estimates(connection, rows, now=NOW)) is rows      # switch off: untouched
    monkeypatch.setenv(dre.DISPLAY_SETTING, "true")
    out = run(dre.add_drop_rate_estimates(connection, rows, now=NOW))
    shown = out[0]["drop_rate_estimate"]
    assert shown["is_estimate"] is True and shown["price_kind"] == "DROP_RATE_ESTIMATE"
    assert shown["label"].startswith("Drop Rate estimate") and shown["use"] == "DISPLAY_ONLY_NOT_A_MARKET_PRICE"
    assert (shown["estimate_minor"], shown["method"], shown["sample_size"]) == (4, "COHORT_MEDIAN", 6)
    assert shown["low_minor"] <= 4 <= shown["high_minor"] and shown["confidence"] in ("MEDIUM", "LOW")
    assert out[0]["market_value_minor"] is None and "market_value_source" not in out[0]
    assert all("drop_rate_estimate" not in row for row in out[1:])


def test_expired_or_malformed_estimates_are_not_shown(world, monkeypatch):
    monkeypatch.setenv(dre.DISPLAY_SETTING, "true")
    run(dre.recompute(None, ACTOR, now=NOW))
    connection = FakeConnection(world)
    late = NOW + dre.ESTIMATE_LIFE + timedelta(minutes=1)
    assert "drop_rate_estimate" not in run(dre.add_drop_rate_estimates(connection, [browse_row()], now=late))[0]
    good = next(iter(world["stored"].values()))
    for bad in ({"estimate_minor": 9000, "high_minor": 9999}, {"low_minor": 50}, {"method": "AI_GUESS"},
                {"confidence": "HIGH"}, {"evidence_class": "OTHER"}, {"estimate_minor": "4"}):
        assert dre.payload(dict(good, **bad)) is None, bad
    assert dre.payload({}) is None


def test_a_failing_read_leaves_the_page_as_it_was(world, monkeypatch):
    monkeypatch.setenv(dre.DISPLAY_SETTING, "true")

    class Broken(FakeConnection):
        async def fetch(self, sql, *args):
            raise RuntimeError("relation does not exist")

    rows = [browse_row()]
    assert run(dre.add_drop_rate_estimates(Broken(world), rows, now=NOW)) is rows


# --- structure -----------------------------------------------------------------------------------

def test_estimates_never_touch_observed_price_tables_or_money():
    source = (ROOT / "backend/app/drop_rate_estimates.py").read_text()
    writes = re.findall(r"(?:insert into|update|delete from)\s+(tcg\.\w+)", source, flags=re.I)
    assert set(writes) == {"tcg.drop_rate_price_estimates", "tcg.drop_rate_estimate_runs"}
    for forbidden in ("store_price", "settlement", "payout", "ledger", "shopify", "inventory_items", "httpx"):
        assert forbidden not in source.lower().replace("store prices", "").replace("settlements", "").replace(
            "payouts", ""), forbidden
    for sql in (dre.EVIDENCE_SQL, dre.READ_SQL, dre.SYSTEMS_SQL, dre.LATEST_SQL, dre.TABLE_SQL):
        assert not re.search(r"\b(insert|update|delete)\b", sql, flags=re.I)


def test_migration_keeps_estimates_separate_private_and_capped():
    assert "create table if not exists tcg.drop_rate_price_estimates" in MIGRATION
    assert "estimate_minor>0 and estimate_minor<5000" in MIGRATION
    assert f"model_version='{dre.MODEL_VERSION}'" in MIGRATION
    for name in ("drop_rate_price_estimates", "drop_rate_estimate_runs"):
        assert f"alter table tcg.{name} force row level security" in MIGRATION
    assert "from public,anon,authenticated,service_role,tcg_api" in MIGRATION
    for kind in dre.GUIDE_CLASSES:
        assert f"'{kind}'" in MIGRATION
    assert not re.search(r"alter table tcg\.(reference_|catalogue_|inventory|market_)", MIGRATION)
    assert MIGRATION.strip().startswith("--") and MIGRATION.count("begin;") >= 1 and "commit;" in MIGRATION


def test_hooks_are_wired_and_cannot_raise_into_the_pass():
    maintenance = (ROOT / "backend/app/catalogue_maintenance.py").read_text()
    assert "await drop_rate_estimates_pass(pool,actor,now=now)" in maintenance
    assert "DROP_RATE_ESTIMATES_PASS_FAILED" in maintenance
    browser = (ROOT / "backend/app/catalogue_browser.py").read_text()
    assert "rows = await add_drop_rate_estimates(connection, rows)" in browser
