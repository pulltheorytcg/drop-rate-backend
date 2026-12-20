# Plan 32 — Separate the internal admin area from the seller app

**Status:** written 19 December 2026. Owner approved Steps 1 and 2 on 19 December; both are built on branch `claude/tender-tesla-51ztlt` (not merged, Step 2's switch off). Steps 3 to 11 and the decisions in section 8 still await the owner.

**Requested by the owner because:** work sometimes lands only on the founder account, so it is unclear whether sellers see it; and the founder account's layout is cluttered, so features are hard to find and test.

**Goal:** one seller/collector app that behaves the same for every account and is tested from ordinary seller test accounts, plus a separate admin area for Drop Rate staff with its own permissions and a record of who changed what.

---

## 1. The short version

Today a founder login is two things at once: a seller account that owns cards, and the staff key to everything internal. Both live inside the same Seller Hub page. That is the cause of both complaints.

The plan separates the two:

1. **Seller app** (`app.droprate.co.uk`, as now). No account gets extra buttons, panels or early features because it is a founder. Early features go to named test accounts, then to everyone.
2. **Admin area** (new, at its own address). All internal tools move there, grouped under six headings: Catalogue, Pricing, Recognition, Stock & orders, Finance, Jobs & health. Entry depends on a staff list, not on being a seller.
3. **Activity log.** Every change made in the admin area is recorded with who, when, what and the result, and staff can read it on screen.

It is done in 11 small steps. Each step is behind a switch, and nothing is removed from the founder account until the owner has confirmed its replacement works.

---

## 2. What exists today (checked 19 December 2026)

Sources: the code at `main` commit `fea08cd`, plus read-only checks of the live database and Railway. No live data was changed.

### Live state

| Fact | Value |
|---|---|
| Production deploy | `drop-rate-api-live` deployed successfully 19 Dec; database healthy; latest migration `20261219120000` |
| Founder accounts (staff + seller in one) | 3 |
| Seller accounts | 4: the owner's personal seller account (114 cards), "Drop Rate - TEST ACCOUNT" (125 cards, no sales), and two with no cards |
| Staff roles other than "founder" | None. No staff, support or read-only role exists |
| Two-step sign-in for founders | Not built. It has been a stated target since September |
| Change record (`tcg.audit_events`) | Exists, cannot be edited or deleted, about 260,000 rows |
| Screen to read the change record | None. The app itself cannot read it |

### Size of the founder-only side

| Where | Founder-only today |
|---|---|
| Server routes | About 306 of 499 (92 of them under `/api/v1/founder/`); 143 read, 163 change something |
| Seller Hub page (`owner.html`) | 13 founder scripts and 3 founder stylesheets that every seller's browser also downloads |
| Founder menu entries and panels | About 48, against about 18 for a seller |
| Places to look | Two: the Founders dashboard inside Settings (16 tool panels stacked on one page), and the older `/founders` page (8 views, about 20 more panels) |
| Database rules that say "founder may" | 104 of 361 row rules, and 42 database functions |
| Phone app (`mobile/src`) | Nothing founder-only. It shows the web app in a frame and is not released. Old admin screens exist only in `mobile/prototype-routes`, which is not wired in |

`reference-value-source.js`, named in the request, was added on 19 December (#1666), after the first count above. It is marked "founder screens only": it shows a value's source, method and confidence on the founder panels. The Seller Hub page loads it for every seller, so it is a 14th founder script on that page and moves with the other founder panels in Step 11. Seller screens use `reference-value-display.js`, which shows the figure only and behaves the same for everyone.

### Three findings that explain the complaints

**A. New scanner features are given to "founders, plus accounts on a list".** The server rule for live number reading, the "Sell for £X" tile, the capture check, the early result sheet and the free-first reader is: founders always get it; a seller gets it only if their account ID is in a Railway setting. So a feature can work on the founder account and be invisible to sellers with nothing on screen to say so. This is the main reason work "ends up founder-only".

**B. The founder account is not a normal seller even on shared screens.** Selling from a founder account skips Drop Rate's checks, adds a storage-location picker, never offers "Drop Rate posts it", shows extra Shopify check buttons on Orders, shows a review queue of other sellers' cards on Collection, and shows a payout schedule panel. Testing from the founder account therefore does not show what a seller sees.

**C. The change record cannot answer "who changed what".** Three reasons:
- Background jobs run under a founder's identity. In the last 30 days about 197,000 of 212,000 rows carry a founder's ID, and most are jobs (for example 63,837 scanner-index rows).
- About 24 founder actions leave no record at all. They mostly write to Shopify, Whatnot or the card library (for example the blog run, shipping-weight backfill, Whatnot buy-it-now apply, DON!! card import).
- Nobody can read the record without direct database access.

---

## 3. Inventory and verdicts

Route counts per group are approximate (they sum to the 306). Step 1 produces the exact checked-in list.

### 3a. Truly internal: moves to the admin area

| Admin group | What is in it today | Routes (about) | Screens today |
|---|---|---|---|
| **Catalogue** | Library links (language, printing, finish answers), missing profiles, duplicate-row moves, unlinked stock, DON!! cards, One Piece Japanese and English promos, Cardmarket shared-product repair, Yu-Gi-Oh! pictures, picture and price coverage, cards with no picture, identity review, official artwork review, free and TCGGraph pictures | 61 | 10 panels on Founders dashboard; `/founders#verification` |
| **Pricing** | Pricing policy and recalculation, pricing health, eBay five-sold and eBay research, market sources and mappings, smoke test, comic and manga asking prices, pooled listing prices, competitor tracking | 47 | Settings panel; `/founders#settings` drawers |
| **Recognition** | Train the scanner (scan bench), free reader health and speed check, scoreboard and test sets, benchmarks, picture index builds, auto-accept replay, scanner events, PSA lookup probe | 42 | More → Founders; 2 dashboard panels |
| **Stock & orders** | Edit and approve any stock, add stock by hand, CSV import review, purchase lots and costs, storage locations, seller checks queue, condition and photo review, all sellers' orders, posted/delivered, postage labels, Shopify settings and one-off jobs, pooling, eBay and Whatnot connection and listing tools, slab grader photos | 115 | `/founders#inventory`, `#media`, `#sales`; 3 dashboard panels; buttons inside seller Orders and Collection |
| **Finance** | Fees and postage reconciliation, refunds, manual sales, payout queue (approve, reject, send), Whatnot fees, sale ownership report, all-seller Business view, seller invitations | 26 | `/founders#reports`, `#balance`; Business tabs |
| **Jobs & health** | Action Required, failed automation events and replay, route health, switches that differ from default, storage status, exports, growth report, Search Console, blog run, wanted-list refresh | 17 | `/founders#dashboard`; Growth panel |

All of these are correctly restricted. They move as they are; their rules do not change.

### 3b. Seller features wrongly tied to founder: open to all accounts

| Item | Today | Proposed |
|---|---|---|
| Live number reading, "Sell for £X" tile, capture check, early result sheet, free-first reader | Founders always; sellers only if listed | Remove "founder" from the rule. A pilot is on for the listed test accounts only, then for everyone. A founder's seller account gets it only if listed like any other |
| Sellers syncing their own cards to Shopify, eBay, Whatnot | Three switches, off in code by default; founders publish through internal routes instead | Keep the switches. Show their live state in the admin area so it is obvious whether sellers have it |
| Scan photos kept beyond 30 days | Founders and listed test accounts | Tie to the test-account list only |

### 3c. Founder differences inside shared seller screens: owner decision needed

These exist because founder accounts hold Drop Rate's own stock. Recommendation in the last column.

| Difference | Recommendation |
|---|---|
| Selling skips Drop Rate's checks; founder's confirmation counts as verified | Keep as a "house stock" rule tied to the account type, written down in one list. Not a login privilege |
| Storage-location picker when selling | Remove from the seller sell sheet; set location in admin → Stock |
| "Verify Shopify" and "Check Shopify" on Orders, technical reason lists | Move to admin → Stock & orders |
| Seller checks queue on Collection | Move to admin → Stock & orders |
| Payout schedule panel (sellers are paid automatically) | Move to admin → Finance |
| Pricing health panel in Settings | Move to admin → Pricing |
| Founder scan feedback trains the scanner directly; seller feedback waits for review | Keep the rule, but grant it by staff role, not by being a founder |

### 3d. Loose ends found on the way

- `docs/ACCESS_CONTROL_MODEL.md` says founders cannot enter the seller portal. They can, since 4 November. The document is out of date.
- 17 migrations check a looser admin rule that skips the founder list. All three admin logins are on the list today, so there is no live hole, but the new design should use one rule everywhere.
- No test checks that an ordinary seller is refused on every internal route. Tests cover many routes one by one, not all of them.

---

## 4. The admin area

### Where it lives

**Recommended: `admin.droprate.co.uk`, served by the same Railway service and the same database.** A separate address gives a separate browser sign-in. The owner can stay signed in to the admin area in one tab and be signed in as a test seller on `app.droprate.co.uk` in another. Sellers' browsers never download admin scripts.

Fallback if a new address is not wanted: `/admin` on the existing address. It works, but the sign-in is shared with the seller app, so testing as a seller means signing out of admin.

No new service, no second database, no copy of any business rule. The admin pages call the same server routes as today.

### Sign-in and roles

- **Same Supabase sign-in, same password rules.** Nothing is weakened.
- **A staff list in the database** (`tcg.staff_accounts`: person, role, active), separate from seller accounts. Like today's founder list it can only be changed by a tracked migration, and every change to it is recorded.
- **First release has one role, Admin, held by the same three people.** The server and the database keep using today's founder rule until Step 10, so permissions are identical on day one.
- **Narrower roles come later, one area at a time:** Catalogue & recognition, Stock & orders, Finance, Read-only. Each needs its own database rules and its own tests before anyone is given it. They are not promised for the first release.
- **Recommended addition: a second sign-in step (authenticator app code) for the admin area, and a shorter admin session** (12 hours, against 30 days for sellers). This strengthens sign-in and has been a stated target since September.
- **Row-level security is kept.** No rule is dropped or loosened. Hidden menus are never the protection; every route keeps its server check.

### Activity log

- A new record, `tcg.admin_actions`, that cannot be edited or deleted. One row per admin change: who, their role, when, the action in plain words, what it touched, the confirmation phrase typed (where one is required), and whether it succeeded.
- Written by the server for every admin route that changes something, including the 24 that record nothing today.
- Linked by request number to the existing detailed before/after record, which stays as it is.
- An **Activity** page in the admin area: filter by person, date, group and item.
- Later (Step 10): background jobs get their own named system identity, so the record separates "a person did this" from "a job did this".

### Navigation

Six headings, each a short list of pages. A page has one job. Read-only reports and actions that change something are visually separate, and every change keeps its existing dry run and confirmation.

```
Catalogue     Coverage · Missing pictures · Library links · Printing & finish picks
              · Identity review · Artwork review · Imports to the library
Pricing       Health · Policy · Sources & mappings · eBay research · Book prices · Pool prices
Recognition   Train the scanner · Reader health · Scoreboard · Benchmarks · Pilots
Stock         All stock · Seller checks · Photos & condition · Orders · Labels
& orders      · Storage · Purchase lots · Shopify · eBay · Whatnot
Finance       Payout queue · Fees & postage · Refunds · Settlements · Sellers · Invitations
Jobs & health Action required · Jobs · Failed events · Switches · Activity · Growth
```

**Recognition → Pilots** and **Jobs & health → Switches** answer the owner's first complaint directly: one page listing every early feature, whether it is on, and for which accounts.

---

## 5. Steps, in order

Each step is its own branch, pull request, CI run, deploy and live check. Each new thing has a switch that is off until the owner turns it on. Rollback for every step is: turn the switch off, or redeploy the previous release. No step deletes or rewrites data.

| # | Step | What the owner sees change | Removed from founder account |
|---|---|---|---|
| 1 | **Safety net.** A checked-in list of every route marked public, seller, internal or machine. A test that fails if a route is unlisted, and a test that an ordinary seller is refused on every internal route. Write `docs/SELLER_TEST_ACCOUNTS.md` | Nothing in the app. A document listing the test accounts | Nothing |
| 2 | **Pilots stop following the founder.** Early scanner features go to listed test accounts only. The founder seller accounts are added to the list first if the owner wants them kept | The founder account's scanner matches the test seller's exactly. If a pilot is not on for sellers, the founder no longer sees it either | Nothing |
| 3 | **Empty admin area.** New address, sign-in, staff list, six headings, Activity page, second sign-in step if approved | A new address to sign in to. Menus are there; pages say "coming". Seller Hub unchanged | Nothing |
| 4 | **Jobs & health** pages (mostly read-only, lowest risk) plus Pilots and Switches | Action Required, job status, switches and pilots in the admin area. Old screens still work | Nothing |
| 5 | **Catalogue** pages | Catalogue tools in the admin area, one page each instead of one long stack | Nothing |
| 6 | **Recognition** pages | Train the scanner and reader health in the admin area | Nothing |
| 7 | **Pricing** pages | Pricing tools in the admin area | Nothing |
| 8 | **Stock & orders** pages | All-seller stock, orders, labels, seller checks, channel tools in the admin area | Nothing |
| 9 | **Finance** pages (last, most sensitive) | Payout queue, fees, refunds, sellers, invitations in the admin area | Nothing |
| 10 | **One rule for staff.** The database's founder rule reads the staff list; the 17 looser checks are aligned; jobs get a system identity | Nothing on screen. Activity page now separates people from jobs | Nothing |
| 11 | **Clean the seller app.** After the owner signs off each group: hide its old founder panels (switch), then one release later delete them. Remove the 13 founder scripts from the Seller Hub, the founder buttons on Orders and Collection, and retire `/founders` | The founder account's Seller Hub looks the same as the test seller's: about 18 entries, no Founders dashboard | The old panels, group by group, only after sign-off |

Steps 4 to 9 each end with a short checklist the owner runs in the admin area. A group is only hidden from the founder account in Step 11 after its checklist is signed off. Steps 1 and 2 are useful alone and can ship before any decision on the rest.

Routes keep their current addresses, including `/api/v1/founder/...`. Renaming them adds risk and changes nothing the owner can see.

---

## 6. Seller test accounts

**Keep, and write down.** Today nothing in the repository lists the test accounts or says how to use them.

- **Keep "Drop Rate - TEST ACCOUNT"** (125 cards, no sales). It is already the account the code refers to as the test seller.
- **Add one fresh test seller** with no cards, to test the new-seller journey (sign-up, first scan, first sale). Created through the normal sign-up page, not by editing the database.
- **Document in `docs/SELLER_TEST_ACCOUNTS.md`** (Step 1): each account's name, what it is for, which pilots it is listed for, and the rule that passwords live in the owner's password manager and never in the repository.
- **Rule from Step 2 on:** a seller feature is checked from a test seller account before it is called done. The founder account is not accepted as proof.
- **Recommended:** mark test accounts in the database (one true/false field on the account, added by migration) so they are left out of business totals and can never be sent a real payout. This is a decision for the owner (section 8).

The owner's personal seller account and the two empty seller accounts are left untouched.

---

## 7. Risks and how each step is tested

| Risk | Where | Guard |
|---|---|---|
| A seller reaches an internal route | Every step | Step 1 test runs on every change: an ordinary seller is refused on every internal route; an unlisted new route fails CI |
| A founder loses a tool before its replacement works | 4–9, 11 | Old screens stay until sign-off. Hiding is a switch, deletion is one release later |
| Pilot change removes a feature the owner uses daily | 2 | List the founder seller accounts first, confirm in Pilots, then remove the automatic rule. Tests: listed gets it, unlisted does not, founder unlisted does not |
| The staff-list change locks out staff, or stops background jobs that run as a founder | 10 | Rehearsed against a copy of the live rules; migration checks all three logins and each job identity still pass before it commits; reversible by one migration; done in a quiet hour with health checks after |
| An admin change is made but not recorded | 3 onward | The log row is written in the same database step as the change where the change is local. For changes sent to Shopify, eBay or Whatnot: log "started" first, then the result. Test: every changing internal route writes exactly one row |
| Double-click or retry repeats an action | 4–9 | Existing dry run, confirmation phrase and retry-safe rules are kept; tests for duplicate and retry on each moved page |
| Two staff act on the same item | 8, 9 | Existing stale-version refusals kept; test with two sessions |
| Shopify, eBay, Whatnot or Stripe fails mid-action | 8, 9 | Pages show the server's reason; nothing is marked done until read back, as now; tests with a failing and a half-failing provider |
| Second sign-in step locks the owner out | 3 | Two people enrolled before it is required; recovery codes stored offline; switch to turn the requirement off |
| Admin and seller sign-ins interfere | 3 | Separate address gives separate browser storage; test both signed in at once |
| Money | 9 | No payout, fee or ledger rule changes. Finance pages call the same routes. Ledger stays append-only. Tested with wrong-owner, duplicate and stale cases before sign-off |
| Plan drifts into a rebuild | All | No new service, no route renames, no rule changes. Each step is one pull request with its own rollback |

Every step is tested for: normal use, repeat and retry, stale data, wrong owner, two people at once, outside service failing, bad data from an outside service, partial failure, and failing closed. Database steps (3, 10, and the test-account field) run against real PostgreSQL in CI and are rehearsed before being applied through the normal migration workflow.

---

## 8. Decisions needed from the owner

| # | Decision | Recommendation |
|---|---|---|
| 1 | Approve the plan and the step order | Approve; start with Steps 1 and 2 |
| 2 | Admin address | `admin.droprate.co.uk` (needs a DNS record and a Railway domain, set by the owner) |
| 3 | Second sign-in step for the admin area | Yes, authenticator app, with recovery codes |
| 4 | House-stock differences in section 3c | As recommended in the table |
| 5 | After Step 2, should the founders' seller accounts stay on the pilot lists? | No: test pilots from the test accounts. Add them only if a pilot is needed for real house stock |
| 6 | Mark test accounts in the database | Yes |
| 7 | A second, empty test seller | Yes |

---

## 9. Not verified, and not in this plan

**Not verified**
- Which pilots and seller-sync switches are on in production. Railway settings were not read, to avoid exposing secret values. The existing founder page "switches that differ from default" shows this without secrets.
- The route counts come from reading the code, not from the running server. Step 1 replaces them with a tested list.
- Older Git history: only the latest 50 commits were available.
- No signed-in browser check was made of the founder or seller screens.

**Not in this plan**
- Any change to pricing, payout, ownership, recognition or publication rules.
- Narrower staff roles beyond Admin (described, not scheduled).
- The phone app (it follows the web app automatically).
- Renaming routes or database objects that contain the word "founder".
