"""No page script injects styles the Content-Security-Policy blocks (9 Dec 2026).

Every page carries style-src 'self' (main.py). A <style> element, a style="" attribute (in markup, in
HTML strings or via setAttribute) or style.cssText is refused by the browser, so the styling silently
never applies: on 9 Dec the scan bench reached a founder's phone unstyled for exactly that reason.
Styling belongs in a served .css file. Setting one CSSOM property (el.style.height = ...) is allowed by
the CSP and stays permitted for computed sizes such as chart bars.
"""
from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "backend" / "app" / "static"
SCRIPT_PATTERNS = {
    "a <style> element": re.compile(r"""createElement\(\s*["']style["']\s*\)|["'`][^"'`\n]*<style[\s>]""", re.I),
    "a style attribute": re.compile(r"""setAttribute\(\s*["']style["']|\sstyle\s*=\s*\\?["'][^"'\n]*:""", re.I),
    "style.cssText": re.compile(r"\.style\.cssText|\.cssText\s*=", re.I),
    "a constructed stylesheet": re.compile(r"insertRule\(|adoptedStyleSheets|new\s+CSSStyleSheet", re.I),
}


def _scripts():
    for path in sorted(STATIC.rglob("*.js")):
        if "vendor" in path.parts or path.name.endswith(".min.js"):
            continue
        yield path


def test_no_script_injects_styles_the_csp_blocks():
    offenders = []
    for path in _scripts():
        text = path.read_text(encoding="utf-8", errors="ignore")
        # Comments may explain the rule; they are blanked (line numbers kept) before checking the code.
        text = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), text, flags=re.S)
        text = re.sub(r"(?m)^\s*//.*$", "", text)
        for what, pattern in SCRIPT_PATTERNS.items():
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{path.relative_to(STATIC)}:{line}: {what}")
    assert not offenders, "Move these styles into a served .css file:\n" + "\n".join(offenders)


def test_no_page_has_inline_style_blocks_or_attributes():
    offenders = []
    for path in sorted(STATIC.rglob("*.html")):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"<style[\s>]", text, re.I):
            offenders.append(f"{path.relative_to(STATIC)}: <style> block")
        if re.search(r"\sstyle\s*=\s*[\"']", text, re.I):
            offenders.append(f"{path.relative_to(STATIC)}: style attribute")
    assert not offenders, "\n".join(offenders)


def test_the_policy_still_allows_only_same_origin_styles():
    main = (STATIC.parent / "main.py").read_text(encoding="utf-8")
    assert "style-src 'self'" in main and "unsafe-inline" not in main


def test_the_new_stylesheets_are_linked():
    owner = (STATIC / "owner.html").read_text(encoding="utf-8")
    assert "/assets/founder-scan-bench.css" in owner and "/assets/founder-panels.css" in owner
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "/assets/founder-panels.css" in index
    for name in ("founder-scan-bench.css", "founder-panels.css", "packing-slip.css"):
        assert (STATIC / name).is_file(), name
