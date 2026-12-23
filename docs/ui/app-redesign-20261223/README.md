# App rework: approved design and build tasks

23 December 2026. Owner request: rework the app's look and its journeys to match the Shopify store; buttons, signs and tags look out of place; make it simple for a seller to find what they need. The owner approved the design in chat on 23 Dec and asked for the screens to be built in Claude Code sessions.

**Nothing in this folder changes the app.** It is the brief for the sessions that build it.

## What is here
- `screens-collection-item-scan.png`, `screens-selling-shop.png`, `internal-dashboard.png`: the approved screens at phone width (internal dashboard at desktop width).
- `artboards/*.dc.html`: the source of each approved screen. Read them for exact sizes, colours, spacing and wording. They are design files, not app code: do not serve or import them. They use inline styles, which the app's pages may not (`style-src 'self'`).
- Design canvas (owner's account): https://claude.ai/artifact/2iTay43c6a2YWYRBqUVWfv
- Names, prices and counts on the screens are sample data. Grey shapes stand in for card pictures.

## Already live (23 Dec, deployment `a6e30ae7`)
- **Style set:** `backend/app/static/dr-ui.css`, shown at `/assets/dr-ui-reference.html`, documented in `docs/ui/DR_UI_STYLE_SET.md` (PR #1687). No screen uses it yet. `tests/test_dr_ui_foundation.py` fails when a new button or tag class name appears in any other stylesheet.
- **iPhone home-screen icon** (PR #1688).

## Owner decisions (23 Dec, in chat)
1. The app matches the store: light background, navy text, blue actions.
2. This is UX as well as UI: each screen task also simplifies the journey on that screen.
3. No logo bar at the top on a phone.
4. Bottom bar: **Collection / Shop / Scan / Sell / Profile**. Home and Collection are merged: the Collection tab opens on the summary screen (`Main.dc.html`); "View all" opens the full list (`Collection.dc.html`). Search is not a bar item: it is reached from "Search and add", the Collection list's search field and Shop's search field.
5. People can buy cards in the app, through Shopify's checkout, with Shop on the bar.
6. Founder and seller accounts become the same. The three founders keep 0% commission and are the only people who can open the internal area. **Plan 32 (`plans/32-separate-admin-from-seller.md`, PR #1669) owns this work**; this rework only supplies its look. The admin navigation follows Plan 32's six headings, not the eight drawn on `Internal.dc.html`.

## Rules for every task
- Read `CLAUDE.md`, `BUILD_STATUS.md` and the tests for the area first. One owner per task; check open PRs and branches for the same files before starting (`scanner-flow.js` and the scan sheet change often; PR #1686 touches slab display; PR #1669 is Plan 32).
- Styling, layout and navigation only. No change to identity, ownership, pricing, Store Price, settlement, RLS or what any account can read.
- Each area ships behind its own switch, default off. Rollback is the switch.
- Use the `drui-` classes. One `drui-button--main` per screen. Pages carry no `<style>` block and no `style=""` attribute.
- A missing value is words ("No price yet", "Not recorded"), never £0. Market value keeps its source and date. Partial totals say "x of y valued".
- Before a screen task starts, list the screen's current actions and where each goes in the new layout, so no working function is dropped. List anything removed in the PR.
- Evidence per PR: 390 px and desktop screenshots before and after, exact-head CI, `tests/ui` updated. An emulated viewport is not a real-phone check: list the owner's iPhone check as outstanding until he does it.

## Tasks

### UI-3 (look only): one shell
- **Current → intended:** dark navy shell with a top logo bar and Home / Collection / Scan / Search / Selling → light shell, no logo bar on a phone, bottom bar Collection / Shop / Scan / Sell / Profile; side navigation on desktop.
- **Scope:** `owner.html`, `workspace-shell.*`, `hub-experience.*`, `premium-hub.css`.
- **Not in scope:** which account sees what (Plan 32). Shop appears in the bar only once UI-9's switch is on; until then the bar is Collection / Scan / Sell / Profile.
- **Acceptance:** every existing destination is still reachable; Profile holds what the account button and More menu held (profile, settings, payouts links, sign out).
- **State:** Ready.

### UI-4: Collect screens
- **Scope:** summary screen, Collection list, Item, Search and add (`hub-experience.*`, `owner-collection.css`, `owner-inventory.*`, `catalogue-browser.*`).
- **Simplify:** Scan and Search are the two ways to add; both end in "Add to collection". Remove any third route that duplicates them.
- **Acceptance:** screens match `Main`, `Collection` and `Item`. Adding an item does not offer it for sale.
- **Verification:** `tests/ui` catalogue and collection checks; owner times one search-to-collection run on his iPhone.
- **Depends on:** UI-3. **State:** Ready.

### UI-5: Scan result sheet
- **Scope:** styling and markup of the result sheet in `scanner-flow.css` only.
- **Protected:** no answer, score, version order or decision changes. Every version of the suggested number is still offered (PR #1685).
- **Acceptance:** matches `Scan`: one main button, version tiles with the picked one outlined, a "Check the number" tag when the read was a guess.
- **Verification:** owner repeats a set of test scans; Wrong taps no worse than the 20 Dec run (22 of 65).
- **State:** Blocked until the owner of the scanner files is agreed.

### UI-6: Selling
- **Scope:** `owner-portal.*`, `owner-fulfillment.*`, `owner-quick-sell.*`, `owner-imports.*`, `owner-labels.*`.
- **Simplify:** Sales, Payouts, Settlements and Balance become one Selling area with three tabs: Orders, For sale, Payouts. The More menu today links to the payouts view four times under different names; one entry remains.
- **Acceptance:** matches `Selling`. An order waiting to be posted carries the "To post" tag and one main button. "You receive after fees" appears only when fees are recorded; otherwise "Fees not settled yet".
- **Depends on:** UI-3. **State:** Ready.

### UI-9: Shop (buy in the app)
- **Current → intended:** buying happens only on droprate.co.uk → a Shop tab lists the store's in-stock items with search and filters; "Add" builds a basket; Checkout hands over to Shopify's own checkout.
- **Protected:** no payment details in the app. No new order path: Drop Rate still learns of a sale only from Shopify's verified webhook. A sold item must not be buyable twice.
- **Acceptance:** matches `Shop`. A test purchase from the app appears in Shopify and in Drop Rate against the right copy and owner. An item sold elsewhere while in a basket is refused at checkout with a clear message.
- **Open:** how listings are read and the checkout created (Shopify Storefront API is the expected route; not verified against this store's plan). Explain the choice before building (`CLAUDE.md` section 14).
- **Depends on:** the Shopify fee fault below. **State:** Proposed.

### UI-8: Clean-up
- Delete stylesheets replaced by `dr-ui.css`; a signed-in page loads at most 5 stylesheets; no `!important` outside `dr-ui.css`. After UI-3 to UI-6 are on and checked. **State:** Proposed.

## Faults found 23 Dec (read-only; separate tasks, not part of the restyle)
| What | Evidence |
| --- | --- |
| The catalogue list behind browse pages has not been republished since 6 Dec; pages fall back to slower live reads | Open `SCHEDULED_JOB_SILENT` alert since 19 Dec |
| 8 of 15 `REFERENCE_PRICES` runs in the 7 days to 22 Dec ended INCOMPLETE | `tcg.catalogue_job_runs` |
| Shopify order #1006 recorded the card price but not the £2.90 postage or £1.82 payment fee | Checked 22 Dec; may arrive with the 29 Dec payout, not confirmed |
| 4 order items not reconciled; 3 sales over a week old not marked posted | `tcg.order_items`; open `SALE_NOT_POSTED` alerts from 8 Dec |
| n8n workflow `dr-98-private-r2-art-market-evidence-sports-bowman` has never succeeded | Open `SCHEDULED_JOB_FAILING` alert, 22 Dec. Owner decides whether the sports, MTG, Lorcana and Yu-Gi-Oh! evidence workflows are switched off |

## Not designed yet
- The public landing and sign-in pages (still dark navy).
- Desktop layouts of the signed-in screens.
- The live auction scanner: raised by the owner 23 Dec; proposed as a founders-only Chrome extension pilot; no task until he says go.
