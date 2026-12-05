-- Event printing labels for library rows (Plan 25, 5 Dec 2026).
--
-- One Piece promotion printings of one number (EB01-003_p2 / _p3 / _p4) are all
-- named "Promotion card" by the library provider; the official pictures show
-- which is the plain event card and which says FINALIST or CHAMPION. The
-- library sync rewrites reference_cards.name on every refresh, so the label is
-- kept here, keyed like a library row, and read by the printing order and the
-- display. Filled only by a separate guarded step from a read-only picture
-- dry run; this migration adds no rows.
--
-- Rollback: drop table tcg.reference_card_event_labels;

begin;

create table if not exists tcg.reference_card_event_labels (
  provider text not null,
  system_code text not null,
  language text not null,
  provider_id text not null,
  event_role text not null check (event_role in ('PARTICIPATION','FINALIST','CHAMPION','TOP','JUDGE','WINNER')),
  label text not null check (length(label) between 2 and 80),
  source text not null check (source in ('OFFICIAL_PICTURE_OCR','FOUNDER')),
  created_at timestamptz not null default now(),
  primary key (provider, system_code, language, provider_id)
);

create index if not exists reference_card_event_labels_provider_id_idx
  on tcg.reference_card_event_labels (provider_id);

alter table tcg.reference_card_event_labels enable row level security;

drop policy if exists reference_card_event_labels_read on tcg.reference_card_event_labels;
create policy reference_card_event_labels_read on tcg.reference_card_event_labels
  for select to tcg_api using ((select tcg.current_user_id()) is not null);

drop policy if exists reference_card_event_labels_write on tcg.reference_card_event_labels;
create policy reference_card_event_labels_write on tcg.reference_card_event_labels
  for all to tcg_api using ((select tcg.is_platform_admin())) with check ((select tcg.is_platform_admin()));

grant select, insert, update on tcg.reference_card_event_labels to tcg_api;

commit;
