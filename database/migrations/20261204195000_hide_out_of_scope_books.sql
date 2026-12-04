begin;

-- Hide comics and manga outside the owner's scope from seller screens
-- (owner decision, 4 Dec 2026; plan 13 WP6). Nothing is deleted.
--
-- Scope kept visible:
--   * every Marvel and DC book (single issues, trade paperbacks, hardcovers);
--   * Image and Dark Horse single issues (OTHER_COMICS);
--   * English manga volumes from Viz, Kodansha and Yen Press;
--   * any book a seller holds, whatever it is.
-- Everything else is hidden: about 1,204 of 1,591 books on 4 Dec 2026
-- (547 other-publisher comics, almost all collected editions, and 657 manga
-- from other publishers). No seller held any of them.
--
-- How:
--   * catalogue_product_profiles.identity_status gets one more value,
--     HIDDEN_OUT_OF_SCOPE. The catalogue SQL and the published search index
--     both skip it (catalogue_browser.SOURCE_CTE, catalogue_r2_live.chunk_sql).
--   * tcg.catalogue_scope_hides keeps each hidden book's previous status, so
--     exact barcode look-up still treats it as the book it was, and the hide
--     can be reversed. The existing audit trigger records every change too.
--
-- Reverse one book or all of them:
--   update tcg.catalogue_product_profiles pr
--      set identity_status = h.previous_identity_status, version = pr.version + 1
--     from tcg.catalogue_scope_hides h
--    where h.catalogue_id = pr.catalogue_id and h.restored_at is null
--      and pr.identity_status = 'HIDDEN_OUT_OF_SCOPE';
--   update tcg.catalogue_scope_hides set restored_at = now() where restored_at is null;

alter table tcg.catalogue_product_profiles
    drop constraint catalogue_product_profiles_identity_status_check;
alter table tcg.catalogue_product_profiles
    add constraint catalogue_product_profiles_identity_status_check
    check (identity_status = any (array['LEGACY_UNREVIEWED'::text, 'STRUCTURED'::text,
        'VERIFIED'::text, 'NEEDS_REVIEW'::text, 'HIDDEN_OUT_OF_SCOPE'::text]));

create table tcg.catalogue_scope_hides (
    catalogue_id uuid primary key references tcg.catalogue_products(id),
    previous_identity_status text not null
        check (previous_identity_status <> 'HIDDEN_OUT_OF_SCOPE'),
    reason text not null,
    hidden_at timestamptz not null default pg_catalog.now(),
    restored_at timestamptz
);

comment on table tcg.catalogue_scope_hides is
    'Books hidden from seller screens as outside the owner''s scope (4 Dec 2026). previous_identity_status restores them. Never deleted to tidy up.';

alter table tcg.catalogue_scope_hides enable row level security;
create policy catalogue_scope_hides_read on tcg.catalogue_scope_hides
    for select to tcg_api using ((select tcg.current_user_id()) is not null);
revoke all on tcg.catalogue_scope_hides from public, anon, authenticated;
grant select on tcg.catalogue_scope_hides to tcg_api;

with books as (
    select b.catalogue_id, b.system_code, pr.identity_status,
           coalesce(b.attributes ->> 'book_format', '') as book_format,
           lower(coalesce(b.attributes ->> 'publisher', '')) as publisher
      from tcg.comic_printing_details b
      join tcg.catalogue_product_profiles pr
        on pr.catalogue_id = b.catalogue_id and pr.collectible_type = 'COMIC'
     where pr.identity_status <> 'HIDDEN_OUT_OF_SCOPE'
), out_of_scope as (
    select catalogue_id, identity_status,
           case system_code when 'MANGA' then 'MANGA_PUBLISHER_OUT_OF_SCOPE'
                else 'COMIC_OUT_OF_SCOPE' end as reason
      from books
     where not (system_code in ('MARVEL_COMICS', 'DC_COMICS')
             or (system_code = 'OTHER_COMICS' and book_format = 'SINGLE_ISSUE'
                 and (publisher like '%image%' or publisher like '%dark horse%'))
             or (system_code = 'MANGA'
                 and (publisher like 'viz%' or publisher like '%kodansha%'
                      or publisher like 'yen press%')))
       -- Anything a seller holds stays visible, in any state.
       and not exists (select 1 from tcg.inventory_items i where i.catalogue_id = books.catalogue_id)
)
insert into tcg.catalogue_scope_hides (catalogue_id, previous_identity_status, reason)
select catalogue_id, identity_status, reason from out_of_scope;

update tcg.catalogue_product_profiles pr
   set identity_status = 'HIDDEN_OUT_OF_SCOPE', version = pr.version + 1
  from tcg.catalogue_scope_hides h
 where h.catalogue_id = pr.catalogue_id and h.restored_at is null;

do $check$
begin
    if exists (select 1 from tcg.catalogue_scope_hides h
                 join tcg.inventory_items i on i.catalogue_id = h.catalogue_id) then
        raise exception 'A hidden book is held by a seller';
    end if;
end
$check$;

commit;
