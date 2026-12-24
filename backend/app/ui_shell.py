"""The light app shell (UI-3, 23 Dec 2026), behind TCG_UI_SHELL_ENABLED, default off.

Presentation only. With the switch off the seller page is served exactly as written. With it on,
three things are added to the page and nothing is taken away: a marker on <body>, two stylesheets
after the page's own, and one script after the page's own. The script draws the new bar; the old
navigation is hidden only once that script has run, so a failed download leaves the old one working.

No route, permission, price or piece of account data is read or changed here.
Brief: docs/ui/app-redesign-20261223/README.md.
"""
from __future__ import annotations

import re

_BODY = '<body class="'
_STYLES = (
    '<link rel="stylesheet" href="/assets/dr-ui.css">'
    '<link rel="stylesheet" href="/assets/drui-shell.css">'
)
_SCRIPT = '<script src="/assets/drui-shell.js" defer></script>'
# UI-4 (collect screens), behind TCG_UI_COLLECT_ENABLED. Only ever added on top of the shell.
_COLLECT_STYLE = '<link rel="stylesheet" href="/assets/drui-collect.css">'
_COLLECT_SCRIPT = '<script src="/assets/drui-collect.js" defer></script>'
# UI-6 (selling), behind TCG_UI_SELL_ENABLED. Only ever added on top of the shell.
_SELL_STYLE = '<link rel="stylesheet" href="/assets/drui-sell.css">'
_SELL_SCRIPT = '<script src="/assets/drui-sell.js" defer></script>'
# UI-9 (Shop), behind TCG_UI_SHOP_ENABLED. Only ever added on top of the shell.
_SHOP_STYLE = '<link rel="stylesheet" href="/assets/drui-shop.css">'
_SHOP_SCRIPT = '<script src="/assets/drui-shop.js" defer></script>'


def stamp_shell(html: str, *, enabled: bool, shop: bool = False, collect: bool = False,
                sell: bool = False) -> str:
    """Return the page with the light shell switched on, or unchanged.

    ``shop`` (UI-9) adds the marker the bar reads to draw Shop, plus the Shop's stylesheet and
    script. It needs the shell. A page that does not have each expected anchor exactly once is returned
    unchanged rather than half-stamped.

    ``collect`` (UI-4) adds the collect screens' marker, stylesheet and script. It needs the shell:
    with ``enabled`` off it does nothing. ``sell`` (UI-6) does the same for the selling screens,
    and is independent of ``collect``.
    """
    if not enabled:
        return html
    if html.count(_BODY) != 1 or html.count("</head>") != 1 or html.count("</body>") != 1:
        return html
    marker = ('<body data-drui-shell="on" ' + ('data-drui-shop="on" ' if shop else "")
              + ('data-drui-collect="on" ' if collect else "")
              + ('data-drui-sell="on" ' if sell else "") + 'class="')
    styles = (_STYLES + (_COLLECT_STYLE if collect else "") + (_SELL_STYLE if sell else "")
              + (_SHOP_STYLE if shop else ""))
    scripts = (_SCRIPT + (_COLLECT_SCRIPT if collect else "") + (_SELL_SCRIPT if sell else "")
               + (_SHOP_SCRIPT if shop else ""))
    return (html.replace(_BODY, marker)
                .replace("</head>", styles + "</head>")
                .replace("</body>", scripts + "</body>"))


# The public pages (landing, sign in, create account) in the light look, behind
# TCG_UI_PUBLIC_ENABLED. Stylesheets only: no script, no markup or wording change.
_PUBLIC_STYLES = ('<link rel="stylesheet" href="/assets/dr-ui.css">'
                  '<link rel="stylesheet" href="/assets/drui-public.css">')


def stamp_public(html: str, *, enabled: bool, kind: str) -> str:
    """Mark a public page for the light look. ``kind`` is "landing" or "auth".

    Off, or a page without the expected <body class="..."> and </head>: returned unchanged.
    """
    if not enabled or kind not in ("landing", "auth") or 'data-drui-public="on"' in html:
        return html
    body = re.search(r"<body(?: class=\"([^\"]*)\")?>", html)
    if body is None or html.count("</head>") != 1:
        return html
    classes = ((body.group(1) or "") + f" drui-public-{kind}").strip()
    marked = html[:body.start()] + f'<body class="{classes}" data-drui-public="on">' + html[body.end():]
    return marked.replace("</head>", _PUBLIC_STYLES + "</head>", 1)


def mark_postage_labels(html: str, *, enabled: bool) -> str:
    """Tell the owner page that postage labels are switched on, or return it unchanged.

    The page only asks for the posting address when this mark is present, so an
    account sees no new request and no new form while labels are off.
    """

    if not enabled or html.count("<body ") != 1:
        return html
    return html.replace("<body ", '<body data-postage-labels="on" ', 1)
