-- Label provenance for scan answers (CardSight stopgap, owner decision 3 Dec 2026).
--
-- Additive only. Records, for every new seller answer to a scan, where the
-- confirmed answer came from, and keeps our own engine's first suggestion next
-- to it (our data) for the founder shadow-accuracy report.
--
-- CardSight's own identification is NEVER stored here (its terms allow only
-- short-term caching and forbid using its results as labels, ground truth or
-- to measure any model). The long-term record says only that the assisting
-- provider was CardSight and which provenance class the label is in.
-- Training/evaluation exports filter on label_provenance through
-- backend/app/recognition_label_policy.py (TRAINING_ALLOWED_LABEL_SOURCES).
--
-- Rows written before this migration keep NULL provenance (CardSight had never
-- been called); the policy derives their source from the outcome.
--
-- tcg_api already has table-level INSERT and SELECT on recognition_feedback,
-- which covers the new columns; no grant changes. RLS policies unchanged.
-- Rollback: drop the four columns and the constraints (no other object uses them).

begin;

alter table tcg.recognition_feedback
    add column if not exists label_provenance text,
    add column if not exists assist_provider text,
    add column if not exists engine_top_catalogue_id uuid references tcg.catalogue_products(id),
    add column if not exists engine_top_candidate_id uuid references tcg.recognition_candidates(id);

alter table tcg.recognition_feedback
    drop constraint if exists recognition_feedback_label_provenance_check;
alter table tcg.recognition_feedback
    add constraint recognition_feedback_label_provenance_check
    check (label_provenance is null or label_provenance in (
        'OUR_SEARCH',
        'OUR_MODEL_SUGGESTION',
        'OUR_STOCK_PHOTO',
        'OUR_REJECTION',
        'CARDSIGHT_ACCEPTED',
        'CARDSIGHT_CORRECTED_BY_SEARCH',
        'CARDSIGHT_UNRESOLVED'
    ));

alter table tcg.recognition_feedback
    drop constraint if exists recognition_feedback_assist_provider_check;
alter table tcg.recognition_feedback
    add constraint recognition_feedback_assist_provider_check
    check (assist_provider is null or assist_provider = 'CARDSIGHT');

-- A CardSight class always names CardSight, and a label CardSight assisted
-- always says which class it is in.
alter table tcg.recognition_feedback
    drop constraint if exists recognition_feedback_provenance_assist_check;
alter table tcg.recognition_feedback
    add constraint recognition_feedback_provenance_assist_check
    check (
        (label_provenance not like 'CARDSIGHT\_%' or assist_provider = 'CARDSIGHT')
        and (assist_provider is null or label_provenance is not null)
    );

create index if not exists recognition_feedback_label_provenance_idx
    on tcg.recognition_feedback(label_provenance)
    where label_provenance is not null;
create index if not exists recognition_feedback_engine_top_catalogue_idx
    on tcg.recognition_feedback(engine_top_catalogue_id)
    where engine_top_catalogue_id is not null;
create index if not exists recognition_feedback_engine_top_candidate_idx
    on tcg.recognition_feedback(engine_top_candidate_id)
    where engine_top_candidate_id is not null;

comment on column tcg.recognition_feedback.label_provenance is
    'Where the confirmed answer came from: OUR_SEARCH, OUR_MODEL_SUGGESTION, OUR_STOCK_PHOTO, OUR_REJECTION, '
    'CARDSIGHT_ACCEPTED, CARDSIGHT_CORRECTED_BY_SEARCH (label is OUR_SEARCH), CARDSIGHT_UNRESOLVED (fail closed). '
    'NULL = written before 3 Dec 2026. Training/eval use only recognition_label_policy.TRAINING_ALLOWED_LABEL_SOURCES.';
comment on column tcg.recognition_feedback.assist_provider is
    'CARDSIGHT when the scan consulted CardSight. Never what CardSight said.';
comment on column tcg.recognition_feedback.engine_top_catalogue_id is
    'Our own engine''s top catalogue card for the scan when the answer was given (shadow report).';
comment on column tcg.recognition_feedback.engine_top_candidate_id is
    'Our own engine''s first non-rejected candidate for the scan when the answer was given (shadow report).';

commit;
