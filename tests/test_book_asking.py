"""eBay UK asking prices kept for exact comic and manga editions (6 Dec 2026)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import book_asking as asking
from test_book_ebay_context_matching import canonical_row

NOW = datetime(2026, 12, 6, 18, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


def row(cid, *, stock=False, expires=None, **updates):
    return {**canonical_row(catalogue_id=cid, **updates), "in_stock": stock, "asking_expires_at": expires}


A, B, C, D = (f"607ab7c5-4e33-5bd0-8725-640ccb506c9{i}" for i in range(4))


def test_the_plan_puts_stock_first_and_skips_fresh_and_unready_editions():
    rows = [row(A, stock=True), row(B, expires=NOW + timedelta(days=2)), row(C, expires=NOW - timedelta(days=1)),
            row(D, barcode_gtin=None)]
    planned = asking.plan(rows, now=NOW)
    assert planned["editions"] == 3 and planned["not_lookup_ready"] == 1
    assert [e["target"].catalogue_id for e in planned["queue"]] == [A, C]
    assert planned["due_in_stock"] == 1 and planned["in_stock"] == 1


def test_a_found_price_is_the_middle_of_the_exact_listings_and_kept_a_week():
    target = asking.plan([row(A)], now=NOW)["queue"][0]["target"]
    result = {"status": "AVAILABLE", "items": [{"price_minor": 900, "url": "https://ebay.co.uk/itm/1", "title": "x"},
                                               {"price_minor": 500}, {"price_minor": 700}]}
    saved = asking.stored(result, target, now=NOW)
    assert saved[:7] == (A, target.isbn, "AVAILABLE", 3, 500, 700, 900)
    assert saved[8:] == (NOW, NOW + timedelta(days=asking.FOUND_DAYS))
    none = asking.stored({"status": "UNAVAILABLE", "reason": "NO_EXACT_ACTIVE_LISTINGS"}, target, now=NOW)
    assert none[2:7] == ("NO_EXACT_LISTINGS", 0, None, None, None)
    assert none[9] == NOW + timedelta(days=asking.NOT_FOUND_DAYS)
    # Budget or provider trouble concludes nothing and saves nothing.
    assert asking.stored({"status": "UNAVAILABLE", "reason": "DAILY_CALL_LIMIT"}, target, now=NOW) is None
    assert "DAILY_CALL_LIMIT" in asking.STOP_REASONS


def test_the_run_needs_the_confirm_word_and_a_bounded_limit():
    with pytest.raises(ValidationError):
        asking.RunRequest(confirm="YES")
    with pytest.raises(ValidationError):
        asking.RunRequest(confirm="RUN_BOOK_ASKING", limit=51)
    assert asking.RunRequest(confirm="RUN_BOOK_ASKING").limit == 10
    assert any("require_platform_admin_request" in str(d.dependency) for d in asking.router.dependencies)


def test_the_table_keeps_asking_apart_from_sold_and_checks_its_own_numbers():
    sql = (ROOT / "database/migrations/20261206120000_book_asking_prices.sql").read_text(encoding="utf-8")
    assert sql.split("\n\n")[-1].strip().endswith("commit;") and "\nbegin;\n" in sql
    for rule in ("asking_low_minor <= asking_median_minor", "status in ('AVAILABLE','NO_EXACT_LISTINGS')",
                 "enable row level security", "tcg.is_platform_admin()"):
        assert rule in sql
    # Asking prices are never written to the sold snapshots.
    source = (ROOT / "backend/app/book_asking.py").read_text(encoding="utf-8")
    assert "catalogue_market_snapshots" not in source and "market_observations" not in source
