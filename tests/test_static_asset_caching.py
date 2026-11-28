"""Public /assets files may be reused by browsers; pages and APIs never are."""
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import get_settings


def client(monkeypatch):
    # Inert credentials; the lifespan (database, jobs) is not started.
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://invalid.example/unused")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-only-public-key")
    get_settings.cache_clear()
    try:
        return TestClient(create_app(), raise_server_exceptions=True)
    finally:
        get_settings.cache_clear()


def test_versioned_assets_are_cached_for_a_day_and_unversioned_revalidate(monkeypatch):
    c = client(monkeypatch)
    versioned = c.get("/assets/catalogue-browser.js?v=test")
    assert versioned.status_code == 200
    assert versioned.headers["cache-control"] == "public, max-age=86400"
    plain = c.get("/assets/catalogue-browser.js")
    assert plain.headers["cache-control"] == "no-cache"
    # A revalidation answers 304 with the same policy, not a full download.
    etag = plain.headers.get("etag")
    if etag:
        again = c.get("/assets/catalogue-browser.js", headers={"If-None-Match": etag})
        assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"


def test_pages_api_and_missing_assets_stay_no_store(monkeypatch):
    c = client(monkeypatch)
    assert c.get("/riot.txt").headers["cache-control"] == "no-store"
    assert c.get("/health/live").headers["cache-control"] == "no-store"
    missing = c.get("/assets/does-not-exist.js?v=1")
    assert missing.status_code == 404 and missing.headers["cache-control"] == "no-store"
    assert c.get("/api/v1/me").headers["cache-control"] == "no-store"
