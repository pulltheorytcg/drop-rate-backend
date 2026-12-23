"""The public pages (landing, sign in, create account) in the light look: TCG_UI_PUBLIC_ENABLED."""
import re
from pathlib import Path

import pytest

from app.ui_shell import stamp_public

STATIC = Path("backend/app/static")
PAGES = (("seller-hub-launch.html", "landing"), ("index.html", "auth"), ("owner-join.html", "auth"))
COMMENT = re.compile(r"/\*.*?\*/", re.S)


@pytest.mark.parametrize("name,kind", PAGES)
def test_off_changes_nothing_and_on_adds_only_a_mark_and_two_stylesheets(name, kind):
    html = (STATIC / name).read_text(encoding="utf-8")
    assert stamp_public(html, enabled=False, kind=kind) == html
    on = stamp_public(html, enabled=True, kind=kind)
    assert on.count('data-drui-public="on"') == 1 and f"drui-public-{kind}" in on
    assert on.count("/assets/dr-ui.css") == 1 and on.count("/assets/drui-public.css") == 1
    assert stamp_public(on, enabled=True, kind=kind) == on            # twice is the same as once
    # Nothing else moves: same scripts, forms, links and wording.
    strip = lambda text: re.sub(r"<body[^>]*>", "<body>", text).replace(
        '<link rel="stylesheet" href="/assets/dr-ui.css"><link rel="stylesheet" href="/assets/drui-public.css">', "")
    assert strip(on) == strip(html)
    assert on.count("<script") == html.count("<script")


def test_an_unexpected_page_or_kind_is_left_alone():
    for html in ("<html><body><p>x</p></body></html>", "<html><head></head><p>no body</p></html>",
                 '<html><head></head><head></head><body class="a"></body></html>'):
        assert stamp_public(html, enabled=True, kind="auth") == html
    page = '<html><head></head><body class="a"></body></html>'
    assert stamp_public(page, enabled=True, kind="other") == page


def test_stylesheet_applies_only_to_marked_pages_and_uses_shared_colours():
    css = COMMENT.sub("", (STATIC / "drui-public.css").read_text(encoding="utf-8"))
    for prelude in re.findall(r"([^{}]+)\{", css):
        for selector in re.split(r",(?![^()]*\))", prelude):
            selector = selector.strip()
            assert re.match(r'body[^ ]*\[data-drui-public="on"\]\.drui-public-landing'
                            r'|body\.premium-hub\.drui-public-auth\[data-drui-public="on"\] #auth-view'
                            r'|body\[data-drui-public="on"\]\.drui-public-auth:has\(#auth-view:not\(\.hidden\)\)', selector), selector
    tokens = set(re.findall(r"(--drui-[a-z0-9-]+)\s*:", (STATIC / "dr-ui.css").read_text(encoding="utf-8")))
    assert set(re.findall(r"var\((--drui-[a-z0-9-]+)", css)) <= tokens
    assert sorted(set(re.findall(r"#[0-9a-fA-F]{3,8}\b", css))) == ["#ffffff"]
    assert "url(" not in css and "@import" not in css


def test_routes_use_the_switch(monkeypatch):
    source = Path("backend/app/main.py").read_text(encoding="utf-8")
    assert source.count("enabled=_ui_public_enabled()") == 4          # landing twice, /app, /owner/join
    import app.main as main
    for value, expected in ((None, False), ("true", True), ("false", False), ("maybe", False)):
        if value is None:
            monkeypatch.delenv("TCG_UI_PUBLIC_ENABLED", raising=False)
        else:
            monkeypatch.setenv("TCG_UI_PUBLIC_ENABLED", value)
        assert main._ui_public_enabled() is expected
