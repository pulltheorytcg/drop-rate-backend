-- Plan 22 (1 Dec 2026): Drop Rate's private files move from Cloudflare R2 to
-- Supabase Storage. Same bucket name as R2, so every stored object key and
-- database pointer (e.g. tcg.reference_history_r2_archives.storage_bucket)
-- stays valid.
--
-- Private: no public URL, and deliberately NO storage.objects policies, so
-- anon/authenticated API callers cannot list, read or write it. Only the
-- app's S3 access key (service level) reaches it; browsers get short-lived
-- signed links from the backend exactly as before.
--
-- 200 MB per object: reference-history archives may reach ~130 MB. The
-- project-wide upload limit (dashboard setting) must be at least this.
-- Idempotent; never changes or deletes an existing bucket's contents.
-- Plain Postgres (CI) has no Supabase storage schema: then this is a no-op.
do $$
begin
  if to_regclass('storage.buckets') is null then
    raise notice 'storage.buckets absent (not Supabase); plan 22 bucket skipped';
    return;
  end if;
  insert into storage.buckets (id, name, public, file_size_limit)
  values ('drop-rate-private', 'drop-rate-private', false, 209715200)
  on conflict (id) do nothing;
  if exists (select 1 from storage.buckets where id = 'drop-rate-private' and public) then
    raise exception 'drop-rate-private must stay private';
  end if;
end $$;
