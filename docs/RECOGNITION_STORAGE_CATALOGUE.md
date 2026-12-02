# Scanning cards from the storage-file catalogue (plan 23 WP-S)

Magic, Yu-Gi-Oh! and Lorcana card lists are not in PostgreSQL. They are approved
files in private storage, loaded into a small in-memory index per game
(`r2_first_catalogue.Snapshot`). This note says how a scan uses them.

Scans consult only Magic, Yu-Gi-Oh! and Lorcana
(`recognition_r2_reference.SCAN_SYSTEMS`). Riftbound is left out: its only
source is deferred pending Riot's permission, so there is no Riftbound list.

## Settings

- `TCG_STORAGE_CATALOGUE_SCAN_ENABLED` (default `true`): scans consult the
  storage-file catalogue. `false` makes every scan behave as before plan 23
  WP-S. Independent of browsing.
- `TCG_R2_FIRST_CATALOGUE_ENABLED` must also be `true` (it already is for
  catalogue browsing); without it there is no storage catalogue at all.

## One game list

`backend/app/recognition_games.py` holds the only list (`SYSTEM_BY_GAME`).
Generated from it: the vision JSON schema enum, the Pydantic `game` Literal, the
prompt paragraph "Supported game lines", `GET /api/v1/recognition/status`
(`supported_games`, `manual_entry_games`) and so the scanner page's hand-entry
chooser. To add a game, add one line there. A new game is review-only until
someone adds it to `_EXACT_VALIDATED_GAMES` after that game's own evaluation.

## The lookup is bounded

`r2_first_service.reference_lookup` (used only by
`recognition_r2_reference.r2_reference_candidates`):

- needs one card game; anything else is refused before any read;
- uses only what was printed and read: collector number (with its few exact
  spellings, for example `045/280` → `045`, `45`), set code, exact name;
- returns at most 50 rows in total;
- runs `Snapshot.lookup`, whose statements are pinned to the number or name
  index (`indexed by`): SQLite raises rather than walk the whole list. It never
  counts matches and never uses the text-search column;
- reads only an index already in memory. If the index is cold or broken the
  scan gets no storage candidates, records `STORAGE_CATALOGUE_UNAVAILABLE` and
  carries on with its other evidence.

Order: set code + number; if that finds the printing, stop. Otherwise number
only, then exact name. Cards not yet released are never returned.

## Candidates are review-only

Each printing is scored with `score_candidate` and keeps its hard rejects: wrong
game, different collector number, different language. A confidently read set
code that differs is also a reject, because numbers and names repeat between
sets. A storage-file printing can never be an exact match, in any game.

Finish is not read from a photo. Where one printing exists in several finishes
(Magic foil, non-foil, etched) the result carries `needs_choice: ["finish"]` and
`choices.finish` with that printing's own options and their exact keys. The
scanner shows a "Choose finish" list with nothing selected and cannot add the
card until one is chosen. `edition` and `parallel` are reserved names for the
same mechanism and are not implemented.

## Pictures

Only Magic has an approved picture source (Scryfall, owner decision 28 Nov
2026). At most 8 candidates of one scan are compared, through the same dHash
code as other reference pictures. The result only orders look-alike printings
for the reviewer. Nothing is stored and no fingerprint index is built. If the
picture host fails, the text candidates are still returned.

## Confirming

The scanner confirms the chosen finish through `POST
/api/v1/catalogue-browser/select`, which re-reads the approved file, creates the
catalogue product and its link, and now also a `NEEDS_REVIEW` profile row with
the game's `system_code`. That row is what lets later scans and scan
corrections see the card. It records the game, never an approval.

A seller's profile insert needs migration
`20261201190000_plan23_storage_reference_profile.sql`. Without the profile row
the scan-correction record (`CORRECTED_BY_SEARCH` feedback) is refused, so the
save would fail. Therefore each scan first checks whether that insert rule
exists (`profiles_writable`: one `pg_policies` read, cached 5 minutes, any error
counts as "not yet"). Until it exists the scan offers no storage suggestion and
returns `storage_catalogue_notice` ("not available yet"), which the scanner
shows; the card is added by search or hand entry exactly as before. Once the
migration is applied, suggestions appear within 5 minutes without a redeploy.

## Review and value

"Review only" means the seller reviews: a storage suggestion is never an exact
match and is never preselected. Under £50 the seller's confirmation is enough to
list, except when the scan carries a printing-ambiguity flag
(`STORAGE_REFERENCE_AMBIGUOUS_PRINTING` is one) and seller listing checks are on.
Cards from these games show no collection value: Cardmarket guides are shown on
catalogue browse pages only.
