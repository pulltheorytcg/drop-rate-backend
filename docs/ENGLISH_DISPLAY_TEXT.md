# English text for Japanese cards (19 December 2026)

Owner decision, 19 Dec 2026: "When I've got Japanese cards on there, the data shows up in Japanese
as well. Even though it's a Japanese card, it should still be written in English."

Code: `backend/app/english_display.py`. Migration: `20261219130000_reference_english_display.sql`
(not applied). Switches, both default off: `TCG_ENGLISH_DISPLAY_FILL_ENABLED` (daily job fills the
side tables) and `TCG_ENGLISH_DISPLAY_ENABLED` (API answers show the English words).
Tests: `tests/test_english_display.py`, `tests/english_display_postgres.py` (workflow
`english-display.yml`).

## The rule in one line

Displayed words only. A Japanese printing stays its own row with its own id, number, language,
picture and price; its Japanese text stays stored and searchable; English words are added beside
it only from an exact source. No model translation, no romanising, no guessing: where no exact
English value exists the original text is shown and the card is counted as missing.

## Measured before (production, read only, 19 Dec 2026)

| Line | Printings | Name in Japanese script | Set name in Japanese script | Rarity in Japanese script |
|---|---|---|---|---|
| Pokémon Japanese (TCGdex) | 13,361 | 12,952 | 13,185 | 0 |
| One Piece Japanese (Punk Records + Bandai Official) | 5,032 | 5,014 | 5,030 | 22 ("SPカード") |
| Dragon Ball Fusion World Japanese | 3,499 | 3,499 | 2,973 | 0 |

No English value was stored anywhere for these rows (no column, nothing in `evidence`). Naruto rows
(language `Unknown`), sealed products (3,995), the 14 Chinese One Piece DON!! rows and the 5 Korean
Pokémon catalogue rows carry no Japanese, Chinese or Korean script. There are no Korean or Chinese
rows with native script in the library. Catalogue rows: 16 cards with Japanese script (10 One
Piece, 6 Pokémon); comics and manga rows have none.

Already done before this change: Shopify, eBay and Whatnot listing text (`listing_names.py`,
15 Dec) and the Shopify card pages (`card_pages.py`, 13-14 Dec) read in English and still state
"Japanese". The app itself (catalogue, library, collection) did not.

## Where each English value comes from

See the module docstring for the exact order. In short:

* One Piece / Fusion World names: the English library record with the same printing id, else the
  English records with the same collector number when they all agree.
* Pokémon names: PokeAPI species table (as listings already use), basic Energy table, then the
  English name CardTrader publishes for that Japanese printing, by exact collector number inside a
  reviewed Japanese expansion that passes a cross-check against the names we can read ourselves.
* Set names: the English library set with the same printed code (Bandai games); the reviewed
  table `card_pages.JP_POKEMON_SET_NAMES`, else the reviewed CardTrader Japanese expansion name.
* Rarity: fixed table (`SPカード` -> `SP Card`).

CardTrader terms relied on: https://static.cardtrader.com/en/pages/terms-of-service (API use to
handle inventory on CardTrader or other marketplaces; see `docs/CARDTRADER_MEDIA.md`). Names only:
no price, offer or picture is read. About 104 product-export requests on the first pass (one per
reviewed set, 1.1 s apart), then only for sets with new or 30-day-old rows.

## Replay on 19 Dec data (nothing written)

* One Piece Japanese names: 4,987 of 5,032 (99.1%): 18 already Latin, 4,505 same printing id, 464
  English twin by number; 45 have no English printing in the library.
* Fusion World Japanese names: 3,478 of 3,499 (99.4%), all by English twin; 7 numbers whose English
  records disagree, 14 with no English printing.
* One Piece and Fusion World set names: every set resolves (by code, or Bandai product words).
* Pokémon Japanese names: the species table alone names 8,682 (65.0%, SQL replica of the parser).
  CardTrader publishes exactly one English name for the exact number of 12,534 printings (93.8%)
  across the 104 reviewed sets that hold cards. On three sets compared name by name (E1, SM7b, SV9:
  160 names we can read ourselves) CardTrader agreed on 159 and was more specific on 1 ("Xerneas ◇
  Prism Star"); none conflicted. The per-set cross-check and the two "one name each way" rules
  could not be replayed on all 13,361 rows here (the full name list was not exported), so the
  production figure will be at or a little under 93.8% plus the species names in the ten
  unnumbered sets.
* Pokémon Japanese set names: 12,581 of 13,361 printings (94.2%) sit in a set with a reviewed
  English name.

## What stays in Japanese, and why

* Pokémon PMCG1-6 and neo1-4 (780 printings, 1996-2001): the cards have no collector number at the
  source, and the stored "Japanese" names of several early sets are machine translations at the
  provider ("金星" for Venusaur). Species names that are real still resolve; the rest needs a
  reviewed checklist per set. Their ten set names are also not in a reviewed table.
* Pokémon numbers CardTrader lists under two names (14), names not distinct inside a set (for
  example three "Fairy Charm" cards), letter-numbered Energy with no table entry.
* One Piece: 45 Japan-only printings; Fusion World: 21.

## Not wired yet

* Search by the English name of a Japanese printing (search still matches the stored text only).
* Scanner result tiles, card detail pages outside the catalogue browser, the mobile app's own
  screens, and R2-first catalogues (Magic, Yu-Gi-Oh!, Lorcana) are not changed here.
* Listing text keeps its own rule (`listing_names.py`); it does not yet read the new tables, so a
  Japanese Pokémon trainer card on a listing still keeps its Japanese name.

## Release order

1. Deploy code (both switches off: nothing changes).
2. Apply the migration (adds two tables; no existing row changes).
3. `TCG_ENGLISH_DISPLAY_FILL_ENABLED=true`: the daily pass fills the tables and writes a receipt
   (`tcg.reference_sync_runs`, source `english_display_text`) with counts per line and per
   expansion. Review the receipt.
4. `TCG_ENGLISH_DISPLAY_ENABLED=true`: the catalogue browser, the library and the collection show
   the English words. Off again restores the stored text at once.
