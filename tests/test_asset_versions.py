"""Served pages stamp /assets links with a content fingerprint (3 Dec 2026)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from app import asset_versions
from app.asset_versions import VersionedHTMLResponse, asset_fingerprint, version_assets

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "backend" / "app" / "main.py"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


def test_hand_written_tag_is_replaced_by_the_file_fingerprint(tmp_path):
    (tmp_path / "scanner-flow.js").write_bytes(b"console.log(1)")
    html = '<script src="/assets/scanner-flow.js?v=scan-speed-20261202" defer></script>'
    out = version_assets(html, tmp_path)
    assert out == f'<script src="/assets/scanner-flow.js?v={_digest(b"console.log(1)")}" defer></script>'


def test_changed_file_gets_a_new_url_and_unchanged_keeps_it(tmp_path):
    path = tmp_path / "a.js"
    path.write_bytes(b"one")
    first = version_assets('<script src="/assets/a.js"></script>', tmp_path)
    assert version_assets('<script src="/assets/a.js"></script>', tmp_path) == first
    path.write_bytes(b"two!")  # different size, so the cache is refreshed
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    second = version_assets('<script src="/assets/a.js"></script>', tmp_path)
    assert second != first and _digest(b"two!") in second


def test_untagged_css_and_single_quotes_are_versioned(tmp_path):
    (tmp_path / "css").mkdir()
    (tmp_path / "css" / "site.css").write_bytes(b"body{}")
    out = version_assets("<link rel='stylesheet' href='/assets/css/site.css'>", tmp_path)
    assert out == f"<link rel='stylesheet' href='/assets/css/site.css?v={_digest(b'body{}')}'>"


def test_missing_outside_and_other_links_are_left_exactly_as_written(tmp_path):
    (tmp_path.parent / "secret.js").write_bytes(b"x")
    html = (
        '<script src="/assets/missing.js?v=1"></script>'
        '<script src="/assets/../secret.js?v=1"></script>'
        '<script src="https://cdn.example.com/assets/a.js"></script>'
        '<img src="/assets/logo.png?v=1">'
        '<script>const u = "/assets/a.js";</script>'
    )
    assert version_assets(html, tmp_path) == html


def test_response_class_versions_real_static_files():
    body = VersionedHTMLResponse('<script src="/assets/scanner-flow.js?v=old" defer></script>').body.decode()
    expected = asset_fingerprint("scanner-flow.js")
    assert expected and f"/assets/scanner-flow.js?v={expected}" in body
    assert "v=old" not in body


def test_every_page_route_in_main_uses_the_versioned_response():
    source = MAIN.read_text(encoding="utf-8")
    assert "from .asset_versions import VersionedHTMLResponse as HTMLResponse" in source
    assert "from fastapi.responses import FileResponse, HTMLResponse" not in source
    assert asset_versions.STATIC_DIR == MAIN.parent / "static"
