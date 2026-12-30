"""Page improver: weekly tests of search titles and descriptions against holdout pages.

The fake database below follows the functions of 20261230200000_page_improver_tests.sql;
tests/page_improver_postgres.py runs the same journey through the real ones on PostgreSQL.
"""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import asyncpg
import httpx
import pytest

from app import card_pages as cp
from app import page_improver as pi

ROOT = Path(__file__).parents[1]
MIGRATION = ROOT / "database" / "migrations" / "20261230200000_page_improver_tests.sql"
START = date(2027, 3, 1)
ACTOR = uuid4()


async def no_sleep(_seconds):
    return None


def card(n: int, **changes) -> dict[str, str]:
    title = f"Nami OP01-{n:03d} English"
    page = {"display_title": title, "number": f"OP01-{n:03d}", "price_gbp": "3.20",
            "intro": f"{title}. UK price: £3.20.", "seo_title": f"{title} UK Price £3.20 | Drop Rate",
            "seo_description": f"{title} is a Rare card. UK price: £3.20.", "noindex": "false"}
    return page | changes


def handle(n: int) -> str:
    return f"nami-op01-{n:03d}-english"


TREATABLE = [n for n in range(1, 200) if not pi.is_holdout("card", handle(n))]
HELD = [n for n in range(1, 200) if pi.is_holdout("card", handle(n))]


HELD_PINNED = [1, 2, 3, 4, 5]


class Shop:
    """Shopify pages plus the nightly job: ``night`` applies the live changes as card_pages does."""

    def __init__(self, pages):
        self.built = {("card", handle(n)): card(n) for n in pages}
        self.pages = dict(self.built)
        self.fail = False
        self.calls = 0

    def night(self, db):
        for key, built in self.built.items():
            if built is None:
                self.pages[key] = None
                continue
            changes = {c["field"]: c["value"] for c in db.changes
                       if (c["kind"], c["handle"]) == key and c["status"] in ("ACTIVE", "KEPT")}
            out = cp.with_overrides(built, changes, now=datetime(2027, 3, 1, tzinfo=timezone.utc))
            self.pages[key] = {k: v for k, v in out.items() if k in built}

    async def graphql(self, *, query, variables):
        assert "mutation" not in query
        self.calls += 1
        if self.fail:
            raise RuntimeError("Shopify is down")
        out = {}
        for name, want in variables.items():
            page = self.pages.get((want["type"], want["handle"]))
            out["p" + name[1:]] = page and {"handle": want["handle"], **{k: {"value": v} for k, v in page.items()}}
        return out


class Db:
    """What the migration's functions do, in memory. ``rows``: {(day, kind, handle): (clicks, impressions, pos)}."""

    def __init__(self):
        self.today = START
        self.rows: dict = {}
        self.changes: list[dict] = []
        self.tests: list[dict] = []
        self.decisions: list[dict] = []
        self.passes: list[date] = []
        self.error: Exception | None = None
        self.refuse_start = False
        self.override: dict = {}

    def traffic(self, pages, first, days, clicks, impressions, position=8.0):
        """Totals spread over the days, so whole-window sums come out as given."""
        for n in pages:
            for d in range(days):
                share = [total * (d + 1) // days - total * d // days for total in (clicks, impressions)]
                self.rows[(first + timedelta(days=d), "card", handle(n))] = (*share, position)

    def _sum(self, kind, page, start, end):
        found = [v for (d, k, h), v in self.rows.items() if (k, h) == (kind, page) and start <= d <= end]
        return sum(v[0] for v in found), sum(v[1] for v in found), found[0][2] if found else None

    async def fetchval(self, sql, actor, *args):
        assert actor == ACTOR
        if self.error:
            raise self.error
        name = re.search(r"page_improver_(\w+)", sql).group(1)
        return getattr(self, "do_" + name)(*args)

    def do_inputs(self, site):
        assert site == "https://droprate.co.uk"
        days = sorted({d for d, _, _ in self.rows})
        last = days[-1] if days else None
        recent = [d for d in days if d > last - timedelta(days=28)] if days else []
        pages = []
        for kind, page in sorted({(k, h) for d, k, h in self.rows if d in recent}):
            clicks, impressions, position = self._sum(kind, page, recent[0], last)
            pages.append({"kind": kind, "handle": page, "clicks": clicks, "impressions": impressions,
                          "position": position})
        codes = {"wins": ("CLEAR_WIN",), "losses": ("CLEAR_LOSS",), "no_difference": ("NO_CLEAR_DIFFERENCE",),
                 "undecided": ("NOT_ENOUGH_DATA", "PAGES_GONE", "SEARCH_DATA_STOPPED")}
        variants = [{"variant": v, "running": sum(t["variant"] == v and t["status"] == "RUNNING" for t in self.tests),
                     **{k: sum(t["variant"] == v and t["code"] in c for t in self.tests) for k, c in codes.items()}}
                    for v in sorted({t["variant"] for t in self.tests})]
        return json.dumps({
            "today": self.today, "first_day": days[0] if days else None, "last_day": last,
            "days_with_data": len(recent), "pages_seen": len(pages), "pages": pages,
            "changes": [{k: c[k] for k in ("kind", "handle", "field", "status", "changed_on")} for c in self.changes],
            "running": [t for t in self.tests if t["status"] == "RUNNING"], "variants": variants,
            "changed_last_7_days": sum(c["made_on"] > self.today - timedelta(days=7) for c in self.changes),
            "pass_due": not any(p > self.today - timedelta(days=7) for p in self.passes),
            "last_pass_at": self.passes[-1] if self.passes else None} | self.override, default=str)

    def do_figures(self, test_id, _site, before_from, before_to, after_from, after_to):
        assert before_to - before_from == after_to - after_from
        test = self.tests[test_id - 1]
        assert before_to < test["started"] < after_from
        days = {d for d, _, _ in self.rows}
        out = []
        for page, role in test["pages"].items():
            own = next((c for c in self.changes if c["test"] == test_id and c["handle"] == page), None)
            before, after = (self._sum(test["kind"], page, *w) for w in ((before_from, before_to), (after_from, after_to)))
            out.append({"handle": page, "role": role, "value": own and own["value"],
                        "live": role == "HOLDOUT" or own["status"] == "ACTIVE", "disturbed": False,
                        "before_clicks": before[0], "before_impressions": before[1],
                        "after_clicks": after[0], "after_impressions": after[1]})
        return {"pages": out, "days_before": sum(before_from <= d <= before_to for d in days),
                "days_after": sum(after_from <= d <= after_to for d in days)}

    def do_start(self, variant, kind, field, treated, holdouts, started, review, reason, numbers):
        if self.refuse_start:
            raise asyncpg.UniqueViolationError("A page already has a live change")
        treated, holdouts = json.loads(treated), json.loads(holdouts)
        assert not any((c["handle"], c["status"]) == (t["handle"], "ACTIVE") for c in self.changes for t in treated)
        assert not {t["handle"] for t in treated} & set(holdouts)
        test_id = len(self.tests) + 1
        self.tests.append({"id": test_id, "variant": variant, "kind": kind, "field": field, "started_on": started,
                           "started": started, "review_after": review, "extended": False, "status": "RUNNING",
                           "code": None, "pages": {t["handle"]: "TREATED" for t in treated}
                           | dict.fromkeys(holdouts, "HOLDOUT")})
        self.changes += [{"kind": kind, "handle": t["handle"], "field": field, "value": t["value"], "status": "ACTIVE",
                          "made_on": started, "changed_on": started, "test": test_id} for t in treated]
        return test_id

    def do_decide(self, test_id, decision, code, reason, numbers, drop, review):
        test = self.tests[test_id - 1]
        assert test["status"] == "RUNNING" and self.today >= test["review_after"] and isinstance(json.loads(numbers), dict)
        self.decisions.append({"test": test_id, "decision": decision, "code": code, "numbers": json.loads(numbers)})
        if decision == "EXTEND":
            assert not test["extended"]
            test |= {"extended": True, "review_after": review}
            return "EXTENDED"
        for change in self.changes:
            if change["test"] == test_id and change["status"] == "ACTIVE":
                kept = decision == "KEEP" and change["handle"] not in drop
                change |= {"status": "KEPT"} if kept else {"status": "REVERTED", "changed_on": self.today}
        test |= {"status": "KEPT" if decision == "KEEP" else "REVERTED", "code": code}
        return test["status"]

    def do_pass_record(self, report):
        json.loads(report)
        self.passes.append(self.today)
        return len(self.passes)


@pytest.fixture(autouse=True)
def _wired(monkeypatch):
    @asynccontextmanager
    async def connection(pool, user_id, request_id, **kwargs):
        yield pool

    monkeypatch.setattr(pi, "user_connection", connection)
    monkeypatch.setenv(cp.SETTING, "true")
    monkeypatch.delenv(pi.search_console.SITE_SETTING, raising=False)
    yield
    from app.settings import get_settings
    get_settings.cache_clear()


def world(treated=4, held=4, impressions=280, clicks=6, history=70):
    """``history`` days of data up to two days before the start; totals are per 28 days."""
    pages = TREATABLE[:treated] + HELD[:held]
    db, shop = Db(), Shop(pages)
    first = START - timedelta(days=history + 1)
    for block in range(0, history, 28):
        db.traffic(pages, first + timedelta(days=block), 28, clicks, impressions)
    db.rows = {k: v for k, v in db.rows.items() if k[0] <= START - timedelta(days=2)}
    return db, shop


def run(db, shop, *, apply=True):
    return asyncio.run(pi.run_pass(db, shop, ACTOR, apply=apply, sleep=no_sleep))


def later(db, shop, *, treated, held, days=70):
    """Traffic after the change as (clicks, impressions) per page per 28 days, then on to the review date."""
    test = db.tests[0]
    for (day, kind, page), figures in list(db.rows.items()):
        if day == START - timedelta(days=2):  # Google's figures for the last day before the change arrive later
            db.rows[(START - timedelta(days=1), kind, page)] = figures
    roles = {role: [n for n in range(1, 200) if test["pages"].get(handle(n)) == role] for role in ("TREATED", "HOLDOUT")}
    for block in range(0, days, 28):
        first = START + timedelta(days=7 + block)
        db.traffic(roles["TREATED"], first, 28, *treated)
        db.traffic(roles["HOLDOUT"], first, 28, *held)
    shop.night(db)
    db.today = test["review_after"]


# --- The journey ---------------------------------------------------------------------------------

def test_propose_apply_then_a_clear_win_is_kept():
    db, shop = world()
    dry = run(db, shop, apply=False)
    assert dry["mode"] == "DRY_RUN" and len(dry["proposed"]["tests"]) == 1 and not db.tests and not db.passes
    shown = dry["proposed"]["tests"][0]["treated"][0]
    assert "£3.20" in shown["shows"] and cp.PRICE_TOKEN in shown["value"] and shown["impressions"] == 280

    done = run(db, shop)
    assert done["proposed"]["tests"][0]["result"] == "STARTED" and db.passes == [START]
    assert db.tests[0]["variant"] == dry["proposed"]["tests"][0]["variant"]
    assert {h for h, r in db.tests[0]["pages"].items() if r == "HOLDOUT"} == {handle(n) for n in HELD[:4]}

    later(db, shop, treated=(20, 280), held=(6, 280))
    assert shop.pages[("card", handle(TREATABLE[0]))]["seo_title"] == shown["shows"]
    out = run(db, shop)
    decision = out["scored"]["decisions"][0]
    assert (decision["decision"], decision["code"], decision["recorded"]) == ("KEEP", "CLEAR_WIN", "KEPT")
    assert decision["numbers"]["changed"] == {"before_clicks": 28, "before_impressions": 1120,
                                              "after_clicks": 80, "after_impressions": 1120}
    assert decision["numbers"]["click_rate_ratio"] > 1.2 and decision["numbers"]["z"] >= pi.CLEAR_Z
    windows = decision["numbers"]["windows"]
    assert windows == {"before_from": "2027-02-01", "before_to": "2027-02-28",
                       "after_from": "2027-03-08", "after_to": "2027-04-04"}
    assert {c["status"] for c in db.changes if c["test"] == 1} == {"KEPT"}


def test_a_clear_loss_is_reverted_and_the_built_text_returns():
    db, shop = world(clicks=8)
    run(db, shop)
    later(db, shop, treated=(1, 280), held=(8, 280))
    decision = run(db, shop)["scored"]["decisions"][0]
    assert (decision["decision"], decision["code"]) == ("REVERT", "CLEAR_LOSS")
    shop.night(db)
    assert shop.pages[("card", handle(TREATABLE[0]))] == card(TREATABLE[0])


def test_pages_that_fall_out_of_the_results_are_a_loss():
    db, shop = world()
    run(db, shop)
    later(db, shop, treated=(1, 10), held=(6, 280))
    assert run(db, shop)["scored"]["decisions"][0]["code"] == "CLEAR_LOSS"


def test_a_sitewide_rise_is_not_credited_to_the_wording():
    db, shop = world()
    run(db, shop)
    later(db, shop, treated=(20, 280), held=(20, 280))
    first = run(db, shop)["scored"]["decisions"][0]
    assert (first["decision"], first["code"]) == ("EXTEND", "NO_CLEAR_DIFFERENCE")
    assert first["numbers"]["click_rate_ratio"] == 1.0
    db.today = db.tests[0]["review_after"]
    second = next(d for d in run(db, shop)["scored"]["decisions"] if d["test_id"] == 1)
    assert (second["decision"], second["code"]) == ("REVERT", "NO_CLEAR_DIFFERENCE")
    assert not any(d["decision"] == "KEEP" for d in db.decisions)


def test_thin_evidence_extends_once_then_reverts():
    db, shop = world()
    run(db, shop)
    later(db, shop, treated=(1, 8), held=(1, 8))
    review = db.tests[0]["review_after"]
    assert run(db, shop)["scored"]["decisions"][0]["decision"] == "EXTEND"
    assert db.tests[0]["review_after"] == review + timedelta(days=28)
    assert run(db, shop)["scored"]["due"] == 0  # not asked again before the new date
    db.today = db.tests[0]["review_after"]
    last = next(d for d in run(db, shop)["scored"]["decisions"] if d["test_id"] == 1)
    assert (last["decision"], last["code"]) == ("REVERT", "NOT_ENOUGH_DATA")
    assert last["numbers"]["window_days"] == 56
    assert [d["decision"] for d in db.decisions if d["test"] == 1] == ["EXTEND", "REVERT"]


def test_nothing_is_decided_before_googles_figures_are_in_but_not_for_ever():
    db, shop = world()
    run(db, shop)
    shop.night(db)
    db.today = db.tests[0]["review_after"]
    out = run(db, shop)["scored"]
    assert out["decisions"] == [] and out["waiting"][0]["reason"] == "SEARCH_DATA_NOT_IN_YET"
    db.today += timedelta(days=pi.SEARCH_DATA_GRACE_DAYS + 1)
    assert run(db, shop)["scored"]["decisions"][0]["code"] == "SEARCH_DATA_STOPPED"


# --- Repeats, assignment, caps --------------------------------------------------------------------

def test_a_second_pass_starts_no_second_test_on_the_same_page_or_field():
    db, shop = world()
    run(db, shop)
    shop.night(db)
    db.today += timedelta(days=7)
    again = run(db, shop)
    assert again["proposed"]["tests"] == [] and len(db.tests) == 1
    assert again["proposed"]["skipped"]["changed_recently"] == 4
    live = [(c["handle"], c["field"]) for c in db.changes if c["status"] == "ACTIVE"]
    assert len(live) == len(set(live))


def test_a_page_is_not_tested_again_for_twelve_weeks_after_a_revert():
    row = {"kind": "card", "handle": handle(1), "clicks": 0, "impressions": 50, "position": 9}
    change = {"kind": "card", "handle": handle(1), "field": "seo_title", "status": "REVERTED"}

    def blocked(days):
        pages, _ = pi.eligible_pages({"pages": [row], "changes": [
            change | {"changed_on": (START - timedelta(days=days)).isoformat()}]}, today=START)
        return pages.get(("card", handle(1)), {"blocked_fields": "whole page"})["blocked_fields"]

    assert blocked(10) == "whole page" and blocked(60) == {"seo_title"} and blocked(90) == set()


def test_assignment_is_fixed_by_the_address():
    assert [pi.is_holdout("card", handle(n)) for n in range(1, 13)] == [
        pi.is_holdout("card", handle(n)) for n in range(1, 13)]
    assert HELD[:5] == HELD_PINNED, "changing the hash moves pages between the two sides of running tests"
    share = sum(pi.is_holdout("card", f"card-{n}-english") for n in range(3000)) / 3000
    assert 0.30 < share < 0.37
    db, shop = world()
    assert run(db, shop, apply=False)["proposed"] == run(db, shop, apply=False)["proposed"]


def test_the_weekly_cap_counts_what_was_already_changed_this_week():
    db, shop = world(treated=40, held=6)
    run(db, shop)
    assert sum(c["made_on"] == START for c in db.changes) == pi.BASE_WEEKLY_PAGES
    shop.night(db)
    out = run(db, shop)["proposed"]  # a second pass the same week, e.g. from the founder route
    assert out["tests"] == [] and len(db.changes) == 10
    assert {n["reason"] for n in out["not_started"] if n["variant"].startswith("card-title")} == {"WEEKLY_CAP_REACHED"}
    db.override = {"changed_last_7_days": None}  # an unreadable count means none are left, never all of them
    assert run(db, shop)["proposed"]["tests"] == []


def _record(variant, **counts):
    return {"variant": variant, **counts}


def test_winners_earn_pages_up_to_the_ceiling_and_losers_are_retired():
    record = pi.standings([_record("card-title-worth", wins=2, losses=1),
                           _record("card-title-number-first", wins=1, no_difference=2, losses=2),
                           _record("card-title-price-first", wins=2, no_difference=0, undecided=9)])
    assert record["card-title-worth"]["state"] == "SCALED"
    assert record["card-title-number-first"]["state"] == "RETIRED"
    assert record["card-title-price-first"]["state"] == "TESTING"  # two decisions, and undecided ones never count
    assert record["set-title-code-first"]["state"] == "TESTING"
    assert pi.weekly_cap(record) == 20
    assert pi.weekly_cap(pi.standings([_record(v.key, wins=9) for v in pi.VARIANTS])) == pi.WEEKLY_CEILING == 50


def test_a_scaled_wording_goes_first_with_more_pages_and_a_retired_one_is_never_used():
    db, shop = world(treated=40, held=6)
    db.override = {"variants": [_record("card-title-worth", wins=3), _record("card-title-number-first", losses=5),
                                _record("card-desc-answer-first", losses=9), _record("card-desc-question", losses=9)]}
    out = run(db, shop, apply=False)["proposed"]
    assert out["weekly_cap"] == 20
    assert [(t["variant"], len(t["treated"])) for t in out["tests"]] == [("card-title-worth", 20)]
    named = {t["variant"] for t in out["tests"]} | {n["variant"] for n in out["not_started"]}
    assert not named & {"card-title-number-first", "card-desc-answer-first", "card-desc-question"}


# --- Pages and figures that cannot be used ----------------------------------------------------------

def test_pages_gone_or_no_longer_indexable_are_left_out():
    db, shop = world(treated=6)
    shop.pages[("card", handle(TREATABLE[0]))] = None
    shop.pages[("card", handle(TREATABLE[1]))] = card(TREATABLE[1], noindex="true")
    out = run(db, shop)["proposed"]
    assert out["skipped"]["page_gone"] == 1 and out["skipped"]["not_indexable"] == 1
    assert {p["handle"] for p in out["tests"][0]["treated"]} == {handle(n) for n in TREATABLE[2:6]}


def test_a_page_lost_during_a_test_is_not_judged_and_is_put_back():
    db, shop = world(treated=5, held=5)
    run(db, shop)
    lost, hidden = TREATABLE[0], HELD[0]
    shop.built[("card", handle(lost))] = None
    shop.built[("card", handle(hidden))] = card(hidden, noindex="true")
    later(db, shop, treated=(20, 280), held=(6, 280))
    decision = run(db, shop)["scored"]["decisions"][0]
    assert decision["code"] == "CLEAR_WIN" and decision["drop"] == [handle(lost)]
    assert decision["numbers"]["excluded"] == {handle(lost): "PAGE_GONE", handle(hidden): "NOT_INDEXABLE"}
    assert {c["handle"]: c["status"] for c in db.changes}[handle(lost)] == "REVERTED"


def test_a_test_with_no_page_left_is_reverted_and_not_held_against_the_wording():
    db, shop = world()
    run(db, shop)
    for n in TREATABLE[:4]:
        shop.built[("card", handle(n))] = None
    later(db, shop, treated=(20, 280), held=(6, 280))
    assert run(db, shop)["scored"]["decisions"][0]["code"] == "PAGES_GONE"
    assert pi.standings(json.loads(db.do_inputs(pi.site()))["variants"])[db.tests[0]["variant"]]["decided"] == 0


def test_a_wording_that_never_reached_the_page_cannot_win():
    db, shop = world()
    run(db, shop)
    later(db, shop, treated=(20, 280), held=(6, 280))
    shop.pages = dict(shop.built)
    decision = run(db, shop)["scored"]["decisions"][0]
    assert decision["code"] == "PAGES_GONE" and "WORDING_NOT_SHOWN" in decision["numbers"]["excluded"].values()


def test_invalid_search_figures_are_counted_not_used():
    good = {"kind": "card", "handle": handle(1), "clicks": 0, "impressions": 40, "position": 9.04}
    bad = [{"clicks": None}, {"impressions": None}, {"impressions": 0}, {"impressions": -5}, {"clicks": 41},
           {"position": None}, {"position": 0}, {"position": -3}, {"position": 99999}, {"position": "NaN"},
           {"position": 45}, {"position": 1.5}, {"clicks": 4}, {"kind": "blog"}]
    rows = [good] + [good | b | {"handle": handle(i + 2)} for i, b in enumerate(bad)]
    pages, skipped = pi.eligible_pages({"pages": rows}, today=START)
    assert list(pages) == [("card", handle(1))] and pages[("card", handle(1))]["position"] == 9.0
    assert skipped == {"invalid_figures": 10, "not_enough_impressions": 1, "position_outside_window": 2,
                       "already_clicked": 1}
    zero = dict.fromkeys(pi._FIGURES, 0)
    assert pi.judge(zero, zero)[0] == "NOT_ENOUGH_DATA"


# --- States that must stay quiet --------------------------------------------------------------------

@pytest.mark.parametrize("error, status", [
    (asyncpg.UndefinedFunctionError("function does not exist"), "MIGRATION_NOT_APPLIED"),
    (asyncpg.InsufficientPrivilegeError("Platform admin required"), "NOT_ALLOWED"),
    (RuntimeError("connection lost"), "FAILED"),
])
def test_database_trouble_is_reported_never_raised(error, status):
    db, shop = world()
    db.error = error
    for apply in (False, True):
        assert run(db, shop, apply=apply)["status"] == status
    assert shop.calls == 0


def test_a_refused_start_is_reported_and_changes_nothing():
    db, shop = world()
    db.refuse_start = True
    out = run(db, shop)
    assert out["status"] == "OK" and out["proposed"]["tests"][0]["result"] == "REFUSED" and not db.changes


def test_empty_short_or_thin_search_data_says_so():
    assert run(Db(), Shop([]))["status"] == "NO_SEARCH_DATA"
    db, shop = world(history=10)
    out = run(db, shop)["proposed"]
    assert out["status"] == "WAITING_FOR_HISTORY" and out["eligible_pages"] == 8 and shop.calls == 0
    db, shop = world(impressions=12, clicks=0)
    out = run(db, shop)["proposed"]
    assert out["tests"] == [] and out["not_started"][0]["reason"] == "NOT_ENOUGH_DATA"
    assert out["not_started"][0]["needs_impressions"] == 250


def test_shopify_down_or_card_pages_off_starts_and_decides_nothing(monkeypatch):
    db, shop = world()
    run(db, shop)
    later(db, shop, treated=(20, 280), held=(6, 280))
    shop.fail = True
    out = run(db, shop)
    assert out["scored"]["waiting"][0]["reason"] == "PAGES_NOT_READABLE" and out["proposed"]["tests"] == []
    assert run(db, None)["proposed"]["status"] == "SHOPIFY_NOT_AVAILABLE" and not db.decisions
    db, shop = world()
    monkeypatch.setenv(cp.SETTING, "false")
    assert run(db, shop)["proposed"]["status"] == "CARD_PAGES_OFF" and not db.tests


# --- Wordings ----------------------------------------------------------------------------------------

SET_PAGE = {"name": "Emperors in the New World (OP-09)", "code": "OP-09", "language": "English",
            "priced_count": "120", "top_cards": '["gid://x"]', "intro": "120 with a UK price; the best is £900.00.",
            "seo_title": "Emperors in the New World (OP-09) English Card List & UK | Drop Rate",
            "seo_description": "…", "noindex": "false"}


def _page_for(variant):
    return card(24, display_title="Monkey D. Luffy OP01-024 English", price_gbp="1234.50",
                intro="UK price: £1,234.50.") if variant.kind == "card" else SET_PAGE


@pytest.mark.parametrize("variant", pi.VARIANTS, ids=lambda v: v.key)
def test_no_wording_holds_a_stale_price_a_date_or_a_source(variant):
    page = _page_for(variant)
    text = pi.wording(variant, page)
    assert text and not re.search(r"£\s?\d", text.replace(cp.PRICE_TOKEN, ""))
    shown = cp.checked_override(variant.field, text, page)
    limit = cp.SEO_TITLE_MAX if variant.field == "seo_title" else cp.SEO_DESCRIPTION_MAX
    assert len(shown) <= limit and "{" not in shown and not pi._FORBIDDEN.search(shown)
    assert cp._amounts(shown) <= {"£1,234.50"}
    if variant.kind == "card":
        assert "£1,234.50" in shown and "Monkey D. Luffy" in shown and "OP01-024" in shown and "English" in shown
        # Tomorrow's price is filled tomorrow; with no price the built text comes back.
        assert "£9.99" in cp.checked_override(variant.field, text, page | {"price_gbp": "9.99"})
        assert cp.checked_override(variant.field, text, page | {"price_gbp": ""}) is None
        assert pi.wording(variant, page | {"price_gbp": ""}) is None


def test_wordings_read_as_intended():
    shown = {v.key: cp.checked_override(v.field, pi.wording(v, _page_for(v)), _page_for(v)) for v in pi.VARIANTS}
    assert shown["card-title-number-first"] == "OP01-024 Monkey D. Luffy English Price UK £1,234.50 | Drop Rate"
    assert shown["card-title-worth"] == "Monkey D. Luffy OP01-024 English Worth £1,234.50 in UK | Drop Rate"
    assert shown["set-title-most-valuable"] == "Emperors in the New World (OP-09) Most Valuable Cards UK | Drop Rate"
    assert shown["set-title-code-first"] == "OP-09 Card Prices UK: Emperors in the New World | Drop Rate"
    japanese = pi.wording(pi.VARIANTS[4], SET_PAGE | {"language": "Japanese"})
    assert japanese == "OP-09 Japanese Card Prices UK: Emperors in the New World | Drop Rate"


@pytest.mark.parametrize("change", [
    {"display_title": "Luffy OP01-024 Cardmarket promo English"}, {"display_title": "Luffy OP01-024 12 March 2026 English"},
    {"display_title": "Luffy OP01-024 £5 English"}, {"display_title": "Luffy OP01-024 {x} English"},
    {"display_title": "A Very Long Card Name Indeed With Many Words OP01-024 Parallel 2 Japanese"},
    {"display_title": "Luffy English"}, {"display_title": ""}])
def test_a_page_whose_own_words_break_a_rule_gets_no_title(change):
    assert pi.wording(pi.VARIANTS[1], card(24) | {"number": "OP01-024"} | change) is None


def test_most_valuable_needs_enough_priced_cards_and_a_top_list():
    for change in ({"priced_count": "9"}, {"priced_count": ""}, {"top_cards": ""}):
        assert pi.wording(pi.VARIANTS[3], SET_PAGE | change) is None
    assert pi.wording(pi.VARIANTS[4], SET_PAGE | {"code": ""}) is None


def test_the_price_token_is_safe_with_code_that_does_not_know_it():
    # Before the token existed, checked_override refused any amount the page does not show.
    assert cp._amounts(cp.PRICE_TOKEN) == {"£0.00"} and cp.money(0) == ""
    assert cp.checked_override("seo_title", "Nami OP01-024 English {price} UK", card(24)) is None


# --- Switch, loop, routes, migration ------------------------------------------------------------------

def test_the_switch_is_off_by_default(monkeypatch):
    monkeypatch.delenv(pi.SWITCH, raising=False)
    assert pi.enabled() is False
    monkeypatch.setenv(pi.SWITCH, "true")
    assert pi.enabled() is True


class Stop(BaseException):
    pass


def _loop(monkeypatch, db, *, checks):
    """Run the loop for some checks; returns the sleeps and how many passes it asked for."""
    sleeps, passes = [], []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > checks:
            raise Stop

    async def one_pass(pool, settings, actor, *, apply):
        passes.append(apply)
        db.passes.append(db.today)
        if len(passes) == 1:
            raise RuntimeError("a bad pass")

    monkeypatch.setattr(pi.asyncio, "sleep", sleep)
    monkeypatch.setattr(pi, "run_with_shopify", one_pass)
    loop = pi.run_loop(db, object(), str(ACTOR))
    with pytest.raises(Stop):
        while True:
            loop.send(None)
    return sleeps, passes


def test_the_loop_sleeps_first_survives_errors_and_runs_once_a_week_across_restarts(monkeypatch):
    db, _ = world()
    monkeypatch.setenv(pi.SWITCH, "true")
    sleeps, passes = _loop(monkeypatch, db, checks=3)
    assert sleeps[0] == pi.LOOP_FIRST_DELAY_SECONDS and passes == [True]
    assert _loop(monkeypatch, db, checks=2)[1] == []  # restarted the same week: nothing to do
    db.today += timedelta(days=7)
    assert _loop(monkeypatch, db, checks=1)[1] == [True]
    db.error = asyncpg.UndefinedFunctionError("x")
    assert _loop(monkeypatch, db, checks=2)[1] == []


def test_the_loop_touches_nothing_with_the_switch_off(monkeypatch):
    monkeypatch.delenv(pi.SWITCH, raising=False)
    db, _ = world()
    db.error = AssertionError("read with the switch off")
    assert _loop(monkeypatch, db, checks=2)[1] == []


def test_main_starts_the_loop_only_inside_the_actor_guard():
    source = (ROOT / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    lines = source.splitlines()
    at = next(i for i, line in enumerate(lines) if "page_improver.run_loop(" in line)
    indent = len(lines[at]) - len(lines[at].lstrip())
    guard = next(line for line in reversed(lines[:at]) if line.strip() and len(line) - len(line.lstrip()) < indent)
    assert guard.strip() == "if settings.catalogue_maintenance_actor_user_id:"
    assert source.count("page_improver.run_loop(") == 1 and "job_db, settings" in lines[at + 1]


@pytest.mark.asyncio
async def test_routes_are_founders_only(monkeypatch):
    for key, value in {"TCG_DATABASE_URL": "postgres://example:example@localhost/example",
                       "TCG_AUTH_ISSUER": "https://project.supabase.co/auth/v1", "TCG_AUTH_AUDIENCE": "authenticated",
                       "TCG_SUPABASE_PUBLISHABLE_KEY": "test-public-value"}.items():
        monkeypatch.setenv(key, value)
    from app.main import create_app
    from app.settings import get_settings
    get_settings.cache_clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()),
                                 base_url="https://app.droprate.co.uk") as client:
        assert (await client.get("/api/v1/founder/page-improver")).status_code == 401
        assert (await client.post("/api/v1/founder/page-improver/apply",
                                  json={"confirm": "APPLY_PAGE_TESTS"})).status_code == 401
    assert pi.router.dependencies[0].dependency is pi.require_platform_admin_request
    with pytest.raises(ValueError):
        pi.PageImproverRun(confirm="yes")


def test_migration_is_additive_private_and_grants_only_the_five_functions():
    sql = MIGRATION.read_text(encoding="utf-8")
    code = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    for table in ("page_improver_tests", "page_improver_test_pages", "page_improver_decisions", "page_improver_passes"):
        assert f"alter table tcg.{table} enable row level security" in code
        assert f"alter table tcg.{table} force row level security" in code
        assert f"revoke all on tcg.{table} from public, anon, authenticated, service_role, tcg_api" in code
    granted = set(re.findall(r"grant execute on function tcg_private\.(\w+)\(", code))
    assert granted == {f"page_improver_{n}" for n in ("inputs", "figures", "start", "decide", "pass_record")}
    assert not re.search(r"\b(?:drop|truncate|delete from)\b", code, re.I)
    assert not re.search(r"alter table tcg\.(?!page_improver_)|on tcg\.(?:seo_page_changes|search_console_rows) ", code)
    assert code.count("perform tcg_private.page_improver_require_actor(p_actor)") == 5
    assert cp.PRICE_TOKEN in code and "Rollback" in sql
    versions = [p.name.split("_", 1)[0] for p in MIGRATION.parent.glob("*.sql")]
    assert versions.count("20261230200000") == 1
