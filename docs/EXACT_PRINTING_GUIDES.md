# Exact printing guides (One Piece and Dragon Ball Fusion World)

Status: code and tests only. Both switches default OFF. Nothing applied to production.

## What it does

For One Piece and Fusion World, English and Japanese, a library printing takes a Cardmarket
price guide only when CardTrader's catalogue export names the Cardmarket product of that same
printing in that same language. Code: `backend/app/exact_printing_guides.py`, called from the
existing nightly refreshers `one_piece_market.py` and `dragon_ball_market.py`.

A printing is linked only when all of this holds:

- its set name ends in one release code (`[OP-01]`, `【OP-01】`, `[FB01]`) or a two-release
  code (`[OP15-EB04]`), and each code is exactly one CardTrader expansion;
- the card number has exactly one printing of that kind (base, or other version) on our side
  and on CardTrader's side. Two alternate arts of one number are never guessed apart;
- rarity agrees, CardTrader offers the language, every Cardmarket ID exists in Cardmarket's
  file in the singles category, and exactly one of them sits in an expansion of the printing's
  language. Cardmarket sells Japanese releases as separate expansions whose boosters and decks
  are marked "(Non-English)", "(Japanese)" or "(Asia Region Legal)". A Japanese printing never
  takes a product from an English expansion, and the reverse;
- Cardmarket's product name carries the same card number and the card's English name;
- no other library row claims the same Cardmarket product.

Anything else stays blank. Event, promo and stamped versions are never linked.

Where the older rule already holds a quote for the printing: same product, the old quote is
kept and marked confirmed; different product, the printing gets no price.

## Switches

| Switch | Default | Effect |
|---|---|---|
| `TCG_EXACT_PRINTING_GUIDES_ENABLED` | off | The nightly refreshers store these quotes. |
| `TCG_EXACT_PRINTING_PRICE_ENABLED` | off | The one-market-price rule and the coverage receipt count them. |

Stored quotes keep `physical_valuation_eligible = false`, so stock valuation paths are not
changed by either switch. No schema change, no migration.

## Sources

- CardTrader API v2, `/blueprints/export` (authenticated):
  https://www.cardtrader.com/docs/api/full/reference
- Cardmarket product catalogue and price guide files (`downloads.s3.cardmarket.com`), already
  used by the existing refreshers.

The CardTrader export is kept in R2 job state (`exact-printings-<game>`), refreshed after
7 days and used for at most 30. A failed fetch falls back to the stored copy; with neither,
the refresh runs exactly as before.

## Replay on real files, 19 Dec 2026 (nothing written)

Share of printings with a price the price rule would show:

| Line | Printings | Before | After |
|---|---|---|---|
| One Piece English | 4,785 | 57.5% | 73.7% |
| One Piece Japanese | 5,032 | 0.1% | 59.4% |
| Fusion World English | 4,636 | 16.3% | 45.6% |
| Fusion World Japanese | 3,499 | 0.0% | 20.9% |

The new rule and the older quotes named the same product on every printing where both had
one (about 6,900 printings, no disagreement).

## What it cannot reach

- Numbers with several other versions (alternate art plus manga art, reprint versions): needs
  a picture comparison.
- Promotion, event-pack and limited-product sets: the set name carries no release code.
- Japanese Fusion World after FB05: Cardmarket lists no Japanese singles.
