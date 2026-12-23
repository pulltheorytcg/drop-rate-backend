"""The light app shell (UI-3, 23 Dec 2026), behind TCG_UI_SHELL_ENABLED, default off.

Presentation only. With the switch off the seller page is served exactly as written. With it on,
three things are added to the page and nothing is taken away: a marker on <body>, two stylesheets
after the page's own, and one script after the page's own. The script draws the new bar; the old
navigation is hidden only once that script has run, so a failed download leaves the old one working.

No route, permission, price or piece of account data is read or changed here.
Brief: docs/ui/app-redesign-20261223/README.md.
"""
from __future__ import annotations

_BODY = '<body class="'
_STYLES = (
    '<link rel="stylesheet" href="/assets/dr-ui.css">'
    '<link rel="stylesheet" href="/assets/drui-shell.css">'
)
_SCRIPT = '<script src="/assets/drui-shell.js" defer></script>'


def stamp_shell(html: str, *, enabled: bool, shop: bool = False) -> str:
    """Return the page with the light shell switched on, or unchanged.

    ``shop`` adds the marker the bar reads to draw Shop. Nothing passes it yet: it belongs to
    UI-9's own switch. A page that does not have each expected anchor exactly once is returned
    unchanged rather than half-stamped.
    """
    if not enabled:
        return html
    if html.count(_BODY) != 1 or html.count("</head>") != 1 or html.count("</body>") != 1:
        return html
    marker = '<body data-drui-shell="on" ' + ('data-drui-shop="on" ' if shop else "") + 'class="'
    return (html.replace(_BODY, marker)
                .replace("</head>", _STYLES + "</head>")
                .replace("</body>", _SCRIPT + "</body>"))
