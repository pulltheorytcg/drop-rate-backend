-- English display text for Japanese printings (owner decision 19 Dec 2026: "Even though it's a
-- Japanese card, it should still be written in English").
--
-- Two side tables beside the card library. They hold only English words to SHOW for a non-English
-- printing or set, each with the rule that produced it and the exact library text it was read from.
-- Nothing in tcg.reference_cards / tcg.reference_sets changes: the Japanese name, the printing id,
-- the number, the language, the picture and every price stay exactly as they are, so a Japanese
-- printing is still its own row and Japanese-text search works as before. A value is shown only
-- while the library row still carries source_name (backend/app/english_display.py); an empty
-- name_en means "no exact English value: show the original".
--
-- Filled by the daily job english_display.daily_fill (switch TCG_ENGLISH_DISPLAY_FILL_ENABLED,
-- default off) and read by the API only with TCG_ENGLISH_DISPLAY_ENABLED (default off). Until this
-- migration is applied both switches do nothing (job receipt MIGRATION_MISSING; answers unchanged).
-- Additive only; no existing row or object is altered. To undo: drop the two tables.

begin;

create table if not exists tcg.reference_display_text (
 provider text not null,
 system_code text not null,
 language text not null check (language <> 'English'),
 provider_id text not null,
 name_en text check (name_en is null or (btrim(name_en) <> '' and name_en !~ '[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]')),
 name_basis text not null,
 source_name text not null,
 rarity_en text check (rarity_en is null or (btrim(rarity_en) <> '' and rarity_en !~ '[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]')),
 rarity_basis text not null,
 source_rarity text,
 rule text not null,
 resolved_at timestamptz not null default now(),
 primary key (provider, system_code, language, provider_id),
 foreign key (provider, system_code, language, provider_id)
   references tcg.reference_cards(provider, system_code, language, provider_id) on delete cascade
);

create table if not exists tcg.reference_set_display_text (
 provider text not null,
 system_code text not null,
 language text not null check (language <> 'English'),
 set_id text not null,
 name_en text check (name_en is null or (btrim(name_en) <> '' and name_en !~ '[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]')),
 name_basis text not null,
 source_name text not null,
 rule text not null,
 resolved_at timestamptz not null default now(),
 primary key (provider, system_code, language, set_id),
 foreign key (provider, system_code, language, set_id)
   references tcg.reference_sets(provider, system_code, language, set_id) on delete cascade
);

-- Same access as the library tables they sit beside (20260930153431_recognition_master_library.sql):
-- any signed-in user reads; only a platform admin (the job's actor) writes; nobody deletes.
alter table tcg.reference_display_text enable row level security;
alter table tcg.reference_display_text force row level security;
alter table tcg.reference_set_display_text enable row level security;
alter table tcg.reference_set_display_text force row level security;

drop policy if exists reference_display_text_admin on tcg.reference_display_text;
drop policy if exists reference_display_text_read on tcg.reference_display_text;
drop policy if exists reference_display_text_insert on tcg.reference_display_text;
drop policy if exists reference_display_text_update on tcg.reference_display_text;
create policy reference_display_text_admin on tcg.reference_display_text for all to postgres using(true) with check(true);
create policy reference_display_text_read on tcg.reference_display_text for select to tcg_api using((select tcg.current_user_id()) is not null);
create policy reference_display_text_insert on tcg.reference_display_text for insert to tcg_api with check((select tcg.is_platform_admin()));
create policy reference_display_text_update on tcg.reference_display_text for update to tcg_api using((select tcg.is_platform_admin())) with check((select tcg.is_platform_admin()));

drop policy if exists reference_set_display_text_admin on tcg.reference_set_display_text;
drop policy if exists reference_set_display_text_read on tcg.reference_set_display_text;
drop policy if exists reference_set_display_text_insert on tcg.reference_set_display_text;
drop policy if exists reference_set_display_text_update on tcg.reference_set_display_text;
create policy reference_set_display_text_admin on tcg.reference_set_display_text for all to postgres using(true) with check(true);
create policy reference_set_display_text_read on tcg.reference_set_display_text for select to tcg_api using((select tcg.current_user_id()) is not null);
create policy reference_set_display_text_insert on tcg.reference_set_display_text for insert to tcg_api with check((select tcg.is_platform_admin()));
create policy reference_set_display_text_update on tcg.reference_set_display_text for update to tcg_api using((select tcg.is_platform_admin())) with check((select tcg.is_platform_admin()));

revoke all on tcg.reference_display_text, tcg.reference_set_display_text from public, anon, authenticated;
grant select, insert, update on tcg.reference_display_text, tcg.reference_set_display_text to tcg_api;

commit;
