"""Plan 24-H part 3: consent for on-device storage, the collection changes
feed, the web manifest and the static-only service worker.

The database is a stand-in here (the migration itself is exercised in
``tests/device_storage_consents_pglite.mjs``); the real app, routes, sign-in
dependencies and middleware are used.
"""
from __future__ import annotations

import json
import re
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app import device_storage
from app.access_control import require_owner_portal_request
from app.auth import AuthenticatedUser, require_user
from app.device_storage import (
    CHANGES_LIMIT, CURSOR_MAX_AGE, STORAGE_NOTICE_VERSION, decode_cursor, encode_cursor,
)
from app.http_etag import ETAG_PATHS
from app.main import create_app
from app.settings import get_settings

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend/app/static"
MIGRATION = ROOT / "database/migrations/20261204100000_device_storage_consents.sql"
OWNER, OTHER_OWNER = uuid4(), uuid4()
USER = uuid4()
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
MONEY_PATHS = [
    "/api/v1/owner/finance/summary", "/api/v1/owner/finance/sales", "/api/v1/owner/finance/settlements",
    "/api/v1/owner/finance/payouts", "/api/v1/payout-preferences", "/api/v1/stripe/connect/status",
]


class FakeDatabase:
    """Just enough of a connection for the two routes: consent rows and inventory rows."""

    def __init__(self):
        self.consents: list[dict] = []
        self.items: list[dict] = []
        self.sessions: list[dict] = []

    def item(self, owner=OWNER, status="APPROVED", changed=NOW, **extra):
        row = {"id": uuid4(), "inventory_code": "INV-1", "catalogue_id": uuid4(), "version": 1, "sale_intent": "KEEP",
               "status": status, "product_type": "CARD", "game": "Pokemon", "name": "Card", "set_name": "Set",
               "card_number": "1", "variant": None, "rarity": None, "language": "EN", "condition": "NM",
               "grading_company": None, "grade": None, "market_value_minor": 100, "store_price_minor": None,
               "recommended_retail_minor": None, "pricing_updated_at": None, "created_at": changed,
               "updated_at": changed, "_owner": owner, **extra}
        self.items.append(row)
        return row

    async def fetchval(self, sql):
        assert sql == "select now()"
        return NOW

    async def fetchrow(self, sql, *args):
        if sql == device_storage.LATEST_CHOICE_SQL:
            return self.consents[-1] if self.consents else None
        assert sql == device_storage.RECORD_CHOICE_SQL
        owner, version, choice, source, device = args
        row = {"id": uuid4(), "notice_version": version, "choice": choice, "source": source,
               "device_class": device, "decided_at": NOW, "_owner": owner}
        self.consents.append(row)
        return {key: value for key, value in row.items() if not key.startswith("_")}

    async def fetch(self, sql, owner, since, limit):
        assert sql == device_storage.CHANGES_SQL
        rows = [row for row in self.items if row["_owner"] == owner and row["updated_at"] > since]
        rows.sort(key=lambda row: (row["updated_at"], str(row["id"])))
        return [{**{k: v for k, v in row.items() if not k.startswith("_")},
                 "in_collection": row["status"] in {"DRAFT", "INSPECTION", "APPROVED", "RESERVED"},
                 "changed_at": row["updated_at"]} for row in rows[:limit]]


@pytest.fixture
def database(monkeypatch):
    fake = FakeDatabase()

    @asynccontextmanager
    async def connection(pool, user_id, request_id, *, readonly_snapshot=False):
        fake.sessions.append({"user_id": user_id, "readonly": readonly_snapshot})
        yield fake

    monkeypatch.setattr(device_storage, "user_connection", connection)
    return fake


@pytest.fixture
def app(monkeypatch, database):
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://invalid.example/unused")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-only-public-key")
    get_settings.cache_clear()
    try:
        application = create_app()
        application.state.db_pool = object()
        yield application
    finally:
        get_settings.cache_clear()


@pytest.fixture
def client(app):
    return TestClient(app)


@pytest.fixture
def signed_in(app):
    user = AuthenticatedUser(user_id=USER, session_id="test-session", email="seller@example.test")
    app.dependency_overrides[require_user] = lambda: user
    app.dependency_overrides[require_owner_portal_request] = lambda: {
        "owner_id": OWNER, "display_name": "Seller", "owner_type": "CONSIGNOR"}
    return user


def choice(**changes):
    return {"choice": "GRANTED", "notice_version": STORAGE_NOTICE_VERSION, "source": "PROFILE",
            "device_class": "PHONE", **changes}


# ---- consent ----

def test_both_routes_need_a_sign_in(client):
    assert client.post("/api/v1/owner/device-storage-consent", json=choice()).status_code == 401
    assert client.get("/api/v1/owner/inventory/changes").status_code == 401


def test_a_choice_is_recorded_versioned_and_never_cached(client, signed_in, database):
    answer = client.post("/api/v1/owner/device-storage-consent", json=choice(source="SIGN_UP"))
    assert answer.status_code == 201
    body = answer.json()
    assert body["recorded"] is True and body["replayed"] is False
    assert body["consent"]["choice"] == "GRANTED" and body["consent"]["notice_version"] == STORAGE_NOTICE_VERSION
    assert answer.headers["cache-control"] == "no-store"
    [row] = database.consents
    assert row["_owner"] == OWNER and row["source"] == "SIGN_UP" and row["device_class"] == "PHONE"
    assert database.sessions[-1]["user_id"] == USER          # written under the person's own sign-in (RLS)


def test_a_retry_is_one_decision_and_a_change_of_mind_is_a_new_row(client, signed_in, database):
    first = client.post("/api/v1/owner/device-storage-consent", json=choice()).json()
    again = client.post("/api/v1/owner/device-storage-consent", json=choice()).json()
    assert again["replayed"] is True and again["consent"]["id"] == first["consent"]["id"]
    assert len(database.consents) == 1
    client.post("/api/v1/owner/device-storage-consent", json=choice(choice="WITHDRAWN"))
    client.post("/api/v1/owner/device-storage-consent", json=choice())
    assert [row["choice"] for row in database.consents] == ["GRANTED", "WITHDRAWN", "GRANTED"]


def test_an_old_notice_version_is_refused_and_nothing_is_written(client, signed_in, database):
    answer = client.post("/api/v1/owner/device-storage-consent", json=choice(notice_version=STORAGE_NOTICE_VERSION + 1))
    assert answer.status_code == 409
    assert database.consents == []


@pytest.mark.parametrize("bad", [
    {"choice": "MAYBE"}, {"source": "ELSEWHERE"}, {"device_class": "FRIDGE"}, {"notice_version": "one"},
    {"owner_id": str(OTHER_OWNER)}, {"user_id": str(uuid4())}, {"decided_at": "2001-01-01T00:00:00Z"},
])
def test_invalid_or_extra_fields_are_refused(client, signed_in, database, bad):
    # The owner, the user and the time come from the sign-in and the database, never from the browser.
    assert client.post("/api/v1/owner/device-storage-consent", json=choice(**bad)).status_code == 422
    assert database.consents == []


def test_notice_version_matches_the_page_the_script_and_the_migration():
    assert f'data-notice-version="{STORAGE_NOTICE_VERSION}"' in (STATIC / "storage-notice.html").read_text()
    assert f"const NOTICE_VERSION = {STORAGE_NOTICE_VERSION};" in (STATIC / "device-store.js").read_text()
    sql = MIGRATION.read_text()
    for value in ["GRANTED", "REFUSED", "WITHDRAWN", "SIGN_UP", "SIGN_IN_PROMPT", "PROFILE", "PHONE", "TABLET", "DESKTOP", "UNKNOWN"]:
        assert f"'{value}'" in sql


def test_the_migration_is_additive_append_only_audited_and_later_than_everything_else():
    sql = MIGRATION.read_text()
    assert "enable row level security" in sql
    assert "grant select, insert on tcg.device_storage_consents to tcg_api" in sql
    assert "revoke update, delete, truncate on tcg.device_storage_consents from tcg_api" in sql
    assert "revoke all on tcg.device_storage_consents from anon, authenticated" in sql
    assert "tcg.audit_events" in sql and "user_id = tcg.current_user_id()" in sql
    assert not re.search(r"\b(drop|truncate|delete from|alter table (?!tcg\.device_storage_consents))", sql.split("begin;", 1)[1].replace(
        "revoke update, delete, truncate", ""), re.I)
    # Later than every migration that existed when it was written (the last
    # one then was 20261204090000), and its version is unique. Not "the newest
    # file": a later migration landing on main must not break this test.
    versions = [path.name.split("_", 1)[0] for path in MIGRATION.parent.glob("*.sql")]
    assert versions.count(MIGRATION.name.split("_", 1)[0]) == 1
    assert MIGRATION.name > "20261204090000_retire_unread_automation_outbox_writers.sql"
    grants = json.loads((ROOT / "tests/fixtures/tcg_api_production_grants.json").read_text())
    assert grants["tcg.device_storage_consents"] == "s i"


# ---- changes feed ----

def changes(client, since=None, **params):
    if since is not None:
        params["since"] = encode_cursor(since) if isinstance(since, datetime) else since
    return client.get("/api/v1/owner/inventory/changes", params=params)


def test_changes_route_is_not_swallowed_by_the_item_route_and_is_never_cached(client, signed_in):
    answer = changes(client, NOW - timedelta(hours=1))
    assert answer.status_code == 200 and set(answer.json()) == {"cursor", "reset", "changed", "removed"}
    assert answer.headers["cache-control"] == "no-store" and "etag" not in answer.headers
    assert "/api/v1/owner/inventory/changes" not in ETAG_PATHS


def test_added_changed_and_removed_items_since_the_cursor(client, signed_in, database):
    since = NOW - timedelta(hours=1)
    old = database.item(changed=since - timedelta(minutes=5))
    added = database.item(changed=NOW - timedelta(minutes=30), status="DRAFT")
    repriced = database.item(changed=NOW - timedelta(minutes=20), market_value_minor=250)
    sold = database.item(changed=NOW - timedelta(minutes=10), status="SOLD")
    withdrawn = database.item(changed=NOW - timedelta(minutes=5), status="WITHDRAWN")
    body = changes(client, since).json()
    assert body["reset"] is False
    assert [item["id"] for item in body["changed"]] == [str(added["id"]), str(repriced["id"])]
    assert body["changed"][1]["market_value_minor"] == 250
    assert body["removed"] == [str(sold["id"]), str(withdrawn["id"])]
    assert str(old["id"]) not in json.dumps(body)
    assert "in_collection" not in body["changed"][0] and "changed_at" not in body["changed"][0]
    assert database.sessions[-1] == {"user_id": USER, "readonly": True}
    # The next cursor is just before the server's "now", so nothing committed meanwhile is missed.
    assert decode_cursor(body["cursor"]) == NOW - device_storage.CURSOR_OVERLAP
    assert changes(client, body["cursor"]).json() == {"cursor": body["cursor"], "reset": False, "changed": [], "removed": []}


def test_another_owners_items_never_appear_whatever_the_request_says(client, signed_in, database):
    theirs = database.item(owner=OTHER_OWNER, changed=NOW - timedelta(minutes=1))
    mine = database.item(changed=NOW - timedelta(minutes=1))
    for extra in [{}, {"owner_id": str(OTHER_OWNER)}, {"owner": str(OTHER_OWNER)}]:
        body = changes(client, NOW - timedelta(hours=1), **extra).json()
        assert [item["id"] for item in body["changed"]] == [str(mine["id"])]
        assert str(theirs["id"]) not in json.dumps(body)
    assert "where i.owner_id = $1" in device_storage.CHANGES_SQL


def test_the_feed_carries_collection_fields_only():
    sql = device_storage.CHANGES_SQL.lower()
    for word in ["cost", "payout", "settlement", "stripe", "bank", "address", "location", "certificate", "photo", "token"]:
        assert word not in sql, word


@pytest.mark.parametrize("since", [
    None, "", "not-a-cursor", "%%%", encode_cursor(NOW - CURSOR_MAX_AGE - timedelta(seconds=1)),
    encode_cursor(NOW + timedelta(minutes=5)),
    "MjAyNi0xMi0wNFQxMjowMDowMA",   # a time with no zone
])
def test_a_missing_stale_or_unreadable_cursor_asks_for_a_fresh_copy(client, signed_in, database, since):
    database.item(changed=NOW - timedelta(minutes=1))
    body = changes(client, since).json()
    assert body == {"cursor": encode_cursor(NOW - device_storage.CURSOR_OVERLAP), "reset": True, "changed": [], "removed": []}


def test_too_many_changes_ask_for_a_fresh_copy_instead_of_a_partial_one(client, signed_in, database):
    for _ in range(CHANGES_LIMIT + 1):
        database.item(changed=NOW - timedelta(minutes=1))
    body = changes(client, NOW - timedelta(hours=1)).json()
    assert body["reset"] is True and body["changed"] == [] and body["removed"] == []
    database.items.pop()
    assert len(changes(client, NOW - timedelta(hours=1)).json()["changed"]) == CHANGES_LIMIT


def test_cursor_round_trip():
    assert decode_cursor(encode_cursor(NOW)) == NOW
    assert decode_cursor("") is None and decode_cursor("a" * 121) is None


# ---- nothing private on the device ----

def test_allowed_stores_tripwire():
    """Adding a store, or keeping another answer on the device, must be a deliberate, reviewed change."""
    script = (STATIC / "device-store.js").read_text()
    assert re.search(r'const STORES = (\[[^\]]*\]);', script).group(1) == '["profile", "collection", "games", "meta"]'
    hub = (STATIC / "owner-portal.js").read_text()
    block = hub[hub.index("const DEVICE_READS = {"):hub.index("};", hub.index("const DEVICE_READS = {"))]
    kept = dict(re.findall(r'"(/api/[^"]+)": \{store: "([a-z]+)"', block))
    assert kept == {
        "/api/v1/owner/profile": "profile", "/api/v1/owner/inventory": "collection",
        "/api/v1/owner/overview": "collection", "/api/v1/catalogue-browser/games": "games",
    }
    for path in kept:
        assert not re.search(r"payout|settlement|finance|stripe|bank|address|photo|scan|token", path)
    assert set(kept) <= ETAG_PATHS
    for word in ["payout", "settlement", "bank", "stripe", "address", "token", "photo"]:
        assert word in re.search(r"const NEVER_STORED = /([^/]+)/i;", script).group(1)
    # The only places that open a database or a cache.
    users = sorted(path.name for path in STATIC.glob("*.js") if re.search(r"indexedDB\.open|caches\.open", path.read_text()))
    assert users == ["device-store.js", "service-worker.js"]
    # Sign-in tokens stay where hub-session.js keeps them; the device store never sees a session.
    assert "access_token" not in script and "refresh_token" not in script


def test_money_answers_are_still_no_store_and_never_kept(client, app):
    from fastapi.responses import JSONResponse
    for path in MONEY_PATHS:
        assert path not in ETAG_PATHS
        app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != path]
        app.add_api_route(path, lambda: JSONResponse({"amount_minor": 1}), methods=["GET"])
        answer = client.get(path)
        assert answer.headers["cache-control"] == "no-store" and "etag" not in answer.headers, path


def test_service_worker_keeps_fingerprinted_static_files_only(client):
    answer = client.get("/sw.js")
    assert answer.status_code == 200 and answer.headers["content-type"].startswith("text/javascript")
    assert answer.headers["cache-control"] == "no-store"          # a new worker is never served stale
    worker = answer.text
    assert 'url.pathname.startsWith("/assets/")' in worker and "[0-9a-f]{12}" in worker and "immutable" in worker
    assert "/api/" not in worker.split("*/", 1)[1]                 # no API path is ever named in the code
    assert worker.count("caches.open(") == 1 and "SHELL_CACHE" in worker
    assert "skipWaiting" in worker and "clients.claim" in worker


def test_service_worker_decisions():
    """Run the worker's own request test against real addresses."""
    script = r"""
      const fs = require('node:fs'); const vm = require('node:vm');
      const self = {location: {origin: 'https://app.example'}, addEventListener() {}};
      const ctx = vm.createContext({self, URL, caches: {}, fetch() {}});
      vm.runInContext(fs.readFileSync(process.argv[1], 'utf8') + '\nself.shellRequest = shellRequest;', ctx);
      const ask = (url, method = 'GET', headers = {}) => self.shellRequest({url, method, headers: new Headers(headers)});
      const out = {
        stamped: ask('https://app.example/assets/owner-portal.js?v=0123456789ab'),
        logo: ask('https://app.example/assets/brand-assets/storefront-logo-458.webp?v=abcdef012345'),
        unstamped: ask('https://app.example/assets/owner-portal.js'),
        handTag: ask('https://app.example/assets/owner-portal.js?v=channel-fees-20261202'),
        page: ask('https://app.example/owner'),
        api: ask('https://app.example/api/v1/owner/inventory?v=0123456789ab'),
        money: ask('https://app.example/api/v1/owner/finance/payouts'),
        post: ask('https://app.example/assets/owner-portal.js?v=0123456789ab', 'POST'),
        range: ask('https://app.example/assets/clip.mp4?v=0123456789ab', 'GET', {Range: 'bytes=0-1'}),
        elsewhere: ask('https://cdn.example/assets/a.js?v=0123456789ab'),
      };
      console.log(JSON.stringify(out));
    """
    result = subprocess.run(["node", "-e", script, str(STATIC / "service-worker.js")], capture_output=True, text=True, check=True)
    decisions = json.loads(result.stdout)
    assert {name for name, cached in decisions.items() if cached} == {"stamped", "logo"}


def test_manifest_and_pages(client):
    answer = client.get("/assets/manifest.webmanifest")
    assert answer.status_code == 200
    manifest = answer.json()
    assert manifest["start_url"] == "/app" and manifest["display"] == "standalone"
    for icon in manifest["icons"]:
        assert client.get(icon["src"]).status_code == 200
    for route in ["/app", "/owner", "/owner/join", "/join", "/storage-notice"]:
        assert re.search(r'<link rel="manifest" href="/assets/manifest\.webmanifest', client.get(route).text), route
    notice = client.get("/storage-notice")
    assert notice.status_code == 200 and "Never kept on your device" in notice.text
    assert "<script" not in notice.text


def test_sign_up_states_stay_signed_in_and_offers_the_optional_box_unticked():
    page = (STATIC / "owner-join.html").read_text()
    assert page.count("We keep you signed in on this device.") == 3
    boxes = re.findall(r'<input id="owner-(?:join|existing|oauth)-device-storage"[^>]*>', page)
    assert len(boxes) == 3
    for box in boxes:
        assert "checked" not in box and "required" not in box and "data-device-storage-choice" in box
    assert page.count("Keep my collection and card data on this device so the app opens faster.") == 3
    assert page.count('href="/storage-notice"') == 3
    hub = (STATIC / "owner.html").read_text()
    switch = re.search(r'<input id="owner-device-storage-switch"[^>]*>', hub).group(0)
    assert "checked" not in switch
    assert 'id="owner-device-storage-yes"' in hub and 'id="owner-device-storage-no"' in hub
    assert "Showing saved data from" in (STATIC / "owner-portal.js").read_text()


def test_content_security_policy_is_unchanged_and_there_is_no_analytics(client):
    policy = client.get("/owner").headers["content-security-policy"]
    assert "script-src 'self';" in policy and "default-src 'self';" in policy
    assert "connect-src 'self' " in policy and "frame-ancestors 'none'" in policy
    for directive in ["worker-src", "manifest-src", "unsafe-inline", "unsafe-eval"]:
        assert directive not in policy                             # the worker and manifest ride on default-src 'self'
    assert client.get("/sw.js").headers["content-security-policy"] == policy
    tracker = re.compile(r"gtag|google-analytics|googletagmanager|segment\.|mixpanel|plausible|posthog|hotjar|sentry|amplitude|fbq\(|clarity", re.I)
    for path in list(STATIC.glob("*.js")) + list(STATIC.glob("*.html")):
        assert not tracker.search(path.read_text(encoding="utf-8")), path.name


def test_hub_asks_only_an_account_that_has_never_answered() -> None:
    """Cut list 14 Dec 2026, item 4: sign-up asks with a tick box, so the hub's
    first-visit question is only for an account with no recorded answer. The
    setting stays in Settings and the read route the hub uses stays owner-guarded."""
    from pathlib import Path

    from app import device_storage

    static = Path(__file__).resolve().parents[1] / "backend" / "app" / "static"
    hub = (static / "owner-portal.js").read_text()
    page = (static / "owner.html").read_text()
    join = (static / "owner-join.html").read_text()

    assert 'apiRequest("/api/v1/owner/device-storage-consent")' in hub
    assert "deviceStorageAskUser !== user" in hub
    assert 'id="owner-device-storage-switch"' in page
    assert join.count("data-device-storage-choice") == 3

    read = next(route for route in device_storage.router.routes
                if route.path == "/api/v1/owner/device-storage-consent" and route.methods == {"GET"})
    assert any(dependency.call is device_storage.require_owner_portal_request
               for dependency in read.dependant.dependencies)
