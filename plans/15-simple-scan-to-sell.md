# 15 – Scan a card, add it, sell it in one tap

**Status:** In progress · **Branch:** `task/15-simple-scan-to-sell` · **Size:** L

## Goal
A seller (or the founder) scans a card, checks the match, and taps **Add and sell**. The card goes live on Shopify and eBay follows automatically through Shopify Marketplace Connect. Every card in the collection shows one clear status and one **Sell** / **Stop** button.

## Why
- 28 Nov 2026 the owner could not find how to list a card: selling sits in a folded section inside an item popup, behind a four-step form, a founder review and two server flags.
- The database only lets a platform administrator publish (`20261010153600`), so a seller's button always fails.
- Sellers cannot record where a card is or who posts it, and only the founder can confirm a scanned card's exact printing (own stock only).

## Owner decisions
- 28 Nov: "It should be super simple to scan a card, add it to inventory, click a button to sell it on shopify/ebay."
- 28 Nov: "the database shouldn't only let admins publish, the database should automatically track seller inventories, when its sold, how much for and where, and fund allocations too." (Sale, fee, commission and ledger tracking already exist per Inventory ID and owner; payout timing is plan 06.)
- Decision 10: no founder approval before listing.
- Approved 28 Nov: cards that are unclear or worth **£50 or more** wait for a human identity check (CLAUDE.md §9).
- eBay route: Marketplace Connect auto-lists new Shopify products; the app's own eBay listing is off.

## Steps
Each step ends with a checkpoint to the owner before the next one starts.

| # | Step | Done means | Status |
|---|---|---|---|
| 1 | Sellers may publish their own approved cards (database) | Migration `20261128210000_seller_publication_owner_actor.sql`; real-database test proves own item yes, other seller no, no/spoofed/inactive user no, admin still yes; PR green; owner says yes; applied through the migration gate | PR #1154 all checks green; waiting on owner to merge and apply |
| 2 | Simple screens | Scan result shows condition, language, price (prefilled from market value) and **Add and sell** / **Add to collection only**; collection rows show status + **Sell** / **Stop**; plain-language reason when a card cannot sell; works for the founder end to end | Built on branch: `POST /owner/inventory/{id}/sell` and `/stop-selling` (`quick_sell.py`), scan form (price, who posts, founder location, two buttons), Sell/Stop on rows and tiles (`owner-quick-sell.js`). Not yet seen running in a browser |
| 3 | Who posts the card | Seller records "I'll post it" or "send to Drop Rate"; the card has a valid location/custodian so a sale can be recorded; shipping rules respected | Built: "I'll post it" creates the seller's own `SELLER-DISPATCH` location and, if missing, a default RAW_CARD/GRADED_CARD shipping profile copied from Drop Rate's approved packaging standard; "Drop Rate" waits in the check queue and "Arrived and correct" records an owner-scoped `DROP-RATE-HELD` location. Sale trigger (`validate_optional_consignment_cost`) accepts these (identity confirmed + location). Label buying / who prints postage stays plan 05 |
| 4 | Seller card check | A seller-confirmed scan counts as confirmed for cards under £50 when recognition is exact; unclear or £50+ cards show "Checking version" and wait for a human; tests for both | Built: rule in `quick_sell.identity_decision`; founder queue `GET /api/v1/seller-checks`, `POST /{id}/confirm`, `POST /{id}/reject` (platform admin only, `seller_checks.py`) and a "Seller cards to check" panel on the founder's Collection page |
| 5 | Switch on | Owner yes to `TCG_SHOPIFY_SELLER_SYNC_ENABLED` and `TCG_SHOPIFY_PUBLISH_ENABLED`; one real card listed and withdrawn as a live check | Not started |

## Rules kept
- Item must be APPROVED + FOR_SALE at the expected version to publish; every link change is audited.
- Raw cards must be Near Mint to publish today; cards £50+ need first-party front/back photos.
- No bulk publishing; nothing goes live without the owner's yes on migrations and flags.

## Still open before merge
- See the new screens running against a real app (local server or test deploy) with the founder account and one seller account.
- Full CI on the PR.
- Owner yes to merge, apply both migrations, and switch on `TCG_SHOPIFY_SELLER_SYNC_ENABLED` / `TCG_SHOPIFY_PUBLISH_ENABLED`; then one real card listed and stopped as a live check.

## Log
- 28 Nov 2026 – Flow mapped, design mocked up and approved. Step 1 built (PR #1154). The real-database test caught that a missing signed-in user passed the new rule (NULL, not false); fixed before merge. Live rules were never affected.
