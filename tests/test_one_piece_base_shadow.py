"""One Piece base cards (lead, 7 Dec 2026): a shadow eBay search with the base-card rule, nothing stored.

Off by default and outside the shadow: a base printing that shares its number with parallels is still
refused. In the shadow, a listing is the base card only without parallel or special words, Asia/Asian
prints, another number, another set code or another language."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import one_piece_base_shadow as shadow
from app.reference_asking_estimator import (
    ONE_PIECE_BASE_RULE, estimate_reference_asking_price, reference_asking_eligibility,
)
from test_reference_asking_estimator import NOW, one_piece, reference, row


def base_ref(**changes):
    value = one_piece(reference_group_count=3)
    value.update(changes)
    return value


def listing(index, title, **changes):
    return row(index, str(100 + index), title=title, **changes)


GOOD = "Bandai One Piece Card Game Koby OP16-064 R Foil EN Mint"


def ruled(rows, ref=None):
    token = ONE_PIECE_BASE_RULE.set(True)
    try:
        return estimate_reference_asking_price(ref or base_ref(), rows, observed_at=NOW, now=NOW)
    finally:
        ONE_PIECE_BASE_RULE.reset(token)


def test_outside_the_shadow_a_base_card_with_parallels_is_still_refused():
    assert reference_asking_eligibility(base_ref()) == "UNRESOLVED_PARALLEL_IDENTITY"
    token = ONE_PIECE_BASE_RULE.set(True)
    try:
        assert reference_asking_eligibility(base_ref()) is None
        # Parallels and reprints stay refused even in the shadow.
        assert reference_asking_eligibility(base_ref(provider_id="OP16-064_p1")) == "UNRESOLVED_PARALLEL_IDENTITY"
        assert reference_asking_eligibility(base_ref(provider_id="OP16-064_r1")) == "UNRESOLVED_PARALLEL_IDENTITY"
        # Other games are untouched.
        pokemon = base_ref(system_code="POKEMON_TCG", provider="TCGdex")
        assert reference_asking_eligibility(pokemon) is not None
    finally:
        ONE_PIECE_BASE_RULE.reset(token)


def test_plain_base_listings_price_the_base_card():
    result = ruled([listing(i, GOOD) for i in range(1, 4)])
    assert result["status"] == "READY" and result["seller_count"] == 3


@pytest.mark.parametrize("title, reason", [
    ("Bandai One Piece Koby OP16-064 Alt Art Foil EN Mint", None),
    ("Bandai One Piece Koby OP16-064 Parallel Foil EN Mint", None),
    ("Bandai One Piece Koby OP16-064 SP Foil EN Mint", "BASE_RULE_PARALLEL_OR_SPECIAL_WORDS"),
    ("Bandai One Piece Koby OP16-064 Treasure Rare Foil EN Mint", "BASE_RULE_PARALLEL_OR_SPECIAL_WORDS"),
    ("Bandai One Piece Koby OP16-064 Wanted Poster Foil EN Mint", "BASE_RULE_PARALLEL_OR_SPECIAL_WORDS"),
    ("Bandai One Piece Koby OP16-064 Gold Signed Foil EN Mint", "BASE_RULE_PARALLEL_OR_SPECIAL_WORDS"),
    ("Bandai One Piece Koby OP16-064 R Foil Asia English Mint", "BASE_RULE_ASIAN_PRINT"),
    ("Bandai One Piece Koby OP16-064 R Foil Asian English Mint", "BASE_RULE_ASIAN_PRINT"),
])
def test_parallel_special_and_asian_listings_are_never_the_base_card(title, reason):
    result = ruled([listing(i, title) for i in range(1, 4)])
    assert result["status"] != "READY"
    if reason:
        assert result["rejection_counts"].get(reason) == 3
    else:  # the normal matcher already refuses alt art and parallel for a base card
        assert sum(result["rejection_counts"].values()) == 3


@pytest.mark.parametrize("title", [
    "Bandai One Piece Koby OP16-064 OP16-065 R Foil EN Mint",  # another card number
    "Bandai One Piece Koby OP16-064 R Foil EN Mint OP15",      # another set code
    "Bandai One Piece Koby OP16-064 R Foil Japanese Mint",     # another language
])
def test_another_number_set_code_or_language_is_never_the_base_card(title):
    assert ruled([listing(i, title) for i in range(1, 4)])["status"] != "READY"


def test_japanese_target_refuses_english_and_asian_prints():
    ref = reference(provider="Punk Records", system_code="ONE_PIECE_CARD_GAME", provider_id="OP16-064",
                    set_id="OP16", set_name="The Time of Battle [OP-16]", name="コビー", language="Japanese",
                    card_number="OP16-064", finish=None, rarity="R", reference_group_count=3,
                    english_twins=[{"name": "Koby", "set_name": "The Time of Battle [OP-16]"}])
    ok = ruled([listing(i, "Bandai One Piece Koby OP16-064 R Foil Japanese Mint") for i in range(1, 4)], ref)
    assert ok["status"] == "READY"
    assert ruled([listing(i, GOOD) for i in range(1, 4)], ref)["status"] != "READY"
    asian = ruled([listing(i, "Bandai One Piece Koby OP16-064 R Foil Japanese Asia Mint") for i in range(1, 4)], ref)
    assert asian["rejection_counts"].get("BASE_RULE_ASIAN_PRINT") == 3


def test_targets_are_held_base_printings_with_parallels_only():
    sql = shadow.TARGETS_SQL
    assert "m.match_status='VERIFIED'" in sql and "m.provider_variant_key in ('',p.variant)" in sql
    assert "'^(OP|ST|EB|PRB)[0-9]{1,3}-[0-9]{1,4}$'" in sql, "base printings only"
    assert "o.provider_id like m.provider_id || '\\_%'" in sql, "only numbers that have parallels"
    assert "i.status not in ('WITHDRAWN','SOLD')" in sql


def key(n):
    return {"provider": "Punk Records", "system_code": "ONE_PIECE_CARD_GAME", "language": "English",
            "provider_id": f"OP16-{n:03d}"}


def test_choose_skips_recent_cards_and_keeps_to_25_a_day():
    now = datetime(2026, 12, 8, 10, tzinfo=timezone.utc)
    targets = [key(n) for n in range(1, 40)]
    recent = [{"keys": [list(key(1).values()), list(key(2).values())], "started_at": now - timedelta(days=1)}]
    picked = shadow.choose(targets, recent, now)
    assert [p[3] for p in picked] == ["OP16-003", "OP16-004", "OP16-005", "OP16-006", "OP16-007"]
    today = [{"keys": json.dumps([list(key(n).values()) for n in range(10, 33)]), "started_at": now - timedelta(hours=1)}]
    assert len(shadow.choose(targets, today, now)) == 2, "23 today: 2 left of 25"


def test_free_calls_respect_headroom_and_the_hold_back():
    morning = datetime(2026, 12, 8, 10, tzinfo=timezone.utc)
    assert shadow.free_calls(0, 2500, morning) == 2490 - 500
    assert shadow.free_calls(1990, 2500, morning) == 0
    assert shadow.free_calls(1990, 2500, morning.replace(hour=21)) == 500


class Connection:
    def __init__(self, used_today=0):
        self.used_today = used_today

    async def fetchrow(self, sql, *args):
        return {"used_today": self.used_today, "last_started": None}

    async def fetch(self, sql, *args):
        if sql == shadow.TARGETS_SQL:
            return [key(n) for n in range(1, 10)]
        return []

    async def fetchval(self, *args):
        return True


def factory(connection):
    @asynccontextmanager
    async def open_(pool, actor, request_id):
        yield connection
    return open_


SETTINGS = SimpleNamespace(ebay_asking_schedule_enabled=True, ebay_client_id="id", ebay_client_secret="secret",
                           ebay_marketplace_id="EBAY_GB", ebay_origin_postcode="AB1 2CD",
                           catalogue_maintenance_actor_user_id="00000000-0000-0000-0000-000000000001",
                           asking_wide_stock_enabled=True)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setitem(shadow._last_slot, "at", None)
    monkeypatch.setattr(shadow, "require_platform_admin", lambda connection: asyncio.sleep(0))


def test_off_by_default_nothing_is_searched(monkeypatch):
    monkeypatch.delenv(shadow.SETTING, raising=False)
    calls = []
    async def collect(*args, **kwargs):
        calls.append(kwargs)
    out = asyncio.run(shadow.shadow_pass("pool", "actor", SETTINGS, now=datetime(2026, 12, 8, 10, tzinfo=timezone.utc),
                                         client="client", collect=collect, connection_factory=factory(Connection())))
    assert out is None and calls == []


def test_on_the_shadow_never_applies_and_sets_the_rule_only_while_it_runs(monkeypatch):
    monkeypatch.setenv(shadow.SETTING, "true")
    calls = []
    async def collect(pool, actor, client, **kwargs):
        calls.append({**kwargs, "rule": ONE_PIECE_BASE_RULE.get()})
        return {"requests": 30, "status": "COMPLETE"}
    now = datetime(2026, 12, 8, 10, tzinfo=timezone.utc)
    asyncio.run(shadow.shadow_pass("pool", "actor", SETTINGS, now=now, client="client", collect=collect,
                                   connection_factory=factory(Connection())))
    assert len(calls) == 1
    call = calls[0]
    assert call["apply"] is False and call["run"] is True and call["rule"] is True
    assert len(call["reference_keys"]) == shadow.CARDS_PER_PASS
    assert call["max_queries"] == shadow.CARDS_PER_PASS * shadow.CALLS_PER_CARD
    assert call["observe"] is shadow.shadow_observe
    assert ONE_PIECE_BASE_RULE.get() is False, "the rule is off again afterwards"
    # Once a quarter hour.
    asyncio.run(shadow.shadow_pass("pool", "actor", SETTINGS, now=now + timedelta(minutes=5), client="client",
                                   collect=collect, connection_factory=factory(Connection())))
    assert len(calls) == 1


def test_no_shadow_when_the_day_has_no_free_calls(monkeypatch):
    monkeypatch.setenv(shadow.SETTING, "true")
    calls = []
    async def collect(*args, **kwargs):
        calls.append(kwargs)
    asyncio.run(shadow.shadow_pass("pool", "actor", SETTINGS, now=datetime(2026, 12, 8, 10, tzinfo=timezone.utc),
                                   client="client", collect=collect, connection_factory=factory(Connection(1990))))
    assert calls == []


def test_the_card_log_lists_accepted_titles_and_stores_nothing(caplog):
    token = ONE_PIECE_BASE_RULE.set(True)
    try:
        rows = [listing(1, GOOD), listing(2, GOOD), listing(3, "Bandai One Piece Koby OP16-064 SP Foil EN Mint")]
        estimate = estimate_reference_asking_price(base_ref(), rows, observed_at=NOW, now=NOW)
        with caplog.at_level("WARNING"):
            shadow.shadow_observe(base_ref(), rows, estimate, NOW)
    finally:
        ONE_PIECE_BASE_RULE.reset(token)
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("EBAY_ASKING_ONE_PIECE_BASE_SHADOW "))
    payload = json.loads(line.split(" ", 1)[1])
    assert payload["stored"] is False
    assert [a["title"] for a in payload["accepted"]] == [GOOD, GOOD]
    assert payload["rejected"] == {"BASE_RULE_PARALLEL_OR_SPECIAL_WORDS": 1}
    assert "seller1" not in line and "username" not in line, "never the seller"


def test_maintenance_loop_runs_it_after_the_schedule_without_stopping_feeds():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "backend/app/catalogue_maintenance.py").read_text(encoding="utf-8")
    assert "await shadow_pass(pool,actor,settings,now=now)" in source
    assert source.index("await scheduled_asking_pass(pool,actor,settings,now=now)") < source.index("await shadow_pass(")
    assert "log.error('EBAY_ASKING_ONE_PIECE_BASE_SHADOW_FAILED %s',type(exc).__name__)" in source
