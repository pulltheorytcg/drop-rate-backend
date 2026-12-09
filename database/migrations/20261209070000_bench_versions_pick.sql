-- Scan bench: a founder can pick a card's other version (9 Dec 2026, owner: "some of the right cards don't even show up").
--
-- The bench now offers every version of each suggested card number (catalogue cards and card-library printings),
-- not only the scan's own candidates. A pick from that list is picked_from 'VERSIONS' and names either a catalogue
-- card (catalogue_id) or a card-library printing (provider + provider_id, read from tcg.reference_cards by the API).
-- Only these two checks change; everything else about the table, its guard and its policies is as it was.
--
-- Rollback (only while no 'VERSIONS' label exists):
--   alter table tcg.recognition_bench_labels drop constraint recognition_bench_labels_picked_from_check,
--     add constraint recognition_bench_labels_picked_from_check check (picked_from in ('CANDIDATES', 'SEARCH'));
--   alter table tcg.recognition_bench_labels drop constraint recognition_bench_labels_check1,
--     add constraint recognition_bench_labels_check1 check (level not in ('PRINTING', 'CARD')
--       or (candidate_id is not null or catalogue_id is not null));

begin;

alter table tcg.recognition_bench_labels
    drop constraint recognition_bench_labels_picked_from_check,
    add constraint recognition_bench_labels_picked_from_check
        check (picked_from in ('CANDIDATES', 'SEARCH', 'VERSIONS'));

alter table tcg.recognition_bench_labels
    drop constraint recognition_bench_labels_check1,
    add constraint recognition_bench_labels_check1
        check (level not in ('PRINTING', 'CARD')
               or candidate_id is not null or catalogue_id is not null
               or (provider is not null and provider_id is not null));

commit;
