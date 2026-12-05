-- One grading certificate can be in active stock only once (5 Dec 2026).
--
-- The unique index from 20261001034809 covered every status, so a slab that was
-- SOLD or WITHDRAWN blocked its certificate for ever: a buyer who later resold it
-- on Drop Rate was refused. It now covers active stock only (DRAFT, INSPECTION,
-- APPROVED, RESERVED); a sold or withdrawn slab no longer blocks. Same index name,
-- so the API's mapping of the violation to SLAB_ALREADY_IN_STOCK is unchanged.
-- Raw cards and products have no cross-account block, and this does not add one.
--
-- Checked read-only on 5 Dec: 9 slabs with a certificate, all active (8 APPROVED,
-- 1 DRAFT), so the narrower index installs with no conflict.
--
-- Rollback (only if no two active-or-closed rows share a certificate):
--   drop index tcg.inventory_items_grader_certificate_unique; then re-run
--   20261001034809_unique_graded_certificate.sql.

begin;

drop index if exists tcg.inventory_items_grader_certificate_unique;

create unique index inventory_items_grader_certificate_unique
on tcg.inventory_items (
    upper(btrim(grading_company)),
    regexp_replace(btrim(certificate_number), '[[:space:]-]+', '', 'g')
)
where grading_company is not null
  and certificate_number is not null
  and btrim(certificate_number) <> ''
  and status in ('DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED');

commit;
