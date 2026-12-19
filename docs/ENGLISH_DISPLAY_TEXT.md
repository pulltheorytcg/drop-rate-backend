# English text for Japanese cards (19 December 2026)

Owner decision, 19 Dec 2026: "When I've got Japanese cards on there, the data shows up in Japanese
as well. Even though it's a Japanese card, it should still be written in English."

Code: `backend/app/english_display.py`. Migration: `20261219190000_reference_english_display.sql`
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

## 100% English (owner decision 19 Dec 2026, second change)

"About 99% of Japanese One Piece and Fusion World cards will show English names. That should be 100%.
That's just a translation job, is it not?" The owner approved translation where no exact source exists.
After the exact sources below, three fallback tiers now run, Japanese printings only, each stored with
its own `name_basis` so it is always told apart from an exact name, and an exact source always replaces
it when one appears (a set whose stored names are fallbacks is asked of CardTrader again every pass):

1. `REVIEWED_TRANSLATION`: `backend/data/english_display_translations.json` (676 printings, 10 vintage
   sets; printing id, original text, English text, derivation, reviewed date 2026-12-19). A row applies
   only while the library still holds its original text. Every original was checked against production
   on 19 Dec (md5 of id=name per provider and game: all 4 groups identical). Built by hand from, in order:
   the one English name the library gives the same character elsewhere (One Piece 45, Fusion World 21);
   CardTrader's English card list for the same Japanese vintage expansion (all 593 vintage rows matched
   a name CardTrader lists there; the stored vintage "Japanese" text is a machine translation of the
   English name, e.g. 奇妙な = Oddish, 染色 = Typhlosion, 猟犬 = Houndoom/Houndour by rarity); a faithful
   translation in the official English style (17 modern Pokémon rows such as スイレン = Lana, カイ = Irida,
   and One Piece P-134 食い逃げ常習犯 = "Habitual Dine-and-Dasher", a Japan-only card). A reviewed
   CardTrader expansion name is also used for a set name when that expansion's cross-check could not run.
2. `LIBRARY_SAME_JAPANESE_NAME`: the one English name exact sources gave the same Japanese text in
   another printing of the same game (a reprint).
3. `UNIDENTIFIED_SET_AND_NUMBER`: English set name and printed number ("Battle Partners 094/100"); listed
   in the receipt (`unidentified`). Also what a trainer card shows on a day CardTrader cannot be read and
   nothing was stored before; the next pass that reads CardTrader replaces it.

Projected coverage (read-only replay 19 Dec): One Piece JP 5,032/5,032 (exact 4,987, reviewed 45);
Fusion World JP 3,499/3,499 (exact 3,478, reviewed 21); Pokémon JP 13,361/13,361 (vintage 780: exact
species/energy 228, reviewed 552 of which 84 correct a stored Latin fragment such as "d" = Unown D;
modern 12,581: exact by species table and CardTrader number, reviewed 17, plus any same-text or
set-and-number rows the daily receipt lists). Set names: every Japanese set (the 10 vintage sets from
the table). Rarity: the only Japanese rarity text ("SPカード") is in the fixed table.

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

## What stayed in Japanese before the fallback tiers (now covered by them)

* Pokémon PMCG1-6 and neo1-4 (780 printings, 1996-2001): the cards have no collector number at the
  source, and the stored "Japanese" names of several early sets are machine translations at the
  provider ("金星" for Venusaur). Species names that are real still resolve; the rest needs a
  reviewed checklist per set. Their ten set names are also not in a reviewed table.
* Pokémon numbers CardTrader lists under two names (14), names not distinct inside a set (for
  example three "Fairy Charm" cards), letter-numbered Energy with no table entry.
* One Piece: 45 Japan-only printings; Fusion World: 21.

## Search by the English name (19 Dec 2026)

"Typing an English name like Charizard won't find the Japanese card yet ... It should still come up."
With `TCG_ENGLISH_DISPLAY_ENABLED` on, every search a collector or seller uses also returns the Japanese
printings whose stored English display name matches; the Japanese text is still searched exactly as
before, and with the switch off or the tables missing every query is byte-for-byte today's:

* catalogue browser (`english_display.search_keys` -> `product_query(english_keys=...)`): the same
  all-terms test on the English words, at least one term in the English name; the matching entry keys
  join the text predicate and rank with exact names (exact number, exact name, then the rest). The
  published R2 index cannot see English words, so a query carrying English matches no longer has the
  shape its shortcut recognises and runs as the bounded live SQL (plan 17); a search with no English
  match keeps today's query and the index shortcut. Publication parity checks the unchanged query.
* library (`/api/v1/reference-library/cards`), scanner correction search (`/api/v1/owner/catalogue-search`
  with `include_reference`), seller catalogue search, collection (`/api/v1/owner/inventory`,
  `/api/v1/inventory`), channels, and the mobile app's search (`/api/v1/catalogue/search`,
  `/api/v1/owner/catalogue-search`): `catalogue_search_ids` (a catalogue card through its one verified
  library printing) or `reference_match_sql` (a library printing).
* Index: migration `20261219233000_reference_display_text_search.sql` (not applied) adds `pg_trgm` in
  the `extensions` schema (production does not have it yet: owner approval needed) and a GIN trigram
  index on `name_en`. Local PostgreSQL 16, 72,000 library rows and 22,000 display rows: a selective
  name ("Garchomp") uses the trigram index and the library primary key; a very common one
  (1,466 matches) scans the 22,000 display rows, 55-65 ms end to end; the library search 12 ms.

## Remaining screens (19 Dec 2026)

Same overlay (English shown, `original_*` kept, language still Japanese; ids, numbers, pictures and
prices untouched; switch off gives the same answer): scanner result tiles (`recognition._run_payload`,
`overlay_snapshots` on each candidate's displayed card, applied after every decision read the stored
text; the stored recognition evidence is not rewritten), the scanner's early sheet and "mine isn't
here" versions (`free_first.early_card`, `all_versions`), seller and mobile search results
(`/api/v1/owner/catalogue-search`, `/api/v1/catalogue/search`), and the inventory list
(`/api/v1/inventory`; `/api/v1/owner/inventory` already had it). The mobile app (`mobile/src`) shows
these endpoints' `name`/`set_name` fields, so it needs no change of its own.
File-stored catalogues: every active publication is English (lorcast, mtgjson, ygoprodeck,
cardcollectorcapital(+heritage), sportscardchecklist; figures "Not applicable"); the downloaded
YGOPRODeck and Lorcast sources hold no Japanese script in card or set names. Nothing to change there.

## Listings (19 Dec 2026)

`listing_names.english_names` gains a third tier: the English display words of the row's verified
library printing, attached as `library["display"]` by `english_display.attach_listing_text` when the
display switch is on (Shopify publish and preview in `shopify_pipeline.py`, eBay listing plan in
`ebay_sales.py`, linked-draft reconciliation). Exact listing rules still come first; a display row
counts only while it was read from the library's current text; a bare `UNIDENTIFIED_SET_AND_NUMBER`
label never becomes a title (the stored name is kept). A Japanese Pokémon trainer card now reads e.g.
"Iris's Fighting Spirit 094/100 ... Japanese"; the language marker is unchanged. Whatnot sells the
Shopify product, so it follows Shopify. Nothing is published or synced by this change: a listing or
card page already live keeps its current text until it is next created, relisted or deliberately
re-synced (the linked-draft reconciliation and Shopify card pages are run by a person).

## Not wired yet

* Admin-only identity review pages (`identity_review.py`) still show the stored text.

## Release order

1. Deploy code (both switches off: nothing changes).
2. Apply the migration (adds two tables; no existing row changes).
3. `TCG_ENGLISH_DISPLAY_FILL_ENABLED=true`: the daily pass fills the tables and writes a receipt
   (`tcg.reference_sync_runs`, source `english_display_text`) with counts per line and per
   expansion. Review the receipt.
4. `TCG_ENGLISH_DISPLAY_ENABLED=true`: the catalogue browser, the library and the collection show
   the English words. Off again restores the stored text at once.
