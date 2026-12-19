-- Price history read back from our own archives (19 Dec 2026). NOT APPLIED.
--
-- Since 26 Oct 2026 about 1,260,300 rows of tcg.reference_market_history (every change of a card
-- library printing's price evidence) were written to 240 verified gzip files in private storage
-- and removed from the database (tcg.reference_history_r2_archives holds their receipts). Since
-- 19 Dec the raw daily Cardmarket guide files can be kept as well (cardmarket_guide_archive.py).
-- No code read either back, so the estimate engine had no trend. backend/app/price_history_reader.py
-- verifies each file against its recorded SHA-256 and reduces it to one point per series per day.
--
--   tcg.price_history_series  one row per series: (source, line, item key, field, currency).
--                             e.g. ('REFERENCE_MARKET_VALUE', 'POKEMON', 'CARD|TCGdex|English|sv1-1',
--                             'market_value', 'GBP') or ('CARDMARKET_PRICE_GUIDE', 'cardmarket:6',
--                             '279298', 'trend', 'EUR').
--   tcg.price_history_points  one value per series per UTC day, in minor units of the series'
--                             currency, with the observation time and the file it came from.
--                             Primary key (series_id, day): a re-run cannot add a second point.
--                             A day's point can only move to a LATER observation of that same day
--                             (a day split across two archive files); never deleted, never older.
--   tcg.price_history_files   which archive files were read (DONE) or refused (REJECTED, with the
--                             reason), so a pass resumes where the last one stopped.
--
-- Size (see docs/PRICE_HISTORY_READER_20261219.md): measured on PostgreSQL 16 with this exact DDL,
-- 96 bytes a point and 330 bytes a series, indexes included. The 1,260,300 archived rows give at most
-- ~2.6 million points (one GBP market value plus ~1.1 priced quotes a row) and ~185,000 series:
-- ~250 MB + ~60 MB, about 310 MB. Below the 500 MB line, so no weekly rollup is built (a rollup
-- would also have to delete points). Reading each new daily archive adds ~48,000 points (~4.6 MB) a
-- day, ~1.7 GB a year: a rollup or retention rule is needed within the year (owner decision).
-- Cardmarket guide points are only read for games listed in TCG_PRICE_HISTORY_GUIDE_GAMES
-- (default none): all six games daily would add ~400,000 points a day.
--
-- Also: job name PRICE_HISTORY_BACKFILL is added to catalogue_job_runs_job_check (the list is the
-- one in 20261215170000_catalogue_job_run_names.sql plus this name; nothing removed), and a
-- private read function lists the history archive receipts, which tcg_api cannot read directly.
--
-- Private tables: RLS forced; tcg_api reads when signed in, writes only as platform admin; no
-- DELETE grant. Display: nothing reads these tables for any screen.
--
-- Rollback (nothing else refers to these objects; the archive files are untouched by this):
--   begin;
--   drop function if exists tcg_private.reference_history_r2_archive_files();
--   drop table if exists tcg.price_history_points;
--   drop table if exists tcg.price_history_series;
--   drop table if exists tcg.price_history_files;
--   -- only after deleting or renaming PRICE_HISTORY_BACKFILL receipts:
--   -- re-add catalogue_job_runs_job_check with the list of 20261215170000.
--   commit;

begin;

create table if not exists tcg.price_history_files (
 id integer generated always as identity primary key,
 kind text not null check(kind in ('REFERENCE_HISTORY','CARDMARKET_GUIDE')),
 object_key text not null unique check(length(object_key) between 1 and 400),
 sha256 text check(sha256 ~ '^[0-9a-f]{64}$'),
 status text not null check(status in ('DONE','REJECTED')),
 reason text check(reason is null or length(reason)<=120),
 reader_version integer not null check(reader_version>=1),
 rows_read integer not null default 0 check(rows_read>=0),
 points_read integer not null default 0 check(points_read>=0),
 invalid_points integer not null default 0 check(invalid_points>=0),
 attempts integer not null default 1 check(attempts between 1 and 100),
 first_read_at timestamptz not null default clock_timestamp(),
 read_at timestamptz not null default clock_timestamp(),
 read_by uuid not null,
 check((status='DONE')=(reason is null))
);

create table if not exists tcg.price_history_series (
 id bigint generated always as identity primary key,
 source text not null check(source ~ '^[A-Z0-9_]{1,40}$'),
 line text not null check(length(line) between 1 and 60),
 item_key text not null check(length(item_key) between 1 and 300),
 field text not null check(length(field) between 1 and 80),
 currency text not null check(currency in ('GBP','EUR','USD','JPY')),
 unique(line,item_key,source,field,currency)
);

create table if not exists tcg.price_history_points (
 series_id bigint not null references tcg.price_history_series(id),
 observed_at timestamptz not null,
 value_minor bigint not null check(value_minor>0 and value_minor<10000000000),
 day date not null,
 file_id integer not null references tcg.price_history_files(id),
 primary key(series_id,day),
 check(day=(observed_at at time zone 'UTC')::date)
);

alter table tcg.price_history_files enable row level security;
alter table tcg.price_history_files force row level security;
alter table tcg.price_history_series enable row level security;
alter table tcg.price_history_series force row level security;
alter table tcg.price_history_points enable row level security;
alter table tcg.price_history_points force row level security;

drop policy if exists price_history_files_postgres on tcg.price_history_files;
create policy price_history_files_postgres on tcg.price_history_files
 for all to postgres using(true) with check(true);
drop policy if exists price_history_series_postgres on tcg.price_history_series;
create policy price_history_series_postgres on tcg.price_history_series
 for all to postgres using(true) with check(true);
drop policy if exists price_history_points_postgres on tcg.price_history_points;
create policy price_history_points_postgres on tcg.price_history_points
 for all to postgres using(true) with check(true);

drop policy if exists price_history_files_read on tcg.price_history_files;
create policy price_history_files_read on tcg.price_history_files
 for select to tcg_api using((select tcg.is_platform_admin()));
drop policy if exists price_history_files_insert on tcg.price_history_files;
create policy price_history_files_insert on tcg.price_history_files
 for insert to tcg_api with check((select tcg.is_platform_admin()) and read_by=(select tcg.current_user_id()));
drop policy if exists price_history_files_update on tcg.price_history_files;
create policy price_history_files_update on tcg.price_history_files
 for update to tcg_api using((select tcg.is_platform_admin()))
 with check((select tcg.is_platform_admin()) and read_by=(select tcg.current_user_id()));

drop policy if exists price_history_series_read on tcg.price_history_series;
create policy price_history_series_read on tcg.price_history_series
 for select to tcg_api using((select tcg.current_user_id()) is not null);
drop policy if exists price_history_series_insert on tcg.price_history_series;
create policy price_history_series_insert on tcg.price_history_series
 for insert to tcg_api with check((select tcg.is_platform_admin()));

drop policy if exists price_history_points_read on tcg.price_history_points;
create policy price_history_points_read on tcg.price_history_points
 for select to tcg_api using((select tcg.current_user_id()) is not null);
drop policy if exists price_history_points_insert on tcg.price_history_points;
create policy price_history_points_insert on tcg.price_history_points
 for insert to tcg_api with check((select tcg.is_platform_admin()));
-- Only for the same-day refinement in price_history_reader.UPSERT_POINTS_SQL.
drop policy if exists price_history_points_update on tcg.price_history_points;
create policy price_history_points_update on tcg.price_history_points
 for update to tcg_api using((select tcg.is_platform_admin()))
 with check((select tcg.is_platform_admin()));

revoke all on tcg.price_history_files,tcg.price_history_series,tcg.price_history_points
 from public,anon,authenticated,service_role,tcg_api;
grant select,insert,update on tcg.price_history_files to tcg_api;
grant select,insert on tcg.price_history_series to tcg_api;
grant select,insert,update on tcg.price_history_points to tcg_api;

comment on table tcg.price_history_points is
 'Daily price points read back from verified private archives (reference market history, Cardmarket guides). Market history for trend and backtests only: never a Market Value, Store Price, listing price or settlement input.';
comment on table tcg.price_history_series is 'One price series per (source, line, item key, field, currency).';
comment on table tcg.price_history_files is 'Archive files read into price history (DONE) or refused (REJECTED) with the reason.';

-- tcg_api cannot read tcg.reference_history_r2_archives (revoked in 20261026204421). The reader
-- needs only the object identities and recorded hashes; nothing else is returned.
create or replace function tcg_private.reference_history_r2_archive_files()
returns table(archive_id text, archive_object_key text, archive_file_sha256 text,
              manifest_object_key text, manifest_file_sha256 text, row_count bigint,
              content_root_sha256 text, earliest_recorded_at timestamptz,
              latest_recorded_at timestamptz, archived_at timestamptz)
language plpgsql stable security definer set search_path=pg_catalog as $$
begin
 if tcg.current_user_id() is null or not coalesce(tcg.is_platform_admin(),false) then
  raise exception 'Platform administrator required' using errcode='42501';
 end if;
 return query select a.archive_id,a.archive_object_key,a.archive_file_sha256,a.manifest_object_key,
   a.manifest_file_sha256,a.row_count,a.content_root_sha256,a.earliest_recorded_at,
   a.latest_recorded_at,a.archived_at
  from tcg.reference_history_r2_archives a order by a.archived_at,a.archive_id;
end;$$;
revoke all on function tcg_private.reference_history_r2_archive_files() from public,anon,authenticated;
grant execute on function tcg_private.reference_history_r2_archive_files() to tcg_api;

alter table tcg.catalogue_job_runs
  drop constraint if exists catalogue_job_runs_job_check;

alter table tcg.catalogue_job_runs
  add constraint catalogue_job_runs_job_check
  check (job = any(array[
    'REFERENCE_PRICES', 'SHOPIFY_SYNC', 'SEALED_REFERENCE_PRICES',
    'CATALOGUE_COVERAGE', 'CATALOGUE_VALUES', 'CARDMARKET_VALUES',
    'POKEWALLET_PRICES', 'POKEWALLET_DBS_PRICES',
    'POKEWALLET_POKEMON_PRICES', 'ONE_PIECE_OFFICIAL_BASE_GUIDES',
    'CARDTRADER_EXPANSION_GUIDES', 'DROP_RATE_DAILY_MODEL',
    'CARDTRADER_SOURCE_PREFLIGHT',
    'LIBRARY_COVERAGE', 'PSA_CACHE_PURGE',
    'PRICE_HISTORY_BACKFILL'
  ]::text[]));

commit;
