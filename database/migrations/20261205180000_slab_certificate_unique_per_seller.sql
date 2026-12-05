-- One grading certificate per seller's active stock (owner decision, 5 Dec 2026).
--
-- The unique index from 20261001034809 allowed a certificate once in the whole
-- database, whatever its status: another account's slab was refused, and a SOLD
-- or WITHDRAWN slab blocked its certificate for ever. The owner decided that
-- duplicates are allowed across accounts (any seller can add any slab, card or
-- product); the founders are alerted instead (slab_certificate_alerts.py). The
-- index now stops only one seller adding the same slab twice to their own active
-- stock (DRAFT, INSPECTION, APPROVED, RESERVED). New name
-- inventory_items_grader_certificate_per_owner_unique; the old index is dropped.
--
-- Checked read-only on 5 Dec: 9 slabs with a certificate, all active, one per
-- certificate, so the new index installs with no conflict.
--
-- Rollback (only if no certificate is held twice by then): drop index
-- tcg.inventory_items_grader_certificate_per_owner_unique; then re-run
-- 20261001034809_unique_graded_certificate.sql.

begin;

drop index if exists tcg.inventory_items_grader_certificate_unique;

create unique index inventory_items_grader_certificate_per_owner_unique
on tcg.inventory_items (
    owner_id,
    upper(btrim(grading_company)),
    regexp_replace(btrim(certificate_number), '[[:space:]-]+', '', 'g')
)
where grading_company is not null
  and certificate_number is not null
  and btrim(certificate_number) <> ''
  and status in ('DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED');

commit;
