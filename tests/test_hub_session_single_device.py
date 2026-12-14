"""Plan 24-H, part 1: one sign-in per device, shared by every tab.

The behaviour (cross-tab refresh and sign-out, renewal ahead of expiry, the
lock, revocation) is exercised in ``tests/ui/hub-session-device.cjs``. These
checks guard what must stay true of the served pages and scripts around it.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend/app/static"
MAIN = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
SESSION = (STATIC / "hub-session.js").read_text(encoding="utf-8")

SCRIPT_TAG = re.compile(r"<script\b[^>]*>", re.IGNORECASE)
SRC = re.compile(r"""\bsrc\s*=\s*(["'])(.*?)\1""", re.IGNORECASE)


def served_html() -> dict[str, str]:
    """Every page the app serves: the static HTML files and markup built in main.py."""
    pages = {path.name: path.read_text(encoding="utf-8") for path in sorted(STATIC.rglob("*.html"))}
    pages["main.py"] = MAIN
    return pages


def test_no_served_page_loads_a_script_from_another_origin():
    pages = served_html()
    assert {"owner.html", "index.html", "owner-join.html", "join.html"} <= set(pages)
    seen = 0
    for name, html in pages.items():
        for tag in SCRIPT_TAG.findall(html):
            source = SRC.search(tag)
            if name == "main.py" and source is None:
                continue
            assert source is not None, f"{name}: inline <script> is not allowed by the policy: {tag}"
            url = source.group(2)
            seen += 1
            # Same-origin, absolute-path only: no scheme, no protocol-relative //host.
            assert url.startswith("/") and not url.startswith("//"), f"{name}: {url}"
            assert "://" not in url, f"{name}: {url}"
    assert seen > 30


def test_content_security_policy_still_limits_scripts_to_this_origin():
    assert '"script-src \'self\'; style-src \'self\'; "' in MAIN
    assert "\"default-src 'self'; \"" in MAIN
    assert "unsafe-inline" not in MAIN and "unsafe-eval" not in MAIN
    assert "f\"connect-src 'self' {settings.supabase_url}; \"" in MAIN


def test_session_storage_key_belongs_to_one_file():
    for path in sorted(STATIC.glob("*.js")):
        if path.name == "hub-session.js":
            continue
        assert "drop_rate_hub_session" not in path.read_text(encoding="utf-8"), path.name


def test_refresh_requests_come_from_the_session_file_only():
    # recognition-scanner.js (founder scanner) still names the request; it is
    # being edited by another work package and is listed here so a new caller
    # anywhere else fails this test. owner-scan-launch.js passes a callback
    # that hub-session.js no longer calls.
    allowed = {"hub-session.js", "recognition-scanner.js", "owner-scan-launch.js"}
    callers = {path.name for path in STATIC.glob("*.js")
               if "grant_type=refresh_token" in path.read_text(encoding="utf-8")}
    assert callers <= allowed, callers - allowed
    assert "hub-session.js" in callers
    launch = (STATIC / "owner-scan-launch.js").read_text(encoding="utf-8")
    assert 'await window.PullTheoryHubSession.refresh(() => authRequest("/token?grant_type=refresh_token", {' in launch


def test_session_file_puts_no_token_in_a_url_and_logs_nothing():
    assert "console." not in SESSION
    # The only query strings it builds: the grant type and the sign-out scope.
    queries = set(re.findall(r"\?[a-z_]+=[^`\"'&]*", SESSION))
    assert queries == {"?grant_type=refresh_token", "?scope=${scope === "}, queries
    assert re.search(r'scope === "global" \? "global" : "local"', SESSION)
    assert "BroadcastChannel" in SESSION and 'addEventListener("storage"' in SESSION
    assert "navigator?.locks" in SESSION
    assert "DEVICE_MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000" in SESSION
    assert "REFRESH_AT = 0.8" in SESSION


def test_no_script_builds_a_url_carrying_a_token():
    pattern = re.compile(r"[?&](?:access_token|refresh_token|jwt|session)=\$\{")
    for path in sorted(STATIC.glob("*.js")):
        assert not pattern.search(path.read_text(encoding="utf-8")), path.name


def test_profile_offers_sign_out_everywhere():
    owner = (STATIC / "owner.html").read_text(encoding="utf-8")
    profile = owner[owner.index('id="owner-view-profile"'):]
    assert 'id="owner-signout-everywhere"' in profile
    portal = (STATIC / "owner-portal.js").read_text(encoding="utf-8")
    assert "PullTheoryHubSession.signOutEverywhere()" in portal


@pytest.mark.skipif(shutil.which("node") is None or not (ROOT / "tests/ui/node_modules/jsdom").is_dir(),
                    reason="node with tests/ui dependencies is needed for the browser-side checks")
def test_cross_tab_behaviour():
    result = subprocess.run(["node", "hub-session-device.cjs"], cwd=ROOT / "tests/ui",
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
