-- Korean cards: kept in a collection, never sold, never priced (owner decision, 7 Dec 2026).
--
-- "Korean cards CAN be added to a collection; selling stays off." Selling is refused at every door
-- in the app (Sell, bulk sell, quick sell, approval, CSV import-to-sell), each with the message
-- below. This makes the database refuse it too, whatever the code does: every channel job
-- (Shopify, eBay, Whatnot) only takes items with sale_intent='FOR_SALE', so a Korean item can never
-- reach a listing. And a Korean item never carries a price or a value: "no price yet", never another
-- language's price.
--
-- A Korean item is one whose own language, or whose catalogue printing's language, is Korean.
--
-- Install guard: there are no Korean items today (checked 7 Dec 2026); the migration refuses to
-- install (raises, nothing changes) if any Korean item is already for sale.
--
-- Rollback: drop trigger inventory_korean_never_for_sale on tcg.inventory_items;
--           drop function tcg.enforce_korean_never_for_sale();

begin;

create or replace function tcg.is_korean_language(value text)
returns boolean
language sql
immutable
set search_path = ''
as $$
  select lower(btrim(coalesce(value, ''))) in ('korean', 'ko', 'kr', 'kor')
$$;

create or replace function tcg.enforce_korean_never_for_sale()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  korean boolean;
begin
  korean := tcg.is_korean_language(new.language)
    or exists (select 1 from tcg.catalogue_products p
               where p.id = new.catalogue_id and tcg.is_korean_language(p.language));
  if not korean then
    return new;
  end if;
  if new.sale_intent = 'FOR_SALE' then
    raise exception 'Korean cards can be kept in your collection but not sold on Drop Rate yet'
      using errcode = '23514', constraint = 'korean_items_never_for_sale';
  end if;
  -- No price and no value, ever: never another language's price.
  new.store_price_minor := null;
  new.market_value_minor := null;
  new.recommended_retail_minor := null;
  new.imported_valuation_minor := null;
  new.imported_price_override_minor := null;
  new.latest_pricing_snapshot_id := null;
  return new;
end;
$$;

revoke all on function tcg.enforce_korean_never_for_sale() from public, anon, authenticated;
grant execute on function tcg.is_korean_language(text) to authenticated;

do $$
begin
  if exists (select 1 from tcg.inventory_items i
             left join tcg.catalogue_products p on p.id = i.catalogue_id
             where i.sale_intent = 'FOR_SALE'
               and (tcg.is_korean_language(i.language) or tcg.is_korean_language(p.language))) then
    raise exception 'A Korean item is already for sale: review it before installing this guard';
  end if;
end;
$$;

drop trigger if exists inventory_korean_never_for_sale on tcg.inventory_items;
create trigger inventory_korean_never_for_sale
  before insert or update on tcg.inventory_items
  for each row execute function tcg.enforce_korean_never_for_sale();

commit;
