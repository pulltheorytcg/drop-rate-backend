from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = (ROOT / "backend/app/owner_portal_api.py").read_text()
ITEM = (ROOT / "backend/app/static/owner-inventory.js").read_text()
HTML = (ROOT / "backend/app/static/owner.html").read_text()


def test_whatnot_readiness_is_not_false_company_shopify_install():
    # Whatnot is Drop Rate's own account, set up by the founder in Railway. It is
    # never the native Shopify Whatnot app on the company storefront, and the
    # status sellers see is worked out on the server from the switches.
    assert '**whatnot_channel_status(settings)' in API
    assert '"connection_mode": "PLATFORM_MANAGED"' in API
    for retired in ('"connection_status": "DEVELOPER_ACCESS_REQUIRED"', '"connection_mode": "SELLER_OAUTH"'):
        assert retired not in API

    # The owner screens are unchanged in this pull request (other sessions own
    # those files); they still say "not connected" until they read connection_status.
    assert 'code:"WHATNOT",label:"Whatnot"' in ITEM
    assert 'state:"Not connected in Drop Rate — publishing unavailable"' in ITEM
    assert 'action:null' in ITEM
    assert 'https://apps.shopify.com/whatnot' not in ITEM
    assert 'https://apps.shopify.com/whatnot' not in HTML
    assert 'Planned channels · Whatnot' in HTML
    assert 'Whatnot is not available to connect yet' in HTML


def test_whatnot_status_does_not_expose_secrets_or_fake_oauth():
    section = API.split('"code": "WHATNOT"', 1)[1].split('"states": [],', 1)[0]
    assert '**whatnot_channel_status(settings)' in section
    for unsafe in ('oauth_client_secret', 'access_token', 'refresh_token', 'api_token', 'webhook_secret',
                   'shopify_install_url', 'auth_code'):
        assert unsafe not in section


def test_whatnot_status_is_one_of_three_and_defaults_to_not_connected():
    from types import SimpleNamespace

    from app.whatnot_sales import channel_status

    off = SimpleNamespace()
    assert channel_status(off) == {"connected": False, "sync_enabled": False, "connection_status": "NOT_CONNECTED"}
    keys = dict(whatnot_api_token="t", whatnot_webhook_secret="s", whatnot_dimension_profile_id="7")
    assert channel_status(SimpleNamespace(**keys))["connection_status"] == "PUBLISHING_OFF"
    assert channel_status(SimpleNamespace(**keys, whatnot_seller_sync_enabled=True))["connection_status"] \
        == "PUBLISHING_OFF"
    on = channel_status(SimpleNamespace(**keys, whatnot_seller_sync_enabled=True, whatnot_publish_enabled=True))
    assert on == {"connected": True, "sync_enabled": True, "connection_status": "CONNECTED"}
    # Switches on without credentials is still "not connected".
    assert channel_status(SimpleNamespace(whatnot_seller_sync_enabled=True, whatnot_publish_enabled=True))[
        "connection_status"] == "NOT_CONNECTED"
    # Only yes/no facts and a status word ever leave the server.
    assert set(on) == {"connected", "sync_enabled", "connection_status"}
