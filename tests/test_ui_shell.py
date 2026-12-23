"""The light app shell (UI-3, 23 Dec 2026): TCG_UI_SHELL_ENABLED, default off.

Off, the seller page is served exactly as it is written. On, the page gains a marker, two stylesheets
and one script, and loses nothing. Nothing else is switched: no route, no permission, no data.
The bar's behaviour is checked in tests/ui/drui-shell.cjs; its look in tests/ui/drui-shell-browser.py.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import get_settings
from app.ui_shell import stamp_shell

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend/app/static"
OWNER = (STATIC / "owner.html").read_text(encoding="utf-8")
COMMENT = re.compile(r"/\*.*?\*/", re.S)


def _client(monkeypatch, value: str | None) -> TestClient:
    monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://invalid.example/unused")
    monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.supabase.co/auth/v1")
    monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
    monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-only-public-key")
    if value is None:
        monkeypatch.delenv("TCG_UI_SHELL_ENABLED", raising=False)
    else:
        monkeypatch.setenv("TCG_UI_SHELL_ENABLED", value)
    get_settings.cache_clear()
    try:
        return TestClient(create_app())
    finally:
        get_settings.cache_clear()


def _unversioned(html: str) -> str:
    return re.sub(r'(/assets/[A-Za-z0-9_\-./]+)\?v=[^"\'#\s]*', r"\1", html)


# ---- the stamp itself -------------------------------------------------------------------------------------------

def test_off_returns_the_page_exactly_as_written():
    assert stamp_shell(OWNER, enabled=False) is OWNER
    assert stamp_shell(OWNER, enabled=False, shop=True) is OWNER


def test_on_adds_a_marker_two_stylesheets_and_one_script_and_removes_nothing():
    stamped = stamp_shell(OWNER, enabled=True)
    assert '<body data-drui-shell="on" class="owner-portal-page hub-restoring premium-hub">' in stamped
    assert "data-drui-shop" not in stamped
    added = ('<link rel="stylesheet" href="/assets/dr-ui.css">'
             '<link rel="stylesheet" href="/assets/drui-shell.css">')
    script = '<script src="/assets/drui-shell.js" defer></script>'
    # Taking the three additions back out gives the original page, byte for byte.
    restored = (stamped.replace(' data-drui-shell="on"', "").replace(added, "").replace(script, ""))
    assert restored == OWNER
    # After every stylesheet and every script the page already has, so the page's own load order is untouched.
    assert stamped.index(added) > stamped.rindex('<link rel="stylesheet" href="/assets/owner-wanted.css">')
    assert stamped.index(added) < stamped.index("</head>")
    assert stamped.rindex("<script") == stamped.index(script) and stamped.rstrip().endswith(script + "</body>\n</html>")
    for name in ("dr-ui.css", "drui-shell.css", "drui-shell.js"):
        assert (STATIC / name).is_file()


def test_shop_is_marked_only_when_asked_and_nothing_asks_yet():
    assert '<body data-drui-shell="on" data-drui-shop="on" class="' in stamp_shell(OWNER, enabled=True, shop=True)
    # UI-9 owns Shop. Until it exists, no caller passes shop.
    callers = [path for path in (ROOT / "backend/app").rglob("*.py")
               if path.name != "ui_shell.py" and re.search(r"stamp_shell\([^)]*shop", path.read_text(encoding="utf-8"), re.S)]
    assert callers == []


def test_stamping_twice_or_a_page_of_another_shape_changes_nothing_further():
    once = stamp_shell(OWNER, enabled=True)
    assert stamp_shell(once, enabled=True) == once          # the plain <body class=" anchor is gone: no second copy
    for odd in ("", "<html><body>no class</body></html>", OWNER.replace("</head>", ""), OWNER + "</body>",
                OWNER.replace('<body class="', '<body id="x" class="')):
        assert stamp_shell(odd, enabled=True) == odd        # never half-stamped


# ---- the switch and the served page -----------------------------------------------------------------------------

def test_switch_is_off_unless_set_and_a_bad_value_reads_as_off(monkeypatch):
    for value, expected in ((None, False), ("false", False), ("true", True), ("maybe", False), ("", False)):
        if value is None:
            monkeypatch.delenv("TCG_UI_SHELL_ENABLED", raising=False)
        else:
            monkeypatch.setenv("TCG_UI_SHELL_ENABLED", value)
        monkeypatch.setenv("TCG_DATABASE_URL", "postgresql://invalid.example/unused")
        monkeypatch.setenv("TCG_AUTH_ISSUER", "https://example.supabase.co/auth/v1")
        monkeypatch.setenv("TCG_AUTH_AUDIENCE", "authenticated")
        monkeypatch.setenv("TCG_SUPABASE_PUBLISHABLE_KEY", "test-only-public-key")
        get_settings.cache_clear()
        try:
            assert get_settings().ui_shell_enabled is expected, value
        finally:
            get_settings.cache_clear()


@pytest.mark.parametrize("value", [None, "false", "maybe"])
def test_served_seller_page_is_unchanged_when_the_switch_is_off(monkeypatch, value):
    page = _client(monkeypatch, value).get("/owner")
    assert page.status_code == 200
    assert "drui" not in page.text
    assert _unversioned(page.text) == _unversioned(OWNER)


def test_served_seller_page_carries_the_shell_when_the_switch_is_on(monkeypatch):
    client = _client(monkeypatch, "true")
    page = client.get("/owner")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert _unversioned(page.text) == _unversioned(stamp_shell(OWNER, enabled=True))
    # The three files are fingerprinted like every other asset, so a changed file is a new address.
    for name in ("dr-ui.css", "drui-shell.css", "drui-shell.js"):
        link = re.search(r'/assets/%s\?v=([0-9a-f]{12})"' % re.escape(name), page.text)
        assert link, name
        asset = client.get(f"/assets/{name}?v={link.group(1)}")
        assert asset.status_code == 200 and "immutable" in asset.headers["cache-control"]
    # The page still allows only its own styles and scripts.
    assert "style-src 'self'" in page.headers["content-security-policy"]
    assert "unsafe-inline" not in page.headers["content-security-policy"]


def test_only_the_seller_page_is_stamped(monkeypatch):
    client = _client(monkeypatch, "true")
    for path in ("/app", "/founders", "/owner/join", "/join", "/seller-hub", "/storage-notice"):
        page = client.get(path)
        assert page.status_code == 200 and "drui" not in page.text, path
    main = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert main.count("stamp_shell(") == 1


# ---- UI-4: the collect screens, behind their own switch ----------------------------------------------------------

COLLECT_STYLE = '<link rel="stylesheet" href="/assets/drui-collect.css">'
COLLECT_SCRIPT = '<script src="/assets/drui-collect.js" defer></script>'


def test_collect_adds_its_marker_stylesheet_and_script_after_the_shells_and_only_with_the_shell():
    assert stamp_shell(OWNER, enabled=False, collect=True) is OWNER          # no shell, no collect
    shell_only = stamp_shell(OWNER, enabled=True)
    assert "drui-collect" not in shell_only                                  # the shell alone adds nothing of UI-4's
    both = stamp_shell(OWNER, enabled=True, collect=True)
    assert '<body data-drui-shell="on" data-drui-collect="on" class="' in both
    assert both.replace(' data-drui-collect="on"', "").replace(COLLECT_STYLE, "").replace(COLLECT_SCRIPT, "") == shell_only
    assert both.index("/assets/drui-shell.css") < both.index(COLLECT_STYLE) < both.index("</head>")
    assert both.index("/assets/drui-shell.js") < both.index(COLLECT_SCRIPT) < both.index("</body>")
    assert stamp_shell(both, enabled=True, collect=True) == both


@pytest.mark.parametrize("shell,collect,expected", [
    (None, None, (False, False)), ("true", None, (True, False)), ("true", "true", (True, True)),
    (None, "true", (False, False)), ("true", "maybe", (True, False)), ("false", "true", (False, False)),
])
def test_served_page_carries_collect_only_when_both_switches_are_on(monkeypatch, shell, collect, expected):
    if collect is None:
        monkeypatch.delenv("TCG_UI_COLLECT_ENABLED", raising=False)
    else:
        monkeypatch.setenv("TCG_UI_COLLECT_ENABLED", collect)
    page = _client(monkeypatch, shell).get("/owner")
    assert page.status_code == 200
    assert ('data-drui-shell="on"' in page.text, 'data-drui-collect="on"' in page.text) == expected
    assert ("/assets/drui-collect.js" in page.text, "/assets/drui-collect.css" in page.text) == (expected[1], expected[1])
    if expected == (False, False):
        assert _unversioned(page.text) == _unversioned(OWNER)
    assert "unsafe-inline" not in page.headers["content-security-policy"]


def test_collect_switch_is_off_unless_set(monkeypatch):
    for name in ("TCG_DATABASE_URL", "TCG_AUTH_ISSUER", "TCG_AUTH_AUDIENCE", "TCG_SUPABASE_PUBLISHABLE_KEY"):
        monkeypatch.setenv(name, {"TCG_DATABASE_URL": "postgresql://invalid.example/unused",
                                  "TCG_AUTH_ISSUER": "https://example.supabase.co/auth/v1",
                                  "TCG_AUTH_AUDIENCE": "authenticated"}.get(name, "test-only-public-key"))
    for value, expected in ((None, False), ("false", False), ("true", True), ("maybe", False)):
        if value is None:
            monkeypatch.delenv("TCG_UI_COLLECT_ENABLED", raising=False)
        else:
            monkeypatch.setenv("TCG_UI_COLLECT_ENABLED", value)
        get_settings.cache_clear()
        try:
            assert get_settings().ui_collect_enabled is expected, value
        finally:
            get_settings.cache_clear()


def test_collect_stylesheet_waits_for_its_script_and_the_script_is_presentation_only():
    css = COMMENT.sub("", (STATIC / "drui-collect.css").read_text(encoding="utf-8"))
    for prelude in re.findall(r"([^{}]+)\{", css):
        for selector in re.split(r",(?![^()]*\))", prelude):
            selector = selector.strip()
            if selector and not selector.startswith("@"):
                assert re.match(r'body[^ ]*\[data-drui-collect-ready="on"\]', selector), selector
    tokens = set(re.findall(r"(--drui-[a-z0-9-]+)\s*:", (STATIC / "dr-ui.css").read_text(encoding="utf-8")))
    assert set(re.findall(r"var\((--drui-[a-z0-9-]+)", css)) <= tokens
    assert sorted(set(re.findall(r"#[0-9a-fA-F]{3,8}\b", css))) == ["#ffffff"]      # white text on the action colour
    script = (STATIC / "drui-collect.js").read_text(encoding="utf-8")
    code = re.sub(r"(?m)^\s*//.*$", "", COMMENT.sub("", script))
    for forbidden in ("fetch(", "apiRequest", "XMLHttpRequest", "localStorage", "sessionStorage", "access_token",
                      "innerHTML", "document.cookie", "/api/", ".style."):
        assert forbidden not in code, forbidden
    assert code.rindex('body.dataset.druiCollectReady = "on"') > code.rindex("search.append(other)")
    assert 'body.dataset.druiShellReady !== "on"' in code      # never without the shell


def test_the_pages_own_scripts_change_only_behind_the_collect_marks():
    """owner-portal.js gained two things for UI-4. Each is behind a mark only the collect switch sets."""
    portal = (STATIC / "owner-portal.js").read_text(encoding="utf-8")
    assert portal.count('document.body.dataset.druiCollect === "on"') == 1
    assert portal.count('document.body.dataset.druiCollectReady === "on"') == 1
    assert portal.count("druiCollect") == 2
    assert '"Value pending"' in portal                          # today's words stay for everyone else


# ---- UI-6: selling as one area with three tabs, behind its own switch -------------------------------------------

SELL_STYLE = '<link rel="stylesheet" href="/assets/drui-sell.css">'
SELL_SCRIPT = '<script src="/assets/drui-sell.js" defer></script>'


def test_sell_adds_its_marker_stylesheet_and_script_only_with_the_shell_and_apart_from_collect():
    assert stamp_shell(OWNER, enabled=False, sell=True) is OWNER             # no shell, no selling tabs
    shell_only = stamp_shell(OWNER, enabled=True)
    assert "drui-sell" not in shell_only
    assert "drui-sell" not in stamp_shell(OWNER, enabled=True, collect=True)  # UI-4 on does not bring UI-6
    sell = stamp_shell(OWNER, enabled=True, sell=True)
    assert '<body data-drui-shell="on" data-drui-sell="on" class="' in sell
    assert "drui-collect" not in sell                                        # and UI-6 on does not bring UI-4
    assert sell.replace(' data-drui-sell="on"', "").replace(SELL_STYLE, "").replace(SELL_SCRIPT, "") == shell_only
    assert sell.index("/assets/drui-shell.css") < sell.index(SELL_STYLE) < sell.index("</head>")
    assert sell.index("/assets/drui-shell.js") < sell.index(SELL_SCRIPT) < sell.index("</body>")
    assert stamp_shell(sell, enabled=True, sell=True) == sell
    both = stamp_shell(OWNER, enabled=True, collect=True, sell=True)
    assert both.replace(' data-drui-sell="on"', "").replace(SELL_STYLE, "").replace(SELL_SCRIPT, "") \
        == stamp_shell(OWNER, enabled=True, collect=True)


@pytest.mark.parametrize("shell,sell,expected", [
    (None, None, (False, False)), ("true", None, (True, False)), ("true", "true", (True, True)),
    (None, "true", (False, False)), ("true", "maybe", (True, False)), ("false", "true", (False, False)),
])
def test_served_page_carries_sell_only_when_both_switches_are_on(monkeypatch, shell, sell, expected):
    monkeypatch.delenv("TCG_UI_COLLECT_ENABLED", raising=False)
    if sell is None:
        monkeypatch.delenv("TCG_UI_SELL_ENABLED", raising=False)
    else:
        monkeypatch.setenv("TCG_UI_SELL_ENABLED", sell)
    page = _client(monkeypatch, shell).get("/owner")
    assert page.status_code == 200
    assert ('data-drui-shell="on"' in page.text, 'data-drui-sell="on"' in page.text) == expected
    assert ("/assets/drui-sell.js" in page.text, "/assets/drui-sell.css" in page.text) == (expected[1], expected[1])
    assert "drui-collect" not in page.text
    if expected == (False, False):
        assert _unversioned(page.text) == _unversioned(OWNER)
    assert "unsafe-inline" not in page.headers["content-security-policy"]


def test_sell_switch_is_off_unless_set(monkeypatch):
    for name in ("TCG_DATABASE_URL", "TCG_AUTH_ISSUER", "TCG_AUTH_AUDIENCE", "TCG_SUPABASE_PUBLISHABLE_KEY"):
        monkeypatch.setenv(name, {"TCG_DATABASE_URL": "postgresql://invalid.example/unused",
                                  "TCG_AUTH_ISSUER": "https://example.supabase.co/auth/v1",
                                  "TCG_AUTH_AUDIENCE": "authenticated"}.get(name, "test-only-public-key"))
    for value, expected in ((None, False), ("false", False), ("true", True), ("maybe", False)):
        if value is None:
            monkeypatch.delenv("TCG_UI_SELL_ENABLED", raising=False)
        else:
            monkeypatch.setenv("TCG_UI_SELL_ENABLED", value)
        get_settings.cache_clear()
        try:
            assert get_settings().ui_sell_enabled is expected, value
        finally:
            get_settings.cache_clear()


def test_sell_stylesheet_waits_for_its_script_and_the_script_is_presentation_only():
    css = COMMENT.sub("", (STATIC / "drui-sell.css").read_text(encoding="utf-8"))
    for prelude in re.findall(r"([^{}]+)\{", css):
        for selector in re.split(r",(?![^()]*\))", prelude):
            selector = selector.strip()
            if selector and not selector.startswith("@"):
                assert re.match(r'body[^ ]*\[data-drui-sell-ready="on"\]', selector), selector
    tokens = set(re.findall(r"(--drui-[a-z0-9-]+)\s*:", (STATIC / "dr-ui.css").read_text(encoding="utf-8")))
    assert set(re.findall(r"var\((--drui-[a-z0-9-]+)", css)) <= tokens
    assert sorted(set(re.findall(r"#[0-9a-fA-F]{3,8}\b", css))) == ["#ffffff"]
    script = (STATIC / "drui-sell.js").read_text(encoding="utf-8")
    code = re.sub(r"(?m)^\s*//.*$", "", COMMENT.sub("", script))
    for forbidden in ("fetch(", "apiRequest", "XMLHttpRequest", "localStorage", "sessionStorage", "access_token",
                      "innerHTML", "document.cookie", "/api/", ".style.", "formatMoney", "_minor"):
        assert forbidden not in code, forbidden
    assert code.rstrip().endswith('body.dataset.druiSellReady = "on";\n})();')     # the mark is the last thing it does
    assert 'body.dataset.druiShellReady !== "on"' in code


def test_the_pages_own_script_changes_only_behind_the_sell_mark_and_uses_the_servers_own_test():
    """owner-portal.js gained one thing for UI-6: a sold row whose fees are not recorded says so in words.
    The test for "recorded" is the server's own ``financials_complete``; nothing is worked out in the page."""
    portal = (STATIC / "owner-portal.js").read_text(encoding="utf-8")
    guard = 'if (document.body.dataset.druiSellReady === "on" && !item.financials_complete) {'
    assert portal.count(guard) == 1 and portal.count("druiSell") == 1
    block = portal[portal.index(guard):]
    block = block[:block.index("body.append(row);")]
    assert 'if (!item.fees_reconciled) row.children[6].textContent = "Fees not settled yet";' in block
    assert 'else row.children[7].textContent = "Postage cost not recorded yet";' in block
    assert "formatMoney" not in block and "_minor" not in block       # words only, no arithmetic


# ---- the stylesheet ---------------------------------------------------------------------------------------------

def _declarations(block: str) -> dict[str, str]:
    return {name: " ".join(value.split()) for name, value in re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", block)}


def test_the_scanner_keeps_every_colour_the_dark_theme_gives_it():
    """UI-5 owns the scanner. Inside its dialog the shell re-states the dark theme's own values, so a
    value changed in premium-hub.css must be changed here too (or the scanner would drift apart)."""
    dark = re.search(r"body\.premium-hub \{(.*?)\n\}", (STATIC / "premium-hub.css").read_text(encoding="utf-8"), re.S).group(1)
    shell = COMMENT.sub("", (STATIC / "drui-shell.css").read_text(encoding="utf-8"))
    kept = re.search(r'body\.premium-hub\[data-drui-shell-ready="on"\] \.dr-scanner\{(.*?)\}', shell, re.S).group(1)
    assert _declarations(kept) == _declarations(dark)
    assert "color-scheme:dark" in kept
    light = re.search(r'body\.premium-hub\[data-drui-shell-ready="on"\]\{(.*?)\}', shell, re.S).group(1)
    assert set(_declarations(light)) <= set(_declarations(dark)), "the shell re-values existing names only"


def test_the_shell_stylesheet_uses_the_shared_colours_and_adds_no_button_or_tag_of_its_own():
    shell = COMMENT.sub("", (STATIC / "drui-shell.css").read_text(encoding="utf-8"))
    scanner = re.search(r'\.dr-scanner\{.*?\}', shell, re.S).group(0)
    outside = shell.replace(scanner, "")
    # Outside the scanner's kept values, the only colours written by hand are white button text and two shadows.
    assert sorted(set(re.findall(r"#[0-9a-fA-F]{3,8}\b", outside))) == ["#071b3f0f", "#071b3f14", "#ffffff"]
    tokens = set(re.findall(r"(--drui-[a-z0-9-]+)\s*:", (STATIC / "dr-ui.css").read_text(encoding="utf-8")))
    assert set(re.findall(r"var\((--drui-[a-z0-9-]+)", shell)) <= tokens
    assert not re.search(r"\.drui-[a-z-]+\{", outside.replace(" ", "")) or all(
        selector.strip().startswith("body") for selector in re.findall(r"([^{}]+)\{", outside) if ".drui-" in selector)


def test_nothing_in_the_stylesheet_applies_until_the_script_has_drawn_the_bar():
    """Fail closed: a page that was stamped but whose script did not run keeps its old look and navigation."""
    shell = COMMENT.sub("", (STATIC / "drui-shell.css").read_text(encoding="utf-8"))
    for prelude in re.findall(r"([^{}]+)\{", shell):
        for selector in re.split(r",(?![^()]*\))", prelude):
            selector = selector.strip()
            if not selector or selector.startswith("@"):
                continue
            assert re.match(r'(html:has\(> )?body[^ ]*\[data-drui-shell-ready="on"\]', selector), selector
    script = (STATIC / "drui-shell.js").read_text(encoding="utf-8")
    assert script.rindex('body.dataset.druiShellReady = "on"') > script.rindex("app.append(bar)")


def test_the_shell_script_is_presentation_only():
    script = (STATIC / "drui-shell.js").read_text(encoding="utf-8")
    code = re.sub(r"(?m)^\s*//.*$", "", COMMENT.sub("", script))
    for forbidden in ("fetch(", "apiRequest", "XMLHttpRequest", "localStorage", "sessionStorage", "access_token",
                      "innerHTML", "document.cookie", "/api/"):
        assert forbidden not in code, forbidden
    assert 'signOut.click()' in code                       # the page's own sign-out, not a second one
    assert code.count("activateOwnerView(") == 6            # Collection, Search, Scan, Sell, Profile, Search and add
    assert 'body.dataset.druiShell !== "on"' in code        # does nothing on an unmarked page
