"""Plan 24-H part 2: compression, year-long caching of fingerprinted files,
sized logo and favicon, and ETags on a short list of safe reads.

Money endpoints stay ``no-store``; the policy header is unchanged.
"""
from __future__ import annotations

import gzip
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.testclient import TestClient

from app import asset_versions
from app.asset_versions import IMMUTABLE, asset_cache_control, asset_fingerprint, stylesheet, version_assets, version_css
from app.http_compression import CompressTextMiddleware, is_compressible
from app.http_etag import CACHE_CONTROL, ETAG_PATHS, ReadETagMiddleware, body_etag, etag_matches
from app.main import create_app
from app.settings import get_settings

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend/app/static"
PAGES = ["index.html", "owner.html", "owner-join.html", "join.html", "seller-hub-launch.html"]
MONEY_PATHS = [
    # The seller hub's money reads, then the founder-side ones.
    "/api/v1/owner/finance/summary", "/api/v1/owner/finance/sales", "/api/v1/owner/finance/settlements",
    "/api/v1/owner/finance/payouts", "/api/v1/payout-preferences", "/api/v1/stripe/connect/status",
    "/api/v1/finance/sales", "/api/v1/finance/settlements", "/api/v1/finance/payouts",
]


@pytest.fixture
def app(monkeypatch):
    # Inert credentials; the lifespan (database, jobs) is not started.
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://invalid.example/unused")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-only-public-key")
    get_settings.cache_clear()
    try:
        yield create_app()
    finally:
        get_settings.cache_clear()


@pytest.fixture
def client(app):
    return TestClient(app, raise_server_exceptions=True)


def replace_route(app: FastAPI, path: str, handler) -> None:
    """Stand in for a signed-in read so the real middleware stack can be exercised."""
    app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != path]
    app.add_api_route(path, handler, methods=["GET"])


# ---- compression ----

def test_text_is_gzipped_and_pictures_fonts_and_small_answers_are_not(client):
    script = client.get("/assets/owner-portal.js", headers={"Accept-Encoding": "gzip"})
    raw = (STATIC / "owner-portal.js").read_bytes()
    assert script.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in script.headers["vary"]
    assert script.content == raw                                  # the client decodes it back
    assert script.num_bytes_downloaded < len(raw) / 3             # before / after on the wire
    style = client.get("/assets/owner-portal.css", headers={"Accept-Encoding": "gzip, br"})
    assert style.headers["content-encoding"] == "gzip"
    page = client.get("/owner", headers={"Accept-Encoding": "gzip"})
    assert page.headers["content-encoding"] == "gzip" and "<title>" in page.text
    for name in ["brand-assets/storefront-logo-458.webp", "brand-assets/favicon-64.png", "fonts/InterVariable.woff2"]:
        assert "content-encoding" not in client.get(f"/assets/{name}", headers={"Accept-Encoding": "gzip"}).headers, name
    small = client.get("/health/live", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in small.headers and small.json()["status"] == "ok"
    plain = client.get("/assets/owner-portal.js", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.content == raw


def test_compression_middleware_rules():
    inner = FastAPI()
    big = "collection " * 400

    @inner.get("/json")
    async def as_json():
        return JSONResponse({"text": big})

    @inner.get("/stream")
    async def as_stream():
        async def parts():
            for _ in range(5):
                yield big.encode()
        return StreamingResponse(parts(), media_type="text/plain")

    @inner.get("/events")
    async def as_events():
        return PlainTextResponse(big, media_type="text/event-stream")

    @inner.get("/encoded")
    async def already_encoded():
        return Response(gzip.compress(big.encode()), media_type="text/plain", headers={"Content-Encoding": "gzip"})

    @inner.get("/tiny")
    async def tiny():
        return PlainTextResponse("x" * 1023)

    @inner.get("/floor")
    async def at_floor():
        return PlainTextResponse("x" * 1024)

    @inner.get("/empty")
    async def empty():
        return Response(status_code=204)

    inner.add_middleware(CompressTextMiddleware, minimum_size=1024)
    c = TestClient(inner)
    gz = {"Accept-Encoding": "gzip"}
    assert c.get("/json", headers=gz).headers["content-encoding"] == "gzip"
    assert c.get("/json", headers=gz).json() == {"text": big}
    stream = c.get("/stream", headers=gz)
    assert stream.headers["content-encoding"] == "gzip" and stream.text == big * 5
    assert "content-length" not in stream.headers
    assert "content-encoding" not in c.get("/events", headers=gz).headers
    encoded = c.get("/encoded", headers=gz)
    assert encoded.text == big                                   # not compressed twice
    assert "content-encoding" not in c.get("/tiny", headers=gz).headers
    assert c.get("/floor", headers=gz).headers["content-encoding"] == "gzip"
    assert c.get("/empty", headers=gz).status_code == 204
    assert "content-encoding" not in c.get("/json", headers={"Accept-Encoding": "br"}).headers
    assert is_compressible("application/json; charset=utf-8") and is_compressible("image/svg+xml")
    assert not is_compressible("image/webp") and not is_compressible("font/woff2") and not is_compressible(None)


# ---- fingerprints and caching ----

def test_pages_stamp_pictures_and_the_stamped_url_is_cached_for_a_year(client):
    html = client.get("/owner").text
    icon = re.search(r'<link rel="icon"[^>]*href="(/assets/brand-assets/favicon-64\.png\?v=([0-9a-f]{12}))"', html)
    logo = re.search(r'src="(/assets/brand-assets/storefront-logo-458\.webp\?v=([0-9a-f]{12}))"', html)
    assert icon and logo
    assert icon.group(2) == asset_fingerprint("brand-assets/favicon-64.png")
    for url in (icon.group(1), logo.group(1)):
        answer = client.get(url)
        assert answer.status_code == 200 and answer.headers["cache-control"] == IMMUTABLE == "public, max-age=31536000, immutable"
    script = re.search(r'src="(/assets/hub-session\.js\?v=[0-9a-f]{12})"', html).group(1)
    assert client.get(script).headers["cache-control"] == IMMUTABLE
    # Every stylesheet and script link on the page is stamped with the current fingerprint.
    links = re.findall(r'(?:src|href)="(/assets/[^"?]+\.(?:js|css))\?v=([^"]+)"', html)
    assert len(links) > 40
    for path, version in links:
        assert version == asset_fingerprint(path[len("/assets/"):]), path


def test_only_the_current_fingerprint_is_immutable(client):
    current = asset_fingerprint("catalogue-browser.js")
    assert client.get(f"/assets/catalogue-browser.js?v={current}").headers["cache-control"] == IMMUTABLE
    # Another release's fingerprint (old page after a deploy, or a new page reaching an
    # old instance) must never pin these bytes: it revalidates.
    assert client.get("/assets/catalogue-browser.js?v=000000000000").headers["cache-control"] == "no-cache"
    # A hand-written tag keeps the one-day rule; no tag revalidates; a miss is no-store.
    assert client.get("/assets/catalogue-browser.js?v=unified-20261104").headers["cache-control"] == "public, max-age=86400"
    assert client.get("/assets/catalogue-browser.js").headers["cache-control"] == "no-cache"
    assert client.get(f"/assets/nope.js?v={current}").headers["cache-control"] == "no-store"
    assert asset_cache_control("/assets/../main.py", "000000000000") == "no-cache"
    assert asset_cache_control("/owner", current) == "no-cache"
    # Pages and API answers are untouched by any of this.
    assert client.get("/owner").headers["cache-control"] == "no-store"
    assert client.get("/api/v1/me").headers["cache-control"] == "no-store"


def test_stylesheets_are_served_with_their_fonts_and_pictures_stamped(client):
    font = asset_fingerprint("fonts/InterVariable.woff2")
    sheets = [path for path in sorted(STATIC.glob("*.css")) if "/assets/fonts/InterVariable.woff2" in path.read_text(encoding="utf-8")]
    assert sheets
    name = sheets[0].name
    version = asset_fingerprint(name)
    answer = client.get(f"/assets/{name}?v={version}")
    assert answer.headers["cache-control"] == IMMUTABLE and answer.headers["content-type"].startswith("text/css")
    assert f"/assets/fonts/InterVariable.woff2?v={font}" in answer.text
    assert client.get(f"/assets/fonts/InterVariable.woff2?v={font}").headers["cache-control"] == IMMUTABLE
    # Revalidation of a stylesheet is an empty 304.
    again = client.get(f"/assets/{name}", headers={"If-None-Match": answer.headers["etag"]})
    assert again.status_code == 304 and again.content == b"" and again.headers["cache-control"] == "no-cache"
    assert client.post(f"/assets/{name}").status_code == 405
    # A hand-written tag inside a stylesheet is replaced by the real fingerprint.
    founder = (STATIC / "brand-assets/drop-rate-founder-hq.png")
    stamped = version_css('a{background:url("/assets/brand-assets/drop-rate-founder-hq.png?v=20260926")}')
    assert stamped == f'a{{background:url("/assets/brand-assets/drop-rate-founder-hq.png?v={asset_fingerprint(founder.relative_to(STATIC).as_posix())}")}}'


def test_a_changed_font_changes_the_stylesheet_fingerprint(tmp_path):
    (tmp_path / "fonts").mkdir()
    (tmp_path / "fonts/a.woff2").write_bytes(b"one")
    (tmp_path / "site.css").write_text(
        "@font-face{src:url('/assets/fonts/a.woff2')}\n"
        "b{background:url(/assets/missing.png)}\n"
        "c{background:url(https://example.test/assets/x.png)}\n"
        "d{background:url(data:image/png;base64,AAAA)}\n"
        "e{background:url(/assets/../secret.png)}", encoding="utf-8")
    first, body = stylesheet("site.css", tmp_path)
    text = body.decode()
    assert f"url('/assets/fonts/a.woff2?v={asset_fingerprint('fonts/a.woff2', tmp_path)}')" in text
    # Missing, external, inline and outside-the-folder links are left exactly as written.
    for untouched in ["url(/assets/missing.png)", "url(https://example.test/assets/x.png)",
                      "url(data:image/png;base64,AAAA)", "url(/assets/../secret.png)"]:
        assert untouched in text
    assert stylesheet("site.css", tmp_path)[0] == first == asset_fingerprint("site.css", tmp_path)
    (tmp_path / "fonts/a.woff2").write_bytes(b"two!")
    second, _ = stylesheet("site.css", tmp_path)
    assert second != first
    page = version_assets('<link rel="stylesheet" href="/assets/site.css?v=hand"><img src="/assets/fonts/a.woff2">', tmp_path)
    assert f'href="/assets/site.css?v={second}"' in page
    assert f'src="/assets/fonts/a.woff2?v={asset_fingerprint("fonts/a.woff2", tmp_path)}"' in page
    assert stylesheet("fonts/a.woff2", tmp_path) is None and stylesheet("../x.css", tmp_path) is None


def test_sized_logo_and_favicon_replace_the_full_size_file():
    favicon, logo, original = (STATIC / "brand-assets" / name for name in
                               ["favicon-64.png", "storefront-logo-458.webp", "storefront-logo.png"])
    assert favicon.stat().st_size < 10 * 1024
    assert logo.stat().st_size < 60 * 1024 < original.stat().st_size / 8
    from PIL import Image
    with Image.open(favicon) as image:
        assert image.size == (64, 64)
    with Image.open(logo) as image, Image.open(original) as full:
        assert image.size == (458, 312)
        assert abs(image.width / image.height - full.width / full.height) < 0.01   # same shape, not cropped
    for name in PAGES:
        html = (STATIC / name).read_text(encoding="utf-8")
        assert '<link rel="icon" type="image/png" sizes="64x64" href="/assets/brand-assets/favicon-64.png">' in html, name
        assert 'src="/assets/brand-assets/storefront-logo.png"' not in html, name
        assert 'href="/assets/brand-assets/storefront-logo.png"' not in html, name
    assert "storefront-logo.png" not in (STATIC / "workspace-shell.js").read_text(encoding="utf-8")


# ---- ETags on safe reads ----

def test_safe_reads_get_an_etag_and_an_unchanged_answer_is_an_empty_304(app):
    state = {"items": [{"id": 1, "name": "Pikachu"}]}

    async def inventory():
        return state

    replace_route(app, "/api/v1/owner/inventory", inventory)
    c = TestClient(app)
    first = c.get("/api/v1/owner/inventory?limit=24&offset=0")
    assert first.status_code == 200 and first.json() == state
    etag = first.headers["etag"]
    assert re.fullmatch(r'"[0-9a-f]{32}"', etag)
    assert first.headers["cache-control"] == CACHE_CONTROL == "private, no-cache"
    assert "Authorization" in first.headers["vary"]
    again = c.get("/api/v1/owner/inventory?limit=24&offset=0", headers={"If-None-Match": etag})
    assert again.status_code == 304 and again.content == b""
    assert again.headers["etag"] == etag and again.headers["cache-control"] == "private, no-cache"
    # The security headers of every response are still there.
    assert again.headers["x-content-type-options"] == "nosniff" and "script-src 'self'" in again.headers["content-security-policy"]
    assert c.get("/api/v1/owner/inventory", headers={"If-None-Match": f'W/{etag}, "other"'}).status_code == 304
    state["items"].append({"id": 2, "name": "Eevee"})
    changed = c.get("/api/v1/owner/inventory", headers={"If-None-Match": etag})
    assert changed.status_code == 200 and changed.headers["etag"] != etag and len(changed.json()["items"]) == 2


def test_signed_out_and_failed_reads_keep_no_store_and_get_no_etag(client, app):
    for path in sorted(ETAG_PATHS):
        answer = client.get(path, headers={"If-None-Match": '"anything"'})
        assert answer.status_code in {401, 403}, path
        assert answer.headers["cache-control"] == "no-store" and "etag" not in answer.headers, path

    async def broken():
        return JSONResponse({"detail": "try again"}, status_code=503)

    replace_route(app, "/api/v1/owner/overview", broken)
    failed = TestClient(app).get("/api/v1/owner/overview")
    assert failed.status_code == 503 and failed.headers["cache-control"] == "no-store" and "etag" not in failed.headers


def test_money_endpoints_stay_no_store(app):
    assert ETAG_PATHS == {"/api/v1/owner/inventory", "/api/v1/owner/overview", "/api/v1/owner/profile",
                          "/api/v1/owner/channels", "/api/v1/catalogue-browser/games"}
    for path in ETAG_PATHS:
        assert not re.search(r"financ|payout|settlement|stripe|sales|balance|withdraw|bank|ledger", path), path
    served = {getattr(route, "path", "") for route in app.router.routes}
    for path in MONEY_PATHS:
        assert path in served, f"{path} is no longer a route: update this list"

        async def money():
            return {"available_to_withdraw_minor": 12345}

        replace_route(app, path, money)
    c = TestClient(app)
    for path in MONEY_PATHS:
        answer = c.get(path, headers={"If-None-Match": '"x"'})
        assert answer.status_code == 200
        assert answer.headers["cache-control"] == "no-store" and "etag" not in answer.headers, path
    # Other methods on a listed path, and neighbouring paths, are untouched too.

    async def item():
        return {"id": 1}

    replace_route(app, "/api/v1/owner/inventory/{inventory_id}", item)
    neighbour = TestClient(app).get("/api/v1/owner/inventory/abc")
    assert neighbour.headers["cache-control"] == "no-store" and "etag" not in neighbour.headers


def test_etag_helpers():
    etag = body_etag(b"{}")
    assert etag == body_etag(b"{}") != body_etag(b"{ }")
    assert etag_matches(etag, etag) and etag_matches(f'"a", W/{etag}', etag)
    assert not etag_matches(None, etag) and not etag_matches('"a"', etag) and not etag_matches("*", etag)
    inner = FastAPI()

    @inner.get("/read")
    async def read():
        async def parts():
            yield b'{"a":'
            yield b"1}"
        return StreamingResponse(parts(), media_type="application/json")

    inner.add_middleware(ReadETagMiddleware, paths=frozenset({"/read"}))
    c = TestClient(inner)
    first = c.get("/read")
    assert first.json() == {"a": 1} and first.headers["etag"] == body_etag(b'{"a":1}')
    assert c.get("/read", headers={"If-None-Match": first.headers["etag"]}).status_code == 304


def test_policy_header_is_unchanged(client):
    policy = client.get("/owner").headers["content-security-policy"]
    assert policy.startswith("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob: ")
    assert policy.endswith("font-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
    assert "unsafe" not in policy
    assert asset_versions.STATIC_DIR == STATIC


def test_hub_loads_on_demand_in_the_browser_side_checks():
    import shutil
    import subprocess
    if shutil.which("node") is None or not (ROOT / "tests/ui/node_modules/jsdom").is_dir():
        pytest.skip("node with tests/ui dependencies is needed for the browser-side checks")
    result = subprocess.run(["node", "hub-load-on-demand.cjs"], cwd=ROOT / "tests/ui",
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr


# ---- static file types do not depend on the host (4 Dec 2026) ----

@pytest.fixture
def host_without_image_types(monkeypatch):
    """A host like Railway's image: its MIME database has no .webp or .woff2."""
    import mimetypes

    import starlette.responses

    forgotten = (".webp", ".woff2", ".woff", ".avif", ".webmanifest")
    original = mimetypes.guess_type

    def guess_type(url, strict=True):
        if str(url).lower().endswith(forgotten):
            return None, None
        return original(url, strict)

    monkeypatch.setattr(mimetypes, "guess_type", guess_type)
    monkeypatch.setattr(starlette.responses, "guess_type", guess_type)
    for table in (mimetypes.types_map, getattr(mimetypes, "_db", None) and mimetypes._db.types_map[True]):
        if table:
            for extension in forgotten:
                monkeypatch.delitem(table, extension, raising=False)
    assert starlette.responses.guess_type("logo.webp") == (None, None)


def test_pictures_and_fonts_keep_their_type_and_are_never_gzipped_on_a_host_without_their_mime_entry(
        host_without_image_types, app):
    client = TestClient(app)
    gz = {"Accept-Encoding": "gzip"}
    for name, expected in [("brand-assets/storefront-logo-458.webp", "image/webp"),
                           ("brand-assets/favicon-64.png", "image/png"),
                           ("fonts/InterVariable.woff2", "font/woff2")]:
        response = client.get(f"/assets/{name}", headers=gz)
        assert response.status_code == 200, name
        assert response.headers["content-type"] == expected, name
        assert "content-encoding" not in response.headers, name
        assert response.content == (STATIC / name).read_bytes(), name
    script = client.get("/assets/owner-portal.js", headers=gz)
    assert script.headers["content-type"].startswith("text/javascript")
    assert script.headers["content-encoding"] == "gzip"


def test_every_shipped_static_extension_has_an_explicit_type():
    from app.static_types import STATIC_TYPES

    shipped = {path.suffix.lower() for path in STATIC.rglob("*") if path.is_file() and path.suffix}
    assert shipped <= set(STATIC_TYPES), sorted(shipped - set(STATIC_TYPES))


def test_compression_skips_compressed_files_even_when_labelled_text():
    from app.static_types import is_precompressed_path

    inner = FastAPI()
    body = b"\x00" * 4096

    @inner.get("/mislabelled/{name}")
    async def mislabelled(name: str):
        return Response(body, media_type="text/plain")

    inner.add_middleware(CompressTextMiddleware, minimum_size=1024)
    c = TestClient(inner)
    gz = {"Accept-Encoding": "gzip"}
    for name in ("a.webp", "a.PNG", "a.jpg", "a.woff2", "a.ico", "a.gz", "a.br"):
        assert is_precompressed_path(f"/mislabelled/{name}")
        assert "content-encoding" not in c.get(f"/mislabelled/{name}", headers=gz).headers, name
    assert c.get("/mislabelled/a.txt", headers=gz).headers["content-encoding"] == "gzip"
