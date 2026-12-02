-- Plan 22 / Live Check (owner approved 1 Dec 2026): one dedicated Supabase
-- login may READ the card pictures in the private bucket, nothing else.
-- No insert/update/delete policy exists on storage.objects, so it cannot
-- write or remove files; signed-in users have no access to the tcg schemas.
-- Applied to production on 1 Dec 2026 (version 20261201182902).
-- Plain Postgres (CI) has no Supabase storage schema: then this is a no-op.
do $$
begin
  if to_regclass('storage.objects') is null then
    raise notice 'storage.objects absent (not Supabase); Live Check policy skipped';
    return;
  end if;
  if not exists (select 1 from pg_policies where schemaname='storage' and tablename='objects'
                 and policyname='live_check_reads_card_pictures') then
    create policy live_check_reads_card_pictures on storage.objects
      for select to authenticated
      using (
        bucket_id = 'drop-rate-private'
        and name like 'drop-rate/private-media/%'
        and auth.uid() = '51cf655d-95bb-4c91-a7f0-8294fdb1bcfe'::uuid
      );
  end if;
end $$;
