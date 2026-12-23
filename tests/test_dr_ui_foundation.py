"""Shared style set (UI-2, 23 Dec 2026): backend/app/static/dr-ui.css.

The app had dozens of button and tag styles, one set per feature stylesheet. dr-ui.css is the one place
for them from now on. These checks keep it self-contained and readable, and stop new button or tag
styles being added anywhere else.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend/app/static"
SHEET = STATIC / "dr-ui.css"
REFERENCE = STATIC / "dr-ui-reference.html"
LEGACY = ROOT / "tests/fixtures/dr_ui_legacy_classes.json"

CLASS = re.compile(r"\.(-?[A-Za-z_][A-Za-z0-9_-]*)")
# A class is a button or tag style when one of its dash/underscore parts is one of these words.
KIND = re.compile(r"(?:^|[-_])(?:btn|button|badge|tag|pill|chip)s?(?:[-_]|$)")
TOKEN = re.compile(r"[{;]\s*(--drui-[a-z0-9-]+)\s*:\s*([^;}]+)")
COMMENT = re.compile(r"/\*.*?\*/", re.S)


def _css(path: Path) -> str:
    return COMMENT.sub("", path.read_text(encoding="utf-8"))


def _selectors(css: str) -> str:
    """Rule preludes only, so a value such as url(x.tag-1.png) is never read as a class."""
    return " ".join(re.findall(r"([^{}]+)\{", css))


def _tokens() -> dict[str, str]:
    return {name: value.strip() for name, value in TOKEN.findall(_css(SHEET))}


def _luminance(colour: str) -> float:
    assert re.fullmatch(r"#[0-9a-fA-F]{6}", colour), colour
    parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_every_class_and_token_is_namespaced_so_the_sheet_changes_no_existing_screen():
    css = _css(SHEET)
    classes = set(CLASS.findall(_selectors(css)))
    assert classes and all(name.startswith("drui-") for name in classes), sorted(
        n for n in classes if not n.startswith("drui-"))
    declared = set(re.findall(r"[{;]\s*(--[a-z0-9-]+)\s*:", css))
    assert declared and all(name.startswith("--drui-") for name in declared)
    assert "!important" not in css
    # No bare element rules: nothing here can restyle a page that does not opt in.
    for prelude in re.findall(r"([^{}]+)\{", css):
        for selector in prelude.split(","):
            selector = selector.strip()
            if not selector or selector.startswith(("@", ":root")):
                continue
            assert ".drui-" in selector, selector


def test_every_token_used_is_defined():
    css = _css(SHEET)
    assert set(re.findall(r"var\((--[a-z0-9-]+)", css)) <= set(_tokens())


def test_text_colours_meet_wcag_aa():
    t = _tokens()
    pairs = [
        ("white on the main button", "#ffffff", t["--drui-action"]),
        ("white on the main button, hover", "#ffffff", t["--drui-action-hover"]),
        ("white on the active filter", "#ffffff", t["--drui-ink"]),
        ("ink on surface", t["--drui-ink"], t["--drui-surface"]),
        ("ink on page", t["--drui-ink"], t["--drui-bg"]),
        ("muted on surface", t["--drui-muted"], t["--drui-surface"]),
        ("muted on page", t["--drui-muted"], t["--drui-bg"]),
        ("link on surface", t["--drui-action"], t["--drui-surface"]),
        ("link on page", t["--drui-action"], t["--drui-bg"]),
        ("danger on surface", t["--drui-danger"], t["--drui-surface"]),
    ] + [
        (f"{kind} tag", t[f"--drui-tag-{kind}-ink"], t[f"--drui-tag-{kind}-bg"])
        for kind in ("detail", "info", "done", "needs", "problem")
    ]
    failures = [(name, round(_contrast(a, b), 2)) for name, a, b in pairs if _contrast(a, b) < 4.5]
    assert failures == []


def test_brand_blue_is_never_a_text_background():
    # White on the store's brand blue is about 4:1, so it is an accent only.
    t = _tokens()
    assert _contrast("#ffffff", t["--drui-brand-blue"]) < 4.5
    assert not re.search(r"background(?:-color)?\s*:\s*var\(--drui-brand-blue\)", _css(SHEET))
    # Its one use as a fill is the colour sample on the reference page, which carries no text.
    assert _css(SHEET).count("background:#1f7bf2") == 1


def test_there_are_exactly_four_buttons_and_five_tags():
    classes = set(CLASS.findall(_selectors(_css(SHEET))))
    buttons = {c for c in classes if c.startswith("drui-button--")} - {"drui-button--wide"}
    tags = {c for c in classes if c.startswith("drui-tag--")}
    assert buttons == {f"drui-button--{k}" for k in ("main", "second", "quiet", "danger")}
    assert tags == {f"drui-tag--{k}" for k in ("detail", "info", "done", "needs", "problem")}


def test_controls_are_big_enough_to_tap():
    t = _tokens()
    assert t["--drui-tap"] == "44px"
    css = _css(SHEET)
    for block in ("drui-button", "drui-field", "drui-filter"):
        body = re.search(r"\.%s\{([^}]*)\}" % block, css).group(1)
        height = re.search(r"min-height:\s*(?:(\d+)px|var\(--drui-tap\))", body)
        assert height and int(height.group(1) or 44) >= 44, block


def test_reference_page_uses_only_the_shared_classes_and_loads_nothing_else():
    html = REFERENCE.read_text(encoding="utf-8")
    assert '<link rel="stylesheet" href="/assets/dr-ui.css">' in html
    assert "<script" not in html and "noindex" in html
    defined = set(CLASS.findall(_selectors(_css(SHEET))))
    used = {c for value in re.findall(r'class="([^"]+)"', html) for c in value.split()}
    assert {c for c in used if c.startswith("drui-")} <= defined
    assert used and all(c.startswith("drui-") for c in used)
    # Pages are served with style-src 'self': no <style> block and no style attribute.
    assert "<style" not in html and not re.search(r"\sstyle\s*=", html)
    for kind in ("main", "second", "quiet", "danger"):
        assert f"drui-button--{kind}" in used
    for kind in ("detail", "info", "done", "needs", "problem"):
        assert f"drui-tag--{kind}" in used


def test_no_new_button_or_tag_class_outside_the_shared_sheet():
    legacy = set(json.loads(LEGACY.read_text(encoding="utf-8"))["classes"])
    found: dict[str, set[str]] = {}
    for path in sorted(STATIC.rglob("*.css")):
        if path == SHEET:
            continue
        for name in CLASS.findall(_selectors(_css(path))):
            if KIND.search(name):
                found.setdefault(name, set()).add(path.name)
    new = {name: sorted(files) for name, files in found.items() if name not in legacy}
    assert new == {}, (
        "New button or tag styles belong in backend/app/static/dr-ui.css "
        "(use drui-button--main/second/quiet/danger or drui-tag--detail/info/done/needs/problem): "
        f"{new}"
    )
    # The list only gets shorter: a name no stylesheet uses any more must be removed from it.
    assert sorted(legacy - set(found)) == []
