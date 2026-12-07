"""Reference picture feature cache (7 Dec 2026, option A): a picture pick downloads nothing for stored
pictures, a missing one is downloaded, logged as PICK_CACHE_MISS and stored, and the bulk build never
runs while a scan read is in flight. Off by default."""
from __future__ import annotations

import asyncio
import io
import logging
import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "ocr_reader"))
import feature_cache  # noqa: E402
import picture_pick  # noqa: E402


import pytest


@pytest.fixture(autouse=True)
def _disk_never_full(monkeypatch):
    """The tests do not depend on the machine's own disk (the disk-limit test sets its own figures)."""
    monkeypatch.setattr(feature_cache, "FULL_SHARE", 1.01)


class KeyPoint:
    def __init__(self, x, y):
        self.pt = (x, y)


def embed(image, model=None):
    v = np.asarray(image.convert("RGB").resize((4, 4)), np.float32).mean(axis=(0, 1)) + 1
    return v / np.linalg.norm(v)


def png(colour):
    b = io.BytesIO()
    Image.new("RGB", (63, 88), colour).save(b, "PNG")
    return b.getvalue()


def fake_orb(monkeypatch):
    """No OpenCV here: ORB is faked (keypoints from the colour), inliers = matching keypoint count."""
    def prepare(picture):
        r, g, b = np.asarray(picture.convert("RGB").resize((1, 1)))[0, 0]
        return [KeyPoint(float(r), float(g)), KeyPoint(float(b), 1.0)], np.full((2, 32), int(r) % 256, np.uint8)

    def inliers(reference, photo):
        return 9 if int(reference[1][0, 0]) == int(photo[1][0, 0]) else 1
    monkeypatch.setattr(picture_pick, "orb_prepare", prepare)
    monkeypatch.setattr(picture_pick, "orb_inliers", inliers)


def test_off_by_default_and_the_volume_path():
    assert feature_cache.enabled({}) is False and feature_cache.enabled({"OCR_FEATURE_CACHE": "on"}) is True
    assert str(feature_cache.directory({})).replace("\\", "/") == "/data/features"


def test_the_store_keeps_features_on_disk_and_in_memory(tmp_path):
    store = feature_cache.FeatureStore(tmp_path, memory_entries=1)
    assert store.get("https://x/a") is None and store.counts["misses"] == 1
    store.put("https://x/a", np.ones(3), np.zeros(3), [KeyPoint(1.0, 2.0)], np.full((1, 32), 7, np.uint8))
    store.put("https://x/b", np.ones(3), np.ones(3), [], None)
    assert len(store.memory) == 1                                         # the LRU keeps the newest only
    fresh = feature_cache.FeatureStore(tmp_path)                          # a restart reads the volume
    entry = fresh.get("https://x/a")
    assert entry is not None and entry["pts"].tolist() == [[1.0, 2.0]] and int(entry["desc"][0, 0]) == 7
    assert fresh.get("https://x/b")["desc"] is None and fresh.has("https://x/a")
    kp, desc = feature_cache.orb_reference(entry)
    assert kp[0].pt == (1.0, 2.0) and desc.shape == (1, 32)
    assert not list(tmp_path.rglob("*.tmp"))                              # written atomically


def test_a_pick_downloads_only_what_is_not_stored_and_stores_it(tmp_path, monkeypatch, caplog):
    fake_orb(monkeypatch)
    store = feature_cache.FeatureStore(tmp_path)
    blobs = {"https://x/red": png((210, 20, 20)), "https://x/blue": png((20, 20, 210))}
    fetched = []

    def fetch(url):
        fetched.append(url)
        return blobs.get(url)
    photo = Image.new("RGB", (63, 88), (210, 20, 20))
    with caplog.at_level(logging.WARNING):
        first = picture_pick.pick(photo, list(blobs), embed_fn=embed, fetch_fn=fetch, cache=store)
    assert fetched == ["https://x/red", "https://x/blue"] and first["cache_misses"] == 2
    assert "PICK_CACHE_MISS references=2 of=2" in caplog.text
    fetched.clear()
    second = picture_pick.pick(photo, list(blobs), embed_fn=embed, fetch_fn=fetch, cache=store)
    assert fetched == [] and second["cache_hits"] == 2 and second["cache_misses"] == 0   # no download at all
    for a, b in zip(first["scores"], second["scores"]):
        assert abs(a["whole"] - b["whole"]) < 1e-2 and abs(a["art"] - b["art"]) < 1e-2 and a["orb"] == b["orb"]
    assert second["scores"][0]["orb"] == 9 and second["scores"][1]["orb"] == 1          # same decision inputs


def test_without_the_cache_the_pick_is_exactly_as_before(monkeypatch):
    monkeypatch.setattr(feature_cache, "store", lambda: None)
    blobs = {"https://x/red": png((210, 20, 20))}
    out = picture_pick.pick(Image.new("RGB", (63, 88), (200, 30, 25)), list(blobs), embed_fn=embed,
                            fetch_fn=blobs.get, orb_fn=lambda picture: 7)
    assert out["scores"][0]["orb"] == 7 and out["cache_hits"] is None and "cached" not in out["scores"][0]


def test_the_bulk_build_skips_stored_pictures_and_waits_while_a_scan_is_read(tmp_path, monkeypatch):
    fake_orb(monkeypatch)
    store = feature_cache.FeatureStore(tmp_path)
    blobs = {"https://x/red": png((210, 20, 20)), "https://x/blue": png((20, 20, 210)), "https://x/bad": b"nope"}
    busy = iter([True, True, False] + [False] * 20)
    out = picture_pick.build_features([*blobs, "https://x/none"], embed_fn=embed, fetch_fn=blobs.get, cache=store,
                                      busy=lambda: next(busy), pause_s=0)
    assert out == {"stored": 2, "already": 0, "not_fetched": 1, "bad": 1}
    again = picture_pick.build_features(list(blobs)[:2], embed_fn=embed, fetch_fn=blobs.get, cache=store)
    assert again["already"] == 2 and again["stored"] == 0


def test_the_reader_routes_and_the_founder_build_job():
    service = (ROOT / "tools/ocr_reader/ocr_reader_service.py").read_text(encoding="utf-8")
    assert '@api.post("/v1/features/build")' in service and '@api.get("/v1/features/status")' in service
    assert 'busy=lambda: _stats["in_flight"] > 0' in service and "key_ok(x_ocr_reader_key" in service
    from app import picture_feature_build as pfb
    from app.access_control import require_platform_admin_request
    assert pfb.URLS_SQL.strip().lower().startswith("select") and "image_url > $1" in pfb.URLS_SQL
    assert any(d.dependency is require_platform_admin_request for d in pfb.router.dependencies)
    assert "app.include_router(picture_feature_build_router)" in (ROOT / "backend/app/main.py").read_text(encoding="utf-8")


def test_the_founder_job_pages_urls_batch_by_batch_and_resumes(monkeypatch):
    from app import picture_feature_build as pfb
    import contextlib
    library = [f"https://x/{i:03d}" for i in range(7)]
    saved = {}

    class Connection:
        async def fetch(self, sql, after, limit):
            return [{"image_url": u} for u in library if u > after][:limit]

    @contextlib.asynccontextmanager
    async def connect(*args, **kwargs):
        yield Connection()

    async def no_admin(connection):
        return None

    async def load():
        return dict(saved) or {"after": "", "sent": 0, "batches": 0}

    async def save(state):
        saved.clear(); saved.update(state)
    calls = []

    async def call_reader(method, path, body=None):
        calls.append((method, path, len((body or {}).get("urls") or [])))
        return (202, {"accepted": 3}) if method == "POST" else (200, {"build": {"state": "DONE", "result": {"stored": 3}}})

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(pfb, "user_connection", connect)
    monkeypatch.setattr(pfb, "require_platform_admin", no_admin)
    monkeypatch.setattr(pfb, "load_state", load)
    monkeypatch.setattr(pfb, "save_state", save)
    monkeypatch.setattr(pfb, "BATCH", 3)
    state = asyncio.run(pfb.run_build(None, "actor", object(), sleep=no_sleep, call_reader=call_reader, max_batches=2))
    assert state["sent"] == 6 and state["after"] == library[5] and [c for c in calls if c[0] == "POST"] == [
        ("POST", "/v1/features/build", 3), ("POST", "/v1/features/build", 3)]
    calls.clear()
    done = asyncio.run(pfb.run_build(None, "actor", object(), sleep=no_sleep, call_reader=call_reader))
    assert done["status"] == "DONE" and done["sent"] == 7 and calls[0] == ("POST", "/v1/features/build", 1)
    # 7 Dec 2026: pressing build after a finished pass starts a new pass from the first URL, so pictures
    # the reader could not fetch are tried again (stored ones are skipped by the reader).
    calls.clear()
    again = asyncio.run(pfb.run_build(None, "actor", object(), sleep=no_sleep, call_reader=call_reader))
    assert again["pass"] == 2 and again["pass_sent"] == 7 and again["sent"] == 14 and len(calls) == 6
    # from_start restarts a pass that stopped part way.
    saved.update(status="STOPPED", after=library[3])
    restarted = asyncio.run(pfb.run_build(None, "actor", object(), sleep=no_sleep, call_reader=call_reader,
                                          max_batches=1, from_start=True))
    assert restarted["pass"] == 3 and restarted["after"] == library[2]


def test_each_pass_counts_what_the_reader_could_not_fetch(monkeypatch):
    from app import picture_feature_build as pfb
    import contextlib
    library = [f"https://x/{i}" for i in range(4)]
    saved = {}

    class Connection:
        async def fetch(self, sql, after, limit):
            return [{"image_url": u} for u in library if u > after][:limit]

    @contextlib.asynccontextmanager
    async def connect(*args, **kwargs):
        yield Connection()

    async def no_admin(connection):
        return None

    async def load():
        return dict(saved) or {"after": "", "sent": 0, "batches": 0}

    async def save(state):
        saved.clear(); saved.update(state)

    async def call_reader(method, path, body=None):
        return (202, {}) if method == "POST" else (200, {"build": {"state": "DONE", "result": {"stored": 1, "not_fetched": 1}}})

    async def no_sleep(_s):
        return None
    for name, value in (("user_connection", connect), ("require_platform_admin", no_admin), ("load_state", load),
                        ("save_state", save), ("BATCH", 2)):
        monkeypatch.setattr(pfb, name, value)
    state = asyncio.run(pfb.run_build(None, "actor", object(), sleep=no_sleep, call_reader=call_reader))
    assert state["status"] == "DONE" and state["not_fetched"] == 2
    source = (ROOT / "backend/app/picture_feature_build.py").read_text(encoding="utf-8")
    assert "from_start: bool = False" in source and '"from_start": from_start' in source


# --- The disk can never make a scan fail: every bad state falls back to today's download ---------------

def _fresh_store(monkeypatch, environ):
    monkeypatch.setattr(feature_cache, "_store", {})
    for name in ("OCR_FEATURE_CACHE", "OCR_FEATURE_DIR"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    return feature_cache.store()


def _pick_downloads(monkeypatch, cache=None):
    fake_orb(monkeypatch)
    blobs = {"https://x/red": png((210, 20, 20))}
    fetched = []

    def fetch(url):
        fetched.append(url)
        return blobs.get(url)
    out = picture_pick.pick(Image.new("RGB", (63, 88), (210, 20, 20)), list(blobs), embed_fn=embed, fetch_fn=fetch,
                            cache=cache)
    return out, fetched


def test_cache_on_with_no_volume_mounted_downloads_as_today(tmp_path, monkeypatch):
    missing = tmp_path / "data"                               # /data does not exist: not mounted
    assert _fresh_store(monkeypatch, {"OCR_FEATURE_CACHE": "on", "OCR_FEATURE_DIR": str(missing / "features")}) is None
    assert not missing.exists()                               # never created on the container's own disk
    out, fetched = _pick_downloads(monkeypatch)
    assert fetched == ["https://x/red"] and out["scores"][0]["orb"] == 9 and out["cache_hits"] is None


def test_an_empty_volume_downloads_and_fills_itself(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    store = _fresh_store(monkeypatch, {"OCR_FEATURE_CACHE": "on", "OCR_FEATURE_DIR": str(tmp_path / "data" / "features")})
    assert store is not None and not list((tmp_path / "data" / "features").rglob("*.npz"))
    out, fetched = _pick_downloads(monkeypatch, store)
    assert fetched == ["https://x/red"] and out["cache_misses"] == 1 and store.has("https://x/red")


def test_an_unwritable_volume_downloads_as_today(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()

    def refuse(self, *args, **kwargs):
        raise PermissionError("read-only")
    monkeypatch.setattr(Path, "write_bytes", refuse)
    assert _fresh_store(monkeypatch, {"OCR_FEATURE_CACHE": "on", "OCR_FEATURE_DIR": str(tmp_path / "data" / "features")}) is None


def test_a_damaged_file_is_a_miss_downloaded_and_rebuilt(tmp_path, monkeypatch):
    store = feature_cache.FeatureStore(tmp_path)
    bad = store.path("https://x/red")
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"not an npz")
    out, fetched = _pick_downloads(monkeypatch, store)
    assert fetched == ["https://x/red"] and out["scores"][0]["orb"] == 9 and store.counts["errors"] == 1
    assert feature_cache.FeatureStore(tmp_path).get("https://x/red") is not None     # rebuilt from the download


def test_a_disk_that_fills_up_never_fails_the_pick(tmp_path, monkeypatch):
    store = feature_cache.FeatureStore(tmp_path)

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(store, "put", full)
    out, fetched = _pick_downloads(monkeypatch, store)
    assert fetched == ["https://x/red"] and "error" not in out["scores"][0]


def test_only_reference_pictures_are_stored_never_the_sellers_photo(tmp_path, monkeypatch):
    store = feature_cache.FeatureStore(tmp_path)
    stored = []
    real_put = store.put
    monkeypatch.setattr(store, "put", lambda url, *a, **k: (stored.append(url), real_put(url, *a, **k)))
    _pick_downloads(monkeypatch, store)
    assert stored == ["https://x/red"] and len(list(tmp_path.rglob("*.npz"))) == 1     # the reference only
    with np.load(next(tmp_path.rglob("*.npz"))) as data:
        assert set(data.files) == {"format", "whole", "art", "pts", "desc"}             # numbers, no picture
    from app import free_number_reader as fr
    assert "from tcg.reference_cards" in fr.REFS_SQL                                    # the URLs picks send



def test_positions_are_stored_as_float16_and_read_back_within_half_a_pixel(tmp_path):
    """7 Dec 2026: the volume is 5,000 MB (the plan maximum); float16 positions save about 6 KB a picture."""
    store = feature_cache.FeatureStore(tmp_path)
    points = [KeyPoint(799.25, 13.5), KeyPoint(0.0, 512.75)]
    store.put("https://x/a", np.ones(3), np.ones(3), points, np.full((2, 32), 1, np.uint8))
    with np.load(next(tmp_path.rglob("*.npz"))) as data:
        assert data["pts"].dtype == np.float16
    entry = feature_cache.FeatureStore(tmp_path).get("https://x/a")
    assert entry["pts"].dtype == np.float32
    assert np.abs(entry["pts"] - np.float32([p.pt for p in points])).max() <= 0.5



def test_the_store_reports_its_disk_and_stops_writing_at_ninety_percent(tmp_path, monkeypatch):
    """7 Dec 2026: the volume is 5,000 MB. At 90% the build stops cleanly and scans keep working."""
    import shutil
    from collections import namedtuple
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(feature_cache, "FULL_SHARE", 0.90)
    used = {"bytes": 4_000_000_000}
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(5_000_000_000, used["bytes"], 5_000_000_000 - used["bytes"]))
    store = feature_cache.FeatureStore(tmp_path)
    stats = store.stats()
    assert stats["disk"]["used_bytes"] == 4_000_000_000 and stats["disk"]["used_share"] == 0.8 and stats["full"] is False
    store.put("https://x/a", np.ones(3), np.ones(3), [], None)                   # under the limit: stored
    used["bytes"] = 4_600_000_000
    store.disk(fresh=True)
    assert store.full() and store.stats()["full"] is True
    try:
        store.put("https://x/b", np.ones(3), np.ones(3), [], None)
        raise AssertionError("stored past the limit")
    except feature_cache.StoreFull:
        pass
    assert store.counts["not_stored_full"] == 1 and store.get("https://x/a") is not None      # nothing removed
    fake_orb(monkeypatch)
    blobs = {"https://x/red": png((210, 20, 20))}
    out = picture_pick.pick(Image.new("RGB", (63, 88), (210, 20, 20)), list(blobs), embed_fn=embed,
                            fetch_fn=blobs.get, cache=store)
    assert out["scores"][0]["orb"] == 9 and out["cache_misses"] == 1                    # a full store still scores
    built = picture_pick.build_features(["https://x/new"], embed_fn=embed, fetch_fn=blobs.get, cache=store)
    assert built["stopped"] == "DISK_FULL" and built["stored"] == 0
    from app import picture_feature_build as pfb
    assert '"the feature volume is at its disk limit"' in (ROOT / "backend/app/picture_feature_build.py").read_text(encoding="utf-8")
    assert pfb.BATCH == 500


def test_the_speed_check_reports_the_picture_cache_hit_rate():
    from app import free_reader_speed_check as sc
    rows = [{"pick_cache_hits": 5, "pick_cache_misses": 1}, {"pick_cache_hits": 3, "pick_cache_misses": 1}, {}]
    assert sc.picture_cache(rows) == {"on": True, "stored": 8, "downloaded": 2, "hit_rate": 0.8}
    assert sc.picture_cache([{}])["on"] is False
    fr = (ROOT / "backend/app/free_number_reader.py").read_text(encoding="utf-8")
    assert '"pick_cache_hits": reply.get("cache_hits"), "pick_cache_misses": reply.get("cache_misses")' in fr


def test_the_bulk_build_downloads_a_few_at_once_and_embeds_one_at_a_time(tmp_path, monkeypatch):
    """Fill of 7 Dec 2026: one slow site (~1 s to answer, 70-240 KB/s) made 0.4 pictures a second."""
    import threading
    import time as clock
    fake_orb(monkeypatch)
    store = feature_cache.FeatureStore(tmp_path)
    urls = [f"https://x/{i}" for i in range(6)]
    at_once, peak, lock = [0], [0], threading.Lock()

    def slow(url):
        with lock:
            at_once[0] += 1
            peak[0] = max(peak[0], at_once[0])
        clock.sleep(0.05)
        with lock:
            at_once[0] -= 1
        return png((10 * len(url), 20, 20))
    embeds = []
    out = picture_pick.build_features(urls, embed_fn=lambda p, m=None: embeds.append(1) or embed(p, m),
                                      fetch_fn=slow, cache=store, fetches=3)
    assert out["stored"] == 6 and peak[0] == 3 and len(embeds) == 12


def test_a_build_download_waits_longer_and_retries_once():
    seen, pauses = [], []

    class Response:
        def __init__(self, body): self.body = body
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n): return self.body

    def flaky(request, timeout):
        seen.append(timeout)
        if len(seen) == 1:
            raise TimeoutError("slow site")
        return Response(b"picture")
    assert picture_pick.build_fetch("https://x/big", opener=flaky, sleep=pauses.append) == b"picture"
    assert seen == [picture_pick.BUILD_FETCH_TIMEOUT_S] * 2 and pauses == [picture_pick.BUILD_RETRY_PAUSE_S]
    assert picture_pick.BUILD_FETCH_TIMEOUT_S >= 20 and picture_pick.FETCH_TIMEOUT_S == 6.0   # scans unchanged
    assert picture_pick.build_fetch("http://x/plain", opener=flaky) is None


def test_the_build_hands_freed_memory_back_every_so_often(tmp_path, monkeypatch):
    fake_orb(monkeypatch)
    monkeypatch.setattr(picture_pick, "TRIM_EVERY", 2)
    store = feature_cache.FeatureStore(tmp_path)
    blobs = {f"https://x/{i}": png((40 * i, 20, 20)) for i in range(5)}
    trims = []
    picture_pick.build_features(list(blobs), embed_fn=embed, fetch_fn=blobs.get, cache=store,
                                trim=lambda: trims.append(1))
    assert len(trims) == 2
    assert picture_pick.trim_heap() in (True, False)            # never raises off Linux
