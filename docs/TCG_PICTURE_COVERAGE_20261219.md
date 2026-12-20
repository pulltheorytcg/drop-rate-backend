# Pictures for Magic, Yu-Gi-Oh!, Lorcana and the blank Pokémon printings (19 Dec 2026)

Three changes, each behind its own switch that defaults to off. No migration. Nothing here
writes a price, a listing, stock or Shopify.

| Switch | What it turns on |
|---|---|
| `TCG_CATALOGUE_PICTURE_COVERAGE_ENABLED` | Picture counts in the daily `CATALOGUE_COVERAGE` receipt |
| `TCG_YUGIOH_PICTURES_AUTO_ENABLED` | The Yu-Gi-Oh! picture copy starts, retries and re-checks by itself |
| `TCG_CARDTRADER_POKEMON_PICTURES_ENABLED` | Daily fill of blank Pokémon pictures from reviewed CardTrader expansions |

## 1. Picture coverage in the receipt

`catalogue_coverage_context.picture_coverage` adds `catalogue.storage_file_pictures` (one row per
published storage-file source) and `catalogue_coverage.pictures_by_line` adds
`summary.pictures_by_line` (one row per line and language, SQL lines included). Both are new
blocks; no earlier block changes, and with the switch off neither exists.

What is counted is what the catalogue view shows:

- Magic: released printings with a valid stored `scryfall_id` (`r2_first_service.picture_rule`,
  the same test as `scryfall_image`).
- Lorcana: released printings whose stored ID builds a Lorcast link (same test as
  `lorcast_image`). The stored record does not say whether Lorcast has the picture: on 19 Dec
  4 of 3,519 (set `cp`) had none at the source, so this line can over-count by those.
- Yu-Gi-Oh!: released printings whose picture we hold in our storage
  (`yugioh_pictures.pictured_printings`, the record `attach_pictures` shows from). A link is
  never counted.
- Football checklist: `NOT_MEASURED` (`ON_DEMAND_COPIES_NOT_COUNTED`); pictures are copied one
  card at a time when a card is opened. Baseball and figures: `NO_PICTURE_SOURCE`.

Cost: a catalogue file is read only if it is already in memory (otherwise `NOT_MEASURED`,
`CATALOGUE_FILE_NOT_IN_MEMORY`), in batches of 20,000 rows off the event loop. Measured on real
Yu-Gi-Oh! data (45,605 rows) 0.10 s; on a Magic-sized file (154,008 rows) 0.27 s. Magic and
Lorcana counts are remembered per catalogue file. A failure leaves that source unmeasured and
never fails the receipt.

## 2. Yu-Gi-Oh! pictures without a manual start

Why coverage depended on a person: the copy ran only after a founder `POST .../yugioh-pictures/copy`;
the five-minute worker restarted only a run that was `RUNNING` or `INTERRUPTED`. A run stopped by
a YGOPRODeck error stayed `STOPPED`, and a finished run was never looked at again, so cards
released later (and pictures that failed) never got a picture.

With the switch on, `resume_if_due` also:

- starts the first run (`FIRST_RUN`);
- retries a stopped run one hour after its last save (`RETRY_AFTER_STOP`); an automatic run that
  keeps being interrupted also waits an hour between tries;
- looks again seven days after a finished run (`WEEKLY_RECHECK`): one card-list request, then
  only the pictures we do not hold.

Unchanged limits: one run at a time (storage lease), at most 8 picture requests a second, one at
a time, 2 MB per picture, 2 GB in total. A run stopped by the 2 GB ceiling is never restarted
automatically. The operator bulk hold pauses automatic starts. YGOPRODeck's rule
(https://ygoprodeck.com/api-guide/) is kept: every picture is downloaded once and served from our
storage; nothing is linked. The status route shows `started_by`, `automatic` and
`automatic_would_start`.

Every one of the 45,605 printings in YGOPRODeck's 19 Dec card list maps to one of 14,735 card
pictures, so a finished copy is 100% of the line (about 1 GB at the measured 65 KB a picture).

## 3. Blank Pokémon pictures from reviewed CardTrader expansions

`cardtrader_pokemon_pictures.py`. CardTrader blueprint pictures are already an accepted reference
source for TCGdex Pokémon (1,446 printings in production use them; mirror policy
`20261030142942_r2_cardtrader_image_filenames.sql`). Terms relied on:
https://static.cardtrader.com/en/pages/terms-of-service and
https://www.cardtrader.com/en/docs/api/full/reference (see `docs/CARDTRADER_MEDIA.md`).

Rule (all must hold): the set is tied to one CardTrader expansion in the reviewed table
`SET_EXPANSIONS` (id, code and name must still match); CardTrader states the blueprint's print
language and it is the printing's language (Japanese: defaults to `jp` and never offers `en`;
English: defaults to `en`); the printed number, and the total where both print it, is the single
candidate on both sides; the names agree (a Japanese name only when it can be checked: a Pokémon
through the PokeAPI table, a basic Energy, or a name our source already holds in English); the
picture address is CardTrader's own path for that blueprint and downloads. Blank rows only, with
provenance, a `tcg.reference_sync_runs` receipt (`cardtrader_pokemon_pictures`), once per 24 hours,
about 25 requests. No offer or price is read.

Replay on 19 Dec against production rows (read only) and the live exports, nothing written:

| | Blank today | Would fill | Left blank |
|---|---|---|---|
| Japanese | 894 | 178 | 716 |
| English | 389 | 149 | 240 |

All 327 matched pictures were downloaded once in the replay and are images.

What stays blank and why:

- 600 Japanese vintage (PMCG1-6 277, neo1-4 323): CardTrader and TCGplayer print no card number for
  them; neo names in our library are machine translations. Needs a source that carries the
  Japanese number or name.
- 159 English Pokémon TCG Pocket (B2a, P-A, B1a): digital cards, no physical printing.
- 81 with the exact number but a Japanese trainer or gym-leader name that cannot be checked by
  machine (VS1 36, SV11B/W 15, PCG9 12, SV-P 8, PCG3 6, SM1p 2, E1 2). A person's decision:
  accept "unique number inside a Japanese expansion" without the name check (the TCGCSV fill
  already works that way), or keep them blank.
- The rest: number collisions (16 Scarlet & Violet Energy foils), totals that differ between the
  sources (7 in SM7a), energy cards without a source number, sets CardTrader files elsewhere.

`JAPANESE_CARDTRADER_EXPANSIONS` (`cardtrader_bulk_guides.py`) stays empty. Its rule needs the
expansion's name to say "JP" or "Japanese"; 4 of CardTrader's 866 Pokémon expansions do, one of
them a set of ours with blanks (M6a), and replayed through that path it fills none of the 12.
CardTrader marks Japanese sets by the blueprint's print language instead, which the new module
reads.

## 4. Second pass, 20 Dec 2026: sharper pictures and 116 more blank Pokémon printings

Owner, 20 Dec: pictures look pixelated, and products show without a picture ("find the pictures").

### Picture size (plain fix, no switch, plus one switch for stored rows)

CardTrader's export gives each blueprint `image_url` = a 180-pixel `preview_` thumbnail and `image.url`
= the full upload in the same blueprint folder. Every CardTrader Pokémon picture we store (1,475 rows on
20 Dec, `cardtrader.com/.../preview_...`) is the thumbnail; this is one cause of the blurred cards.

- New fills (`cardtrader_pokemon_pictures.run`, `cardtrader_reference_artwork`) now try the full upload of
  the same blueprint first and fall back to the thumbnail when it does not download or is under the
  200-pixel display minimum (some vintage scans are 180 pixels at the source). Evidence records
  `picture_size` and the thumbnail address.
- `TCG_CARDTRADER_PICTURE_FULL_SIZE_ENABLED` (default off): the daily pass swaps stored thumbnails for the
  full upload of the same blueprint, 300 rows a day, resuming from the last receipt's cursor
  (`tcg.reference_sync_runs`, source `cardtrader_picture_full_size`); guarded on the stored thumbnail still
  being there; the old address and digest are kept in `evidence.image_reference`. Dry run:
  `upgrade_preview_pictures(pool, actor)` (default) reports and writes nothing.
- Dry run on 20 Dec against 150 random stored thumbnails (read only, real downloads): 150 of 150 full
  uploads usable, shortest side 313 to 870 pixels (median 570) instead of 180.

### Second-pass rules (`TCG_CARDTRADER_POKEMON_PICTURES_V2_ENABLED`, default off)

| Rule | Where | Why it is still the exact printing |
|---|---|---|
| Verified numbering | Japanese trainer cards whose name cannot be checked by machine | Same reviewed expansion, same print language, the number (and total) is the single candidate on both sides, and the expansion's numbering is proven by the cards we can check: at least 8 compared, at most 5% disagreeing |
| Reviewed Japanese-only expansion | VS1, E1, PCG3, PCG9, SM4S | CardTrader states no print language there; the sets were printed only in Japanese; refused as soon as any blueprint in the expansion offers English. Five sample pictures viewed: Japanese text |
| Total not compared | SM7a (cards print /060, our source says /50), M6a (RGB Mew prints B/RGB) | The number alone is the single candidate on both sides and the name must still agree (M6a R: "Mew ex" against our "ミュウ" stays blank) |
| Shared expansion by printed total | 2004 EX trainer kit halves (tk-ex-latia, tk-ex-latio) | CardTrader files the x/10 EX kit inside the XY kit expansions; each of our sets takes only its own total (x/10 or x/30) |

Also: "Technical Machine" and CardTrader's "TM" are compared as the same name.

Replay on 20 Dec (production rows read only, live CardTrader exports, nothing written): switch off 0
matched (same as the 18:59 UTC production receipt); switch on 116 matched, every picture downloaded
(88 full size, 28 only 180-pixel thumbnails at the source).

| Set | Blank | Filled | Rule |
|---|---|---|---|
| VS1 | 43 | 40 | verified numbering 36, Japanese-only 40 (3 secret energies are not at CardTrader) |
| PCG9 | 12 | 12 | verified numbering (our names for these delta cards are machine transliterations) |
| SV11W / SV11B / SV-P | 8 / 7 / 8 | 8 / 7 / 8 | verified numbering (163 compared, 0 disagree each) |
| SM7a | 7 | 7 | total not compared |
| PCG3 / E1 / SM4S | 6 / 3 / 1 | 6 / 3 / 1 | Japanese-only (+ verified numbering) |
| SM1p / M6a | 2 / 4 | 2 / 2 | verified numbering / total not compared |
| tk-ex-latia / tk-ex-latio | 10 / 10 | 10 / 10 | shared expansion by printed total |

Left blank after this (Pokémon English 61, Japanese 620): PMCG1-6 277 and neo1-4 323 (no number at any
reachable source; neo names in our library are machine translations); VS1 3 and MC/MF basic energies 13 (not listed
by CardTrader); SM5p 1, SM12a 1, M6a 2 (name conflicts); English sve 16 and pop6 1 (holo pairs under one
number), stamped-promo pairs (smp 6, bwp 1, hgssp 1, mep 3, miscp 1), mfb 10, 30th-c 7, cel25cc 4,
xya 6, tk-xy-latia 1, tk-xy-p 1, det1 1, xy8 1, exu 1 (our number is stored URL-encoded as "%3F/28").
The 159 English TCG Pocket rows (B2a, P-A, B1a) are digital cards with no physical printing.
