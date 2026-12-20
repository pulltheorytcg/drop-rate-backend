# Football checklist: parallel linking, line names, non-UK line hides (20 Dec 2026)

Owner, 20 Dec 2026: "fix duplicates and hide non-UK product". Three changes, each behind its own
switch, all default **off**. With every switch off the publication is exactly what it was.

| Switch | What it does |
|---|---|
| `TCG_FOOTBALL_CHECKLIST_PARALLEL_LINKING_ENABLED` | Parallel and duplicate subset pages are published as a parallel / alias of their parent card, not as extra rows (`football_parallel_links.py`). Sweep and price job read the same linked view. |
| `TCG_FOOTBALL_CHECKLIST_LINE_HIDES_ENABLED` | Lines with an active row in `tcg_private.football_line_hides` are left out of the publication, the listing sweep and the price job; the coverage receipt counts them as out of scope (`football_line_hides.py`, migration `20261220130000`). |
| `TCG_FOOTBALL_CHECKLIST_HELD_SEASONS_REENTRY_ENABLED` | Lets seasons held `OVER_BUDGET` (2022, 2021-22, 2021, 2020-21) come back in when space frees up. Off (default): they stay held, whatever the two switches above free. The owner has not decided on older seasons. |
| `TCG_FOOTBALL_SWEEP_LINE_ALIASES_ENABLED` | The sweep's LINE check accepts the line's words in any order with a small alias table, and the search query and line check use corrected line names (`football_listing_sweep.py`). |

## 1. Duplicate rows (parallel linking)

**Cause.** 130,378 published rows hold about 61,939 distinct (number, player) pairs per line. The
older rule (`classify_line`) links a parallel page only when its cards equal the parent's
exactly. Most pages missed because: the site writes the player differently on the two pages
("Lamine Yamal Future Stars" on the base page, "Lamine Yamal" on the parallel page); it writes a
letter it cannot encode as `?` on some pages ("Martin ?degaard"); Donruss colour pages span the
base and Rated Rookies (#1-250 = Base #1-200 + Rated Rookies #201-250); Panini parallel names
(Checkerboard, Peacock, Optic, Fireworks...) were not in the colour list; Topps Finest names every
insert "<Insert> Refractor" and its 1/1 "<Insert> SuperFractor"; and the site lists many
subsets twice ("Autograph" / "Chrome Autographs", "Hero Variation" / "Hero Variations").

**Rule** (`plan_parallel_links`, fail closed: unsure = stays rows):
* Cards compare by card number + player, where a whole-word prefix name, or a `?` spelling
  matching exactly one other spelling on that number, counts as the same player.
* Duplicate: two non-base pages with exactly the same cards and per-card print runs, and names
  that are the same words once plurals and the line's own name words are set aside. The lower set
  id survives; the other is recorded as an `ALIAS` entry.
* Parallel: at least three quarters of the page's cards are on one parent page (base, or an insert
  whose name words are all in the page's name, the parent's own name saying no colour), the extra
  name says a colour/finish or every card is serial numbered, and it has no autograph /
  memorabilia / variation word. Deepest parent wins; a tie stays rows. Cards the parent does not
  have stay rows. One entry per print run (Panini auto parallels number per player).
* Split: a pure colour page whose cards are on the base plus exactly one real insert is attached
  to both, each with the numbers it covers.
* A page that already had parallels (older rule) is linked only whole; its parallels move with it
  ("Refractor Violet" + "Prism" becomes base + "Refractor Violet Prism", merged into the base's
  existing "Violet Prism Refractor" entry when the words and print run are the same).

**Identity.** Surviving rows keep their checklist id and identical record content (test). An
absorbed id resolves with `absorbed_cards(lines)` to parent card id + parallel + print run (or the
survivor card for an alias). Nothing is deleted from staging: after a successful publish with the
switch on, each changed staged line gets the new entries **added** to its `parallels` list
(`stored_line`; every subset page, card and picture address stays), so the signed-in parallels
list (`football_checklist_parallels`) offers them. With the switch off those entries are ignored
everywhere (`view_line`), and aliases are never offered as a parallel.

References keyed by checklist id: `tcg.football_listing_observations` is never rewritten; the
price job maps observations on absorbed ids at read time (`football_prices.remap_observations`):
parent card + parallel + print run; a listing that already named a parallel on such a card is
mapped through the moved parallel's new name or left out. `tcg.football_listing_prices` gets new
rows under the parent printing; old rows on absorbed ids expire in 3 days (no delete).
`tcg.r2_first_catalogue_links`, `catalogue_product_profiles` and `reference_image_mirrors` have
0 football rows (checked 20 Dec), so no seller reference points at an absorbed key today.
A key (`x:...`) of an absorbed row no longer resolves in the new publication; it can be resolved
from staging by checklist id (`absorbed_cards`) but no user-facing route does that yet.

**Replay on the real staged data (read only, 20 Dec 2026).** Compact SQL export of card keys per
subset (same canonical-player rule), replayed through this code:
59 lines (2026-27, 2026, 2025, 2024-25, 2024, 2023 in full; 2025-26 Donruss Road to World Cup and
Prizm FIFA): **63,009 rows -> 38,941** (-24,068): 375 parallel pages linked (23,964 rows), 5
duplicate pages collapsed (104 rows), 9,692 rows kept that still repeat another page (unsure).
Not replayed: the other 16 lines of 2025-26, all of 2023-24 and 2022-23, and the held seasons;
the founder dry run below computes every line in production.

| Season | Line | Before | After | Parallel pages | Rows linked | Dup pages | Dup rows | Kept unsure |
|---|---|---|---|---|---|---|---|---|
| 2024-25 | topps-chrome-uefa-club-competitions | 6111 | 1317 | 36 | 4690 | 5 | 104 | 467 |
| 2025-26 | donruss-road-to-world-cup | 6138 | 2066 | 28 | 4072 | 0 | 0 | 1423 |
| 2026 | panini-fifa-prizm-world-cup | 5387 | 3058 | 60 | 2329 | 0 | 0 | 1502 |
| 2024-25 | panini-select-fifa | 3029 | 701 | 21 | 2328 | 0 | 0 | 63 |
| 2024-25 | panini-select-premier-league | 2633 | 824 | 29 | 1809 | 0 | 0 | 203 |
| 2024-25 | panini-select-la-liga | 2071 | 697 | 10 | 1374 | 0 | 0 | 50 |
| 2024-25 | panini-select-serie-a | 2063 | 693 | 18 | 1370 | 0 | 0 | 39 |
| 2025-26 | panini-prizm-fifa | 2406 | 1194 | 31 | 1212 | 0 | 0 | 348 |
| 2026 | panini-world-cup-stickers | 1960 | 1000 | 1 | 960 | 0 | 0 | 0 |
| 2025 | topps-chrome-sapphire-mls | 958 | 358 | 3 | 600 | 0 | 0 | 0 |
| 2024-25 | panini-impeccable-premier-league | 1594 | 996 | 21 | 598 | 0 | 0 | 26 |
| 2024-25 | panini-prizm-premier-league | 1319 | 883 | 12 | 436 | 0 | 0 | 190 |
| 2025 | panini-prizm-fifa-club-world-cup | 1193 | 801 | 16 | 392 | 0 | 0 | 261 |
| 2024-25 | panini-obsidian | 1008 | 640 | 21 | 368 | 0 | 0 | 21 |
| 2026 | donruss-nwsl | 1536 | 1236 | 15 | 300 | 0 | 0 | 552 |

What stays (unsure, by design): auto pages whose card lists differ from their parent by more than
a quarter (Panini Prizm auto parallels list other players than the base auto page), sibling colour
pages with no unnumbered parent ("Lazer Autograph Black/Gold/...", "Idols Bronze/Silver/Gold",
"Printing Plates Cyan/Black/..."), pages with a non-colour name ("Hero Variation", "Genesis",
"Mania", "Zodiac", "Top Hat Tycoon"), pages that differ by one checklist error, and pages that
already had parallels but are only partly on their parent.

## 2. Line names in the sweep (`TCG_FOOTBALL_SWEEP_LINE_ALIASES_ENABLED`)

* LINE check only: every significant word of the line in any order (plural-insensitive). Alias
  table: "fifa" may be left out (Panini's licence word: "Panini Prizm World Cup" is "Panini FIFA
  Prizm World Cup"); "panini" may be left out when the line names a Panini trademark (Prizm,
  Select, Mosaic, Donruss, Obsidian, Optic). A word is dropped only while two required words remain.
* Refused: a title that writes all required words of another line of the season that this line
  does not contain (`SISTER_LINE`), and a product-family word the line does not have ("Chrome",
  "Monopoly", "Sapphire"... `OTHER_PRODUCT_FAMILY`). Card number, player, parallel, print run,
  season, sticker and lot rules are unchanged.
* Corrected names (slug stays the key, ids unchanged), used for the search query and the line check:
  `topps-finest-uefa-club-competions` -> Topps Finest UEFA Club Competitions;
  `topps-chrome-uefa-womens-champioship-league` and `...-championship-league` -> Topps Chrome UEFA
  Womens Champions League; `donruss-elite-premeir-league` -> Donruss Elite Premier League;
  `panini-prizm-premeir-league`, `panini-prizm-preimer-league` -> Panini Prizm Premier League;
  `topps-match-attack-101-road-to-uefa-nations-league-finals` -> Topps Match Attax 101 ...;
  and a season left inside the source name is dropped (`donruss-elite-fifa` product line is
  "2022--23 Donruss Elite FIFA").
* Not changed: stickers, albums and packs stay refused.

## 3. Non-UK line hides

Approved: MLS, K League, NWSL, Copa America / CONMEBOL, Panini Instant (explicit name rules in
`category_for`, tested; not approved and never matched: women's Champions League, Women's World
Cup, single-club sets, stickers, Match Attax / Adrenalyn, older seasons). Dry run against the real
staged data (20 Dec): 20 lines, 12,049 rows in published seasons — MLS 10 lines 6,691; K League
4 / 2,353; NWSL 2 / 1,586; Copa America 2 / 1,326; Panini Instant 2 / 93. Same rule in held
seasons, listed only (not applied): 2021 topps-chrome-mls 400, topps-chrome-sapphire-edition-mls
290, topps-mls 391; 2022 topps-mls 392, topps-mls-chrome 468, topps-mls-finest 269,
topps-mls-renaissance 139. Ambiguous, listed, never hidden: 2022 panini-instant-fifa-world-cup
(101), topps-giovanni-reyna-american-dream-uefa-champions, topps-argentina-fileteado,
topps-lineage-argentina.

Hidden lines: left out of the publication (new generation), the sweep (no eBay call), the price
job (their observations do not count); staged lines, sweep state, observations and prices are
untouched. Apply refuses a line with a seller link or stock on one of its cards (0 today).
Exact look-up of a hidden line's card by `sportscardchecklist:<id>` from staging is not built
(needs a new user-callable lookup into staged JSON).

## Founder routes (platform admin)

* `GET /api/v1/founder/football-checklist/parallel-linking/dry-run` — read-only snapshot: per line
  rows before/after, parallels attached, duplicates collapsed, rows kept unsure; season plan today
  vs after; `would_reenter_if_allowed` (held seasons and rows). Writes nothing.
* `GET /api/v1/founder/football-checklist/line-hides/dry-run` — read-only: included lines with row
  counts per category, held-season matches, ambiguous lines.
* `POST /api/v1/founder/football-checklist/line-hides/apply?confirm=HIDE-NON-UK-FOOTBALL` — writes
  hide rows for the included lines (idempotent). `POST .../line-hides/restore?season=&line_slug=`.

## Job-side path (no login needed)

* `TCG_FOOTBALL_CHECKLIST_DRY_RUN_LOG_ENABLED` (default off): the hourly checklist job logs the
  parallel-linking and line-hides dry runs once per process (again only when staged data or active
  hides change), reading only: one `FOOTBALL_CHECKLIST_DRY_RUN_TOTALS {json}` line, one
  `FOOTBALL_CHECKLIST_DRY_RUN_LINE` line per line whose rows change, about 40
  `FOOTBALL_CHECKLIST_DRY_RUN_LINK` lines (deterministic sample: page -> parent, parallel name,
  cards moved, cards kept as rows), one `FOOTBALL_CHECKLIST_DRY_RUN_HIDE` line per matched line
  (`decision=HIDE` or `LISTED_ONLY`). Each line at most 900 characters, product data only. A failure
  logs `FOOTBALL_CHECKLIST_DRY_RUN_FAILED type=...`.
* `TCG_FOOTBALL_CHECKLIST_LINE_HIDES_APPLY_ENABLED` (default off; needs the migration): the same job
  writes exactly the `HIDE` lines through `tcg_private.football_line_hide_put` as the maintenance
  actor, idempotently, before its publish step, and logs
  `FOOTBALL_LINE_HIDES_APPLIED lines= rows= already= refused=`. Migration missing:
  `FOOTBALL_LINE_HIDES_APPLY_SKIPPED reason=MIGRATION_MISSING`; actor not a platform admin:
  `FOOTBALL_LINE_HIDES_APPLY_FAILED reason=NOT_PLATFORM_ADMIN` (nothing written). All of these, and one
  `FOOTBALL_CHECKLIST_PUBLISHED {generation, record_count, lines_links_recorded, lines_hidden, ...}` line per
  publication, are logged at WARNING or ERROR (production shows WARNING and above). Checked read-only
  20 Dec: the maintenance actor (the `actor_user_id` of `tcg.football_price_runs`, the same actor as
  the sweep) satisfies every condition of `tcg.is_platform_admin()`; no grant change is needed.
* With `TCG_FOOTBALL_CHECKLIST_LINE_HIDES_ENABLED` on, adding or restoring a hide row changes the
  `;hides=<digest>` marker, so the next hourly pass republishes (tested), including the pass in
  which the job itself applied the hides.

## Order for the lead

1. Merge; deploy (all switches off: nothing changes).
2. Apply migration `20261220130000_football_line_hides.sql` through the migration gate (dry run, then apply).
3. Read `GET .../parallel-linking/dry-run` and `GET .../line-hides/dry-run` in production.
4. If approved: `POST .../line-hides/apply?confirm=HIDE-NON-UK-FOOTBALL`; check the dry run shows them as already hidden.
5. Set `TCG_FOOTBALL_CHECKLIST_PARALLEL_LINKING_ENABLED=true` and/or `TCG_FOOTBALL_CHECKLIST_LINE_HIDES_ENABLED=true`
   (leave `TCG_FOOTBALL_CHECKLIST_HELD_SEASONS_REENTRY_ENABLED` off). The hourly job sees the
   publication was made under other switches (revision marker `;links=v1` / `;hides=<digest>`) and
   republishes a new generation through `publish_staged` (same size budget and checks).
6. Verify: publication generation +1, `record_count`, `FOOTBALL_CHECKLIST_JOB` log (`rows`,
   `lines_links_recorded`, `links_record_error` null, `lines_hidden`), a parent card's parallels list in the add form.
7. `TCG_FOOTBALL_SWEEP_LINE_ALIASES_ENABLED=true` independently; watch `LINE_NOT_WRITTEN`,
   `SISTER_LINE`, `OTHER_PRODUCT_FAMILY` counts in the sweep receipts.

Rollback: switch off; the next hourly pass republishes the old shape (revision marker changes back).
Migration rollback is in its header. Note: with linking off, seasons held `OVER_BUDGET` are now
also kept held when space frees up (they do not fit today, so today's publication is unchanged).
