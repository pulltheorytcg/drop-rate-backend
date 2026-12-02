# Collectr re-export identity, sealed products and cancelling an import (2 Dec 2026)

## Problem

A Collectr re-export showed items already held as new: graded slabs and sealed
sets imported earlier no longer matched their stored identity, so they would
come back as "new" on every export. Separately, an unfinished import (PREVIEW)
that had already added draft copies could sit open indefinitely, blocking the
next export, with no way to cancel it in the app.

No production data was read for this work. Everything below comes from the
code and made-up fixture rows.

## Finding (from code and made-up fixtures)

An export row counts as new when its 11-part key (product type, game, set, name,
card number, rarity, finish, grading company, grade, condition, language) is not
in the baseline. Running made-up rows through the key functions on `main` shows
four ways a held item gets a different key:

| # | How the held row was stored | Fields that differ from the new export row |
|---|---|---|
| A | Collectr wrote `Ungraded` in an earlier export; the card was graded later | `grading_company` ('' → 'psa'), `grade` ('' → '10') |
| B | Stored before rows kept `_collectr_source_identity`, then a confirmed catalogue match rewrote the identity fields | `name`, `rarity`, `variant`: whatever the catalogue spells differently (fixture: 'paper dragon ex' / 'paper dragon', 'sir' / 'special illustration rare', 'normal' / 'holofoil') |
| C | Stored by an older parser or a hand correction that left out the grade | `grading_company`, `grade` |
| D | Sealed set: `collectr_product_type` returned CARD for any name without "collection"/"tin pack set", so the row had `missing_card_number` | after a hand match: `name` and/or `condition`; when there is no finished Collectr import, the legacy baseline **dropped every row with a parse issue**, so the sealed row was never in the baseline at all |

Two more bugs in the legacy baseline (used when the owner has no finished
Collectr import yet): `select distinct on (source_row)` kept one row per row
number across **all** batches (row numbers restart in every file), and it read
drafts of unfinished and other-format imports.

The tests that pin these are in `tests/test_collectr_snapshot.py`
(`test_proof_*`) and `tests/test_owner_csv_imports.py`.

**Which of A–D applies to a given account is not known without its rows.**
A read-only check for the owner (Supabase SQL editor, no writes):

```sql
-- 1. Which baseline does the next preview use? (no COMMITTED COLLECTR row = legacy path)
select id, adapter, status, created_at, committed_at
from tcg.import_batches where owner_id = '<owner id>' order by created_at;

-- 2. For the latest COMMITTED COLLECTR batch: rows stored without a source identity (B, C)
select count(*) filter (where not normalized_record ? '_collectr_source_identity') as without_source_identity,
       count(*) filter (where normalized_record->>'grading_company' is distinct from null) as graded_rows,
       count(*) as rows
from tcg.import_candidates where batch_id = '<latest committed batch id>';
```

## Change

1. **Stable identity.** A held row's baseline key comes from its stored Collectr
   row (`raw_record`, or `source_record` on legacy copies) re-read with today's
   parser (`imports._collectr_baseline_key`), so it gets the same key as a fresh
   export of the same row. Fixes B, C and D's rewrites. No stored row changes.
2. **Probably the same card, now graded.** If a held card was ungraded and
   Collectr now reports it graded, with the same card, set, number, name,
   rarity, finish and language, the units that left the ungraded row move to
   the graded row (`imports._collectr_grading_transfers`). This covers the
   common case (an old import recorded the slab as ungraded). The same numbers
   also fit "sold an ungraded copy, bought a slab of the same card", so the
   preview does not hide it:
   - the row is labelled **"Probably the same card, now graded"** and spells
     out the alternative ("if instead you sold the ungraded copy and bought
     this slab, treat it as a new copy"); the preview warning says the same;
   - the row has a choice: **Same card, now graded** (the default, nothing to
     do) or **Treat as a new copy**
     (`POST /api/v1/owner/imports/{id}/candidates/{candidate_id}/new-copy`).
     Choosing a new copy adds the paired units as new draft copies for that
     row and records on it that the held ungraded copies are no longer in
     Collectr (shown on the row: "if you sold it, withdraw it from your
     inventory"; decreases never remove stock automatically). It is
     owner-scoped, version-checked, idempotent (asking twice adds nothing
     more) and allowed while the import is open, or on a finished import only
     while it is still the latest finished Collectr import and no newer import
     is open. Copies already added for the row keep their numbers.
   - When two graded rows (say PSA 9 and PSA 10) could take the same freed
     ungraded unit, the earlier row in the file takes it and the other is a
     new copy; both rows are shown. A slab whose ungraded copy is still in the
     export is a new item. A different finish or language is never paired.
   The held copy itself is not changed (its slab details still need the usual
   review). Fixes A.
3. **Legacy baseline.** One row per (batch, source row); only finished
   (COMMITTED) Collectr/legacy imports; rows with parse issues kept.
4. **Sealed.** `collectr_product_type` reads Collectr's own columns: no card
   number, no rarity and no grade → SEALED (DON!! and the two collection name
   forms unchanged). A number, rarity or grade keeps it a CARD. New sealed
   products are never auto-created in the catalogue; a person picks the match.
   Assumption to confirm against a real export: Collectr leaves Card Number and
   Rarity blank for sealed products.
5. **Cancel.** `POST /api/v1/owner/imports/{id}/cancel`, owner-scoped (another
   owner gets 404). Under the owner's import lock (the same lock confirm, skip
   and add take), the import is checked and **set CANCELLED first**, so no
   confirm or skip can add a draft or finish it afterwards. A finished import
   is refused and nothing is withdrawn (also when a confirm or skip finished
   it just before the lock was taken). If any draft was sent for approval,
   approved, put on sale, listed, reserved or sold, cancelling is refused,
   nothing changes and those copies are listed. Only after the import is
   closed is each draft withdrawn through `owner_inventory.withdraw_copy` (the
   Withdraw button: history kept, nothing deleted). If a withdrawal fails, the
   answer lists the copies still open; asking again on a cancelled import
   finishes them (a copy that moved on in the meantime is reported, never
   withdrawn). The status change is audited by the trigger in migration
   `20261202200000_import_batch_cancel_audit.sql` (the app role cannot write
   audit rows); until it is applied, cancelling answers 503 "not set up yet".
6. **Imports screen.** Recent imports shows an unfinished import's age and two
   buttons: Finish import and Cancel import.

## Not changed

No data migration, no change to committed rows, catalogue, prices, listings,
Shopify, eBay or money. The one open import per owner rule stays; cancelling
is the way out of a stale one.

## After merge (owner's yes for each)

1. Apply migration `20261202200000_import_batch_cancel_audit.sql` (additive:
   one trigger function and one trigger). Rollback lines are at its foot.
2. Run the read-only check above if you want to know which of A–D applied.
3. Preview the next Collectr export: slabs held as ungraded should read
   "Probably the same card, now graded" (or "Skipped" when the stored row
   already had the grade) and held sealed sets "Skipped", provided they were
   imported from Collectr earlier. If a slab is really a new purchase, choose
   "Treat as a new copy" on its row. **A sealed set an earlier import skipped
   is still not in the baseline, so it will show as new once.** Skipped rows
   stay out of the baseline on purpose. Confirm it as the held item or skip it
   again.
