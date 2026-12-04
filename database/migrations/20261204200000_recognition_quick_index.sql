-- Package 24-D part 1: the scanner's instant guess searches the whole stored
-- picture index (tcg.recognition_provider_reference_fingerprints), not only the
-- newest 10,000 verified reference rows.
--
-- A Hamming-distance search cannot use an ordinary index, so each API process
-- keeps one compact copy of the fingerprints (recognition_quick_index.py) and
-- the database is only asked for:
--   1. pages of rows after a (updated_at, id) stamp, at most 2,000 a call,
--      through the new index below (the first build after a start, then only
--      what changed since);
--   2. the name, number, set and picture of at most 8 rows by primary key.
-- Neither function can read the whole table in one call: the planner is left
-- only the index paths (see the settings on each function).
--
-- Additive only: one index and two read-only functions. No table, row, policy
-- or grant on existing objects changes. The fingerprints are of public
-- reference pictures; sellers already reach them per game through
-- tcg.recognition_provider_reference_visual_hints.
begin;

create index if not exists recognition_provider_reference_fingerprints_stamp_idx
    on tcg.recognition_provider_reference_fingerprints(
        fingerprint_version,updated_at,id
    );

create or replace function tcg.recognition_quick_index_page(
    p_after_updated_at timestamptz,
    p_after_id uuid,
    p_limit integer default 2000
)
returns table(
    id uuid,
    system_code text,
    card_number text,
    source_hashes bit(256)[],
    updated_at timestamptz,
    version integer
)
language sql
stable
security definer
set search_path=pg_catalog
-- The planner may not choose to read and sort the whole table (it would for a
-- small table or a large page): only the ordered index scan is left, which
-- stops after the page's rows.
set enable_seqscan=off
set enable_bitmapscan=off
as $$
    select
        page.id,
        page.system_code,
        c.card_number,
        page.source_hashes,
        page.updated_at,
        page.version
    from (
        select rf.*
        from tcg.recognition_provider_reference_fingerprints rf
        where rf.fingerprint_version='dhash16-multicrop-rotate-v1'
          and (rf.updated_at,rf.id) > (
              coalesce(p_after_updated_at,'-infinity'::timestamptz),
              coalesce(p_after_id,'00000000-0000-0000-0000-000000000000'::uuid)
          )
        order by rf.updated_at,rf.id
        limit least(greatest(coalesce(p_limit,2000),1),2000)
    ) page
    left join tcg.reference_cards c
      on c.provider=page.provider
     and c.system_code=page.system_code
     and c.language=page.language
     and c.provider_id=page.provider_id
    order by page.updated_at,page.id
$$;

create or replace function tcg.recognition_quick_index_cards(p_ids uuid[])
returns table(
    id uuid,
    provider text,
    system_code text,
    language text,
    provider_id text,
    set_id text,
    set_name text,
    name text,
    card_number text,
    rarity text,
    finish text,
    image_url text,
    current boolean
)
language sql
stable
security definer
set search_path=pg_catalog
set enable_seqscan=off
as $$
    select
        rf.id,
        rf.provider,
        rf.system_code,
        rf.language,
        rf.provider_id,
        c.set_id,
        s.name as set_name,
        c.name,
        c.card_number,
        c.rarity,
        c.finish,
        c.image_url,
        -- The same rule the scan's own lookup applies: the fingerprint is of
        -- the card's present picture and the set is released.
        (c.image_url=rf.image_url
         and (s.release_date is null or s.release_date<=current_date)) as current
    from unnest((coalesce(p_ids,array[]::uuid[]))[1:8]) wanted(id)
    join tcg.recognition_provider_reference_fingerprints rf
      on rf.id=wanted.id
    join tcg.reference_cards c
      on c.provider=rf.provider
     and c.system_code=rf.system_code
     and c.language=rf.language
     and c.provider_id=rf.provider_id
    join tcg.reference_sets s
      on s.provider=c.provider
     and s.system_code=c.system_code
     and s.language=c.language
     and s.set_id=c.set_id
$$;

revoke all on function tcg.recognition_quick_index_page(timestamptz,uuid,integer)
    from public,anon,authenticated,service_role;
grant execute on function tcg.recognition_quick_index_page(timestamptz,uuid,integer)
    to tcg_api;
revoke all on function tcg.recognition_quick_index_cards(uuid[])
    from public,anon,authenticated,service_role;
grant execute on function tcg.recognition_quick_index_cards(uuid[])
    to tcg_api;

commit;
