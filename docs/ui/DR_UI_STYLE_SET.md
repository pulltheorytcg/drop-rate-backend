# Drop Rate shared style set

23 December 2026. Owner request: rework the app's look to match the Shopify store; buttons, signs and tags look out of place.

## What it is
`backend/app/static/dr-ui.css` is the one place for the app's colours, buttons, tags, fields, filters, cards, sheets and tables. `backend/app/static/dr-ui-reference.html` (served at `/assets/dr-ui-reference.html`) shows every part on one page. It holds no account data and runs no script.

Approved design (owner, 23 Dec): https://claude.ai/artifact/2iTay43c6a2YWYRBqUVWfv

## Why
Measured on `main` at `5d42920`: 40 stylesheets, 518 KB, 1,211 different hex colours, 970 `!important`, and 61 button or tag class names spread over the feature stylesheets. `owner.html` loads 30 stylesheets. Each feature styled its own controls and overrode earlier ones.

## Rules
- Every class starts `drui-`, every token `--drui-`. Loading the file changes nothing until a screen uses the classes.
- **4 buttons:** `drui-button--main` (one per screen), `--second`, `--quiet`, `--danger` (deleting only).
- **5 tags:** `drui-tag--detail` (language, condition, grade), `--info` (a state, nothing to do), `--done`, `--needs` (an action is waiting), `--problem`.
- **Colours** are the store's (`storefront/theme/snippets/dr-brand-system.liquid`). Buttons use `--drui-action` `#1565d8`, slightly darker than the store's `#1f7bf2`, because white text on `#1f7bf2` is about 4:1 and fails WCAG AA. `#1f7bf2` stays as an accent.
- A missing value is words (`drui-value--missing`: "No price yet"), never £0.
- Controls are at least 44 px tall.
- New button or tag styles go in `dr-ui.css`. `tests/test_dr_ui_foundation.py` fails when a new button or tag class name appears in any other stylesheet. `tests/fixtures/dr_ui_legacy_classes.json` lists the 61 names that existed on 23 Dec; it may only get shorter.

## What this does not do
No existing screen uses the new classes yet, so nothing looks different in the app. Moving screens over is separate work, one area at a time, each behind its own switch.

## Relation to Plan 32
Plan 32 (`plans/32-separate-admin-from-seller.md`, PR #1669) separates the internal admin area from the seller app. This style set is the look both use. It does not change who can see what.

## App bar (UI-3, 23 Dec 2026)

`drui-bar` is the app's one navigation: a bottom bar on a phone, a side column with the logo from 1,001 px.
Items are `drui-bar-item`; the current one carries `aria-current="page"`. It is drawn by `drui-shell.js`
only when `TCG_UI_SHELL_ENABLED` is on. `drui-shell.css` is not part of the style set: it is a temporary
sheet that gives the older stylesheets light colours until each screen is moved (UI-4 to UI-8), and it is
deleted with them. New buttons and tags still belong here, in `dr-ui.css`.

## Collect screens (UI-4, 23 Dec 2026)

`drui-collect.css` and `drui-collect.js` lay the summary, Collection, Item and Search screens out to the
approved design when `TCG_UI_COLLECT_ENABLED` is on (with the shell). Like `drui-shell.css` the stylesheet
is temporary and defines no button or tag: the screens use `drui-button--main`, `drui-button--second`,
`drui-filter`, `drui-tag--needs` and `drui-value` from `dr-ui.css`.

## Tabs (UI-6, 23 Dec 2026)

`drui-tabs` holds two to four `drui-tab` buttons for views of one area; the open one carries
`aria-selected="true"`. Each tab is at least 44 px tall. Selling uses it for Orders, For sale and Payouts
(`drui-sell.js`, behind `TCG_UI_SELL_ENABLED`). Do not use tabs for filters: those are `drui-filter`.
`drui-sell.css`, like `drui-shell.css` and `drui-collect.css`, is temporary and defines no button or tag.

## Shop (UI-9)

`drui-shop.css` is layout only, scoped to `#owner-view-shop` under the ready mark. Cards are `drui-card`, facts are `drui-tag--detail`, filters are `drui-filter`, Add is `drui-button--second` (pressed = in the basket), Checkout is `drui-button--main drui-button--wide`.
