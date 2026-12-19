-- English-name search for Japanese printings (owner decision 19 Dec 2026: "typing an English name
-- like Charizard won't find the Japanese card yet. We need to make sure that we're able to find it.
-- It should still come up.").
--
-- backend/app/english_display.py (search_keys, catalogue_search_ids, reference_match_sql) adds the
-- printings whose English display name contains a typed word to the catalogue, library, scanner,
-- collection and mobile searches, with `name_en ilike '%word%'`. This trigram index serves that test
-- (about 22,000 rows today; also fine without it, but kept bounded as the table grows).
--
-- Needs the pg_trgm extension, which production does not have yet (checked read-only 19 Dec 2026:
-- pg_stat_statements, pgcrypto, plpgsql, supabase_vault, uuid-ossp). Adding an extension is an
-- owner-approved step; it is created in the `extensions` schema, as Supabase does for the others.
-- Requires 20261219190000_reference_english_display.sql. Additive only; to undo:
--   drop index if exists tcg.reference_display_text_name_en_trgm;
-- (leave the extension unless nothing else uses it).

begin;

create schema if not exists extensions;
create extension if not exists pg_trgm with schema extensions;

create index if not exists reference_display_text_name_en_trgm
  on tcg.reference_display_text using gin (name_en extensions.gin_trgm_ops)
  where name_en is not null;

commit;
