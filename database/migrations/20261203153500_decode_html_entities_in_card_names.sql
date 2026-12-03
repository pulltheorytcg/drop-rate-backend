-- Fix 5 (video scan-and-sell review, 3 Dec 2026): card names stored with HTML
-- entities ("Kid &amp; Killer", "Babidi&#039;s Spaceship"). They break name
-- matching ("Kid & Killer" vs "Kid &amp; Killer" scores 0.833 < 0.85, so a
-- correct CardSight answer is refused) and show "&amp;" to sellers.
--
-- Read-only survey of production on 3 Dec 2026 (every text name column in tcg
-- that sellers see or matching uses):
--   tcg.reference_cards.name      111 rows: Punk Records One Piece "&amp;"
--                                 (42 English + 11 Japanese) and Bandai Official
--                                 Fusion World "&#039;" (58 English); 18 of the
--                                 Fusion rows carry a rarity receipt whose
--                                 reference_identity.name repeats the encoded name
--   tcg.catalogue_products.name     2 rows: 4267a33f-... "Kid &amp; Killer"
--                                 (EB01-003_p2), fd2b006e-... "Chaka &amp; Pell"
--                                 (EB04-023); both copied from Punk Records rows
--   reference_cards.rarity/set_id, reference_sets.name,
--   reference_sealed_products.name, catalogue_products.set_name/variant/rarity,
--   card_gameplay_identities, comic_printing_details, reference_figure_products,
--   taxonomy_values: 0 rows.
-- The importers now decode at ingest (backend/app/html_text.py), so this is a
-- one-off repair of what is already stored.
--
-- What changes (and nothing else):
--   * tcg.catalogue_products.name, set_name: decoded, only on rows where the
--     decoded text differs. Audited by the existing catalogue_audit trigger.
--   * tcg.reference_cards.name: decoded, only on rows where the decoded text
--     differs. reference_cards has no audit trigger, so one tcg.audit_events
--     row per changed card is written here (entity_type 'reference_cards',
--     entity_id = md5 of the primary key as a uuid, old and new values).
--   * On those same reference_cards rows only: the Fusion World rarity receipt
--     evidence.rarity_reference.reference_identity.name, when it equals the old
--     name exactly, gets the decoded name. The receipt binds the row's own
--     identity (fusion_official_rarity.verified_base_reference compares it with
--     the row); without this the 18 verified C/UC rarities would stop counting
--     as verified and the writer never rewrites an existing receipt.
--   * refreshed_at is left alone: this is not a provider refresh.
--   * Not changed: price quotes (reference_market_prices, reference_catalogue_prices,
--     graded_asking_checks) whose reference_identity holds the old name. Those
--     are observations; the daily guide run rewrites them from the row's name.
--     Until it does, the affected cards' Cardmarket guide price is not shown
--     where the identity check applies (59 + 7 + 2 rows on 3 Dec).
--     Recognition history (recognition_candidates, recognition_runs) is history
--     and is not rewritten.
--
-- Unique constraints: catalogue_products is unique on (id) and (identity_key);
-- reference_cards on (provider, system_code, language, provider_id). None
-- contains the name, so a decoded name cannot collide. As an extra guard, a
-- catalogue product is left alone (and reported by NOTICE) if another product
-- with the same type, game, language, number, set and variant already has the
-- decoded name: the two would then look identical and need a human merge.
-- Production on 3 Dec: no such product.
--
-- Idempotent: every statement only touches rows whose text still changes when
-- decoded, so a second run changes nothing and writes no audit rows.
-- Runs as the table owner (postgres); tcg_api grants are not involved.
--
-- Dry run (read-only, paste into the SQL editor; uses the same decoder body):
--   begin;
--   <the "create function pg_temp.fix5_decode_entities" statement below>
--   select 'catalogue_products' as tbl, id::text as key, name as old_name,
--          pg_temp.fix5_decode_entities(name) as new_name
--     from tcg.catalogue_products
--    where strpos(name, '&') > 0 and name <> pg_temp.fix5_decode_entities(name)
--   union all
--   select 'reference_cards', provider||' / '||language||' / '||provider_id, name,
--          pg_temp.fix5_decode_entities(name)
--     from tcg.reference_cards
--    where strpos(name, '&') > 0 and name <> pg_temp.fix5_decode_entities(name)
--   order by 1, 2;
--   rollback;
-- Expected on 3 Dec 2026: 2 catalogue_products rows, 111 reference_cards rows.

begin;

set local tcg.request_id = 'migration:20261203153500_decode_html_entities_in_card_names';

-- Session-only helper: gone when the migration's connection closes. Decodes
-- the entities seen in provider feeds (numeric, hex and the five XML names plus
-- nbsp), up to three passes for double-encoded text, matching
-- backend/app/html_text.decode_entities. An invalid code point is left as is.
create function pg_temp.fix5_decode_entities(p text) returns text
language plpgsql immutable as $fn$
declare
  v text := p;
  prev text;
  m text[];
  ent text;
  code bigint;
  rep text;
begin
  if v is null or strpos(v, '&') = 0 then
    return v;
  end if;
  for pass in 1..3 loop
    prev := v;
    for m in select regexp_matches(prev,
        '&(#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|amp|quot|apos|lt|gt|nbsp);', 'g') loop
      ent := m[1];
      rep := null;
      if ent ~ '^#[xX]' then
        code := ('x' || lpad(substr(ent, 3), 8, '0'))::bit(32)::bigint;
      elsif ent ~ '^#' then
        code := substr(ent, 2)::bigint;
      else
        code := null;
        rep := case ent when 'amp' then '&' when 'quot' then '"' when 'apos' then ''''
                        when 'lt' then '<' when 'gt' then '>' when 'nbsp' then chr(160) end;
      end if;
      if code is not null and code between 1 and 1114111
         and code not between 55296 and 57343 then
        rep := chr(code::int);
      end if;
      if rep is not null then
        v := replace(v, '&' || ent || ';', rep);
      end if;
    end loop;
    exit when v = prev;
  end loop;
  return v;
end
$fn$;

-- 1. Catalogue products (audited by trigger catalogue_audit).
do $report$
declare r record;
begin
  for r in
    select c.id, c.name, pg_temp.fix5_decode_entities(c.name) as decoded, d.id as other_id
      from tcg.catalogue_products c
      join tcg.catalogue_products d
        on d.id <> c.id and d.name = pg_temp.fix5_decode_entities(c.name)
       and d.product_type = c.product_type and d.game = c.game
       and d.language is not distinct from c.language
       and d.card_number is not distinct from c.card_number
       and d.set_name is not distinct from pg_temp.fix5_decode_entities(c.set_name)
       and d.variant is not distinct from c.variant
     where strpos(c.name, '&') > 0 and c.name <> pg_temp.fix5_decode_entities(c.name)
  loop
    raise notice 'fix5: catalogue product % (%) left alone: % already has "%"',
      r.id, r.name, r.other_id, r.decoded;
  end loop;
end
$report$;

update tcg.catalogue_products c
   set name = pg_temp.fix5_decode_entities(c.name),
       set_name = pg_temp.fix5_decode_entities(c.set_name)
 where ((strpos(c.name, '&') > 0 and c.name <> pg_temp.fix5_decode_entities(c.name))
     or (strpos(c.set_name, '&') > 0 and c.set_name <> pg_temp.fix5_decode_entities(c.set_name)))
   and not exists (
     select 1 from tcg.catalogue_products d
      where d.id <> c.id and d.name = pg_temp.fix5_decode_entities(c.name)
        and d.product_type = c.product_type and d.game = c.game
        and d.language is not distinct from c.language
        and d.card_number is not distinct from c.card_number
        and d.set_name is not distinct from pg_temp.fix5_decode_entities(c.set_name)
        and d.variant is not distinct from c.variant);

-- 2. Reference cards, with an explicit audit row per changed card.
with target as (
  select r.provider, r.system_code, r.language, r.provider_id,
         r.name as old_name, pg_temp.fix5_decode_entities(r.name) as new_name,
         r.evidence #>> '{rarity_reference,reference_identity,name}' as old_receipt_name
    from tcg.reference_cards r
   where strpos(r.name, '&') > 0 and r.name <> pg_temp.fix5_decode_entities(r.name)
), changed as (
  update tcg.reference_cards r
     set name = t.new_name,
         evidence = case
           when jsonb_typeof(r.evidence #> '{rarity_reference,reference_identity}') = 'object'
            and r.evidence #>> '{rarity_reference,reference_identity,name}' = t.old_name
           then jsonb_set(r.evidence, '{rarity_reference,reference_identity,name}', to_jsonb(t.new_name))
           else r.evidence end
    from target t
   where r.provider = t.provider and r.system_code = t.system_code
     and r.language = t.language and r.provider_id = t.provider_id
     and r.name = t.old_name
  returning r.provider, r.system_code, r.language, r.provider_id, t.old_name, r.name as new_name,
            t.old_receipt_name, r.evidence #>> '{rarity_reference,reference_identity,name}' as new_receipt_name
)
insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
select session_user::text,
       current_setting('tcg.request_id', true),
       'UPDATE',
       'reference_cards',
       md5(c.provider || chr(31) || c.system_code || chr(31) || c.language || chr(31) || c.provider_id)::uuid,
       jsonb_build_object('provider', c.provider, 'system_code', c.system_code, 'language', c.language,
                          'provider_id', c.provider_id, 'name', c.old_name,
                          'rarity_receipt_name', c.old_receipt_name),
       jsonb_build_object('provider', c.provider, 'system_code', c.system_code, 'language', c.language,
                          'provider_id', c.provider_id, 'name', c.new_name,
                          'rarity_receipt_name', c.new_receipt_name,
                          'reason', 'HTML_ENTITY_DECODE_FIX5')
  from changed c;

-- 3. Report what is left (expected: nothing).
do $check$
declare n_catalogue int; n_reference int;
begin
  select count(*) into n_catalogue from tcg.catalogue_products
   where strpos(name, '&') > 0 and name <> pg_temp.fix5_decode_entities(name);
  select count(*) into n_reference from tcg.reference_cards
   where strpos(name, '&') > 0 and name <> pg_temp.fix5_decode_entities(name);
  raise notice 'fix5: names still encoded after repair: catalogue_products %, reference_cards %',
    n_catalogue, n_reference;
end
$check$;

drop function pg_temp.fix5_decode_entities(text);

commit;
