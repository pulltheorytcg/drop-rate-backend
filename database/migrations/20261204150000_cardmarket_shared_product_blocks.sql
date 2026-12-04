begin;

-- One Cardmarket product must not price different printings (plan 24-F, F1
-- step 2; CLAUDE.md section 9: exact version or no price).
--
-- Found 4 Dec 2026 (read-only recount of the 2 Dec price accuracy report):
-- - TCGdex gives one Cardmarket product id to a run of different cards
--   (Arceus AR1 to AR9 all carry 278861; Brock and every "Brock's" Pokemon of
--   Gym Heroes carry 274151; five Eevee GX promos carry 369353).
-- - The CardTrader-based catalogue link names exactly one card for the same
--   product by its number, so the two linkers disagree.
-- - Magic: MTGJSON gives two printings with the same name in one set the same
--   mcmId; mtg_links only refused a product claimed by different names or sets.
-- - Dragon Ball Masters: the "shared" pairs are the front and back face of one
--   leader card (same set, number, rarity and finish). That is one printing and
--   is not blocked.
--
-- A product id may price more than one card only when they are:
--   * the same printing in several languages (same number, finish, rarity), or
--   * the two faces of one card (same language, set, number, finish, rarity;
--     provider ids differ only by the back-face "_b" suffix), or
--   * different finish fields of the product (normal and foil): different
--     source_field values never form a group.
-- Otherwise no card in the group shows that price, except one card whose own
-- stored link names it by exact number and name (CardTrader explicit number),
-- which keeps it.
--
-- How it is enforced:
-- 1. tcg.cardmarket_product_blocks lists each wrongly shared product field and
--    the one card (if any) proven to be it. The founder repair pass
--    (cardmarket_product_sharing.py, dry run first) fills it.
-- 2. A BEFORE trigger on the two reference price tables withholds the price of
--    any row that carries a blocked product (quotes '[]', no price: the
--    existing "no price" state), and detects a new wrong share at write time,
--    so a linker cannot write one again. Rows are never deleted; the existing
--    record_reference_market_history trigger keeps the old prices.
-- 3. A BEFORE trigger on tcg.r2_first_cardmarket_guides (Magic, Yu-Gi-Oh!,
--    Lorcana) stores a blocked row already expired, so it is never shown.
--
-- Reversible: drop the three triggers and the two functions; the block table
-- can stay as an audit record.

create table tcg.cardmarket_product_blocks (
    id uuid not null default gen_random_uuid() unique,
    system_code text not null,
    cardmarket_product_id text not null check (cardmarket_product_id ~ '^[1-9][0-9]*$'),
    source_field text not null default '',
    keep_provider text,
    keep_language text,
    keep_provider_id text,
    keep_reference_key text,
    reason text not null check (reason in ('REPAIR_PASS', 'NEW_SHARE_AT_WRITE')),
    cards jsonb not null default '[]'::jsonb check (jsonb_typeof(cards) = 'array'),
    created_by text,
    created_at timestamptz not null default pg_catalog.now(),
    primary key (system_code, cardmarket_product_id, source_field),
    check ((keep_provider is null) = (keep_provider_id is null)
           and (keep_language is null) = (keep_provider_id is null))
);

comment on table tcg.cardmarket_product_blocks is
    'Cardmarket product fields that priced different printings. No card shows the price except the keep_* card proven by exact number and name. Never deleted to tidy up.';

alter table tcg.cardmarket_product_blocks enable row level security;
create policy cardmarket_product_blocks_read on tcg.cardmarket_product_blocks
    for select to tcg_api using ((select tcg.current_user_id()) is not null);
create policy cardmarket_product_blocks_insert on tcg.cardmarket_product_blocks
    for insert to tcg_api with check ((select tcg.is_platform_admin()));
revoke all on tcg.cardmarket_product_blocks from public, anon, authenticated;
grant select, insert on tcg.cardmarket_product_blocks to tcg_api;

-- Every block is an audit event (the runtime role has no INSERT on audit_events).
create function tcg.audit_cardmarket_product_block()
returns trigger
language plpgsql
security definer
set search_path = ''
as $audit$
begin
    insert into tcg.audit_events(
        actor, request_id, action, entity_type, entity_id, old_values, new_values
    ) values (
        coalesce(nullif(pg_catalog.current_setting('tcg.user_id', true), ''), session_user::text),
        nullif(pg_catalog.current_setting('tcg.request_id', true), ''),
        'CARDMARKET_SHARED_PRODUCT_BLOCKED',
        'cardmarket_product_blocks',
        new.id,
        null,
        pg_catalog.to_jsonb(new)
    );
    return null;
end;
$audit$;

create trigger cardmarket_product_blocks_audit
    after insert on tcg.cardmarket_product_blocks
    for each row execute function tcg.audit_cardmarket_product_block();

-- Holder lookups by product id (jsonb containment on the quote array).
create index reference_market_prices_quotes_product
    on tcg.reference_market_prices using gin (quotes jsonb_path_ops);
create index reference_catalogue_prices_quotes_product
    on tcg.reference_catalogue_prices using gin (quotes jsonb_path_ops);

-- True when this card's own stored link names it by exact number and name.
create function tcg.cardmarket_link_proves_card(
    quotes jsonb, product_id text, card_name text, card_number text
) returns boolean
language sql
immutable
set search_path = ''
as $proves$
    select coalesce(jsonb_typeof(quotes) = 'array'
        and quotes -> 0 -> 'reference_identity' ->> 'name' = card_name
        and quotes -> 0 -> 'reference_identity' ->> 'card_number' = card_number
        and exists (
            select 1 from pg_catalog.jsonb_array_elements(quotes) q
            where q ->> 'product_id' = product_id
              and coalesce(q ->> 'match_basis', quotes -> 0 ->> 'match_basis')
                  = 'CARDTRADER_EXPLICIT_NUMBER_AND_SINGLETON_CARDMARKET_ID'), false)
$proves$;

-- Two cards that may share one product field (see the header).
create function tcg.cardmarket_share_allowed(
    a_language text, a_provider_id text, a_set_id text, a_number text, a_finish text, a_rarity text,
    b_language text, b_provider_id text, b_set_id text, b_number text, b_finish text, b_rarity text
) returns boolean
language sql
immutable
set search_path = ''
as $allowed$
    select (a_number is not distinct from b_number
            and a_finish is not distinct from b_finish
            and a_rarity is not distinct from b_rarity)
       and (a_language is distinct from b_language
            or (a_set_id is not distinct from b_set_id
                and a_provider_id is distinct from b_provider_id
                and (a_provider_id ~ '_b(\.png)?$') is distinct from (b_provider_id ~ '_b(\.png)?$')
                and pg_catalog.regexp_replace(a_provider_id, '_b(\.png)?$', '\1')
                    = pg_catalog.regexp_replace(b_provider_id, '_b(\.png)?$', '\1')))
$allowed$;

create function tcg.guard_cardmarket_product_share()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
declare
    quote jsonb;
    product text;
    field text;
    me record;
    holder record;
    different boolean;
    me_proven boolean;
    proven_count integer;
    keep record;
    block record;
begin
    if new.market_value_minor is null or pg_catalog.jsonb_typeof(new.quotes) <> 'array' then
        return new;
    end if;
    select r.name, r.set_id, r.card_number, r.finish, r.rarity into me
      from tcg.reference_cards r
     where (r.provider, r.system_code, r.language, r.provider_id)
         = (new.provider, new.system_code, new.language, new.provider_id);
    if not found then
        return new;
    end if;

    for quote in select value from pg_catalog.jsonb_array_elements(new.quotes) loop
        product := quote ->> 'product_id';
        field := coalesce(quote ->> 'source_field', '');
        continue when coalesce(quote ->> 'source', '') not like '%CARDMARKET%'
                   or product is null or product !~ '^[1-9][0-9]*$';

        -- A product field already blocked: only its proven card may show it.
        select * into block from tcg.cardmarket_product_blocks b
         where b.system_code = new.system_code and b.cardmarket_product_id = product
           and b.source_field = field;
        if found then
            if (block.keep_provider, block.keep_language, block.keep_provider_id)
               is distinct from (new.provider, new.language, new.provider_id) then
                new.quotes := '[]'::jsonb;
                new.market_value_minor := null;
                new.market_value_high_minor := null;
                new.pricing_updated_at := null;
                return new;
            end if;
            continue;
        end if;

        -- A new share: other priced cards carrying the same product field.
        different := false;
        for holder in
            select h.provider, h.language, h.provider_id, r.name, r.set_id, r.card_number, r.finish, r.rarity
              from (select p.provider, p.language, p.provider_id, p.quotes
                      from tcg.reference_market_prices p
                     where p.system_code = new.system_code and p.market_value_minor is not null
                       and p.quotes @> pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object('product_id', product))
                    union all
                    select c.provider, c.language, c.provider_id, c.quotes
                      from tcg.reference_catalogue_prices c
                     where c.system_code = new.system_code and c.market_value_minor is not null
                       and c.quotes @> pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object('product_id', product))) h
              join tcg.reference_cards r
                on (r.provider, r.system_code, r.language, r.provider_id)
                 = (h.provider, new.system_code, h.language, h.provider_id)
             where (h.provider, h.language, h.provider_id) is distinct from (new.provider, new.language, new.provider_id)
               and exists (select 1 from pg_catalog.jsonb_array_elements(h.quotes) q
                            where q ->> 'product_id' = product
                              and coalesce(q ->> 'source_field', '') = field
                              and coalesce(q ->> 'source', '') like '%CARDMARKET%')
        loop
            if not tcg.cardmarket_share_allowed(
                    new.language, new.provider_id, me.set_id, me.card_number, me.finish, me.rarity,
                    holder.language, holder.provider_id, holder.set_id, holder.card_number, holder.finish, holder.rarity) then
                different := true;
            end if;
        end loop;
        continue when not different;

        -- Which card, if exactly one, is proven by its own exact-number link?
        me_proven := tcg.cardmarket_link_proves_card(new.quotes, product, me.name, me.card_number)
            or exists (select 1 from tcg.reference_catalogue_prices c
                        where (c.provider, c.system_code, c.language, c.provider_id)
                            = (new.provider, new.system_code, new.language, new.provider_id)
                          and tcg.cardmarket_link_proves_card(c.quotes, product, me.name, me.card_number));
        select count(*) filter (where proven), max(provider) filter (where proven) as provider,
               max(language) filter (where proven) as language, max(provider_id) filter (where proven) as provider_id
          into keep
          from (select h.provider, h.language, h.provider_id,
                       bool_or(tcg.cardmarket_link_proves_card(h.quotes, product, r.name, r.card_number)) as proven
                  from (select p.provider, p.language, p.provider_id, p.quotes from tcg.reference_market_prices p
                         where p.system_code = new.system_code and p.market_value_minor is not null
                           and p.quotes @> pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object('product_id', product))
                        union all
                        select c.provider, c.language, c.provider_id, c.quotes from tcg.reference_catalogue_prices c
                         where c.system_code = new.system_code and c.market_value_minor is not null
                           and c.quotes @> pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object('product_id', product))) h
                  join tcg.reference_cards r
                    on (r.provider, r.system_code, r.language, r.provider_id)
                     = (h.provider, new.system_code, h.language, h.provider_id)
                 where (h.provider, h.language, h.provider_id) is distinct from (new.provider, new.language, new.provider_id)
                 group by 1, 2, 3) holders;
        proven_count := keep.count + case when me_proven then 1 else 0 end;

        insert into tcg.cardmarket_product_blocks(
            system_code, cardmarket_product_id, source_field,
            keep_provider, keep_language, keep_provider_id, reason, created_by)
        values (
            new.system_code, product, field,
            case when proven_count = 1 then (case when me_proven then new.provider else keep.provider end) end,
            case when proven_count = 1 then (case when me_proven then new.language else keep.language end) end,
            case when proven_count = 1 then (case when me_proven then new.provider_id else keep.provider_id end) end,
            'NEW_SHARE_AT_WRITE',
            coalesce(nullif(pg_catalog.current_setting('tcg.user_id', true), ''), session_user::text))
        on conflict do nothing;

        -- Withhold every other holder that is not the proven card.
        update tcg.reference_market_prices p
           set quotes = '[]'::jsonb, market_value_minor = null, market_value_high_minor = null, pricing_updated_at = null
         where p.system_code = new.system_code and p.market_value_minor is not null
           and p.quotes @> pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object('product_id', product))
           and (p.provider, p.language, p.provider_id) is distinct from (new.provider, new.language, new.provider_id)
           and not (proven_count = 1 and not me_proven
                    and (p.provider, p.language, p.provider_id) = (keep.provider, keep.language, keep.provider_id));
        update tcg.reference_catalogue_prices c
           set quotes = '[]'::jsonb, market_value_minor = null, market_value_high_minor = null, pricing_updated_at = null
         where c.system_code = new.system_code and c.market_value_minor is not null
           and c.quotes @> pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object('product_id', product))
           and (c.provider, c.language, c.provider_id) is distinct from (new.provider, new.language, new.provider_id)
           and not (proven_count = 1 and not me_proven
                    and (c.provider, c.language, c.provider_id) = (keep.provider, keep.language, keep.provider_id));

        if not (proven_count = 1 and me_proven) then
            new.quotes := '[]'::jsonb;
            new.market_value_minor := null;
            new.market_value_high_minor := null;
            new.pricing_updated_at := null;
            return new;
        end if;
    end loop;
    return new;
end;
$guard$;

create trigger cardmarket_product_share_guard
    before insert or update on tcg.reference_market_prices
    for each row execute function tcg.guard_cardmarket_product_share();
create trigger cardmarket_product_share_guard
    before insert or update on tcg.reference_catalogue_prices
    for each row execute function tcg.guard_cardmarket_product_share();

-- Storage-file games: a blocked product is stored already expired (never shown).
create function tcg.guard_r2_cardmarket_product_share()
returns trigger
language plpgsql
security definer
set search_path = ''
as $guard$
begin
    if exists (select 1 from tcg.cardmarket_product_blocks b
                where b.system_code = new.system_code
                  and b.cardmarket_product_id = new.cardmarket_product_id::text
                  and b.source_field = coalesce(new.quotes -> 0 ->> 'source_field', '')
                  and b.keep_reference_key is distinct from new.reference_key) then
        new.expires_at := greatest(new.observed_at + interval '1 second',
                                   least(new.expires_at, pg_catalog.now()));
    end if;
    return new;
end;
$guard$;

create trigger cardmarket_product_share_guard
    before insert or update on tcg.r2_first_cardmarket_guides
    for each row execute function tcg.guard_r2_cardmarket_product_share();

revoke all on function tcg.audit_cardmarket_product_block() from public, anon, authenticated, tcg_api;
revoke all on function tcg.guard_cardmarket_product_share() from public, anon, authenticated;
revoke all on function tcg.guard_r2_cardmarket_product_share() from public, anon, authenticated;

commit;
