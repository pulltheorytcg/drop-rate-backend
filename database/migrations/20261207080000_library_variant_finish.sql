-- Library printings get a real finish in "variant", never the provider id (7 Dec 2026).
--
-- 105 catalogue cards made from library printings had a provider id in variant
-- ("428018:BT18-004.png", "583901:FP-045", "OP10-111_p1", "sv02-265"), or an art treatment
-- ("Base", "Parallel"). Every price job reads variant as the physical finish, so these cards could
-- never be priced, and sellers' sheets printed the id. From now on a library printing becomes a
-- catalogue card with:
--   * variant = the finish when the library makes it certain (tcg.reference_certain_finish:
--     Pokemon, when the printing's own quotes name exactly one finish; One Piece set cards by
--     rarity, parallels Foil, promos never assumed; Dragon Ball SR/SPR/SCR/SEC/GDR Foil),
--     otherwise 'Unknown', which never prices;
--   * identity_key = provider, printing id, language and finish, so a base card and its _p1
--     parallel never merge, nor do two 'Unknown' printings;
--   * the printing id in the profile and in a VERIFIED mapping written in the same transaction.
-- The seller picks an 'Unknown' finish with tcg.set_inventory_finish (POST /api/v1/inventory/{id}/finish):
-- the copy moves to that finish's card of the same printing. Owner or founder only; refused for a
-- copy for sale, reserved, sold or linked to any channel; idempotent; audited.
--
-- Existing cards are unchanged here (the backfill is a separate migration). Nothing is deleted.

begin;

-- 1. The finish a library printing certainly has, or null when only the seller can tell.
create or replace function tcg.reference_certain_finish(
    p_provider text, p_system text, p_language text, p_provider_id text)
returns text
language plpgsql
stable
security definer
set search_path to ''
as $certain$
declare
    v_rarity text;
    v_code text;
    v_finishes text[];
begin
    select upper(regexp_replace(coalesce(c.rarity,''),'[^A-Za-z]','','g')),
           upper(substring(coalesce(c.rarity,'') from '\[([A-Za-z]+)\]'))
      into v_rarity, v_code
      from tcg.reference_cards c
     where c.provider=p_provider and c.system_code=p_system and c.language=p_language
       and c.provider_id=p_provider_id;
    if not found then
        return null;
    end if;
    if p_system='POKEMON_TCG' then
        -- Certain only when the printing's own market quotes name exactly one finish.
        select array_agg(distinct f) into v_finishes from (
            select case lower(btrim(q->>'finish'))
                       when 'normal' then 'Normal'
                       when 'holofoil' then 'Holofoil' when 'holo' then 'Holofoil'
                       when 'reverse holofoil' then 'Reverse Holofoil'
                   end as f
              from tcg.reference_market_prices x
              cross join lateral jsonb_array_elements(coalesce(x.quotes,'[]'::jsonb)) q
             where x.provider=p_provider and x.system_code=p_system and x.language=p_language
               and x.provider_id=p_provider_id) s
         where f is not null;
        if coalesce(array_length(v_finishes,1),0)=1 then
            return v_finishes[1];
        end if;
        return null;
    elsif p_system='ONE_PIECE_CARD_GAME' then
        -- A set card's parallel is the foil alternate art; promos (P-...) are never assumed.
        if p_provider_id ~ '^(OP|EB|ST|PRB)[0-9]{2}-[0-9]{3}_p[0-9]+$' then
            return 'Foil';
        end if;
        if p_provider_id ~ '^P-' then
            return null;
        end if;
        return case v_rarity
            when 'COMMON' then 'Normal' when 'C' then 'Normal'
            when 'UNCOMMON' then 'Normal' when 'UC' then 'Normal'
            when 'LEADER' then 'Normal' when 'L' then 'Normal'
            when 'RARE' then 'Foil' when 'R' then 'Foil'
            when 'SUPERRARE' then 'Foil' when 'SR' then 'Foil'
            when 'SECRETRARE' then 'Foil' when 'SEC' then 'Foil'
        end;
    elsif p_system in ('DRAGON_BALL_SUPER_MASTERS','DRAGON_BALL_SUPER_FUSION_WORLD') then
        -- Only rarities printed foil-only are certain; commons to rares come in both.
        if v_code in ('SR','SPR','SCR','SEC','GDR') then
            return 'Foil';
        end if;
        return null;
    end if;
    return null;
end
$certain$;

revoke all on function tcg.reference_certain_finish(text,text,text,text)
from public,anon,authenticated,service_role;

-- 2. One library printing becomes (or finds) its catalogue card. Variant is the certain finish or
--    'Unknown', never the provider id; the printing id lives in identity_key, the profile's
--    printing_code and a VERIFIED mapping written here, in the same transaction.
create or replace function tcg.materialize_reference_printing(
    p_provider text, p_system text, p_language text, p_provider_id text, p_attributes jsonb default '{}'::jsonb)
returns uuid
language plpgsql
security definer
set search_path to ''
as $printing$
declare
    v_user uuid := tcg.current_user_id();
    v_ref record;
    v_id uuid;
    v_game text;
    v_finish text;
    v_variant text;
    v_key text;
begin
    if v_user is null or coalesce(tcg.current_access_role(),'') not in ('PLATFORM_ADMIN','OWNER') then
        raise exception 'Owner access required' using errcode='42501';
    end if;
    select c.*, s.name as reference_set_name into v_ref
      from tcg.reference_cards c
      join tcg.reference_sets s
        on s.provider=c.provider and s.system_code=c.system_code and s.language=c.language and s.set_id=c.set_id
     where c.provider=p_provider and c.system_code=p_system and c.language=p_language
       and c.provider_id=p_provider_id and btrim(c.card_number)<>''
       and (s.release_date is null or s.release_date<=current_date);
    if not found then
        raise exception 'Reference printing not found' using errcode='P0002';
    end if;
    v_game := case p_system
        when 'POKEMON_TCG' then 'Pokemon' when 'ONE_PIECE_CARD_GAME' then 'One Piece'
        when 'DRAGON_BALL_SUPER_MASTERS' then 'Dragon Ball Super Masters'
        when 'DRAGON_BALL_SUPER_FUSION_WORLD' then 'Dragon Ball Super Fusion World'
        when 'NARUTO_KAYOU' then 'Naruto Kayou' when 'NARUTO_BANDAI_LEGACY' then 'Naruto Bandai Legacy'
        when 'NARUTO_BANDAI' then 'Naruto Bandai' when 'YUGIOH' then 'Yu-Gi-Oh!'
        when 'RIFTBOUND' then 'Riftbound' when 'DISNEY_LORCANA' then 'Disney Lorcana' end;
    if v_game is null then
        raise exception 'Unsupported reference system' using errcode='23514';
    end if;

    -- The printing's own catalogue card, if one is already linked.
    select m.catalogue_id into v_id
      from tcg.provider_catalogue_mappings m
      join tcg.catalogue_products p on p.id=m.catalogue_id
      join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
     where m.source_provider=p_provider and m.system_code=p_system
       and m.provider_entity_type='CARD_PRINTING' and m.provider_id=p_provider_id
       and m.provider_variant_key='' and m.provider_language=p_language and m.match_status='VERIFIED'
       and pr.system_code=p_system and p.language=p_language and p.card_number=v_ref.card_number;
    if v_id is not null then
        return v_id;
    end if;

    v_finish := tcg.reference_certain_finish(p_provider, p_system, p_language, p_provider_id);
    v_variant := coalesce(v_finish, 'Unknown');
    v_key := 'library-printing:v2:' || lower(p_system) || ':' || lower(p_provider) || ':'
             || lower(p_provider_id) || ':' || lower(p_language) || ':' || lower(v_variant);
    insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name,card_number,variant,rarity,language)
    values(v_key,'CARD',v_game,v_ref.name,v_ref.reference_set_name,v_ref.card_number,v_variant,
           coalesce(nullif(v_ref.rarity,''),'Unknown'),p_language)
    on conflict(identity_key) do nothing;
    select p.id into v_id from tcg.catalogue_products p where p.identity_key=v_key;
    if v_id is null or not exists(select 1 from tcg.catalogue_products p where p.id=v_id and p.game=v_game
            and p.language=p_language and p.card_number=v_ref.card_number) then
        raise exception 'Existing reference identity conflicts' using errcode='23514';
    end if;
    insert into tcg.catalogue_product_profiles(catalogue_id,system_code,collectible_type,identity_status,
        set_code,printing_code,attributes)
    values(v_id,p_system,'CARD','NEEDS_REVIEW',v_ref.set_id,p_provider_id,
        coalesce(p_attributes,'{}'::jsonb) || jsonb_build_object('provider',p_provider,'provider_id',p_provider_id,
          'provider_language',p_language,'finish',v_variant,'finish_certain',v_finish is not null,
          'selected_by_user_id',v_user,'reference_evidence',v_ref.evidence,'requires_canonical_review',true))
    on conflict(catalogue_id) do nothing;
    if not exists(select 1 from tcg.catalogue_product_profiles pr where pr.catalogue_id=v_id and pr.system_code=p_system) then
        raise exception 'Existing profile conflicts' using errcode='23514';
    end if;
    insert into tcg.provider_catalogue_mappings(
        catalogue_id, system_code, source_provider, provider_entity_type, provider_id, provider_variant_key,
        provider_language, source_reference, match_status, verification_basis, confidence, verified_by_user_id,
        verified_at, metadata)
    values(v_id, p_system, p_provider, 'CARD_PRINTING', p_provider_id, '', p_language, null,
           'VERIFIED', 'HUMAN', 1, v_user, clock_timestamp(),
           jsonb_build_object('source','LIBRARY_PRINTING_SELECTED','finish',v_variant))
    on conflict(source_provider,provider_entity_type,provider_id,provider_variant_key,provider_language) do nothing;
    if not exists(select 1 from tcg.provider_catalogue_mappings m
                   where m.source_provider=p_provider and m.provider_entity_type='CARD_PRINTING'
                     and m.provider_id=p_provider_id and m.provider_variant_key='' and m.provider_language=p_language
                     and m.catalogue_id=v_id and m.match_status='VERIFIED') then
        raise exception 'Provider printing was mapped concurrently to a different catalogue identity'
            using errcode='23514';
    end if;
    return v_id;
end
$printing$;

revoke all on function tcg.materialize_reference_printing(text,text,text,text,jsonb)
from public,anon,authenticated,service_role;
grant execute on function tcg.materialize_reference_printing(text,text,text,text,jsonb) to tcg_api;

-- 3. The scanner's reference correction keeps its run checks and uses (2).
create or replace function tcg.select_recognition_reference(
    p_run_id uuid, p_provider text, p_system text, p_language text, p_provider_id text)
returns uuid
language plpgsql
security definer
set search_path to 'pg_catalog'
as $select$
declare
    v_user uuid := tcg.current_user_id();
begin
    if v_user is null or coalesce(tcg.current_access_role(),'') not in ('PLATFORM_ADMIN','OWNER') then
        raise exception 'Owner access required' using errcode='42501';
    end if;
    if not exists (
        select 1 from tcg.recognition_runs r join tcg.owner_memberships m on m.owner_id=r.owner_id
         where r.id=p_run_id and m.user_id=v_user and m.active
           and r.status in ('EXACT_CANDIDATE','NEEDS_REVIEW','NO_MATCH','FAILED')) then
        raise exception 'Completed owner scan required' using errcode='42501';
    end if;
    return tcg.materialize_reference_printing(p_provider, p_system, p_language, p_provider_id,
        jsonb_build_object('source','HUMAN_SELECTED_REFERENCE','recognition_run_id',p_run_id));
end
$select$;

revoke all on function tcg.select_recognition_reference(uuid,text,text,text,text)
from public,anon,authenticated,service_role;
grant execute on function tcg.select_recognition_reference(uuid,text,text,text,text) to tcg_api;

-- 4. A seller picks the finish of a card added as 'Unknown'. The copy moves to that finish's own
--    catalogue card of the same printing (made here if needed). Owner or founder only; never for a
--    copy that is for sale, reserved, sold or linked to any channel; idempotent; audited. Owner,
--    cost, price and history are unchanged; identity_confirmed keeps its value.
create or replace function tcg.set_inventory_finish(p_inventory_id uuid, p_finish text)
returns uuid
language plpgsql
security definer
set search_path to ''
as $finish$
declare
    v_user uuid := tcg.current_user_id();
    v_item record;
    v_map record;
    v_allowed text[];
    v_target uuid;
    v_key text;
begin
    if v_user is null then
        raise exception 'Sign in required' using errcode='42501';
    end if;
    select i.id, i.owner_id, i.catalogue_id, i.status, i.sale_intent, i.identity_confirmed,
           p.game, p.name, p.set_name, p.card_number, p.variant, p.rarity, p.language,
           pr.system_code, pr.set_code, pr.printing_code, pr.attributes
      into v_item
      from tcg.inventory_items i
      join tcg.catalogue_products p on p.id=i.catalogue_id
      join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
     where i.id=p_inventory_id
       for update of i;
    if not found then
        raise exception 'Card not found' using errcode='P0002';
    end if;
    if not exists(select 1 from tcg.owner_memberships m
                   where m.owner_id=v_item.owner_id and m.user_id=v_user and m.active)
       and coalesce(tcg.current_access_role(),'')<>'PLATFORM_ADMIN' then
        raise exception 'Only the card''s owner can choose its finish' using errcode='42501';
    end if;
    v_allowed := case v_item.system_code
        when 'POKEMON_TCG' then array['Normal','Holofoil','Reverse Holofoil']
        when 'ONE_PIECE_CARD_GAME' then array['Normal','Foil']
        when 'DRAGON_BALL_SUPER_MASTERS' then array['Normal','Foil']
        when 'DRAGON_BALL_SUPER_FUSION_WORLD' then array['Normal','Foil'] end;
    if v_allowed is null or not (p_finish = any(v_allowed)) then
        raise exception 'That finish does not exist for this game' using errcode='22023';
    end if;
    if v_item.variant = p_finish then
        return v_item.catalogue_id;
    end if;
    if v_item.variant <> 'Unknown' then
        raise exception 'This card''s finish is already set' using errcode='23514';
    end if;
    if v_item.status in ('SOLD','RESERVED') or v_item.sale_intent='FOR_SALE'
       or exists(select 1 from tcg.shopify_inventory_links l where l.inventory_id=v_item.id)
       or exists(select 1 from tcg.ebay_inventory_links l where l.inventory_id=v_item.id)
       or exists(select 1 from tcg.whatnot_inventory_links l where l.inventory_id=v_item.id)
       or exists(select 1 from tcg.listing_inventory_members l where l.inventory_id=v_item.id) then
        raise exception 'Choose the finish before the card is for sale or listed' using errcode='23514';
    end if;
    select m.* into v_map
      from tcg.provider_catalogue_mappings m
     where m.catalogue_id=v_item.catalogue_id and m.provider_entity_type='CARD_PRINTING'
       and m.match_status='VERIFIED' and m.provider_variant_key=''
     limit 1;
    if not found then
        raise exception 'This card is not linked to an exact library printing' using errcode='23514';
    end if;

    -- The printing's card in that finish, if it exists.
    select m.catalogue_id into v_target
      from tcg.provider_catalogue_mappings m
      join tcg.catalogue_products p on p.id=m.catalogue_id
     where m.source_provider=v_map.source_provider and m.provider_entity_type='CARD_PRINTING'
       and m.provider_id=v_map.provider_id and m.provider_language=v_map.provider_language
       and m.match_status='VERIFIED' and p.variant=p_finish
     limit 1;
    if v_target is null then
        v_key := 'library-printing:v2:' || lower(v_map.system_code) || ':' || lower(v_map.source_provider) || ':'
                 || lower(v_map.provider_id) || ':' || lower(v_map.provider_language) || ':' || lower(p_finish);
        insert into tcg.catalogue_products(identity_key,product_type,game,name,set_name,card_number,variant,rarity,language)
        values(v_key,'CARD',v_item.game,v_item.name,v_item.set_name,v_item.card_number,p_finish,v_item.rarity,v_item.language)
        on conflict(identity_key) do nothing;
        select p.id into v_target from tcg.catalogue_products p where p.identity_key=v_key;
        insert into tcg.catalogue_product_profiles(catalogue_id,system_code,collectible_type,identity_status,
            set_code,printing_code,attributes)
        values(v_target,v_item.system_code,'CARD','NEEDS_REVIEW',v_item.set_code,v_item.printing_code,
            coalesce(v_item.attributes,'{}'::jsonb) || jsonb_build_object('finish',p_finish,'finish_certain',false,
              'finish_picked_by_user_id',v_user))
        on conflict(catalogue_id) do nothing;
        insert into tcg.provider_catalogue_mappings(
            catalogue_id, system_code, source_provider, provider_entity_type, provider_id, provider_variant_key,
            provider_language, source_reference, match_status, verification_basis, confidence, verified_by_user_id,
            verified_at, metadata)
        values(v_target, v_map.system_code, v_map.source_provider, 'CARD_PRINTING', v_map.provider_id, p_finish,
               v_map.provider_language, null, 'VERIFIED', 'HUMAN', 1, v_user, clock_timestamp(),
               jsonb_build_object('source','SELLER_PICKED_FINISH','finish',p_finish))
        on conflict(source_provider,provider_entity_type,provider_id,provider_variant_key,provider_language) do nothing;
        if not exists(select 1 from tcg.provider_catalogue_mappings m
                       where m.catalogue_id=v_target and m.provider_id=v_map.provider_id
                         and m.provider_variant_key=p_finish and m.match_status='VERIFIED') then
            raise exception 'This finish was linked concurrently; try again' using errcode='23514';
        end if;
    end if;

    update tcg.inventory_items set catalogue_id=v_target, version=version+1, updated_at=now()
     where id=v_item.id;
    -- Moving the copy clears identity_confirmed (trigger); the pick does not change it.
    if v_item.identity_confirmed then
        update tcg.inventory_items set identity_confirmed=true where id=v_item.id;
    end if;
    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values ('user:' || v_user::text, null, 'INVENTORY_FINISH_PICKED', 'inventory_items', v_item.id,
            jsonb_build_object('catalogue_id', v_item.catalogue_id, 'finish', 'Unknown'),
            jsonb_build_object('catalogue_id', v_target, 'finish', p_finish,
                               'printing', v_map.source_provider || ':' || v_map.provider_language || ':' || v_map.provider_id));
    return v_target;
end
$finish$;

revoke all on function tcg.set_inventory_finish(uuid,text) from public,anon,authenticated,service_role;
grant execute on function tcg.set_inventory_finish(uuid,text) to tcg_api;

-- 5. The scanner's provider candidate confirmation: finish, not art treatment.
create or replace function tcg.materialize_recognition_provider_candidate(
    p_run_id uuid,
    p_candidate_id uuid,
    p_min_score numeric default 0.82
)
returns table(
    catalogue_id uuid,
    catalogue_created boolean,
    mapping_created boolean,
    replayed boolean
)
language plpgsql
security definer
set search_path=pg_catalog
as $function$
declare
    v_user_id uuid;
    v_candidate record;
    v_reference record;
    v_existing_mapping uuid;
    v_catalogue_id uuid;
    v_catalogue_created boolean := false;
    v_mapping_created boolean := false;
    v_identity_key text;
    v_game text;
    v_expected_system text;
    v_reference_number text;
    v_signal_number text;
    v_snapshot_number text;
    v_observed_number text;
    v_observed_number_confidence numeric;
    v_set_name text;
    v_variant text;
    v_rarity text;
    v_profile_system text;
begin
    v_user_id := tcg.current_user_id();
    if v_user_id is null then
        raise exception using
            errcode='42501',
            message='Authenticated user context is required';
    end if;

    if tcg.current_access_role() not in ('PLATFORM_ADMIN','OWNER') then
        raise exception using
            errcode='42501',
            message='Active Drop Rate owner access is required';
    end if;

    select
        r.owner_id,
        r.status,
        r.system_code,
        r.ai_observation,
        r.top_catalogue_id,
        c.id as candidate_id,
        c.source_kind,
        c.system_code as candidate_system_code,
        c.catalogue_id as candidate_catalogue_id,
        c.provider,
        c.provider_id,
        c.provider_language,
        c.rank,
        c.score,
        c.hard_rejected,
        c.signals,
        c.candidate_snapshot
    into v_candidate
    from tcg.recognition_runs r
    join tcg.recognition_candidates c on c.run_id=r.id
    where r.id=p_run_id
      and c.id=p_candidate_id
    for update of r,c;

    if not found then
        raise exception using
            errcode='P0002',
            message='Recognition candidate not found';
    end if;

    if not exists (
        select 1
        from tcg.owner_memberships m
        where m.owner_id=v_candidate.owner_id
          and m.user_id=v_user_id
          and m.active
    ) then
        raise exception using
            errcode='42501',
            message='Recognition candidate does not belong to the current owner';
    end if;

    if v_candidate.status not in ('EXACT_CANDIDATE','NEEDS_REVIEW','NO_MATCH') then
        raise exception using
            errcode='23514',
            message='Recognition run is not ready for provider confirmation';
    end if;

    if v_candidate.system_code is null
       or v_candidate.system_code <> v_candidate.candidate_system_code then
        raise exception using
            errcode='23514',
            message='Candidate system conflicts with the recognition run';
    end if;

    if v_candidate.candidate_catalogue_id is not null then
        return query
        select v_candidate.candidate_catalogue_id, false, false, true;
        return;
    end if;

    if v_candidate.source_kind <> 'PROVIDER'
       or v_candidate.hard_rejected
       or nullif(btrim(v_candidate.provider),'') is null
       or nullif(btrim(v_candidate.provider_id),'') is null
       or nullif(btrim(v_candidate.provider_language),'') is null then
        raise exception using
            errcode='23514',
            message='Candidate is not an eligible unmapped provider printing';
    end if;

    if coalesce(v_candidate.score,0) < greatest(coalesce(p_min_score,0.82),0.82) then
        raise exception using
            errcode='23514',
            message='Provider candidate score is below the materialization threshold';
    end if;

    if coalesce(nullif(v_candidate.signals #>> '{card_number,match}','')::numeric,0) < 0.99
       or coalesce(nullif(v_candidate.signals #>> '{card_number,ocr_conflict}','')::boolean,false)
       or coalesce(nullif(v_candidate.signals #>> '{provider,match}','')::numeric,0) < 0.90
       or coalesce(nullif(v_candidate.signals #>> '{language,match}','')::numeric,0) < 0.99 then
        raise exception using
            errcode='23514',
            message='Provider candidate evidence is not exact enough for human materialization';
    end if;

    select
        rc.provider,
        rc.system_code,
        rc.language,
        rc.provider_id,
        rc.set_id,
        rc.name,
        rc.card_number,
        rc.finish,
        rc.rarity,
        rc.image_url,
        rc.source_url,
        rc.evidence,
        rs.name as reference_set_name
    into v_reference
    from tcg.reference_cards rc
    join tcg.reference_sets rs
      on rs.provider=rc.provider
     and rs.system_code=rc.system_code
     and rs.language=rc.language
     and rs.set_id=rc.set_id
    where rc.provider=v_candidate.provider
      and rc.system_code=v_candidate.candidate_system_code
      and rc.language=v_candidate.provider_language
      and rc.provider_id=v_candidate.provider_id;

    if not found then
        raise exception using
            errcode='23514',
            message='Provider candidate is not backed by the persisted reference library';
    end if;

    v_reference_number := btrim(coalesce(v_reference.card_number,''));
    v_signal_number := btrim(coalesce(v_candidate.signals #>> '{card_number,candidate}',''));
    v_snapshot_number := btrim(coalesce(
        v_candidate.candidate_snapshot->>'base_card_id',
        v_candidate.candidate_snapshot->>'card_number',
        ''
    ));

    if v_reference_number='' then
        raise exception using
            errcode='23514',
            message='Persisted provider reference has no card number';
    end if;

    if v_signal_number<>'' and
       regexp_replace(upper(v_reference_number),'[^A-Z0-9]','','g')
       <> regexp_replace(upper(v_signal_number),'[^A-Z0-9]','','g') then
        raise exception using
            errcode='23514',
            message='Reference card number conflicts with recognition evidence';
    end if;

    if v_snapshot_number<>'' and
       regexp_replace(upper(v_reference_number),'[^A-Z0-9]','','g')
       <> regexp_replace(upper(v_snapshot_number),'[^A-Z0-9]','','g') then
        raise exception using
            errcode='23514',
            message='Provider snapshot conflicts with the persisted reference card';
    end if;

    v_game := btrim(coalesce(v_candidate.ai_observation->>'game',''));
    v_expected_system := case v_game
        when 'Pokemon' then 'POKEMON_TCG'
        when 'One Piece' then 'ONE_PIECE_CARD_GAME'
        when 'Dragon Ball Super Masters' then 'DRAGON_BALL_SUPER_MASTERS'
        when 'Dragon Ball Super Fusion World' then 'DRAGON_BALL_SUPER_FUSION_WORLD'
        when 'Naruto Kayou' then 'NARUTO_KAYOU'
        when 'Naruto Bandai Legacy' then 'NARUTO_BANDAI_LEGACY'
        when 'Naruto Bandai' then 'NARUTO_BANDAI'
        when 'Yu-Gi-Oh!' then 'YUGIOH'
        when 'Riftbound' then 'RIFTBOUND'
        when 'Disney Lorcana' then 'DISNEY_LORCANA'
        else null
    end;

    if v_expected_system is null or v_expected_system <> v_candidate.candidate_system_code then
        raise exception using
            errcode='23514',
            message='Observed game conflicts with the provider candidate system';
    end if;

    v_observed_number := btrim(coalesce(v_candidate.ai_observation->>'card_number',''));
    v_observed_number_confidence :=
        coalesce(nullif(v_candidate.ai_observation->>'card_number_confidence','')::numeric,0);

    if v_observed_number<>'' and v_observed_number_confidence>=0.70 and
       regexp_replace(upper(v_observed_number),'[^A-Z0-9]','','g')
       <> regexp_replace(upper(v_reference_number),'[^A-Z0-9]','','g') then
        raise exception using
            errcode='23514',
            message='Observed card number conflicts with the provider reference';
    end if;

    select pcm.catalogue_id
    into v_existing_mapping
    from tcg.provider_catalogue_mappings pcm
    where pcm.source_provider=v_candidate.provider
      and pcm.provider_entity_type='CARD_PRINTING'
      and pcm.provider_id=v_candidate.provider_id
      and pcm.provider_variant_key=''
      and pcm.provider_language=v_candidate.provider_language;

    if v_existing_mapping is not null then
        if not exists (
            select 1
            from tcg.catalogue_products p
            join tcg.catalogue_product_profiles pr on pr.catalogue_id=p.id
            where p.id=v_existing_mapping
              and pr.system_code=v_candidate.candidate_system_code
              and regexp_replace(upper(coalesce(p.card_number,'')),'[^A-Z0-9]','','g')
                  = regexp_replace(upper(v_reference_number),'[^A-Z0-9]','','g')
              and lower(coalesce(p.language,''))=lower(v_candidate.provider_language)
        ) then
            raise exception using
                errcode='23514',
                message='Existing provider mapping conflicts with the current reference identity';
        end if;

        return query select v_existing_mapping, false, false, true;
        return;
    end if;


    v_set_name := coalesce(
        nullif(btrim(v_candidate.candidate_snapshot->>'set_name'),''),
        nullif(btrim(v_reference.reference_set_name),''),
        'Reference set ' || v_reference.set_id
    );

    -- 7 Dec 2026: variant is the physical finish when the library makes it certain, otherwise
    -- 'Unknown' for the seller to pick (tcg.set_inventory_finish). Never the art treatment or the
    -- provider id; the printing id stays in identity_key, the profile and the mapping.
    v_variant := coalesce(
        tcg.reference_certain_finish(v_candidate.provider, v_candidate.candidate_system_code,
                                     v_candidate.provider_language, v_candidate.provider_id),
        'Unknown');
    v_identity_key :=
        'recognition-provider:v2:' ||
        lower(v_candidate.candidate_system_code) || ':' ||
        lower(v_candidate.provider) || ':' ||
        lower(v_candidate.provider_id) || ':' ||
        lower(v_candidate.provider_language) || ':' ||
        lower(v_variant);

    v_rarity := coalesce(
        nullif(btrim(v_reference.rarity),''),
        nullif(btrim(v_candidate.candidate_snapshot->>'rarity'),''),
        'Unknown'
    );
    v_rarity := case lower(v_rarity)
        when 'superrare' then 'SR'
        when 'super rare' then 'SR'
        when 'secretrare' then 'SEC'
        when 'secret rare' then 'SEC'
        when 'rare' then 'R'
        when 'uncommon' then 'UC'
        when 'common' then 'C'
        when 'leader' then 'L'
        when 'promo' then 'P'
        else left(v_rarity,120)
    end;

    insert into tcg.catalogue_products(
        identity_key,product_type,game,name,set_name,
        card_number,variant,rarity,language
    )
    values(
        v_identity_key,'CARD',v_game,v_reference.name,v_set_name,
        v_reference_number,v_variant,v_rarity,v_candidate.provider_language
    )
    on conflict(identity_key) do nothing
    returning id into v_catalogue_id;

    if v_catalogue_id is not null then
        v_catalogue_created := true;
    else
        select p.id into v_catalogue_id
        from tcg.catalogue_products p
        where p.identity_key=v_identity_key;
    end if;

    if v_catalogue_id is null then
        raise exception using
            errcode='23514',
            message='Provider-backed catalogue identity could not be created';
    end if;

    insert into tcg.catalogue_product_profiles(
        catalogue_id,system_code,collectible_type,identity_status,
        set_code,printing_code,attributes
    )
    values(
        v_catalogue_id,
        v_candidate.candidate_system_code,
        'CARD',
        'NEEDS_REVIEW',
        case when position('-' in v_reference_number)>0
             then split_part(v_reference_number,'-',1)
             else null end,
        v_candidate.provider_id,
        jsonb_build_object(
            'source','HUMAN_CONFIRMED_PROVIDER_CANDIDATE',
            'recognition_run_id',p_run_id::text,
            'recognition_candidate_id',p_candidate_id::text,
            'provider',v_candidate.provider,
            'provider_id',v_candidate.provider_id,
            'provider_language',v_candidate.provider_language,
            'reference_set_id',v_reference.set_id,
            'reference_set_name',v_reference.reference_set_name,
            'reference_evidence',coalesce(v_reference.evidence,'{}'::jsonb),
            'requires_canonical_review',true
        )
    )
    on conflict on constraint catalogue_product_profiles_pkey do nothing;

    select pr.system_code into v_profile_system
    from tcg.catalogue_product_profiles pr
    where pr.catalogue_id=v_catalogue_id;

    if v_profile_system is null or v_profile_system<>v_candidate.candidate_system_code then
        raise exception using
            errcode='23514',
            message='Catalogue profile conflicts with the provider candidate system';
    end if;

    insert into tcg.provider_catalogue_mappings(
        catalogue_id,system_code,source_provider,provider_entity_type,
        provider_id,provider_variant_key,provider_language,
        source_reference,match_status,verification_basis,confidence,
        verified_by_user_id,verified_at,metadata
    )
    values(
        v_catalogue_id,
        v_candidate.candidate_system_code,
        v_candidate.provider,
        'CARD_PRINTING',
        v_candidate.provider_id,
        '',
        v_candidate.provider_language,
        v_reference.source_url,
        'VERIFIED',
        'HUMAN',
        v_candidate.score,
        v_user_id,
        clock_timestamp(),
        jsonb_build_object(
            'recognition_run_id',p_run_id::text,
            'recognition_candidate_id',p_candidate_id::text,
            'human_confirmed_from_scanner',true
        )
    )
    on conflict(source_provider,provider_entity_type,provider_id,provider_variant_key,provider_language)
    do nothing
    returning id into v_existing_mapping;

    if v_existing_mapping is not null then
        v_mapping_created := true;
    end if;

    select pcm.catalogue_id into v_existing_mapping
    from tcg.provider_catalogue_mappings pcm
    where pcm.source_provider=v_candidate.provider
      and pcm.provider_entity_type='CARD_PRINTING'
      and pcm.provider_id=v_candidate.provider_id
      and pcm.provider_variant_key=''
      and pcm.provider_language=v_candidate.provider_language;

    if v_existing_mapping is null or v_existing_mapping<>v_catalogue_id then
        raise exception using
            errcode='23514',
            message='Provider printing was mapped concurrently to a different catalogue identity';
    end if;

    return query
    select v_catalogue_id,v_catalogue_created,v_mapping_created,false;
end
$function$;

revoke all on function tcg.materialize_recognition_provider_candidate(uuid,uuid,numeric)
from public,anon,authenticated,service_role;
grant execute on function tcg.materialize_recognition_provider_candidate(uuid,uuid,numeric)
to tcg_api;

commit;
