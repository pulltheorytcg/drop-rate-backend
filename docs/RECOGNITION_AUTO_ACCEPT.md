# Scan auto-accept (owner phone test 4 Dec 2026, part C)

Owner: "we need to be able to auto confirm cards for them, this depends on our
recognition system". Code: `backend/app/recognition_auto_accept.py`.

## The rule (all must hold)

1. **Our own answer.** Our own engine's first suggestion is a catalogue printing. A CardSight answer is never accepted, and a CardSight suggestion that differs from ours blocks.
2. **Card number.** Its card number matches, was read from the card at high confidence (default ≥ 0.95), and has no OCR conflict.
3. **Name.** The name agrees, read at high confidence (default ≥ 0.95).
4. **Language.** The language agrees, read at high confidence (default ≥ 0.95).
5. **One printing fits.** Exactly one printing fits. If another printing shares the number, or the engine raised a printing-tie flag, the picture comparison must separate them clearly:
   - our match ≥ 0.90; and
   - the gap to the best rival ≥ 0.08.

   A parallel, promo or language is never taken for another (`CLAUDE.md` §9).
6. **Photo and flags.** Image quality is not POOR, there is no counterfeit concern, and no other risk flag is raised.
7. **Value.** The card's known value is under the ceiling (default £20). Above it, or when the value is unknown, the seller is asked.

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

### First replay, 4 Dec 2026

The replay was read-only on production. It used 112 labelled raw-card scans (12 Oct–4 Dec) and the 46 card scans from the 4 Dec morning test.

| Scenario | Labelled scans | Would auto-accept | Correct | Wrong | 4 Dec scans would auto-accept |
|---|---|---|---|---|---|
| A. Strict rule as built | 112 | 0 | 0 | 0 | 0 of 46 |
| B. A, other risk flags ignored | 112 | 0 | 0 | 0 | 0 |
| C. B, number confidence ≥ 0.80 | 112 | 0 | 0 | 0 | 0 |
| D. C, unknown value allowed | 112 | 3 | 3 | 0 | 0 |
| E. D, printing ties ignored (unsafe, §9) | 112 | 8 | 8 | 0 | 19 |

**Blockers on the 112 labelled scans** (a scan can have several):

| Blocker | Scans |
|---|---|
| Another risk flag | 109 |
| Number not read at ≥ 0.95 | 101 |
| Name not certain | 90 |
| Value unknown | 69 |
| Not a catalogue printing (card-library suggestion) | 62 |
| Printing tie | 36 |

**The engine's first suggestion was the card the seller kept on only 22 of the 112.**

**Reading:** the strict rule would have accepted nothing, so it has made no mistakes. It is safe to keep OFF. It only becomes useful when:

- vision reads card numbers more confidently;
- fewer risk flags fire;
- more printings carry a value.

Re-run the report after scanner changes, before switching anything on.
