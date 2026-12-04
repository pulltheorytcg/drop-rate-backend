-- Strict scan auto-accept (owner phone test 4 Dec 2026, part C).
--
-- Additive only. Allows one more label provenance class, OUR_AUTO_ACCEPT: our
-- own engine's answer accepted for the seller without a tap by the strict rule
-- in backend/app/recognition_auto_accept.py. It is never a training, test or
-- accuracy label (recognition_label_policy.TRAINING_ALLOWED_LABEL_SOURCES and
-- SHADOW_REPORT_LABEL_SOURCES leave it out), so we never measure ourselves on
-- our own answers. A seller who changes it writes a normal superseding row.
--
-- Until this is applied the API never auto-accepts (it reads this constraint
-- first), so deploying the code before the migration is safe. The feature is
-- also OFF until TCG_RECOGNITION_AUTO_ACCEPT_ENABLED is set.
-- No grant or RLS change: tcg_api already inserts and reads these rows.
-- Rollback: switch the feature off first. While any OUR_AUTO_ACCEPT rows exist,
-- keep this wider constraint (they are kept as the record of what was
-- accepted). With none, re-create the 3 Dec constraint without the value.

begin;

alter table tcg.recognition_feedback
    drop constraint if exists recognition_feedback_label_provenance_check;
alter table tcg.recognition_feedback
    add constraint recognition_feedback_label_provenance_check
    check (label_provenance is null or label_provenance in (
        'OUR_SEARCH',
        'OUR_MODEL_SUGGESTION',
        'OUR_STOCK_PHOTO',
        'OUR_REJECTION',
        'OUR_AUTO_ACCEPT',
        'CARDSIGHT_ACCEPTED',
        'CARDSIGHT_CORRECTED_BY_SEARCH',
        'CARDSIGHT_UNRESOLVED'
    ));

comment on column tcg.recognition_feedback.label_provenance is
    'Where the confirmed answer came from: OUR_SEARCH, OUR_MODEL_SUGGESTION, OUR_STOCK_PHOTO, OUR_REJECTION, '
    'OUR_AUTO_ACCEPT (accepted without a tap by our strict rule; never a training or accuracy label), '
    'CARDSIGHT_ACCEPTED, CARDSIGHT_CORRECTED_BY_SEARCH (label is OUR_SEARCH), CARDSIGHT_UNRESOLVED (fail closed). '
    'NULL = written before 3 Dec 2026. Training/eval use only recognition_label_policy.TRAINING_ALLOWED_LABEL_SOURCES.';

commit;
