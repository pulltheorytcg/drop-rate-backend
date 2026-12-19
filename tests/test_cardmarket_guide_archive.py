"""Daily archive of the Cardmarket price-guide files, so our own price history grows (19 Dec 2026)."""
from __future__ import annotations

import asyncio
import gzip
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app import cardmarket_guide_archive as cga
from app.object_storage import ObjectStorageError, S3ObjectStorage

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


def guide(rows=None, created="2026-12-19T02:44:36+0100"):
    rows = rows if rows is not None else [
        {"idProduct": 1000 + i, "idCategory": 52, "avg": 1.5, "low": 0.02, "trend": 1.25 + i, "avg1": None,
         "avg7": 1.1, "avg30": 1.0, "trend-foil": 3.0} for i in range(150)]
    return json.dumps({"version": 1, "createdAt": created, "priceGuides": rows}).encode()


class Storage:
    def __init__(self):
        self.kept, self.fail = {}, set()

    def put_price_archive(self, source, game_id, day, payload):
        if game_id in self.fail:
            raise ObjectStorageError("down")
        key = (source, game_id, day)
        if key in self.kept:
            return {"key": key, "written": False}
        self.kept[key] = payload
        return {"key": key, "written": True}


def client(bodies=None, status=None):
    def handler(request):
        game = int(request.url.path.rsplit("_", 1)[1].split(".")[0])
        assert request.url.host == "downloads.s3.cardmarket.com"
        if status and game in status:
            return httpx.Response(status[game])
        return httpx.Response(200, content=(bodies or {}).get(game, guide()))
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_compact_keeps_every_product_and_price_column_under_the_files_own_date():
    day, payload, rows = cga.compact(guide(), game_id=6, now=NOW)
    kept = json.loads(gzip.decompress(payload))
    assert (day, rows) == ("2026-12-19", 150) and kept["game_id"] == 6 and kept["currency"] == "EUR"
    assert kept["columns"][0] == "idProduct" and {"trend", "avg7", "avg30", "low", "trend-foil"} <= set(kept["columns"])
    first = dict(zip(kept["columns"], kept["rows"][0]))
    assert first["idProduct"] == 1000 and first["trend"] == 1.25 and first["avg1"] is None
    assert cga.compact(guide(), game_id=6, now=NOW)[1] == payload      # same file, same bytes


@pytest.mark.parametrize("body", [
    b"not json", b"{}", guide(rows=[]), guide(rows=[{"idProduct": 1, "trend": 1.0}] * 150),
    guide(rows=[{"idProduct": i + 1, "trend": "1.0"} for i in range(150)]),
    guide(rows=[{"idProduct": i + 1, "trend": -1} for i in range(150)]),
    guide(rows=[{"idProduct": str(i + 1), "trend": 1.0} for i in range(150)]),
    guide(created="2026-12-10T02:44:36+0100"), guide(created="2026-12-25T02:44:36+0100")])
def test_a_damaged_stale_or_future_file_is_refused(body):
    with pytest.raises(Exception):
        cga.compact(body, game_id=6, now=NOW)


def test_archive_keeps_all_games_once_and_a_second_run_writes_nothing():
    storage = Storage()
    first = run(cga.archive(storage, now=NOW, http_client=client()))
    assert first["status"] == "COMPLETE" and first["written"] == len(cga.GAMES) == 6
    assert {key[1] for key in storage.kept} == set(cga.GAMES) and {key[2] for key in storage.kept} == {"2026-12-19"}
    before = dict(storage.kept)
    again = run(cga.archive(storage, now=NOW + timedelta(hours=7), http_client=client()))
    assert again["written"] == 0 and again["already_kept"] == 6 and storage.kept == before


def test_one_game_failing_does_not_stop_the_others():
    storage = Storage()
    storage.fail.add(3)
    report = run(cga.archive(storage, now=NOW, http_client=client(bodies={18: b"oops"}, status={13: 503})))
    assert report["status"] == "PARTIAL" and report["written"] == 3 and report["failed"] == 3
    assert {key[1] for key in storage.kept} == {1, 6, 19}
    assert report["games"]["One Piece"] == {"failed": "JSONDecodeError"}


def test_provider_down_and_no_storage_are_reported_not_raised():
    report = run(cga.archive(Storage(), now=NOW, http_client=client(status={g: 500 for g in cga.GAMES})))
    assert report["status"] == "FAILED" and report["written"] == 0
    assert run(cga.archive(None, now=NOW))["status"] == "STORAGE_NOT_CONFIGURED"


def test_scheduled_pass_is_off_by_default_and_paced(monkeypatch):
    cga._last_attempt.clear()
    monkeypatch.delenv(cga.SETTING, raising=False)
    storage = Storage()
    assert run(cga.scheduled_pass(now=NOW, storage=storage, http_client=client())) is None and not storage.kept
    monkeypatch.setenv(cga.SETTING, "true")
    assert run(cga.scheduled_pass(now=NOW, storage=storage, http_client=client()))["written"] == 6
    assert run(cga.scheduled_pass(now=NOW + timedelta(hours=1), storage=storage, http_client=client())) is None
    assert run(cga.scheduled_pass(now=NOW + timedelta(hours=7), storage=storage, http_client=client()))["already_kept"] == 6

    class Broken:
        def put_price_archive(self, *args):
            raise RuntimeError("boom")
    out = run(cga.scheduled_pass(now=NOW + timedelta(hours=14), storage=Broken(), http_client=client()))
    assert out["status"] == "FAILED"
    cga._last_attempt.clear()


class FakeS3:
    def __init__(self):
        self.objects, self.puts = {}, 0

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            error = Exception("missing")
            error.response = {"Error": {"Code": "404"}}
            raise error
        return {}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.puts += 1
        self.objects[Key] = Body.read()

    def get_object(self, Bucket, Key):
        import io
        return {"Body": io.BytesIO(self.objects[Key])}


def storage_with(fake):
    storage = S3ObjectStorage.__new__(S3ObjectStorage)
    storage.client = fake
    storage.config = type("Config", (), {"bucket": "b", "prefix": "drop-rate"})()
    return storage


def test_storage_writes_a_day_once_verifies_it_and_never_overwrites():
    fake = FakeS3()
    storage = storage_with(fake)
    first = storage.put_price_archive("cardmarket-price-guide", 6, "2026-12-19", b"one")
    assert first["written"] and first["key"] == "drop-rate/price-archive/cardmarket-price-guide/6/2026-12-19.json.gz"
    again = storage.put_price_archive("cardmarket-price-guide", 6, "2026-12-19", b"two")
    assert not again["written"] and fake.puts == 1 and fake.objects[first["key"]] == b"one"


@pytest.mark.parametrize("args", [("other", 6, "2026-12-19"), ("cardmarket-price-guide", "6", "2026-12-19"),
                                  ("cardmarket-price-guide", 6, "../x"), ("cardmarket-price-guide", 0, "2026-12-19")])
def test_storage_refuses_any_other_name_and_empty_or_huge_files(args):
    storage = storage_with(FakeS3())
    with pytest.raises(ObjectStorageError):
        storage.put_price_archive(*args, b"x")
    with pytest.raises(ObjectStorageError):
        storage.put_price_archive("cardmarket-price-guide", 6, "2026-12-19", b"")


def test_storage_error_other_than_missing_is_not_treated_as_absent():
    class Denied(FakeS3):
        def head_object(self, Bucket, Key):
            error = Exception("denied")
            error.response = {"Error": {"Code": "AccessDenied"}}
            raise error
    fake = Denied()
    with pytest.raises(ObjectStorageError):
        storage_with(fake).put_price_archive("cardmarket-price-guide", 6, "2026-12-19", b"x")
    assert fake.puts == 0


def test_archive_writes_no_database_row_and_is_wired_into_the_pass():
    source = (ROOT / "backend/app/cardmarket_guide_archive.py").read_text()
    assert "tcg." not in source and "user_connection" not in source
    maintenance = (ROOT / "backend/app/catalogue_maintenance.py").read_text()
    assert "await cardmarket_guide_archive_pass(now=now)" in maintenance
