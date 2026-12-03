# Scan accuracy, speed and the "5 at a time" limit (3 December 2026)

A seller scanned about 180 cards on 2 Dec 2026 (20:49–22:01 UTC): 247 scans, model
`gpt-6.1-sol`, 245 NEEDS_REVIEW, 2 left in OBSERVING, 92 answered (13 CONFIRMED_TOP,
79 CORRECTED_BY_SEARCH). Read-only investigation of `tcg.recognition_runs`,
`recognition_candidates`, `recognition_feedback`, the catalogue and Railway logs. No
photo was opened (none were kept for these runs).

## What really went wrong

**"Corrected by search" mostly was not a wrong answer.** When the seller picks a
reference-library printing from the scan's own suggestions, the scanner links it with
`/runs/{id}/references/select` and records `CORRECTED_BY_SEARCH`, the only outcome the
server accepts for a printing that is not yet in the catalogue. 73 of the 79
"corrections" chose a catalogue card that was created *after* the scan by exactly that
step (74 such cards exist; none existed before). Measured properly (was the first
suggestion the printing the seller kept?), the scanner was right 46 of 92 times (50%):
One Piece 18/32, Pokémon 28/60. The real misses:

| Cause | Scans (of 92 answered) | Example |
|---|---|---|
| Pokémon: the AI misread the set total and set code of a new set (Pitch Black, `me05`, printed `PBL … 064/084`) as Phantasmal Flames (`PFL`, `/094`). 31 of 60 answered Pokémon scans had only the set total wrong; 26 read `PFL`. The number then matched a *different* Pokémon in Phantasmal Flames, which became the suggestion although its name had nothing in common (name read at 0.99). | 25 | Bronzong `064/094` suggested as Sandile `me02-064` |
| Pokémon: same misread, the right card was rejected outright ("collector number mismatch") because only exact numbers were accepted. | (same 25, plus 7 provider rows) | Pitch Black Bronzong `064/84` never offered |
| Pokémon: digital-only TCG Pocket printings (TCGdex sets A1–B2a, P-A: about 2,500 rows in `reference_cards`) were offered for photos of physical cards. They surfaced as soon as the wrong-name rows were removed. | 19 (latent) | Charjabug suggested as `A3-064` (Celestial Guardians, Pocket) |
| One Piece: a CardTrader listing of the same card scored 0.02 above the Punk Records card-list row. The listing cannot be confirmed from a scan (no reference-library entry), so the seller had to search. | 12 | Perona `OP14-033` suggested as CardTrader `363187` |
| Genuine hard cases (parallel vs base with a tie, a misread numerator, a card listed in another set) | 6 | Kikunojo `EB04-012` vs `EB04-012_p1` |

Other findings:

- **"Not yet linked to a Drop Rate catalogue record" (193 runs)** is the normal state:
  the Drop Rate catalogue holds only cards someone has stocked or confirmed; the full
  checklists are in `tcg.reference_cards`. The scanner already lets the seller confirm a
  reference printing in one tap. It is not a missing mapping table.
- **Cards confirmed from a reference printing were never linked back.**
  `tcg.select_recognition_reference` writes the provider printing into the card's
  profile (`attributes.source = HUMAN_SELECTED_REFERENCE`, `provider`, `provider_id`)
  but no `provider_catalogue_mappings` row (74 cards, 0 linked). The next scan of the
  same card offered the reference row again beside the catalogue card and flagged it as
  an "unmapped challenger".
- **Catalogue number lookup ignored padding only by accident.** It compared numbers
  with every separator removed, so a printed `050/084` (key `050084`) never found a
  catalogue `050/84` (`05084`); only the name lookup rescued it, and `1/2` equalled
  `12`.
- **One Piece `set_code` is always blank (113 of 113).** Not a cause: One Piece numbers
  carry the set (`OP14-033`) and identity is resolved from the number.
- `tcg.reference_sets` rows with no code/game (Phantasmal Flames, Ascended Heroes) are
  TCGdex sets without an abbreviation; nothing in the gating reads that column.

## What changed (branch `fix/scan-accuracy-speed-20261203`)

All in `backend/app/recognition_engine.py` unless named. No rule can make a result
exact that was not before; every new path is review-only.

1. **Name gate.** A name read at ≥ 0.90 confidence whose best similarity to a
   candidate's name (catalogue or provider name; also the English reading when the
   AI gave one at ≥ 0.85) is below 0.50 rejects that candidate (`name mismatch`).
   Names are only compared within one script (a Japanese reading is never judged
   against an English name), and containment counts as agreement (`Sabo` / `Sabo -
   OP04-083 (Reprint)`, `DON!!` / `DON!! Card`). Applies to catalogue, storage and
   provider rows; when every provider row is ruled out the decision is NO_MATCH.
2. **Set-total misread.** `064/094` against a printed `064/84` (same number, different
   set total) is no longer an outright rejection when the name agrees (≥ 0.90 at
   ≥ 0.90 confidence): the card stays for review with `number source =
   set_total_conflict`, `OCR_CARD_NUMBER_CONFLICT`, number unresolved, so it can never
   be EXACT. Provider fingerprints give such a number 0.75 instead of 0. An exact
   number still scores higher.
3. **Reference-confirmed cards are linked.** The catalogue lookup reads the profile's
   `HUMAN_SELECTED_REFERENCE` provider printing (`human_selected_provider`). The engine
   treats it as the card's provider identity (the reference row is no longer offered
   twice or flagged as a challenger) but never as exact-printing evidence (only
   VERIFIED mappings and approved artwork are). No data written; works for the 74
   existing cards at once.
4. **Catalogue number key.** `catalogue_number_key` / `CATALOGUE_NUMBER_KEY_SQL` drop
   leading zeros in every digit run and keep `/`.
5. **TCG Pocket excluded.** `reference_library.reference_candidates` excludes the
   Pocket sets with the existing verified list (`reference_applicability.
   POCKET_RELEASES`, matched by set ID *and* title; new `digital_reference_sql`,
   `is_digital_pocket`). The scan also drops Pocket rows from the visual-index hints.
6. **Ties between rows for the same card.** A marketplace listing (CardTrader) that
   leads the card-list row with the same number and name by ≤ 0.05 is given that row's
   score and listed after it (`signals.provider.market_twin` keeps its original
   score). On an exact tie a row in the photo's language comes first, then (provider
   rows) base art before a parallel the photo does not show. `candidate_display_order`
   is now the one order used to store candidates.
7. **Stuck scans.** `ABANDONED_AFTER_MINUTES` 5 → 2 (the longest request deadline is
   55 s) and the sweep also runs when the seller views their scans
   (`GET /recognition/runs`, `GET /recognition/runs/{id}`), not only on the next scan.
8. **Scanner (`scanner-flow.js`).** A reference picture that failed is not asked for
   again for 2 minutes (or until the item is reopened); it was re-requested on every
   redraw: 501 requests in 3.5 minutes for 13 missing pictures, each one opening a
   database connection. The feedback note now says `chosen from scan suggestions` or
   `chosen from search`, so the next review can measure accuracy without this
   reconstruction.

## Expected effect (replay of the 2 Dec scans, no AI calls)

`backend/scripts/recognition_replay.py` rebuilds each run's catalogue candidates from
their stored snapshots, takes its stored provider evidence (minus Pocket rows,
set-total fingerprints recomputed) and runs `resolve_candidates`. On `main` it
reproduces production exactly (46/92). With this branch:

| | main | branch |
|---|---|---|
| Pokémon: first suggestion = card kept | 28 / 60 | **57 / 60** |
| One Piece: first suggestion = card kept | 18 / 32 | **29 / 32** |
| All answered scans | 46 / 92 (50%) | **86 / 92 (93%)** |
| Answered scans that got worse | | 0 |
| All 245 scans: the suggestion's name agrees with the name read | | 242 of 243 with a suggestion |

Decisions stay NEEDS_REVIEW (Pokémon finish is never read from a photo; the new paths
are review-only). Two scans become NO_MATCH (every row had another name).

Not replayed: candidates the new number key or Pocket exclusion would *retrieve*
(the replay can only re-rank what each scan found). Both can only add rows.

### Running the replay

Export (read-only; keep the file in a private scratch folder, never commit it — it
holds sellers' scan readings):

```sql
with runs as (select * from tcg.recognition_runs
              where created_at between '<from>' and '<to>' and status='NEEDS_REVIEW'),
fb as (select distinct on (run_id) * from tcg.recognition_feedback
       where run_id in (select id from runs) order by run_id, created_at desc)
select json_agg(json_build_object('id',r.id,'obs',r.ai_observation,'items',r.provider_evidence->'items',
  'outcome',fb.outcome,'label',fb.label_provenance,
  'selected',case when p.id is not null then json_build_object('id',p.id,'name',p.name,'set_name',p.set_name,
     'card_number',p.card_number,'variant',p.variant,'language',p.language,
     'provider',pr.attributes->>'provider','provider_id',pr.attributes->>'provider_id') end,
  'cands',(select json_agg(json_build_object('rank',c.rank,'src',c.source_kind,'cat',c.catalogue_id,
     'provider',c.provider,'pid',c.provider_id,'plang',c.provider_language,'score',c.score,'rej',c.hard_rejected,
     'snap',case when c.source_kind='CATALOGUE' then c.candidate_snapshot end,'vis',c.signals->'visual',
     'learn',c.signals->'learning','ret',c.signals->'visual_retrieval') order by c.rank)
   from tcg.recognition_candidates c where c.run_id=r.id)) order by r.created_at)
from runs r left join fb on fb.run_id=r.id
left join tcg.catalogue_products p on p.id=fb.selected_catalogue_id
left join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id;
```

(`label` needs migration `20261203090000_recognition_label_provenance`; the replay
leaves out CardSight-accepted labels and refuses an export without `label`, see
[CARDSIGHT_STOPGAP_20261203.md](CARDSIGHT_STOPGAP_20261203.md). For an export made
before that migration, drop `'label',fb.label_provenance,` and pass
`--pre-provenance-export`.)

Save the array as `runs.json`, then
`PYTHONPATH=backend python backend/scripts/recognition_replay.py runs.json --details`.

## Speed (about 18 s a scan)

Stored timings of the 245 finished runs (`provider_evidence->'timings_ms'`):

| Step | p50 | p90 |
|---|---|---|
| Whole scan (start to finish) | 17.6 s | 21.3 s |
| AI reading (OpenAI request) | 15.8 s | 20.2 s |
| Everything of ours (evidence, catalogue, pictures, decision) | ≈ 1.6 s | ≈ 1.7 s (provider pictures), 1.5 s (catalogue pictures) |

90% of the time is the AI reading. Its length follows the output: about 930 output
tokens per card (p90 1,112; reasoning only 208), because the reading includes every
text line, the attack text, notes and markers. Our part was not changed in speed here
except the picture re-request storm, which competed with scans for database
connections. Not changed (needs the benchmark route, task 17d, on confirmed scans):
`TCG_RECOGNITION_REASONING_EFFORT=low` and a shorter reading (fewer free-text fields),
which is where a real cut would come from. The 2 Dec readings also show the model
"correcting" a new set to a set it knows (PBL → PFL, 084 → 094); a prompt line asking
it to copy the printed set code and total exactly is worth benchmarking.

## "Only 5 at a time"

The scanner itself queues up to 50 photos; what is limited is how many are *read at
once*. That number is `min(TCG_RECOGNITION_CLIENT_CONCURRENCY,
per-seller cap U)` where U is derived from the database pool
(`recognition_speed.scan_capacity`, task 17c): pool 12 → reserve 3 → scan budget 9 →
2 connections per photo → U = 4. Production data agrees: never more than 4 of the
seller's scans in flight at once, and no 429 refusals. So the seller saw 4 being read
plus the next one waiting, about 4 cards per 18–20 s (≈ 12–13 cards a minute; 180
cards ≈ 15 minutes).

It is a deliberate safety cap (keeps sign-in, pages and sales from running out of
database connections, and one seller from taking the whole scan budget). A safe higher
value without touching the pool, all within the allowed ranges and needing no code:

| Railway variable | Now (derived) | Proposed |
|---|---|---|
| `TCG_RECOGNITION_DB_CONNECTIONS_PER_SCAN` | 2 | 1 |
| `TCG_RECOGNITION_PER_USER_MAX_IN_FLIGHT` | 4 | 6 |
| `TCG_RECOGNITION_CLIENT_CONCURRENCY` | ≥ 4 | 6 (the scanner's own maximum) |

With one connection per photo U = min(6, 9) = 6; the hard scan budget of 9 connections
and the reserve of 3 are unchanged, and no connection is held during the AI reading
(the 16 s part), so the cost is the evidence lookups running one after another
(≈ 0.2 s more per scan). Expected: 6 cards per ~19 s, about 50% more cards a minute.
Check before switching on: the OpenAI account's rate limit (6 readings at once ≈
85,000 tokens a minute at today's size).

## Stuck scans

The two OBSERVING runs started at 21:57:44 and 21:57:47 UTC; both requests ended at
21:58:05 with Railway "connection closed unexpectedly" (the API process was restarted or
replaced mid-request). The existing sweep only ran when that seller scanned again more than 5
minutes later, and they stopped at 22:01. With this branch they are closed (FAILED,
`ABANDONED`, "Scan the item again") as soon as that seller opens their scans or scans
again. Nothing is written to production by this branch itself.
