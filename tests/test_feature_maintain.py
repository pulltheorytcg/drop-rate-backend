"""The reader's feature volume upkeep: compact float32 positions, prune pictures gone from the library (11 Dec 2026)."""
from __future__ import annotations

import io
import os
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "ocr_reader"))

import feature_cache as fc  # noqa: E402
import feature_maintain as fm  # noqa: E402


def old_file(store, url, n=300, seed=1):
    """A file as written before 7 Dec 14:00: float32 positions."""
    rng = np.random.default_rng(seed)
    pts = (rng.random((n, 2)) * np.float32([560, 780])).astype(np.float32)
    desc = rng.integers(0, 256, (n, 32), dtype=np.uint8)
    path = store.path(url)
    path.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    np.savez_compressed(buffer, format=np.int16(fc.FORMAT), whole=np.ones(384, np.float16), art=np.ones(384, np.float16),
                        pts=pts, desc=desc)
    path.write_bytes(buffer.getvalue())
    return path, pts, desc


def new_file(store, url):
    store.full = lambda: False                     # the test machine's own disk is not the reader's volume
    kps = [fc.Point((float(i), float(i))) for i in range(20)]
    store.put(url, np.ones(384), np.ones(384), kps, np.zeros((20, 32), np.uint8))
    return store.path(url)


def same(ref, photo):
    return len(ref[0])                             # a stand-in match where OpenCV is not installed (CI)


def test_replay_with_the_readers_own_match_agrees_at_float16():
    import pytest  # noqa: PLC0415
    pytest.importorskip("cv2")
    rng = np.random.default_rng(3)
    pts = (rng.random((400, 2)) * np.float32([560, 780])).astype(np.float32)
    desc = rng.integers(0, 256, (400, 32), dtype=np.uint8)
    a, b = fm.replay(pts, desc, 7)
    assert a == b and a > 300                     # nearly every point survives the synthetic view, at both precisions


def test_compact_dry_run_changes_nothing_then_rewrites_old_files_only(tmp_path):
    store = fc.FeatureStore(tmp_path)
    path, pts, desc = old_file(store, "https://x/old")
    fresh = new_file(store, "https://x/new")
    fresh_bytes, old_bytes = fresh.read_bytes(), path.read_bytes()
    dry = fm.compact(store, dry_run=True, orb_fn=same)
    assert dry["files"] == 2 and dry["float32_files"] == 1 and dry["rewritten"] == 0 and dry["replay_checked"] == 1
    assert dry["bytes_saved"] > 0 and path.read_bytes() == old_bytes
    store.get("https://x/old")                     # in memory with float32 positions
    done = fm.compact(store, dry_run=False, orb_fn=same)
    assert done["rewritten"] == 1 and done["kept_replay_differs"] == 0 and done["max_position_error_px"] <= 0.25
    with np.load(path) as data:
        assert data["pts"].dtype == np.float16 and np.array_equal(data["desc"], desc)
        assert data["whole"].dtype == np.float16 and int(data["format"]) == fc.FORMAT
    assert fresh.read_bytes() == fresh_bytes       # a file already float16 is never touched
    assert fc.key("https://x/old") not in store.memory
    entry = store.get("https://x/old")
    assert np.abs(entry["pts"] - pts).max() <= 0.25
    assert fm.compact(store, dry_run=False, orb_fn=same)["float32_files"] == 0


def test_compact_keeps_a_file_whose_match_would_change(tmp_path):
    store = fc.FeatureStore(tmp_path)
    path, _, _ = old_file(store, "https://x/old")
    before = path.read_bytes()
    calls = iter([10, 9])
    done = fm.compact(store, dry_run=False, orb_fn=lambda ref, photo: next(calls))
    assert done["kept_replay_differs"] == 1 and done["rewritten"] == 0 and path.read_bytes() == before


def test_compact_waits_while_a_scan_is_in_flight(tmp_path):
    store = fc.FeatureStore(tmp_path)
    old_file(store, "https://x/old")
    states = iter([True, True, False])
    assert fm.compact(store, dry_run=True, busy=lambda: next(states, False), pause_s=0,
                      orb_fn=same)["replay_checked"] == 1


def keys(n):
    return [f"{i:040x}" for i in range(n)]


def test_prune_refuses_a_short_keep_list_and_counts_on_a_dry_run(tmp_path):
    store = fc.FeatureStore(tmp_path)
    kept, gone = new_file(store, "https://x/kept"), new_file(store, "https://x/gone")
    short = fm.prune(store, [fc.key("https://x/kept")], dry_run=False, max_remove=5)
    assert short["refused"].startswith("KEEP_LIST_TOO_SHORT") and gone.exists()
    keep = keys(fm.MIN_KEEP_KEYS) + [fc.key("https://x/kept")]
    dry = fm.prune(store, keep, dry_run=True)
    assert dry["to_remove"] == 1 and dry["removed"] == 0 and gone.exists() and dry["bytes_to_remove"] > 0


def test_prune_removes_at_most_what_the_dry_run_allowed(tmp_path):
    store = fc.FeatureStore(tmp_path)
    kept, gone = new_file(store, "https://x/kept"), new_file(store, "https://x/gone")
    keep = keys(fm.MIN_KEEP_KEYS) + [fc.key("https://x/kept")]
    refused = fm.prune(store, keep, dry_run=False, max_remove=0)
    assert "MORE_THAN_MAX_REMOVE" in refused["refused"] and gone.exists()
    stale = kept.parent / "abc.1.2.tmp"
    stale.write_bytes(b"x")
    os.utime(stale, (0, 0))
    done = fm.prune(store, keep, dry_run=False, max_remove=1)
    assert done["removed"] == 1 and not gone.exists() and kept.exists() and not stale.exists()
    assert fc.key("https://x/gone") not in store.memory


def test_reader_and_api_routes_are_wired():
    service = (ROOT / "tools/ocr_reader/ocr_reader_service.py").read_text(encoding="utf-8")
    assert '@api.post("/v1/features/maintain")' in service and '"maintain": _maintain_status()' in service
    assert "dry_run = body.get(\"dry_run\", True) is not False" in service      # a dry run unless asked otherwise
    sys.path.insert(0, str(ROOT / "backend"))
    from app import picture_feature_build as pfb
    paths = {r.path for r in pfb.router.routes}
    assert {"/api/v1/founder/recognition/picture-cache/compact", "/api/v1/founder/recognition/picture-cache/prune"} <= paths
    assert pfb.feature_key("https://x/a") == fc.key("https://x/a")
    assert pfb.KEEP_URLS_SQL.strip().lower().startswith("select")
