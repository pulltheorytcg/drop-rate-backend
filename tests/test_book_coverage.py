"""What a comic or manga row shows: covers offered, prices kept, and the Open Library source check."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app import book_coverage as bc
from test_book_community_artwork import imported_book

NOW = datetime(2026, 12, 19, 20, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]


def book(edition_id="OL8537239M", **updates):
    row = {**imported_book(edition_id), "product_type": "COMIC", "previous_identity_status": None,
           "in_stock": False, "asking_status": None, "asking_item_count": None, "asking_expires_at": None}
    row.update(updates)
    return row


def test_an_unchanged_import_is_offered_a_cover_and_can_be_priced_by_its_isbn():
    [entry] = bc.classify([book()], now=NOW)
    assert entry["cover"] == "OPEN_LIBRARY" and entry["edition_id"] == "OL8537239M"
    assert entry["has_isbn"] and entry["price_lookup_ready"] and entry["asking"] == "NEVER_TRIED"
    assert not entry["hidden"]


def test_a_changed_edition_is_offered_no_cover():
    # The import receipt no longer matches the row: another volume must not borrow this cover.
    [entry] = bc.classify([book(issue_number="2")], now=NOW)
    assert entry["cover"] == "NONE" and entry["edition_id"] is None


def test_a_hidden_book_is_measured_apart_and_never_added_to_the_visible_figures():
    rows = [book(), book("OL8537240M", catalogue_id="607ab7c5-4e33-5bd0-8725-640ccb506c90",
                         profile_status="HIDDEN_OUT_OF_SCOPE", previous_identity_status="STRUCTURED")]
    books = bc.classify(rows, now=NOW)
    hidden = [b for b in books if b["hidden"]]
    assert len(hidden) == 1 and hidden[0]["price_lookup_ready"]
    summary = bc.summarise(books)
    assert summary["visible"]["all"]["total"] == 1 and summary["hidden_out_of_scope"]["all"]["total"] == 1
    assert summary["visible"]["by_line"]["MANGA"]["cover_open_library_offered"] == 1


def test_two_source_mappings_for_one_book_pick_no_cover():
    first = book()
    second = dict(first)
    books = bc.classify([first, second], now=NOW)
    assert len(books) == 1 and books[0]["cover"] == "NONE"


def test_the_price_shown_is_only_an_unexpired_asking_price():
    live = book(asking_status="AVAILABLE", asking_item_count=3, asking_expires_at=NOW + timedelta(days=1))
    lapsed = book(asking_status="AVAILABLE", asking_item_count=1, asking_expires_at=NOW - timedelta(days=1))
    none = book(asking_status="NO_EXACT_LISTINGS", asking_item_count=0, asking_expires_at=NOW + timedelta(days=1))
    assert [bc.classify([r], now=NOW)[0]["asking"] for r in (live, lapsed, none)] == ["PRICED", "LAPSED", "NOT_FOUND"]
    block = bc.summarise(bc.classify([live], now=NOW))["visible"]["all"]
    assert block["price_shown"] == 1 and block["price_shown_3_listings"] == 1
    assert bc.summarise(bc.classify([lapsed], now=NOW))["visible"]["all"]["price_shown"] == 0


def test_without_the_source_check_nothing_is_claimed_about_pictures():
    block = bc.summarise(bc.classify([book()], now=NOW))["visible"]["all"]
    assert block["cover_open_library_offered"] == 1 and "cover_shown" not in block
    checked = bc.summarise(bc.classify([book()], now=NOW), {"OL8537239M": True})["visible"]["all"]
    assert checked["cover_shown"] == 1 and checked["cover_open_library_bare"] == 0
    bare = bc.summarise(bc.classify([book()], now=NOW), {"OL8537239M": False})["visible"]["all"]
    assert bare["cover_shown"] == 0 and bare["cover_open_library_bare"] == 1
    unknown = bc.summarise(bc.classify([book()], now=NOW), {})["visible"]["all"]
    assert unknown["cover_shown"] == 0 and unknown["cover_open_library_unknown"] == 1


def test_a_reply_is_read_strictly_and_doubt_is_unknown():
    reply = {"OLID:OL1M": {"bib_key": "OLID:OL1M", "thumbnail_url": "https://covers.openlibrary.org/b/id/123-S.jpg"},
             "OLID:OL2M": {"bib_key": "OLID:OL2M", "info_url": "https://openlibrary.org/books/OL2M"},
             "OLID:OL3M": {"bib_key": "OLID:OL3M", "thumbnail_url": "https://evil.example/b/id/1-S.jpg"},
             "OLID:OL4M": {"bib_key": "OLID:OL9M", "thumbnail_url": "https://covers.openlibrary.org/b/id/5-S.jpg"},
             "OLID:OL5M": "nonsense"}
    assert bc.read_batch(["OL1M", "OL2M", "OL3M", "OL4M", "OL5M", "OL6M"], reply) == {"OL1M": True, "OL2M": False}
    with pytest.raises(ValueError):
        bc.read_batch(["OL1M"], ["not", "an", "object"])


class Client:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    async def get(self, url, params):
        self.calls.append((url, params))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def answer(ids, status=200):
    return httpx.Response(status, json={"OLID:" + i: {"bib_key": "OLID:" + i,
        "thumbnail_url": f"https://covers.openlibrary.org/b/id/{n + 1}-S.jpg"} for n, i in enumerate(ids)})


@pytest.fixture(autouse=True)
def clean():
    bc._cache.clear()
    yield
    bc._cache.clear()


@pytest.mark.asyncio
async def test_the_source_check_batches_and_a_repeat_asks_nothing_again():
    ids = [f"OL{n}M" for n in range(1, 61)]
    ordered = sorted(ids)
    client = Client([answer(ordered[:50]), answer(ordered[50:])])
    first = await bc.check_source(ids + ["not-an-id", ids[0]], client=client, pause=0)
    assert first["requests"] == 2 and first["answered"] == 60 and first["stopped"] is None
    assert client.calls[0][0] == bc.BOOKS_API and client.calls[0][1]["format"] == "json"
    assert client.calls[0][1]["bibkeys"].count("OLID:") == 50
    again = await bc.check_source(ids, client=Client([]), pause=0)
    assert again["requests"] == 0 and again["from_memory"] == 60 and again["answered"] == 60


@pytest.mark.asyncio
@pytest.mark.parametrize("second", [httpx.Response(503), httpx.Response(200, text="<html>busy</html>"),
                                    httpx.ConnectError("down"), httpx.Response(200, json=["x"])])
async def test_a_failed_request_keeps_the_answers_so_far_and_leaves_the_rest_unknown(second):
    ids = sorted(f"OL{n}M" for n in range(1, 121))
    client = Client([answer(ids[:50]), second, answer(ids[100:])])
    report = await bc.check_source(ids, client=client, pause=0)
    assert report["requests"] == 2 and report["answered"] == 50 and report["stopped"]
    assert len(client.replies) == 1          # the third batch was never asked
    assert set(report["pictured"]) == set(ids[:50])


@pytest.mark.asyncio
async def test_a_source_failure_never_breaks_the_report(monkeypatch):
    async def boom(_ids):
        raise RuntimeError("boom")
    monkeypatch.setattr(bc, "check_source", boom)
    assert await bc.check_source_safely(["OL1M"]) == {"status": "FAILED", "reason": "RuntimeError"}


def test_the_source_check_is_off_by_default_and_the_report_is_founder_only(monkeypatch):
    monkeypatch.delenv(bc.SOURCE_CHECK_FLAG, raising=False)
    assert bc.source_check_enabled() is False
    monkeypatch.setenv(bc.SOURCE_CHECK_FLAG, "true")
    assert bc.source_check_enabled() is True
    assert {r.path for r in bc.router.routes} == {"/api/v1/founder/book-coverage/report"}
    assert any("require_platform_admin_request" in str(d.dependency) for d in bc.router.dependencies)
    source = (ROOT / "backend/app/book_coverage.py").read_text(encoding="utf-8").lower()
    # Read only, and never the Covers API: no image is requested, kept or mirrored by the server.
    for word in ("insert into", "update tcg", "delete from"):
        assert word not in source
    assert bc.BOOKS_API == "https://openlibrary.org/api/books"
    assert 'get("https://covers' not in source and "media_assets" not in source.split('"""', 2)[2]


def test_the_source_is_never_asked_about_a_hidden_book():
    source = (ROOT / "backend/app/book_coverage.py").read_text(encoding="utf-8")
    assert 'if b["edition_id"] and not b["hidden"]]' in source
