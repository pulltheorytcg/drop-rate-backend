-- Legacy catalogue cards without a language (library links, 4 Dec 2026).
--
-- 329 legacy card rows have no language, so they cannot be linked to a card
-- library printing and show no current value. For 210 of them our own records
-- agree on one language: exactly one candidate printing in exactly one
-- language, and the Shopify listing's title or tags name only that language.
--
-- tcg_api has no UPDATE right on tcg.catalogue_products (and must keep none).
-- This function is the one narrow way to set a language: platform admins
-- only, card rows only, and only where the language is still empty. It writes
-- its own audit event with the rule and the evidence; the existing
-- catalogue_audit trigger records the row before and after as well.
--
-- Rollback: drop function tcg.set_legacy_card_language(uuid,text,jsonb);

create function tcg.set_legacy_card_language(p_catalogue_id uuid, p_language text, p_evidence jsonb)
returns boolean
language plpgsql
security definer
set search_path to 'pg_catalog'
as $$
begin
    if not tcg.is_platform_admin() then
        raise exception 'Only a platform admin may set a legacy card language' using errcode = '42501';
    end if;
    if p_language is null or p_language not in
        ('English','Japanese','Chinese','Korean','French','German','Italian','Spanish','Portuguese') then
        raise exception 'Unsupported card language' using errcode = '22023';
    end if;
    if p_evidence is null or jsonb_typeof(p_evidence) <> 'object' or coalesce(p_evidence->>'rule','') = '' then
        raise exception 'Evidence with a rule name is required' using errcode = '22023';
    end if;

    update tcg.catalogue_products
       set language = p_language
     where id = p_catalogue_id
       and product_type = 'CARD'
       and language is null;
    if not found then
        return false;
    end if;

    insert into tcg.audit_events(actor, request_id, action, entity_type, entity_id, old_values, new_values)
    values (coalesce(nullif(current_setting('tcg.user_id', true), ''), session_user::text),
            nullif(current_setting('tcg.request_id', true), ''),
            'LEGACY_CARD_LANGUAGE_SET', 'catalogue_products', p_catalogue_id,
            jsonb_build_object('language', null),
            jsonb_build_object('language', p_language, 'evidence', p_evidence));
    return true;
end
$$;

revoke all on function tcg.set_legacy_card_language(uuid, text, jsonb) from public;
grant execute on function tcg.set_legacy_card_language(uuid, text, jsonb) to tcg_api;

comment on function tcg.set_legacy_card_language(uuid, text, jsonb) is
  'Library links (4 Dec 2026): set the language of a legacy card row whose language is empty, platform admins only, with the evidence and rule recorded in tcg.audit_events.';
