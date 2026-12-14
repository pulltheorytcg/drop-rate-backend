"""The nightly card-pages pass resumes after a deploy instead of starting over (14 Dec 2026)."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from app import card_pages as cp
from test_plan30_card_pages import EBAY, NOW, Shopify, _no_sleep, fake_progress

MIGRATION = Path(__file__).parents[1] / "database" / "migrations" / "20261214190000_card_pages_progress.sql"


def _set(code: str, n_cards: int) -> dict:
    cards = []
    for n in range(1, n_cards + 1):
        number = f"{code}-{n:03d}"
        card = {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
                "provider_id": number, "set_id": code, "name": f"Card {number}", "name_en": f"Card {number}",
                "card_number": number, "number": number, "rarity": "Rare", "stock": [],
                "set_name": f"BOOSTER PACK -SET {code}- [{code}]", "set_name_en": f"BOOSTER PACK -SET {code}- [{code}]",
                "set_name_legacy": f"BOOSTER PACK -SET {code}- [{code}]", "release_date": None, "price": None}
        card["key"] = "|".join((card["provider"], card["system_code"], "English", number))
        cards.append(card)
    entry = {"system_code": "ONE_PIECE_CARD_GAME", "language": "English", "name_en": cards[0]["set_name_en"],
             "name_legacy": cards[0]["set_name_en"], "release_date": None, "set_id": code, "stocked": True,
             "cards": cards}
    entry["handle"] = cp.set_handle(entry)
    return entry


@pytest.fixture
def batch(monkeypatch):
    sets = [_set("OP-91", 2), _set("OP-92", 2), _set("OP-93", 2)]
    priced: list[str] = []

    async def load_batch(_connection, *, now, with_prices=True, scope=None):
        assert with_prices is False  # a real pass prices set by set
        return {"sets": sets, "cards": [c for s in sets for c in s["cards"]]}

    async def price_printings(_connection, cards, *, now):
        priced.extend(c["provider_id"] for c in cards)
        return {c["key"]: EBAY for c in cards}

    @asynccontextmanager
    async def connection(*_a, **_k):
        yield None

    monkeypatch.setattr(cp, "load_batch", load_batch)
    monkeypatch.setattr(cp, "price_printings", price_printings)
    monkeypatch.setattr(cp, "user_connection", connection)
    monkeypatch.setattr(cp, "SLICE_CARDS", 2)  # one set per slice
    return {"sets": sets, "priced": priced, "store": fake_progress(monkeypatch)}


def test_slices_group_whole_sets():
    sets = [{"cards": [1] * n} for n in (300, 200, 500, 50, 10)]
    groups = cp.slices(sets, size=600)
    assert [sum(len(e["cards"]) for e in g) for g in groups] == [1000, 60]
    assert sum(len(g) for g in groups) == len(sets)


def test_a_pass_cut_short_carries_on_without_repeating_finished_sets(batch, monkeypatch):
    from app import card_pages_progress as progress
    real_mark = progress.mark
    calls = {"n": 0}

    async def deploy_after_first_slice(*args, **kwargs):
        calls["n"] += 1
        result = await real_mark(*args, **kwargs)
        if calls["n"] == 1:
            raise asyncio.CancelledError  # the API is restarted part-way through
        return result

    monkeypatch.setattr(progress, "mark", deploy_after_first_slice)
    shop = Shopify()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    assert batch["priced"] == ["OP-91-001", "OP-91-002"]
    assert batch["store"][NOW.date()]["done"] == {batch["sets"][0]["handle"]}
    assert not batch["store"][NOW.date()].get("finished_at")

    monkeypatch.setattr(progress, "mark", real_mark)
    batch["priced"].clear()
    report = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    assert batch["priced"] == ["OP-92-001", "OP-92-002", "OP-93-001", "OP-93-002"]  # OP-91 not priced again
    assert report["counts"]["resumed_sets"] == 1
    day = batch["store"][NOW.date()]
    assert day["finished_at"] and day["done"] == {s["handle"] for s in batch["sets"]}
    assert all(("card_set", s["handle"]) in shop.pages for s in batch["sets"])


def test_after_a_finished_pass_a_new_one_starts_over(batch):
    shop = Shopify()
    asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    batch["priced"].clear()
    report = asyncio.run(cp.run_pass(object(), shop, uuid4(), apply=True, now=NOW, sleep=_no_sleep))
    assert report["counts"]["resumed_sets"] == 0 and len(batch["priced"]) == 6


def test_the_loop_runs_only_while_todays_pass_is_unfinished(monkeypatch):
    from app import card_pages_progress as progress
    runs: list[int] = []
    finished = {"value": None}

    async def get(*_a):
        return {"done": set(), "coverage": {}, "finished_at": finished["value"], "started_at": None}

    async def run_pass(*_a, **_k):
        runs.append(1)
        finished["value"] = "done"
        return {}

    sleeps = {"n": 0}

    async def sleep(_seconds):
        sleeps["n"] += 1
        if sleeps["n"] > 3:
            raise asyncio.CancelledError

    class Client:
        @asynccontextmanager
        async def session(self):
            yield

    import app.shopify_one_off_jobs as jobs
    monkeypatch.setenv(cp.SETTING, "true")
    monkeypatch.setattr(progress, "get", get)
    monkeypatch.setattr(cp, "run_pass", run_pass)
    monkeypatch.setattr(cp.asyncio, "sleep", sleep)
    monkeypatch.setattr(jobs, "shopify_client_for", lambda _s: Client())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cp.run_loop(None, None, str(uuid4())))
    assert runs == [1]  # first check runs it; the next hourly checks see it finished


def test_progress_table_is_private_and_reached_only_through_fixed_functions():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "enable row level security" in sql and "force row level security" in sql
    assert "revoke all on tcg.card_pages_progress from public, anon, authenticated, service_role, tcg_api" in sql
    for function in ("card_pages_progress_get(date)", "card_pages_progress_mark(date, text[], jsonb)",
                     "card_pages_progress_finish(date, jsonb)"):
        assert f"grant execute on function tcg_private.{function} to tcg_api" in sql
    assert sql.count("security definer") == 3 and sql.count("set search_path = pg_catalog, tcg") == 3
    assert "delete" not in sql.lower()


def test_progress_that_cannot_be_read_or_written_never_stops_the_pass(monkeypatch):
    from datetime import date
    from app import card_pages_progress as progress

    @asynccontextmanager
    async def broken(*_a, **_k):
        raise RuntimeError("function tcg_private.card_pages_progress_get does not exist")
        yield  # pragma: no cover

    monkeypatch.setattr(progress, "user_connection", broken)
    on = date(2026, 12, 14)
    got = asyncio.run(progress.get(object(), uuid4(), on))
    assert got["done"] == set() and got["finished_at"] is None
    assert asyncio.run(progress.mark(object(), uuid4(), on, ["a"], {})) == 0
    asyncio.run(progress.finish(object(), uuid4(), on, {}))


def test_coverage_keys_survive_the_round_trip():
    from app import card_pages_progress as progress
    cov = {("ONE_PIECE_CARD_GAME", "Set | with bar"): {"covered": True}}
    assert progress.coverage_in(progress.coverage_out(cov)) == cov
