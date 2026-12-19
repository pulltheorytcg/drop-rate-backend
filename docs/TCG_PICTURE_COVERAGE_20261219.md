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
