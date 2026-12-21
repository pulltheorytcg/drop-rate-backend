# Graded slabs in the app: drawn as slabs, with their own value (21 December 2026)

## Owner's request
"I don't like how we currently display graded slabs in the app. It should show up as the slab, and people should see what the value is of the slab too. Like if someone clicks onto a raw card and chooses PSA 10 or whatever as the options it should show up as that."

## Owner's decisions (asked and answered, 21 Dec 2026)
1. **Picture:** where there is no real photo of a slab, the app draws one: the card's picture in a drawn case with the grader and grade, marked "Illustration". **In the app only.** Shopify and eBay listings still need real slab photos.
2. **Value:** the slab's value is the current UK asking average for that exact printing, grader and grade, and it **counts in collection totals**.
3. **Where:** scan results and the collection (not Browse).

Decision 1 changes an earlier rule ("never construct a synthetic slab", `GRADED_FULL_SLAB_RAW_REFERENCE_20261107.md`; "do not generate fake slab images", `CLAUDE.md` section 10). The rule now reads: no fake slab **images**, and nothing drawn may reach a listing. Decision 2 changes "asking evidence never feeds Market Value or totals" (`graded_asking_checks` migration comment, 30 Nov) for slabs only.

## What was built
| Part | Where | Switch (default off) |
|---|---|---|
| Slab value rule | `backend/app/slab_display.py` (`add_slab_values`), called last in `inventory_reference_values.add_shared_reference_values` | `TCG_SLAB_ASKING_VALUE_ENABLED` |
| Held slabs are looked up | `graded_asking_schedule.TARGETS_SQL` (PSA, BGS, CGC slabs in stock join the raw cards) | same |
| Drawn slab | `static/slab-frame.js`, `static/slab-frame.css`; `slab_display.add_slab_illustrations`; `owner-inventory.js` `image()` | `TCG_SLAB_ILLUSTRATION_ENABLED` |
| Card picture behind the drawing | `GET /api/v1/owner/inventory/{id}/reference-image?slab_illustration=1` | same |
| "See it graded" on a raw card's page | `slab_display.add_grade_choices`; `slab-frame.js` `choices()` | value switch (drawing needs the picture switch too) |
| Scanner | `GET /api/v1/grading-certificates/slab-view`; `scanner-flow.js` (`slabViewWanted`, `slabDress`, `valueOf`) | either switch; 404 with both off |

No migration. No write anywhere: every function reads `tcg.graded_asking_checks` and the catalogue.

## The value rule
- Graded single cards only, with both grader and grade recorded, English or Japanese.
- Tracked grades only: PSA 10, PSA 9, BGS 10, BGS 10 Black Label, CGC 10 (what `graded_asking.py` collects). Any other grader or grade: no value, "No slab price yet".
- **Three or more distinct sellers**, the same floor as a raw card's asking value. One or two sellers: no value.
- The check must be no older than `TCG_GRADING_STALE_DAYS` (14). Older: shown as "Historical value", not current, not totalled.
- Verified UK sold evidence for the exact grade still wins when it exists.
- Never another language's, card's or grade's figure; never the raw card's figure.
- In the payload it is honest about what it is: `reference_value.method = UK_GRADED_ASKING_V1`, `status = REFERENCE_ESTIMATE`, `rule = SLAB_ASKING_VALUE_V1`, with the seller count. Totals count it and report it inside "of which estimates". Screens show the figure only (owner decision 19 Dec).
- `recommended_retail_minor` stays empty. The Sell screen's starting price reads the shown value as it does for raw cards; the seller still sets the price.

## The drawing
- DOM and CSS only. It is not an image file, is never stored, and is never a `media_assets` row.
- A plain case and label of our own; no grader's logo, colours or label layout.
- Every drawn slab carries the word "Illustration"; picture alt text and captions say "not a photo of this slab".
- Only for a graded card with **no** real slab picture (first-party photo or the grader's certificate photo). A real photo always wins.
- The card picture inside is the exact printing's single trusted reference picture (same rules as a raw card's reference picture: same catalogue card, same language, one unambiguous picture). Otherwise the case is drawn with "No card picture".
- `reference_image_url`, `reference_image_path` and `image_url` stay empty for graded items, so Shopify and eBay picture code cannot pick the art up. `media_resolver` and publication gates are unchanged: selling a slab still needs its own photos.

## "See it graded" (raw card's page)
Raw, PSA 10, PSA 9, BGS 10, BGS 10 Black Label, CGC 10, each with its value or "No slab price yet". Choosing one draws the card in a slab and shows that grade's value. **A view only:** nothing is saved, the copy stays ungraded and its own value line does not change. In the scanner the existing grader and grade choices do the same for the scan being saved.

## Limits
- A slab's value exists only once the scheduled lookup has checked that card: cards held in stock (raw or slab). A scanned slab of a card nobody holds shows "No value yet for this grade" until it has been added and checked (up to `TCG_GRADING_REFRESH_DAYS`, 200 lookups a day shared with raw stock).
- The lookup asks for BGS and CGC only when a PSA listing matched; a BGS or CGC slab of a card with no PSA listings gets no value.
- Parallels, alternate arts, promos and other special printings are not searched (`SPECIAL_TREATMENT_NOT_SEARCHED`), so their slabs have no value.
- ACE, TAG, SGC and all grades other than the five above have no value.
- Asking prices are higher than sale prices; the worth-grading rule discounts them 15%, the slab value does not (owner decision 2).
- Founder HQ's own grid (`app.js`) is unchanged: it shows the value, not the drawing.

## Tests
- `tests/test_slab_display.py` (26): the rule (three sellers, exact grade, current check, malformed data), totals, raw cards never take a slab's figure, other language and other card never used, sold evidence wins, out-of-date is history, same answer twice, grade choices are view only, drawing never fills a listing field, a real photo wins, unclear art, both switches off change nothing and ask nothing, the scan route's rule, the lookup covers slabs only with the switch, the module never writes.
- `tests/ui/slab-frame.cjs` (19): the drawing, collection and item picture, the raw card's grade choices, the scanner (on, no price, value only, malformed, route failing, script absent).
- Full `pytest` and `tests/ui` pass locally.

## Release
1. Merge; deploy; health checks.
2. `TCG_SLAB_ILLUSTRATION_ENABLED=true`: check a slab with no photo in the collection, its page, and a slab scan.
3. `TCG_SLAB_ASKING_VALUE_ENABLED=true`: the lookup starts covering held slabs; values appear as checks land. Compare the collection total before and after.
4. Rollback: unset either switch. Nothing was written, so there is nothing to undo.

## Picture order (owner, 21 Dec, second message)

"We should always have a PSA slab unless PSA don't have a picture themselves."

For a graded card the app now tries, in this order:

1. **A stored slab picture**: the grader's photo we already hold. Never a scan photo (see below). A seller's own photo counts only if it did not come from the scanner and staff approved it.
2. **The grader's own photo, shown live** from its certificate record: PSA and ACE only, through the existing `GET /api/v1/grading-certificates/official-picture` route. The item payload carries `slab_grader_picture_path` when the grader is PSA or ACE, a certificate number is recorded and nothing is stored. Nothing new is stored. Needs `TCG_SLAB_OFFICIAL_PICTURE_ENABLED`; PSA also needs `TCG_PSA_DEVELOPER_ENABLED` and `TCG_PSA_CACHE_ENABLED`.
3. **The drawing**, only when the grader has no photo or the request fails.

The page caption says which one is on screen ("PSA's photo of this slab, from its certificate record" or "Illustration").

### What cannot be captured automatically

- **BGS, BVG, BCCG, CGC, TAG:** their terms forbid automatic reading (research of 5 Dec, `slab_grader_retry.py` `MANUAL_ONLY`). Not worked around. A BGS slab shows the seller's own photo, or the drawing.
- **PSA, storing:** PSA's written reply of 10 Dec allows a cache of at most 60 days and no permanent copy, so new PSA photos are shown live, not saved.

### Production on 21 Dec (read only)

- 10 active slabs: 8 PSA, 2 ACE, 0 BGS.
- Both ACE slabs have ACE's photos stored (5 Dec).
- 6 PSA slabs have PSA front and back photos stored on 29 Sept (the earlier automatic capture), before PSA's 10 Dec reply. Left as they are; owner to decide.
- 2 PSA slabs have no picture: Charizard V PSA 9 and Boss's Orders PSA 8 (draft). The daily retry tried 5 to 12 Dec over PSA's old route, which now refuses, and its 7-day window has ended. With the three switches above on, their PSA photo shows live.
- Railway variables were not read, so which of these switches are on in production is not confirmed.

Tests: three more in `tests/test_slab_display.py` (path only for PSA or ACE with a certificate and no stored picture; none with the switch off; malformed certificate refused) and `tests/ui/slab-frame.cjs` (20): the grader's photo is tried first and the drawing appears only when it fails.

## Scan photos are never shown (owner, 21 Dec, third message)

"We should never display our own photos that get taken from scans. NEVER. Until I confirm in the future that we can." "The only time a scanned photo should be seen is when somebody's scanning a card and we place it next to what our recognition system recognises it as." "We should also use stock photos or photos directly from grading companies."

Rule, in `backend/app/scan_photo_rule.py`. No switch: it is always on.

- **What counts as a scan photo:** a seller or founder upload that the scanner attached to a saved copy. The scanner names each file `scan-<side>` and the upload records that name. An upload whose recorded name cannot be read counts as a scan photo too.
- **Approval:** a scan photo cannot be approved and is no longer offered in the staff photo review queues. Every screen and listing reads approved photos only, so none can pick one up.
- **Founder HQ's stock grid** was the one reader that also took photos not yet approved; it now skips scan photos.
- **Second check:** the shared collection selector and the Shopify and eBay listing picture resolver skip scan photos even if one were marked approved.
- **Unchanged:** the scanner still shows the photo beside the match while scanning (from the phone's memory, not from storage). Stored scan photos are not deleted or altered; they stay for recognition tuning (2 Dec decision).

Production on 21 Dec (read only): 325 seller or founder photos on saved copies. The rule classes 323 as scan photos and 2 as a seller's own upload (one item). All 325 are awaiting review; none was approved, so none was on a screen or a listing before this change.

Consequences to know:

- A slab whose grader cannot be read automatically (BGS, CGC, TAG) has no listing picture from a scan any more. It needs photos added from the item page, or stays unlisted.
- Comic covers photographed through the scanner are scan photos too. Comic photos chosen on the item page are not.
- The scanner still offers "Save scan as Front photo" and stores it. That choice now leads nowhere visible; left for the owner to decide.

Tests: `tests/test_scan_photo_rule.py` (35).
