# Scan auto-accept (owner phone test 4 Dec 2026, part C)

Owner: "we need to be able to auto confirm cards for them, this depends on our
recognition system". Code: `backend/app/recognition_auto_accept.py`.

## The rule (all must hold), revised 4 Dec from the replay evidence

1. **Our own answer.** Our own engine's first suggestion is either a catalogue printing or a card-library printing. A library printing is linked into the catalogue on Add, exactly as a seller's own tap does, and the server checks that the new catalogue row is that printing. A CardSight answer never counts, and a differing CardSight suggestion blocks.
2. **Card number.** The number read from the card is that printing's own number. Only the part before the "/" is compared, because the reader misreads set totals ("076/094" for 076/84). The read must be at ≥ 0.80, with no OCR conflict. On the labelled scans, reads at ≥ 0.80 were right 67 times out of 67, while reads at 0.50–0.79 were wrong twice in 22.
3. **Name.** The name agrees, read at ≥ 0.95. For a catalogue suggestion this is the catalogue's name signal; for a library suggestion, its own identity check.
4. **Language.** The language agrees, read at ≥ 0.95.
5. **Ties.** A tie is never auto-accepted (`CLAUDE.md` §9). Any printing-tie flag blocks. Another printing with the same number must be clearly beaten by the pictures: ours ≥ 0.90 and a gap ≥ 0.08.
6. **Special printings.** A parallel, reprint or alternate art (`_p`/`_r` ids, a non-base treatment, or "Parallel" in the name) needs a picture match ≥ 0.90. Both wrong accepts in the first draft were library parallels where the seller kept the base card.
7. **Photo and flags.** Image quality is not POOR and there is no counterfeit concern. No real-doubt flag is raised: art treatment conflict, insufficient evidence, finish unresolved or conflict, set or provider conflict, or a game not validated. The structural flags `UNMAPPED_PROVIDER_CANDIDATE` and `UNMAPPED_PROVIDER_CHALLENGER` only say the suggestion or a competitor is a library printing, so they are exempt. A real rival still has to pass rule 5.
8. **Value.** The known value is under £20. An unpriced common or uncommon is allowed. Any other unpriced card asks.

Slabs, sealed products, books and the founder's own scanner are never auto-accepted.

## What the seller sees

- **Added automatically.** The scan is added with no tap and shown as "Added automatically · tap to change".
- **Undo.** Undo (on the review row) withdraws the copy, keeping its history, and the scan goes back to "choose the card".
- **Tap to change.** Tapping the tile does the same and opens the result.
- **Everything else** stays one tap (part B).

## Never measured on itself

- **How it is recorded.** The answer is recorded with `label_provenance = 'OUR_AUTO_ACCEPT'` (migration `20261204190000`).
- **Kept out of training and scoring.** `recognition_label_policy` keeps it out of training, evaluation, the scoreboard and the shadow report.
- **A seller's change is a real label.** A seller who changes the card writes a normal, superseding answer, which is a real label.
- **The server checks again.** It re-checks the rule before recording an `auto_accepted` answer. The browser is never trusted.

## Switching on

It is **OFF**. Every threshold is a Railway variable:

| Variable | Default |
|---|---|
| `TCG_RECOGNITION_AUTO_ACCEPT_ENABLED` | `false` |
| `TCG_RECOGNITION_AUTO_ACCEPT_MAX_VALUE_MINOR` | `2000` |
| `TCG_RECOGNITION_AUTO_ACCEPT_MIN_NUMBER_CONFIDENCE_BPS` | `9500` |
| `TCG_RECOGNITION_AUTO_ACCEPT_MIN_NAME_CONFIDENCE_BPS` | `9500` |
| `TCG_RECOGNITION_AUTO_ACCEPT_MIN_LANGUAGE_CONFIDENCE_BPS` | `9500` |
| `TCG_RECOGNITION_AUTO_ACCEPT_MIN_VISUAL_BPS` | `9000` |
| `TCG_RECOGNITION_AUTO_ACCEPT_MIN_VISUAL_GAP_BPS` | `800` |

Until the migration is applied, nothing is auto-accepted, even when the feature is switched on.

## Founder replay report

`GET /api/v1/founder/recognition/auto-accept-replay?recent_days=1` (platform admin) shows what the rule would have auto-accepted, compared with what the seller really kept:

- **Labelled scans:** truth is the seller's current answer, read only through the label policy.
- **Recent unlabelled scans:** shown alongside.
- **Every blocker counted.**
- **What-if thresholds:** `max_value_minor`, `min_number_confidence` and `min_visual_gap` can be overridden to try other settings.

### Replay, 4 Dec 2026

The replay was read-only on production. It used 110 labelled raw-card scans that had a suggestion, plus the 46 card scans from the 4 Dec morning test. "Correct" means the seller kept that printing, including a library printing turned into a catalogue row on Add.

| Rule | Labelled accepted | Correct | Wrong | 4 Dec accepted |
|---|---|---|---|---|
| First version (strict) | 0 | 0 | 0 | 0 of 46 |
| Revised, without the special-printing check | 29 | 27 | 2 | 3 |
| **Revised (as built)** | **27** | **27** | **0** | **3** |

- **Games:** of the 27, 25 are Pokémon and 2 are One Piece.
- **The engine's first suggestion was the kept printing in 57 of 112 labelled scans.** The earlier figure of 22 counted only rows that already existed in the catalogue.
- **Small sample:** 0 wrong in 27 means the true error rate is below about 11% (95% upper bound), not proven to be zero. Re-run this report as more scans are labelled.
- **Pokémon finish:** a catalogue row made from a Pokémon library printing records no finish (normal, holo or reverse). This is the same whether the seller taps or the rule accepts.

**Still blocking most One Piece scans (this morning, 46):**
- a printing tie or `PROVIDER_PRINTING_AMBIGUITY`: 35, because base and parallel artwork cannot yet be told apart by the picture index;
- an art-treatment conflict: 35.

These need a better picture index for parallels, not looser rules.
