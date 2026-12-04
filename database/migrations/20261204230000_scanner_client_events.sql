-- Scanner client telemetry (video review 4 Dec 2026, item F).
--
-- The 4 Dec recording showed the camera view black for about 26 s, "Start
-- camera" appearing mid-session twice and blank thumbnails, and nothing on the
-- server could say why: no client event was kept. This keeps the smallest
-- record that can: a fixed list of scanner events per scanner session.
--
-- No images, no user or owner id, nothing beyond a random per-session key the
-- scanner makes when it opens. Any signed-in user may insert; only founders
-- (platform admin) may read. Rows older than 30 days are purged by
-- tcg.purge_scanner_client_events(), which the insert route calls.
-- Rollback: drop the function and the table (nothing else refers to them).

begin;

create table if not exists tcg.scanner_client_events (
  id bigint generated always as identity primary key,
  session_key uuid not null,
  event text not null check (event in (
    'CAMERA_STARTED','CAMERA_STOPPED','CAMERA_NO_FRAMES','CAMERA_FRAMES_RESUMED','THUMB_BLANK')),
  reason text check (reason is null or reason in (
    'page_hidden','track_ended','permission','error','closed','user','reopen')),
  seconds integer check (seconds is null or seconds between 0 and 3600),
  kind text check (kind is null or kind in ('photo','reference')),
  at_ms integer not null check (at_ms between 0 and 86400000),
  device_class text not null check (device_class in ('phone','tablet','desktop','unknown')),
  app_version text not null check (length(app_version) between 1 and 40),
  created_at timestamptz not null default now()
);
create index if not exists scanner_client_events_created_idx on tcg.scanner_client_events(created_at);

alter table tcg.scanner_client_events enable row level security;
drop policy if exists scanner_client_events_insert on tcg.scanner_client_events;
create policy scanner_client_events_insert on tcg.scanner_client_events
  for insert with check (tcg.current_user_id() is not null);
drop policy if exists scanner_client_events_read on tcg.scanner_client_events;
create policy scanner_client_events_read on tcg.scanner_client_events
  for select using (tcg.is_platform_admin());

revoke all on tcg.scanner_client_events from public;
grant select, insert on tcg.scanner_client_events to tcg_api;

create or replace function tcg.purge_scanner_client_events()
returns integer
language sql
security definer
set search_path = pg_catalog
as $function$
  with gone as (
    delete from tcg.scanner_client_events
    where created_at < now() - interval '30 days'
    returning 1
  )
  select count(*)::integer from gone
$function$;
revoke all on function tcg.purge_scanner_client_events() from public;
grant execute on function tcg.purge_scanner_client_events() to tcg_api;

commit;
