# Seller test accounts

Plan 32 step 1 (19 December 2026). Read with [plans/32-separate-admin-from-seller.md](../plans/32-separate-admin-from-seller.md).

## The rule

A seller feature is **checked from a seller test account** before it is called done. The founder accounts are not
accepted as proof: a founder account is not an ordinary seller (it holds Drop Rate's own stock, and until Step 2's
switch is on it gets scanner pilots automatically).

Passwords and sign-in details live in the owner's password manager. **Never** in this repository, a pull request,
a chat or a log.

## The accounts

Checked read-only against production on 19 December 2026.

| Account (display name) | Owner id | Kind | Purpose | State on 19 Dec |
|---|---|---|---|---|
| Drop Rate - TEST ACCOUNT | `e6e1c6d9-4ebf-4491-abff-d17f95a8110e` | Seller (CONSIGNOR, role OWNER), one login | The everyday seller test account: scanning, collection, selling, orders, payouts screens | 125 cards, no sales, 170 scans in the last 14 days |
| *(not yet created)* empty test seller | — | Seller | New-seller journey: sign-up, first scan, first sale | Plan 32 decision 7; create through the normal sign-up page, never by editing the database |

The code already names the first account as "the test seller account" (`database/migrations/20261209160000_test_seller_korean_drafts.sql`,
`backend/app/scan_bench.py`, `backend/app/free_reader_health.py`).

Not test accounts, and left alone: the three founder accounts, the owner's personal seller account, and the other
seller accounts.

## Which pilots a test account gets

Scanner pilots are given per account by listing its owner id in a Railway setting. The values are **not** kept in
this repository; read them in Railway (`drop-rate-api-live`, production variables). Do not paste the full variable
list anywhere: it contains secrets.

| Pilot | Its own on/off setting | Accounts that get it |
|---|---|---|
| Live number reading (also: early result sheet, free-first read, paid-check shadow, stream probe, late name read) | `TCG_LIVE_PRE_READ_ENABLED` | `TCG_LIVE_PRE_READ_OWNER_IDS` |
| Capture check | `TCG_CAPTURE_GATE_ENABLED` | `TCG_CAPTURE_GATE_OWNER_IDS` |
| "Sell for £X" on the scanner | `TCG_SCAN_SELL_ENABLED` | `TCG_SCAN_SELL_OWNER_IDS`, or every seller with `TCG_SCAN_SELL_ALL_SELLERS` |
| Benchmark photos | — | `TCG_BENCHMARK_PHOTO_OWNER_IDS` |

While `TCG_PILOTS_LIST_ONLY` is off (the default), founders also get every pilot above without being listed. When it
is on, founders get a pilot only if their own owner id is listed, exactly like a seller. See below.

## Turning on `TCG_PILOTS_LIST_ONLY` (Plan 32 step 2)

Production on 19 December: the founder account "Sunny" used "Sell for £X" 58 times in the last 14 days, without being
listed. Turning the switch on removes that unless the account is listed first.

1. Decide which founder accounts should keep each pilot. Plan 32's recommendation: none; test pilots from the test
   seller account. If a pilot is needed for real house stock, add that founder account's owner id to that pilot's list.
2. Make sure the test seller account's owner id is in each list for the pilots being tested.
3. Set `TCG_PILOTS_LIST_ONLY=true` on `drop-rate-api-live` and redeploy (settings are read at start).
4. Check: Founders dashboard → switches that differ from default (`GET /api/v1/founder/settings-drift`) lists it as on.
5. Check from a phone: the test seller account and the founder account see the same scanner.

Undo: set it back to `false` (or delete it) and redeploy. Nothing is stored or deleted by the switch.

Not changed by the switch: scan photos of founder accounts are still kept past 30 days (that rule is in the
database; changing it would delete photos, so it is a separate owner decision), and the internal staff tools
(scan bench, reader speed check, benchmarks).

## Testing in code

- UI tests (`tests/ui`) fake the account with a stubbed `/api/v1/access/me`; they use no real account.
- `tests/test_route_access_manifest.py` signs in a fake ordinary seller and checks it is refused on every internal
  route listed in `tests/fixtures/route_access_manifest.json`.
- `tests/test_pilot_access.py` checks the pilot rule with the switch off and on.
