-- Move a held copy off a duplicate catalogue row onto the row that already holds the same printing's
-- library link (15 Dec 2026).
--
-- Why: tcg.provider_catalogue_mappings allows one catalogue row per library printing. Some printings
-- have a second, unlinked catalogue row (Collectr / Shopify imports) whose stock can never get the
-- library price or picture (unlinked_stock_links: PRINTING_LINKED_TO_ANOTHER_ROW). The owner approved
-- moving that stock onto the linked row. A plain update of catalogue_id is unsafe for listed stock:
-- the trigger inventory_identity_invalidation clears identity_confirmed, which blocks eBay/Whatnot
-- listing, pricing refresh, pooling and relisting.
--
-- tcg.repoint_copy_to_linked_row moves ONE copy, founder only, and only when:
--   * the copy is on p_from, at p_expected_version, status APPROVED / DRAFT / INSPECTION
--     (never SOLD, RESERVED or WITHDRAWN);
--   * it is in no pooled listing, has no eBay or Whatnot link, and at most one single-copy Shopify
--     link that is not pooled, not reserved, not sold and not a test;
--   * p_from has no library link at all, and p_to has exactly one VERIFIED CARD_PRINTING link with
--     no finish key (the unique printing link that proves both rows are that printing);
--   * both rows are the same game and product type, cards, same language (an empty language on
--     p_from must equal the copy's), never Korean, and the same finish (equal, or Foil/Holofoil as
--     identity_review._variant_equivalent): a known finish is never moved onto an 'Unknown' row;
--   * both rows and their catalogue pictures still read exactly as p_expected (what the caller
--     checked the Shopify listing against); otherwise 40001 and nothing changes.
-- Then, in one transaction: catalogue_id moves; identity_confirmed keeps its value (the trigger
-- clears it, a second update restores it only when it was true); when it was true a CONFIRMED
-- identity event is written with method SAME_PRINTING_REPOINT (actor = the founder who ran it; the
-- evidence is the library link, never a claim that a person looked at the card again); an
-- audit_events row INVENTORY_REPOINTED_TO_LINKED_ROW records from, to, printing and evidence.
-- When the linked row's rarity is blank or 'Unknown' and the duplicate row states one, the linked
-- row takes it (a printing's rarity belongs to the printing; audited by catalogue_audit and in the
-- audit row). Nothing else on either catalogue row changes.
-- Price, owner, cost, location, Shopify link, pricing snapshots and pictures are not touched.
-- Replaying a done move returns ALREADY_REPOINTED. Nothing is deleted.

begin;

alter table tcg.identity_verification_events
    drop constraint if exists identity_verification_events_verification_method_check;
alter table tcg.identity_verification_events
    add constraint identity_verification_events_verification_method_check
    check (
        verification_method in (
            'PHYSICAL_REVIEW',
            'IMPORT_EXACT',
            'IMPORT_DEFAULT_LANGUAGE',
            'PROVIDER_EXACT',
            'SAME_PRINTING_REPOINT',
            'CORRECTION',
            'SYSTEM_INVALIDATION'
        )
    );

create or replace function tcg.repoint_copy_to_linked_row(
    p_inventory_id uuid,
    p_expected_version integer,
    p_from uuid,
    p_to uuid,
    p_expected jsonb,
    p_evidence jsonb default '{}'::jsonb)
returns jsonb
language plpgsql
security definer
set search_path to ''
as $repoint$
declare
    v_user uuid := tcg.current_user_id();
    v_item record;
    v_from record;
    v_to record;
    v_map record;
    v_link record;
    v_links integer;
    v_now jsonb;
    v_version integer;
    v_from_variant text;
    v_to_variant text;
    v_printing text;
    v_rarity text;
begin
    if v_user is null or coalesce(tcg.current_access_role(),'') <> 'PLATFORM_ADMIN' then
        raise exception 'Founder access required' using errcode='42501';
    end if;
    if p_from is null or p_to is null or p_from = p_to then
        raise exception 'REFUSED:SAME_OR_MISSING_ROWS' using errcode='22023';
    end if;
    select i.* into v_item from tcg.inventory_items i where i.id=p_inventory_id for update;
    if not found then
        raise exception 'Copy not found' using errcode='P0002';
    end if;

    -- Replay: the copy is already on p_to because this operation moved it there.
    if v_item.catalogue_id = p_to then
        if exists(select 1 from tcg.audit_events a
                   where a.action='INVENTORY_REPOINTED_TO_LINKED_ROW' and a.entity_type='inventory_items'
                     and a.entity_id=v_item.id
                     and a.old_values->>'catalogue_id'=p_from::text
                     and a.new_values->>'catalogue_id'=p_to::text) then
            return jsonb_build_object('status','ALREADY_REPOINTED','inventory_id',v_item.id,
                'catalogue_id',p_to,'identity_confirmed',v_item.identity_confirmed,'version',v_item.version);
        end if;
        raise exception 'REFUSED:ALREADY_ON_TARGET_NOT_BY_THIS_OPERATION' using errcode='23514';
    end if;
    if v_item.catalogue_id <> p_from then
        raise exception 'REFUSED:COPY_NOT_ON_DUPLICATE_ROW' using errcode='23514';
    end if;
    if v_item.version <> p_expected_version then
        raise exception 'STALE:INVENTORY_CHANGED' using errcode='40001';
    end if;
    if v_item.status not in ('APPROVED','DRAFT','INSPECTION') then
        raise exception 'REFUSED:STATUS_%', v_item.status using errcode='23514';
    end if;
    if exists(select 1 from tcg.listing_inventory_members m where m.inventory_id=v_item.id) then
        raise exception 'REFUSED:POOLED_LISTING_MEMBER' using errcode='23514';
    end if;
    if exists(select 1 from tcg.ebay_inventory_links l where l.inventory_id=v_item.id) then
        raise exception 'REFUSED:EBAY_LINK' using errcode='23514';
    end if;
    if exists(select 1 from tcg.whatnot_inventory_links l where l.inventory_id=v_item.id) then
        raise exception 'REFUSED:WHATNOT_LINK' using errcode='23514';
    end if;
    select count(*) into v_links from tcg.shopify_inventory_links l where l.inventory_id=v_item.id;
    if v_links > 1 then
        raise exception 'REFUSED:SEVERAL_SHOPIFY_LINKS' using errcode='23514';
    end if;
    if v_links = 1 then
        select l.* into v_link from tcg.shopify_inventory_links l where l.inventory_id=v_item.id;
        if coalesce(v_link.listing_key,'') like 'shopify-pool:%'
           or v_link.reserved_order_reference is not null or v_link.reserved_line_reference is not null
           or v_link.sold_at is not null or v_link.sync_state = 'SOLD'
           or coalesce(v_link.test_mode,false) then
            raise exception 'REFUSED:SHOPIFY_LINK_POOLED_RESERVED_SOLD_OR_TEST' using errcode='23514';
        end if;
    end if;

    select p.* into v_from from tcg.catalogue_products p where p.id=p_from;
    select p.* into v_to from tcg.catalogue_products p where p.id=p_to;
    if v_from.id is null or v_to.id is null then
        raise exception 'Catalogue row not found' using errcode='P0002';
    end if;
    if exists(select 1 from tcg.provider_catalogue_mappings m where m.catalogue_id=p_from) then
        raise exception 'REFUSED:DUPLICATE_ROW_HAS_A_LIBRARY_LINK' using errcode='23514';
    end if;
    select count(*) as n, min(m.id::text) as id, min(m.source_provider) as provider,
           min(m.provider_language) as language, min(m.provider_id) as provider_id
      into v_map
      from tcg.provider_catalogue_mappings m
     where m.catalogue_id=p_to and m.provider_entity_type='CARD_PRINTING'
       and m.match_status='VERIFIED' and m.provider_variant_key='';
    if v_map.n <> 1 or exists(select 1 from tcg.provider_catalogue_mappings m
                                where m.catalogue_id=p_to and m.match_status in ('REVIEW','REJECTED')) then
        raise exception 'REFUSED:TARGET_NOT_LINKED_TO_ONE_PRINTING' using errcode='23514';
    end if;
    if v_from.product_type is distinct from 'CARD' or v_to.product_type is distinct from 'CARD'
       or v_from.game is distinct from v_to.game then
        raise exception 'REFUSED:NOT_THE_SAME_GAME_CARD' using errcode='23514';
    end if;
    if v_to.language is null or v_to.language = 'Korean'
       or coalesce(v_from.language, v_item.language) is distinct from v_to.language
       or (v_item.language is not null and v_item.language <> v_to.language)
       or v_map.language is distinct from v_to.language then
        raise exception 'REFUSED:LANGUAGE_DIFFERS' using errcode='23514';
    end if;
    v_from_variant := lower(btrim(coalesce(v_from.variant,'')));
    v_to_variant := lower(btrim(coalesce(v_to.variant,'')));
    if not (v_from_variant = v_to_variant
            or (v_from_variant in ('foil','holofoil') and v_to_variant in ('foil','holofoil')))
       or v_to_variant in ('','unknown') then
        raise exception 'REFUSED:FINISH_DIFFERS' using errcode='23514';
    end if;

    -- Both rows (and their catalogue pictures) still read as the caller checked them.
    v_now := jsonb_build_object(
        'from', jsonb_build_object('product_type',v_from.product_type,'game',v_from.game,'name',v_from.name,
                 'set_name',v_from.set_name,'card_number',v_from.card_number,'variant',v_from.variant,
                 'rarity',v_from.rarity,'language',v_from.language),
        'to', jsonb_build_object('product_type',v_to.product_type,'game',v_to.game,'name',v_to.name,
                 'set_name',v_to.set_name,'card_number',v_to.card_number,'variant',v_to.variant,
                 'rarity',v_to.rarity,'language',v_to.language),
        'media_from', (select coalesce(jsonb_agg(ma.id::text order by ma.id),'[]'::jsonb) from tcg.media_assets ma
                        where ma.catalogue_id=p_from and ma.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT')
                          and ma.approval_status='APPROVED' and ma.rights_status='VERIFIED'
                          and ma.shopify_file_status='READY'),
        'media_to', (select coalesce(jsonb_agg(ma.id::text order by ma.id),'[]'::jsonb) from tcg.media_assets ma
                      where ma.catalogue_id=p_to and ma.scope in ('CANONICAL_CARD','CANONICAL_PRODUCT')
                        and ma.approval_status='APPROVED' and ma.rights_status='VERIFIED'
                        and ma.shopify_file_status='READY'));
    if p_expected is null or v_now <> p_expected then
        raise exception 'STALE:CATALOGUE_ROWS_OR_PICTURES_CHANGED' using errcode='40001';
    end if;

    v_printing := v_map.provider || ':' || v_map.language || ':' || v_map.provider_id;
    if lower(btrim(coalesce(v_to.rarity,''))) in ('','unknown')
       and lower(btrim(coalesce(v_from.rarity,''))) not in ('','unknown') then
        v_rarity := btrim(v_from.rarity);
        update tcg.catalogue_products set rarity=v_rarity where id=p_to;
    end if;
    update tcg.inventory_items set catalogue_id=p_to, version=version+1, updated_at=now()
     where id=v_item.id
     returning version into v_version;
    -- The move clears identity_confirmed (trigger inventory_identity_invalidation). The copy is the
    -- same printing, proven by the unique library link, so a confirmed copy stays confirmed.
    if v_item.identity_confirmed then
        update tcg.inventory_items set identity_confirmed=true where id=v_item.id;
        insert into tcg.identity_verification_events(
            owner_id,inventory_id,catalogue_id,event_type,actor_user_id,verification_method,
            inventory_version,catalogue_snapshot,physical_snapshot,notes)
        values(v_item.owner_id, v_item.id, p_to, 'CONFIRMED', v_user, 'SAME_PRINTING_REPOINT', v_version,
            v_now->'to' || jsonb_build_object('catalogue_id', p_to),
            jsonb_build_object('inventory_id', v_item.id, 'inventory_code', v_item.inventory_code,
                'condition', v_item.condition, 'grading_company', v_item.grading_company, 'grade', v_item.grade,
                'certificate_number', v_item.certificate_number, 'language', v_item.language,
                'status', v_item.status, 'identity_confirmed', true, 'version', v_version,
                'verification_evidence', jsonb_build_object(
                    'basis', 'SAME_PRINTING_UNIQUE_LIBRARY_LINK',
                    'from_catalogue_id', p_from, 'from_catalogue', v_now->'from',
                    'printing', v_printing, 'mapping_id', v_map.id,
                    'prior_confirmation', 'identity_confirmed was true on the duplicate row',
                    'checks', coalesce(p_evidence,'{}'::jsonb))),
            'Moved from a duplicate catalogue row to the row linked to the same library printing. '
            || 'The earlier confirmation is kept; no new physical review.');
    end if;
    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values ('user:' || v_user::text, null, 'INVENTORY_REPOINTED_TO_LINKED_ROW', 'inventory_items', v_item.id,
            jsonb_build_object('catalogue_id', p_from, 'identity_confirmed', v_item.identity_confirmed,
                               'version', v_item.version, 'catalogue', v_now->'from'),
            jsonb_build_object('catalogue_id', p_to, 'identity_confirmed', v_item.identity_confirmed,
                               'version', v_version, 'catalogue', v_now->'to', 'printing', v_printing,
                               'mapping_id', v_map.id, 'filled_rarity', v_rarity,
                               'evidence', coalesce(p_evidence,'{}'::jsonb)));
    return jsonb_build_object('status','REPOINTED','inventory_id',v_item.id,'from_catalogue_id',p_from,
        'catalogue_id',p_to,'identity_confirmed',v_item.identity_confirmed,'version',v_version,
        'printing',v_printing,'filled_rarity',v_rarity);
end
$repoint$;

revoke all on function tcg.repoint_copy_to_linked_row(uuid,integer,uuid,uuid,jsonb,jsonb)
from public,anon,authenticated,service_role;
grant execute on function tcg.repoint_copy_to_linked_row(uuid,integer,uuid,uuid,jsonb,jsonb) to tcg_api;

commit;
