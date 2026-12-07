"""No two routes share a method and path (8 Dec 2026).

GET /api/v1/fulfilment/to-ship/{id}/label was registered twice: the Shopify-label status route
(shipping_labels.py) and the uploaded eBay label (order_labels.py). FastAPI serves the first one
registered, so the uploaded label could never be opened. Any such clash now fails here.
"""
from __future__ import annotations

from collections import Counter

from app.main import create_app
from app.settings import get_settings


def test_no_two_routes_share_a_method_and_path(monkeypatch):
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://invalid.example/unused")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-only-public-key")
    get_settings.cache_clear()
    try:
        application = create_app()
    finally:
        get_settings.cache_clear()
    seen = Counter((method, route.path) for route in application.routes
                   for method in (getattr(route, "methods", None) or ()) if method != "HEAD")
    clashes = sorted(key for key, n in seen.items() if n > 1)
    assert clashes == [], clashes


def test_the_uploaded_ebay_label_has_its_own_path():
    from app import order_labels, shipping_labels
    ebay = {(m, r.path) for r in order_labels.router.routes for m in r.methods}
    shopify = {(m, r.path) for r in shipping_labels.router.routes for m in r.methods}
    assert ("GET", "/api/v1/fulfilment/to-ship/{order_item_id}/uploaded-label") in ebay
    assert not ebay & shopify
