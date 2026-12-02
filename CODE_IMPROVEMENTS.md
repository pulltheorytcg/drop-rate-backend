# Code improvements

Written 28 November 2026 from the repository at `main` (`1c7ce23`), the live Railway configuration and the live Supabase database. Read-only review: nothing in this document has been changed yet. Each item says what we found, why it matters and what to do, roughly in order of value for effort.

## 1. What Drop Rate is built on

| Layer | What we use |
|---|---|
| Backend | Python 3.12, **FastAPI** served by **uvicorn**. Database access through **asyncpg** with hand-written SQL (no ORM). httpx for provider calls, PyJWT for Supabase tokens, Pillow for images, boto3 for R2, ijson for the MTGJSON stream. |
| Web front end | **Plain HTML, CSS and JavaScript, no framework or build step.** Served by FastAPI from `backend/app/static` (`owner.html` is the Seller Hub, `index.html` the founder dashboard, plus join and launch pages). |
| Storefront | **Shopify** with our own theme (`storefront/theme`). Shopify is the shop, cart, checkout and orders; Drop Rate stays authoritative for identity, stock, ownership, pricing and settlement. |
| Mobile | **Expo / React Native** (React 19, Expo Router) in `mobile/`. In the repository; store publication not verified. |
| Automation | **n8n** as its own Railway service. Schedules and triggers only; business rules stay in the API. |
| Database | **Supabase PostgreSQL 17.6**, project `pull-theory-dev`, region **eu-west-2 (London)**. Supabase Auth for sign-in. 117 tables, 168 migrations, row-level security throughout. 769 MB on the Pro plan (8 GB included). |
| Object storage | **Supabase Storage** (private bucket `drop-rate-private`, S3 protocol; moved from Cloudflare R2 on 1 Dec 2026, plan 22): storage-file catalogues (Magic, Yu-Gi-Oh!, Lorcana, sports, figures), about 66,800 mirrored card images, price snapshots, history archives. Code names with "r2" are legacy labels for this store. Cloudflare is no longer used. |
| Payments | **Stripe Connect** for seller payouts; sandbox self-tests run before every deploy, live payouts behind a setting. |
| Data sources | eBay (Browse and seller account), Cardmarket daily files, CardTrader, PokéWallet, TCGdex, MTGJSON, YGOPRODeck, Lorcast, Scryfall images, Bandai and Punk Records checklists, PSA, OpenAI (recognition). |

## 2. Where it runs and how it deploys

- **Code:** GitHub `pulltheorytcg/drop-rate-backend`. Branch → pull request → about 60 CI workflows → squash merge. 680 merged PRs and 1,159 remote branches since 22 September 2026.
- **Hosting:** Railway project `drop-rate-backend`, environment `production`.
  - `drop-rate-api-live`: **1 replica in Amsterdam (`ams`), 1 uvicorn process**, 8 GB memory available (1.4–1.9 GB used), CPU about 2% on average. Domains `app.droprate.co.uk` and `drop-rate-api-live-production.up.railway.app`.
  - Build: Railpack. Start: `uvicorn app.main:create_app --factory --app-dir backend`.
  - Pre-deploy gate (5-minute limit): compile, the **whole pytest suite**, Stripe sandbox self-tests, social-market probe. Health check `/health/ready`.
  - Other services: n8n, payout scheduler, Shopify reconciliation worker, reference-pricing batch, PSA fetchers, plus several finished one-off services and an older `drop-rate-api` that can be removed.
- **Database changes:** applied by hand through the "Supabase migration gate" GitHub workflow (dry run, then apply). Never automatic.

## 3. Features in production (by area)

1. **Inventory and ownership:** exact Inventory ID and owner per physical copy, cost (including bulk allocation), condition, grading, storage location, Action Required queue, approval, full database audit trail.
2. **Catalogue:** about 70,000 database reference cards plus about 200,000 R2-first records across Pokémon (EN/JP), One Piece, Dragon Ball Masters and Fusion World, Naruto, Magic, Yu-Gi-Oh!, Lorcana, sports, figures, comics, manga and sealed. Sets, saved items, number and name search, images (Magic from Scryfall).
3. **Pricing:** UK eBay asking average with outlier removal checked against Cardmarket; Cardmarket daily guides (including Magic, Yu-Gi-Oh!, Lorcana and Japanese One Piece prints); CardTrader bridges for exact printings; PokéWallet, TCGdex; eBay sold research; Drop Rate daily model; price history; stock Market Value. Store Price always set by the owner.
4. **Identity and recognition:** scanning with AI assistance and image matching, identity and condition review queues, provider mappings, graded slabs and PSA certificates.
5. **Shopify:** verified webhooks, single-item and automatic sync (506 live items), order → exact Inventory ID, refunds and restocks, media audits, pooled listings with row-locked reservations (built, bulk switched off).
6. **eBay:** OAuth, seller listing (behind a setting), deletion and notification endpoints, market data.
7. **Seller Hub:** registration, invitations, collection, search, scan, selling, finance, payout preferences, books, launch waitlist.
8. **Operations:** daily catalogue imports, hourly and daily price jobs, R2 history archive, capacity guard, D1 experiments.

## 4. Infrastructure bottlenecks

| # | Bottleneck | Evidence | What to do |
|---|---|---|---|
| I1 | **The website and all background jobs share one process.** | `main.py` starts 10 long-running tasks in the web app's lifespan: maintenance loop, R2 import loop, R2 prewarm, reference mirror loop, live market refresh, Shopify bootstrap, linked-draft reconciliation, and more. A price run takes 4–10 minutes and a Magic import parses a 107 MB catalogue in the same event loop that serves pages. Every deploy restarts them all, and an interrupted price run backs off for an hour. | Move the loops into a separate Railway **worker** service (same image, start command `python -m app.worker`). The web service then only answers requests and can restart freely. Biggest single win. |
| I2 | **One web process, one replica.** | Start command has no `--workers`; `numReplicas: 1`. | After I1: run 2–4 uvicorn workers (or 2 replicas). Do not do this before I1, or every job would run several times. |
| I3 | **Server and database in different countries.** | Railway `ams` (Amsterdam), Supabase `eu-west-2` (London). Every query crosses the sea; a catalogue page makes several. | Move the Railway service to a London region (or the database to Amsterdam). |
| I4 | **Scripts and styles are never cached by browsers.** | Live check: `/assets/catalogue-browser.js?v=…` and `owner.html` both answer `Cache-Control: no-store`. The app's own JS and CSS total about 600 KB, re-downloaded on every visit even though each file name already carries a version. | Send `Cache-Control: public, max-age=31536000, immutable` for `/assets/*` requests that carry `?v=`; keep `no-store` for HTML and API responses. Small change, noticeably faster on phones. |
| I5 | **Slow database queries near the 15-second limit.** | Catalogue parity checks log database-side browse at 10–17 s (why the R2 copies exist). Supabase advisors: 103 unused indexes (slower writes), four RLS policies re-evaluating `current_setting()` per row, nine tables with overlapping permissive policies, one unindexed foreign key. | Wrap `current_setting()` in `(select …)` in those policies; drop confirmed-unused indexes in a reviewed migration; add the missing foreign-key index. Needs owner OK because it touches security policies. |
| I6 | **Data growth.** | `r2_first_cardmarket_guides` 278 MB (about half is reusable space from its daily rewrite), `audit_events` 117 MB and growing, `reference_market_prices` 75 MB. | Archive audit events older than 90 days to R2 (the history archive already exists for prices). Consider storing guide quotes in a compact form. |
| I7 | **Slow, frequent deploys.** | The full test suite runs in the pre-deploy step; n8n redeploys on every merge, including docs-only ones. | Keep CI as the gate and run only a smoke subset pre-deploy; add watch patterns to n8n so it ignores unrelated changes. |
| I8 | **Provider limits, not CPU, cap pricing coverage.** | eBay about 300 cards a day; CardTrader and PokéWallet hourly budgets. CPU is mostly idle. | Prioritise by value (already done for stock first); apply to eBay for a higher Browse limit. |

## 5. Code sweep: where the code is unoptimised or should be split

Measured with a read-only AST scan of `backend/app` (306 modules, 104,268 lines).

### 5.1 Very large functions

164 functions are longer than 100 lines; 35 are longer than 200. The worst:

| Function | Lines | Branches | Suggested split |
|---|---|---|---|
| `recognition.py:recognize_card` | 609 | 53 | Input validation → candidate gathering → scoring → persistence → response, each a function. |
| `recognition_engine.py:score_candidate` | 533 | 130 | One scorer per signal (name, number, set, art, language, finish) returning a typed score; a small combiner. The most complex function in the codebase. |
| `shopify_pipeline.py:publish_inventory_to_shopify` | 458 | 66 | Eligibility check, product build, media, GraphQL write, verification read-back, ledger write. |
| `recognition_engine.py:resolve_candidates` | 416 | 109 | As above. |
| `shopify_pipeline.py:_process_refund` | 412 | 50 | Validate, allocate to order items, restock decision, ledger. |
| `main.py:create_app` | 372 | 51 | Lifespan task wiring, middleware, router registration and static pages into separate modules (`app/startup.py`, `app/middleware.py`). |
| `catalogue_maintenance.py:daily_pass` | 273 | 89 | One function per job (PokéWallet ×3, eBay asking, Cardmarket guides, CardTrader bulk, daily model, reference prices…) behind a small "job" interface `due(latest, now) / run(pool, actor)`; `daily_pass` becomes a loop over a list. Makes adding a job a one-file change and stops one job's bug blocking the rest. |
| `reference_asking_backfill.py:execute_backfill` | 289 | 73 | Discovery, listing fetch, matching, writing. |

### 5.2 Very large modules

| Module | Lines | Notes |
|---|---|---|
| `shopify_pipeline.py` | 3,952 | Publishing, media, refunds, reconciliation, prices and orders in one file with 103 SQL statements. Split into `shopify/publish.py`, `shopify/media.py`, `shopify/orders.py`, `shopify/refunds.py`, `shopify/reconcile.py`. |
| `recognition_engine.py` | 2,375 | See scorers above. |
| `finance.py` | 2,026 | Analytics vs postage reconciliation vs ledgers. |
| `ebay_sales.py`, `recognition.py`, `owner_portal_api.py` | 1,600–1,700 each | `owner_portal_api.py` holds 10+ route handlers of 200+ lines; move logic into services, keep routes thin. |

### 5.3 Copy-pasted helpers

The same small helpers are re-implemented in many modules, often with slightly different rules, which is how pricing edge cases drift apart:

| Helper | Copies |
|---|---|
| `normalise` / `normalized` / `_norm` / `_text` / `clean_text` | 12 + 5 + 12 + 12 + 5 |
| `_money_minor` / `_money` / `_to_gbp_minor` | 8 + 7 + 5 |
| `_time`, `_date`, `_json`, `_key`, `digest` | 4–6 each |
| HTTP client `__init__` | 6 identical (`cardtrader_client`, `punk_records_client`, `shopify_client`, `tcgdex_client`, `tcggraph_client`, `recognition_vision`) |
| `_shopify_client` factory | 4 identical |
| R2 `_authorize` | 3 identical |

Create `app/common/text.py`, `app/common/money.py`, `app/common/http.py` and move callers over one area at a time, with the existing tests as the safety net. Do not merge helpers that intentionally differ (for example card-number normalisation per game); give those explicit names instead.

### 5.4 Pricing module sprawl

Ten `cardmarket_*`, eight `market_*`, eight `pricing_*`, seven `cardtrader_*`, plus one `*_market.py` per game. The same Cardmarket daily files (`products_singles_N`, `price_guide_N`, `products_nonsingles_N`) are downloaded separately by `one_piece_market`, `dragon_ball_market`, `pokemon_catalogue_market`, `sealed_market` and `r2_first_cardmarket` in the same hour.

- Add one **Cardmarket file cache** (download once per game per day, keep in memory or R2, shared by every caller).
- Group pricing into `app/pricing/` with one adapter per source and one module per game that only does matching.

### 5.5 Database access patterns

- `user_connection(` appears **431 times**. Each call checks out a connection, opens a transaction and runs `set_config` for the user and request.
- In `cardmarket_valuations.refresh_cardmarket_values` a **new connection is opened for every single value** (351 catalogue values plus every stock item each run); `one_piece_market` writes 100 rows per connection with `executemany`.
- Prefer set-based writes: one `jsonb_to_recordset` upsert per batch of a few hundred rows (as `r2_first_cardmarket` now does), and one connection per batch.
- SQL lives as strings inside business modules (103 statements in `shopify_pipeline.py` alone). Moving queries into per-area `queries.py` files makes them reviewable and lets the database tests cover them directly.

### 5.6 Imports inside functions

Many modules import inside functions (`main.py` 10, `cardmarket_valuations.py` 9, `one_piece_cardtrader_market.py` 9, `r2_first_cardmarket.py` 9, and others), mostly to avoid circular imports. That hides the dependency graph and costs a lookup per call in hot loops. The splits above (shared helpers, thin routes, services) remove most cycles; then move imports to the top.

### 5.7 Error handling

- 1 `except Exception: pass` (`main.py:368`, task shutdown). It hides why a background task died. Log the exception type and task name.
- Many job steps catch `Exception` and log only `type(exc).__name__`. Fine for not leaking data, but add the failing step and record counts so failures like "Magic relink TimeoutError" are diagnosable without code reading.

### 5.8 Front end

| File | Size |
|---|---|
| `scanner-flow.js` | 113 KB |
| `owner-portal.js` | 109 KB |
| `catalogue-browser.js` | 102 KB |
| `owner-recognition.js` | 87 KB |
| `styles.css` | 87 KB |
| `owner-portal.css` | 78 KB |

- Fix caching first (I4).
- Versions are bumped by hand in `main.py`, `owner.html` and two tests (`?v=…`). A tiny build step (esbuild) that writes content-hashed file names and minifies would remove that chore and the risk of a forgotten bump.
- The large single files mix rendering, state and network code. Split by feature into ES modules (for example `catalogue/search.js`, `catalogue/detail.js`, `catalogue/pricing-labels.js`).

### 5.9 Repository hygiene

- **1,159 remote branches**, almost all merged. Delete merged branches (GitHub "automatically delete head branches" setting) so tools and people can find live work.
- `BUILD_STATUS.md` is 2,200 lines and `docs/` holds 329 files. Keep `BUILD_STATUS.md` to the last two weeks and move older entries to `BUILD_STATUS.history-*.md`; add `docs/README.md` as an index.
- Remove finished one-off Railway services and the old `drop-rate-api` service once confirmed unused.

## 6. Suggested order of work

**Done 28 November 2026 (quick wins):**
- I4: `/assets` with `?v=` now `public, max-age=86400`, without `?v=` `no-cache` (ETag revalidation); pages and API stay `no-store` (#1147, verified live).
- I7: n8n watch patterns set to `automation/n8n/**` and `Dockerfile.n8n`; its deployment for #1147 was SKIPPED as intended.
- Branches: GitHub "Automatically delete head branches" turned on; 118 remote branches whose content is provably already in `main` (merge-tree check) deleted, 1,159 → 1,042. The rest were not proven merged by git alone and were kept.
- I3 is not a quick win: Railway's only European region is Amsterdam and Supabase has no Amsterdam region. Co-locating means migrating the database; London ↔ Amsterdam adds about 5–8 ms per query. Separately, n8n runs in US West (`sfo`) while the API is in Amsterdam; moving it needs its data volume moved, so it is left for a planned change.

1. **Quick, safe wins:** cache versioned assets (I4); move Railway to London (I3); delete merged branches; n8n watch patterns.
2. **Split jobs from the web service** (I1), then add web workers (I2).
3. **Daily pass as a list of jobs** (5.1) and a **shared Cardmarket file cache** (5.4).
4. **Shared helpers** (5.3) and **set-based writes** (5.5), area by area.
5. **Supabase advisor fixes** (I5) with owner sign-off.
6. **Large-module splits** (5.2) when each area is next touched: Shopify pipeline, recognition engine, finance.

## 7. Working with Claude on this codebase

**Do we need to move to VS Code?** No. Claude Code is the same agent in the desktop app, the terminal and the VS Code extension, and it reads the same project files in all of them. What makes Claude effective here is what is in the repository, not the editor. VS Code is worth using if you want to read diffs and files side by side while Claude works, but it is optional.

What would help more:

1. **Run in Linux, not Windows PowerShell.** On this Windows machine 30 tests fail and 188 error before any change (temporary-folder permissions and path length), PowerShell 5.1 rewrites file encodings, and PATH needs refreshing per command. WSL2 (Ubuntu) or a dev container matches Railway and CI, so the full suite becomes a reliable local check and sessions waste less time on shell workarounds.
2. **Commit a project `.claude/` folder** (currently there is none in the repository):
   - `.claude/settings.json` with a permission allowlist for routine read-only commands (pytest, git status/log/diff, read-only SQL) so sessions stop asking for them.
   - **Skills** for the procedures repeated every session:
     - `safe-merge`: check no `REFERENCE_PRICES` / eBay asking run is active, check CI on the PR page, squash-merge, confirm the Railway deploy and `/health/ready`.
     - `migration-gate`: run the Supabase migration workflow dry run, read the pending list, then apply and verify.
     - `price-status`: one query for the latest job receipts, coverage and stock values.
     - `live-verify`: reload the app properly and check a named card's price and image.
   - Optional **hooks**, e.g. run the relevant test file after an edit to `backend/app/*.py`.
3. **Layered `CLAUDE.md` files.** Keep the root safety contract, and add short ones where rules differ: `backend/app/CLAUDE.md` (pricing rules, "stock never uses reference-only quotes", 15-second statement limit, batch writes), `backend/app/static/CLAUDE.md` (bump `?v=` versions in `main.py`, `owner.html` and tests until a build step exists), `database/CLAUDE.md` (migrations only via the gate).
4. **A docs index** (`docs/README.md`) so a session reads the five documents that matter instead of searching 329.

## 8. Issues reported by the owner (28 November 2026)

Confirmed goal: sellers add a card in the app (scan or search), get an accurate value, list it on Shopify and eBay from the app, and are paid when it sells. The owner's main focus now is what has been built and to what quality. Reported from using the app:

| # | Reported | Investigation |
|---|---|---|
| R1 | Scanning takes forever. | See 8.1 |
| R2 | Pricing is missing or wrong for some cards. | See 8.2 |
| R3 | Some images do not show up. | See 8.3 |
| R4 | eBay does not sync. | See 8.4 |
| R5 | Filters are not working properly. | See 8.5 |

### 8.1 Scanning takes forever (R1) — confirmed

Evidence from `tcg.recognition_runs` (last 30 days) and each scan's recorded stage timings:

- 53 scans. 27 failed on 29 October and 1 November ("Recognition vision request was rejected"); none have failed since.
- Every scan that ran took **12–37 seconds**. Not one has ever been confirmed automatically: 20 ended "needs review" and 6 "no match" (including today's).
- Where the time goes: the AI vision call (`gpt-6.1-sol`) is 11.7 s of today's 11.8 s and 18.2 s of 23.1 s on 15 November. The rest: reference library lookup 4.1 s, everything else under 1 s.
- Why the AI call is slow: it writes 500–1,100 output tokens of structured answer per scan, with image detail "high", and 0 cached prompt tokens (the fixed instructions are never reused from cache).

Fixes, in order:
1. Ask the model for a much smaller answer (name, number, set code, language, finish only), lower reasoning effort, and put the fixed instructions first so prompt caching applies.
2. Use "low" image detail for the first pass; only retry with "high" when the match is unclear.
3. Try the image-fingerprint match against our own catalogue images first and skip the AI call when it is confident.
4. Show progress in the app ("Reading card…", "Matching…") instead of a silent wait.
5. Speed up the 4 s reference-library step.

### 8.2 Pricing missing (R2) — causes found

- **Seller drafts never get a value.** 107 items are drafts, many with the identity not confirmed (for example a seller's Japanese OP14 cards). Valuation needs a confirmed identity, so the Collection shows "Value unavailable" with no hint why. Fix: say "Confirm this card to get its value" with a one-tap confirm, and show the catalogue price as a labelled guide meanwhile.
- **Japanese One Piece:** 12 reprint/promo copies stay in identity review; OP16 has no Japanese checklist source yet.
- **Alternate-art stock** cannot use catalogue prices until stock records which printing (base, alt art, manga) the copy is.
- **eBay asking prices** cover about 300 cards a day (quota); they reject most listings for wrong language, mixed lots or wrong card number, so few cards reach 3 sellers.
- **Gaps by source:** Naruto 0%, Fusion World Japanese 13%, One Piece Japanese 34–43%, Yu-Gi-Oh! 30% (reprints left unpriced on purpose).

### 8.3 Images not showing (R3) — causes found

- No source image at all: 2,894 Japanese and 581 English Pokémon cards.
- Yu-Gi-Oh! (45,500), Lorcana (3,500), sports cards and figures show no images by earlier choice; only Magic was switched on (28 Nov).
- Scryfall images were briefly blocked by the page's security policy for anyone with the page open from before the fix; a reload fixes it.
- Seller photos load through `/api/v1/inventory/{id}/image`; one 401 then 200 was seen when the login token refreshed, which can leave a blank tile until scrolled again.

### 8.4 eBay does not sync (R4) — confirmed

- Listing from the app to eBay has been attempted **once** (4 November, one card, £35). eBay rejected it with HTTP 400 and the link has stayed in ERROR since. Nothing has been listed on eBay from the app.
- App-to-eBay sync is gated by three server settings (seller sync, publish, shared store owner); the app answers "Seller sync to Drop Rate eBay is not enabled yet" while any is off.
- **Cause (found in `docs/EBAY_AUDIT_PUBLICATION_FIX_20261104.md`):** the final attempt failed at publish with eBay error 25002 and the hints "missing / account / verification". That is eBay asking for a **seller-account action in Seller Hub** (identity, payments or business verification), not a code bug. An earlier 400 (card name over 65 characters) was already fixed.
- Only `PUBLISH:400` is stored on the item; eBay's full error goes to the server logs only.
- **Decision (owner, 28 Nov):** eBay listing goes through **Shopify's Marketplace Connect**, not the app's own eBay code, which stays switched off. The work is now to check the connector end to end; see Phase B in section 12.

### 8.5 Filters not working properly (R5) — confirmed

Tested live, read-only:

- **"Value: high to low" does nothing for Magic, Yu-Gi-Oh! and Lorcana.** The new catalogues ignore value sorting (Magic came back £21.54, £3.57, £0.13, £0.24…).
- **Slow filters:** Pokémon Japanese sorted by value took 6.8 s; "Items you own" 5.9 s. Across the week the catalogue search takes 0.5 s for half of requests but over 5.8 s for 1 in 10 and 22 s for the slowest 1%.
- **Search kept jumping back into a game** after leaving it (introduced by #1145; fixed in #1149).
- **Collection counts disagree:** header "50 products shown · 106 copies" while the list says "96 products".
- **"Not listed"** in the Collection also returns items labelled "In collection".
- Collection filters for language, game, graded, sealed and selling status returned matching items.

### 8.6 Other issues found in this sweep

- **Background jobs share the web process** (see I1), so price runs and imports slow the app.
- **The money loop has barely run:** 3 orders ever, no live payouts, no eBay listings.
- **107 drafts** across sellers never confirmed or approved; nothing prompts sellers to finish them.

## 9. Breakdown: what to fix, in order

*Superseded by section 12, which folds these into the full end-goal plan.*

| # | Task | Fixes | Size |
|---|---|---|---|
| 1 | Show "Confirm this card to get its value" on unconfirmed drafts, with one-tap confirm and a labelled catalogue guide meanwhile | R2, drafts | Small |
| 2 | Make scans fast: smaller AI answer, prompt caching, low detail first, fingerprint match first, progress messages | R1 | Medium |
| 3 | Value sorting for Magic/Yu-Gi-Oh!/Lorcana (sort by the stored Cardmarket guide) | R5 | Medium |
| 4 | Fix the slow catalogue queries (value sort, "items you own") | R5, speed | Medium |
| 5 | eBay listing: store full errors, fix the payload on one test card, then enable | R4 | Medium |
| 6 | Collection count and "Not listed" fixes | R5 | Small |
| 7 | Record printing (base / alt art / manga) on stock so alt arts get values | R2 | Medium |
| 8 | Images: Pokémon gaps source; decide on Yu-Gi-Oh!/Lorcana images | R3 | Owner decision + medium |
| 9 | Split background jobs from the web service | Speed, reliability | Large |

## 10. End-goal audit (28 November 2026)

The end goal is one journey: **a seller signs up → adds a card (scan or search) → sees an accurate value → lists it on Shopify and eBay from the app → it sells → the seller is paid.** Each step was reviewed in the code, and the biggest claims were checked against the code and the live database (read-only).

Ratings: **Complete** = works end to end; **Works with gaps** = works, with known holes; **Partial** = some pieces exist but the step cannot finish; **Not built**.

### 10.0 Live usage today

| Measure | Live value |
|---|---|
| Seller accounts | 6 (3 have any items) |
| Items | 621: 507 approved, 107 draft, 3 in inspection, 4 withdrawn |
| Live on Shopify | 506 listings, all from 2 accounts (the owner's own) |
| Listed on eBay from the app | 0 (one attempt, 4 Nov, rejected) |
| Orders ever | 3, all from September, all cancelled or refunded |
| Money paid to sellers | £0. No payout request has ever been made; Stripe is a test account only |

### 10.1 Step 1: Sign up and accounts — Works with gaps

- **Good:** login (Supabase) is properly checked; roles come from the database, not from the login token; self sign-up needs a verified email; invites, Google/Apple sign-in exist; each seller's data is fenced off by database row security.
- **Gaps:**
  - The waitlist form has no rate limit.
  - Login rate limiting trusts an IP header a client could fake.
  - The Stripe tables' database rules allow every row; only the Python code keeps sellers apart there.
  - No test checks seller isolation against a real database.

### 10.2 Step 2: Add a card — Works with gaps (web); phone app is only the website

- **Scan (web):** the full chain exists and is careful (no duplicates, nothing saved without the seller confirming). But it is slow (12–37 s, see 8.1) because the whole AI step runs while the phone waits, and there are **three overlapping scanner programs** in the web code.
- **Search to add:** works (1–50 copies at once). Condition is optional, graded slabs use a separate path, and photos can only be added after the item is saved. There are four separate search endpoints doing similar jobs.
- **Phone app:** the Expo app has three screens that **open the website inside the app**. Its native scan/search screens were built as a prototype but are not connected. It has never been tested on a real phone or published to the App Store / Play Store.
- **Tests:** the matching engine is well tested; several intake tests only check that words appear in the source code rather than calling the endpoints.

### 10.3 Step 3: Value — Works with gaps

- **Matches your rule for standard cards:** eBay asking prices, one price per seller, outliers removed with a median filter (the "9 at £40, 1 at £200 → £40" case gives £40), needs 3 sellers, and must agree with Cardmarket or the Cardmarket guide is used instead. Exchange rates are proper.
- **Gaps:**
  - It only applies to **raw Near Mint** cards. Worn cards have no condition adjustment; **graded slabs** need 5 UK sales in 90 days (most will show no value); **sealed** and **comics/manga** use sold data only.
  - Magic, Yu-Gi-Oh! and Lorcana Cardmarket prices show in the catalogue but **never become a stock value**.
  - eBay asking data covers about 300 cards a day (eBay limit).
  - **Two pricing systems run side by side:** the old engine still writes a value onto each item, and one screen (`/pricing/inventory`) reads that old value instead of the new one.
  - An admin-only Collectr import can **set the selling price automatically from US prices**, which breaks your own rules (store price is never automatic; US prices are never a UK value).
- The value is never pushed into the listing price by design: the seller (or you) sets the store price.

### 10.4 Step 4a: List on Shopify — engine Complete; seller self-serve broken

- **Good:** the publishing engine is the strongest part of the codebase: one item = one listing (SKU = Inventory ID), no duplicates, checks Shopify after each write and rolls back to draft if something is wrong. Price changes sync. Orders come in through verified webhooks.
- **Confirmed bug:** when a **seller** presses "Check & sync to Shopify", the database refuses unless that person is a Drop Rate admin. A half-made Shopify draft is left behind. Sellers' cards only reach Shopify through the background job, and only after **you approve each card** (sealed items excepted).
- **Gaps:** after a Shopify sale the product is not archived (it just hits 0 stock); an order for an unlinked product keeps failing and Shopify keeps retrying it.

### 10.5 Step 4b: List on eBay — code mostly there; never worked live

- **Account setup blocker:** eBay asked for a Seller Hub verification on the Drop Rate eBay account (see 8.4). Nothing in code can fix that; you have to clear it in Seller Hub.
- **Model:** every seller's card goes on **one shared Drop Rate eBay store** (not each seller's own eBay account).
- **What works in code:** create, publish, check it went live; condition codes for raw NM and graded cards; when a card sells on Shopify the eBay listing is ended (and the reverse).
- **Not built / gaps:**
  - **Price changes never reach a live eBay listing.**
  - Only Near Mint raw cards are allowed.
  - Some recommended eBay card details are missing (e.g. Graded, Manufacturer).
  - eBay sales are detected **only by eBay's notification**; if one is missed, nothing re-checks, so the card stays for sale on Shopify (oversell risk).
  - eBay cancellations and refunds are not handled.
- All three eBay switches are off.

### 10.6 Step 5: It sells — Works with gaps

- **Good:** a paid Shopify order records the order, the exact item, its owner, the sale and the 10% commission in a ledger that cannot be edited; refunds reverse the commission.
- **Gaps:**
  - **Shipping is not built:** label buying, dispatch and tracking are switched off; who physically posts the card (seller or Drop Rate) is not decided in the system.
  - Shopify shipping money goes to Drop Rate, eBay shipping money goes to the seller (inconsistent).
  - Fees from Shopify/eBay are entered by hand by the founder.

### 10.7 Step 6: The seller is paid — Not built

Checked in the code and the live database:

1. Every marketplace sale is recorded as **"pending" money**, and **nothing ever turns it into "available"**. So a seller's withdrawable balance from Shopify or eBay sales is always £0.
2. Approving a payout only creates a "prepared" record. **The app never sends a transfer to Stripe**; only a test script does.
3. No "paid out" entry is ever written to the ledger, so an approved payout would stay reserved forever.
4. The payout queue screens probably return nothing for the founder because they skip the database user setting (to confirm).
5. Stripe live mode and payout execution are switched off; there is one test Stripe account.

### 10.8 Code health

- 306 Python files (~94,000 lines); the biggest are `shopify_pipeline.py` (3,723), `recognition_engine.py` (2,173), `finance.py` (1,903); several JS files over 2,000 lines.
- 16 `shopify_*` modules, three overlapping scanners, two pricing systems, four search endpoints.
- About 1,650 lines of Cloudflare D1 "shadow" code that nothing uses, plus 38 tests for it.
- Migrations in two folders (`migrations/` 5 files, `database/migrations/` 178).
- 324 docs, and a 2,200-line `BUILD_STATUS.md`.
- Many tests check that words appear in source files rather than testing behaviour.

### 10.9 Scorecard

| Step | Rating | Blocks the end goal? |
|---|---|---|
| 1 Sign up | Works with gaps | No |
| 2 Add a card (web) | Works with gaps (slow scan) | No, but hurts every seller |
| 2 Add a card (phone) | Website inside the app; not on app stores | Yes, if the goal is a phone app |
| 3 Value | Works with gaps (raw NM only) | Partly |
| 4a Shopify | Engine complete; seller button broken; every card needs your approval | **Yes** for other sellers |
| 4b eBay | Now via Shopify Marketplace Connect (owner decision); an eBay sale reaching the backend is untested | **Yes**, until one eBay sale records correctly |
| 5 Sale | Records well; shipping not built | **Yes** |
| 6 Payout | Not built | **Yes** |

**In one line:** the front half (add a card, value it, Shopify engine) is real and mostly good; the back half (eBay live, shipping, getting sellers paid) is not finished, so the journey has never completed once.

## 11. Optimal setup for building with Claude

Keep the Claude desktop app (VS Code optional, see section 7). Add structure in the repository so every session starts from the same plan:

1. **`plans/` folder: one short file per piece of work**, each with: goal in one sentence, what "done" means (a checkable list), current status, next step, decisions needed from the owner. Sessions update it as they go. This replaces long chats as the memory of the project.
2. **`.claude/skills/`** for repeated routines: `safe-merge`, `migration-gate`, `price-status`, `live-verify` (see section 7).
3. **Short `CLAUDE.md` files** in `backend/app/`, `backend/app/static/` and `database/` with the rules that bite there.
4. **`docs/README.md` index** pointing to the ~5 documents that matter; mark the rest as history.
5. **Agents:** one session per plan file, run one or two at a time, each in its own worktree, each ending in a PR that a separate review checks. Not a swarm: the problem here is finishing, not volume.
6. **Freeze side projects** (Cloudflare D1 migration work, new catalogues, new games) until the journey completes once.
7. Later: run tests in WSL2/Linux so local results match CI.

## 12. What to build, in order

**Phase A: make one real sale pay a seller (the critical path).** Goal: one card from a second seller, listed by them, sold on Shopify, posted, and paid out in Stripe test mode, then live.

| # | Task | Why |
|---|---|---|
| A1 | Fix the seller "sync to Shopify" button (allow the seller's own approved item through the publisher safely) | Sellers cannot list themselves today |
| A2 | Decide and build who ships: seller posts it, or Drop Rate does; then labels/dispatch/tracking for that choice | A sale cannot complete without posting |
| A3 | Release funds: turn "pending" into "available" when the order is delivered/after a hold period, as new ledger entries | Sellers can never be paid today |
| A4 | Execute payouts: approved payout → Stripe transfer → "paid out" ledger entry → webhook confirms | Payout is not wired |
| A5 | End-to-end test in Stripe test mode, then switch live with owner approval | Proves the loop |

**Phase B: eBay as the second channel, through Shopify Marketplace Connect.**

Decided by the owner on 28 Nov: eBay listing goes through **Shopify's Marketplace Connect** on the `droprate_tcg` eBay account (auto-list new Shopify products; import eBay orders for linked products only). The app's own eBay listing code stays **off** (`TCG_EBAY_PUBLISH_ENABLED` and `TCG_EBAY_SELLER_SYNC_ENABLED` set to `false` on 28 Nov). The ~398 eBay listings that existed before are separate stock and are never linked or imported. So the eBay gaps in 10.5 (price updates, missed eBay notifications, Seller Hub verification for the app's own route) no longer block the goal; the connector handles listing, price and stock on eBay.

What still has to be checked or built:

| # | Task |
|---|---|
| B1 | Check one Drop Rate card on eBay: correct title, photos, condition, price and category, and that it ends when it sells on Shopify |
| B2 | Sell one test card on eBay: confirm the connector imports the order into Shopify, the backend's Shopify order webhook matches it to the exact item and owner, and the ledger records it. **Risk:** the backend rejects an order whose price differs from the Shopify price, so if the connector sets a different eBay price, eBay sales would fail to record |
| B3 | Record eBay's fees on these orders (today fees are entered by hand) |
| B4 | Hide or remove the app's own "Sync to Drop Rate eBay" button and, later, retire the unused eBay listing code (Phase D) |

**Phase C: the seller experience (your reported issues).**

| # | Task |
|---|---|
| C1 | Faster scanning (8.1) and remove the two older scanner programs |
| C2 | "Confirm this card to get its value" on drafts |
| C3 | Value sort for every game; faster catalogue queries; Collection counts and "Not listed" |
| C4 | Condition and graded valuation; record printing for alt arts |
| C5 | Decide: real phone app on the stores, or keep the website (it works on phones) for now |

**Phase D: clean-up (alongside, small pieces).** Retire the old pricing engine and stop the Collectr import setting prices; remove the unused D1 shadow code; merge the duplicate search endpoints; split background jobs from the web service; replace source-text tests with real ones in the areas being changed.

**Owner decisions needed before Phase A:**
1. Who posts sold cards: the seller, or Drop Rate (consignment)?
2. When does a seller's money become available: on delivery, or a fixed number of days after the sale?
3. Should sellers' non-sealed cards still need your approval before listing?
