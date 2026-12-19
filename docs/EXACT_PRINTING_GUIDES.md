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

## Japanese Pokémon (`pokemon_japanese_exact.py`, switch `TCG_EXACT_ID_QUOTES_POKEMON_JP`, default off)

The same idea for Japanese Pokémon printings. One switch stores the guides (from the existing
`refresh_pokemon_catalogue_prices` pass, when CardTrader is configured) and lets the one market
price (`market_price.pokemon_exact_guide`, same finish rule as English) and the coverage receipt
(`library_coverage.EXACT_ID_SQL`, `$4`) count them. Off: no call, no write, no count.

A printing is linked only when: its TCGdex set code is the code of exactly one CardTrader
Pokémon expansion (game 5) whose singles state no print language but Japanese; our id is
`<set>-<number>` and our card number "<number>/<printed total>"; one printing of that number on
each side, same printed total (a mirror or other parallel of the number makes two, so neither
links); one Cardmarket ID; that product is a Pokémon single in today's Cardmarket file, its name
equals CardTrader's, and its expansion is one Cardmarket marks Japanese (every sealed product
says "JP"/"Japanese") with no product stored for an English printing; no other printing holds
the product; TCGdex, where it names a product for the printing, names the same one. Guides go to
`tcg.reference_catalogue_prices` (`CARDMARKET_CATALOGUE`, basis
`CARDTRADER_JAPANESE_NUMBER_TOTAL_SINGLETON_CARDMARKET_ID`, `reference_language` Japanese,
`physical_valuation_eligible=false`), replacing only a lapsed or empty row or one of its own.

TCGdex is not used as evidence of an expansion's language: on 19 Dec 2026 TCGdex named Simplified
Chinese products (Cardmarket expansion 6603, "30th Celebration Simplified Chinese") for all 173
priced Japanese 30th Celebration (M6a) printings; CardTrader names the Japanese expansion 6602.

### Replay, 19 Dec 2026 (live library rows, CardTrader exports, Cardmarket files; nothing written)

Japanese Pokémon: 13,361 printings, 9,821 priced (73.5%). Linked 453: Black Bolt (SV11B) 174,
White Flare (SV11W) 174, Forbidden Light (SM6) 105 (all 105 equal TCGdex's product, already
priced). New prices: up to 348 printings, 73.5% to about 76.1%.

Not linked (count): set_not_tied 3,211; cardmarket_expansion_not_japanese 9,057 (Cardmarket marks
only 5 Pokémon expansions JP); no_cardtrader_printing 282; blueprint_not_japanese 80;
printed_total_differs 80; printing_id_not_understood 24; cardmarket_name_differs 9;
cardmarket_ids_not_one 3; several_cardtrader_printings 1; tcgdex_names_another_product 161 (M6a).

Owner decision open: accepting "CardTrader states Japanese only and no English printing holds a
product of the expansion" as language evidence would add 398 more (Mega Brave 85, Inferno X 113,
Nihil Zero 114, SVK 44, SVLN 21, SVLS 20, WCS23 1), none held by another printing.
