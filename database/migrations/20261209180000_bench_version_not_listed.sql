-- Scan bench: "Right card, but my language/version isn't listed" (owner via Fable, 11 Dec 2026).
--
-- Sunny labelled Korean Ninja Spinner cards "not sure which version" because the bench offered only the
-- Japanese printings: the card was right, the version simply is not in our catalogue or library. That is a
-- catalogue gap, not doubt, so it gets its own control:
--   * picked_via VERSION_NOT_LISTED_BUTTON, recorded at CARD level (the card is right);
--   * catalogue_gap, a stored flag computed from picked_via, so it can never disagree with it.
-- "Right card, not sure which version" (NOT_SURE_BUTTON) is unchanged.
-- Rollback (only while no label has picked_via VERSION_NOT_LISTED_BUTTON): drop the column and restore the
-- picked_via check without VERSION_NOT_LISTED_BUTTON.
begin;

alter table tcg.recognition_bench_labels drop constraint recognition_bench_labels_picked_via_check;
alter table tcg.recognition_bench_labels add constraint recognition_bench_labels_picked_via_check
    check (picked_via is null or picked_via in (
        'ROW_BUTTON', 'TILE_BUTTON', 'COMPARE_BUTTON', 'SEARCH_RESULT', 'NOT_SURE_BUTTON', 'CANT_TELL_BUTTON',
        'NOT_IN_CATALOGUE_BUTTON', 'VERSION_NOT_LISTED_BUTTON'));

alter table tcg.recognition_bench_labels
    add column catalogue_gap boolean generated always as (coalesce(picked_via = 'VERSION_NOT_LISTED_BUTTON', false)) stored;

-- Only a card-level label can say the card is right but its version is missing.
alter table tcg.recognition_bench_labels add constraint recognition_bench_labels_version_not_listed_is_card
    check (picked_via is distinct from 'VERSION_NOT_LISTED_BUTTON' or level = 'CARD');

commit;
