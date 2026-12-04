"""The Sell sheet's Whatnot line follows how a card really reaches Whatnot (4 Dec 2026)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app import owner_portal_api as api

ROOT = Path(__file__).resolve().parents[1]


def test_the_shopify_sales_channel_fact_is_a_plain_yes_or_no():
    assert api._whatnot_sales_channel_set(
        SimpleNamespace(shopify_whatnot_publication_id="gid://shopify/Publication/355266855259")) is True
    assert api._whatnot_sales_channel_set(SimpleNamespace(shopify_whatnot_publication_id=None)) is False
    assert api._whatnot_sales_channel_set(SimpleNamespace(shopify_whatnot_publication_id="  ")) is False
    # A malformed value never breaks the channel list.
    assert api._whatnot_sales_channel_set(SimpleNamespace(shopify_whatnot_publication_id="not-a-gid")) is False


def test_the_sheet_never_claims_whatnot_lists_now():
    js = (ROOT / "backend/app/static/owner-quick-sell.js").read_text(encoding="utf-8")
    assert '["Whatnot", "Lists now"]' not in js
    assert 'whatnot.via_shopify_sales_channel' in js and "Sent with Shopify · live once activated" in js
    route = (ROOT / "backend/app/owner_portal_api.py").read_text(encoding="utf-8")
    assert '"via_shopify_sales_channel": _whatnot_sales_channel_set(settings)' in route
    html = (ROOT / "backend/app/static/owner.html").read_text(encoding="utf-8")
    assert "owner-quick-sell.js?v=whatnot-honest-20261204" in html
