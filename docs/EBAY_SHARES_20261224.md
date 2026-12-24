# eBay Browse allowance: who spends it, and fair shares (24 Dec 2026; switch off)

## The real ceiling

eBay's own answer (collector receipts, 24 Dec 16:20 UTC): `buy.browse` limit **5,000 calls**, window
86,400 s, reset **08:00 UTC**. `getItems` (`buy.browse.item.bulk`) has its own 5,000 and showed
5,000 remaining (unused). 5,000 is eBay's default for every application. More needs eBay's
**Application Growth Check** (developer.ebay.com, "API Call Limits": "If your volume increases, you can
get higher limits after completing our Application Growth Check"). eBay checks that the app follows
the API License Agreement and uses calls efficiently. Not applied for.

Our own numbers, all below eBay's: the collector's `MAX_DAILY` 4,500 a UTC day and `HEADROOM` 500
(owner, 28 Nov); books 500 (lead, 6 Dec; `NEW_LINE_DAILY_CAP`, also 500 an eBay window); football 300
(`football_listing_sweep_daily_calls`); graded 200 a UTC day; book listing context 500 a UTC day.

## Who spent it (ledger `tcg.reference_asking_runs`, read only)

| UTC day | Card collector | Books | Graded | Football | Other |
| --- | ---: | ---: | ---: | ---: | ---: |
| 21 Dec | 3,797 | 500 | 193 | 0 | 0 |
| 22 Dec | 3,614 | 500 | 200 | 167 | 0 |
| 23 Dec | 3,811 | 500 | 79 | 100 | 0 |

- **Books are not starved.** The book job spends its whole 500 every night, 00:00-08:40 UTC, and the
  `DAILY_CALL_LIMIT` lines with `looked_up: 0` are the passes after that. It saved 66-80 results a
  day (21-24 Dec): 16 UK prices, 1 US price, the rest "no exact listing". All 374 look-up-ready visible
  books have been asked on eBay UK (13 single issues have no ISBN). 98 wait for eBay US.
  52 are priced now (Manga 42, Marvel 10, DC 0).
- **Football is not starved.** All 27 published lines (3 seasons) were swept in full by 23 Dec 05:29.
  None is due until 7 days after its sweep. 418 priced is a matching limit (3 sellers, exact
  card), not a call limit.

## Fair shares (`backend/app/ebay_shares.py`)

`TCG_EBAY_SHARES_ENABLED` (default off; off = every job plans exactly as before, tested).

| Variable | Default | Bounds |
| --- | ---: | --- |
| `TCG_EBAY_SHARE_BOOKS` | 500 | 0-500 (the book job's own 500 still applies) |
| `TCG_EBAY_SHARE_FOOTBALL` | 300 | 0-1,500 |
| `TCG_EBAY_SHARE_OTHER` | 150 | 0-500 |
| `TCG_EBAY_SHARE_NARUTO` | 0 | 0-500 (24 Dec: the Naruto set sweep; 0 = not a consumer, the others unchanged) |
| `TCG_EBAY_SHARE_RELEASE_PERCENT` | 75 | 50-95 |

An unreadable value falls back to the default; one out of bounds is clamped. The cards (collector and
graded) get the rest of eBay's limit less a 25-call safety margin: 4,025 with the defaults. Each
consumer's unspent minimum is protected in eBay's window until the release point (75%: 02:00 UTC).
From there the protection falls in a straight line to nothing at the reset. Released calls are
offered a quarter to each consumer per plan. Plans made from one snapshot never add up to more than
eBay's remaining allowance less the margin, so two consumers racing cannot overspend. If eBay reports
less than the ledger explains, every protection shrinks alike. A counter that cannot be read means no
call (`SHARE_COUNTER_UNREADABLE`) for books, football, the collector and the other ledger jobs.

Wired in: `book_asking.window_plan`, `football_listing_sweep.run_once`, the collector's
`allow_quota_request` headroom (`refreshed_quota`), `ebay_call_ledger.reserve_on` for OTHER jobs.
Not wired: the figure market job (`FIGURE_MARKET_V1`, switched off). Its calls still count under OTHER.

## Days to first-pass coverage

- **Books (UK):** done. **Books (US):** 98 waiting at about 70 look-ups a day: about 1.5 days at the
  current 500, with shares on or off.
- **Football:** first pass done. A full resweep is at most 1,340 calls (sum of `last_total` / 200 a page; eBay serves at most 10,000 results a search);
  at 300 a window that is about 4.5 days, inside the 7-day resweep.
- Turning shares on changes neither figure: it protects them from the cards in a busy window.

Tests: `tests/test_ebay_shares.py`.
