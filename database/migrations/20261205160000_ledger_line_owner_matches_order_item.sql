-- A ledger line for an order item must carry that order item's owner
-- (owner requirement, 4 Dec 2026: "we need to be 100% sure that the sale of any
-- card is going to the right owner that it's allocated to").
--
-- Every code path already writes the order item's own owner (audited 4 Dec:
-- Shopify, eBay, Whatnot, refunds, fees, release; the commission trigger copies
-- the parent row's owner). order_items is immutable (order_items_immutable), so
-- an order item's owner never changes after the sale. This makes the database
-- refuse any future line that breaks the rule, whatever the code does.
--
-- Install guard: the ledger is locked against concurrent inserts, and the
-- migration refuses to install (raises, nothing changes) unless every existing
-- line with an order item already has that item's owner.
--
-- Rollback: drop trigger financial_ledger_order_item_owner on
-- tcg.financial_ledger_entries; drop function tcg.enforce_ledger_order_item_owner();
--
-- One explicit transaction: the migration gate runs a file statement by
-- statement without an implicit transaction, and LOCK TABLE needs one. The
-- lock, the check, the function and the trigger install together or not at all.

begin;

lock table tcg.financial_ledger_entries in share row exclusive mode;

do $$
declare
  mismatched bigint;
begin
  select count(*) into mismatched
  from tcg.financial_ledger_entries le
  join tcg.order_items oi on oi.id = le.order_item_id
  where le.owner_id is distinct from oi.owner_id;
  if mismatched > 0 then
    raise exception 'Ledger owner guard not installed: % ledger line(s) differ from their order item owner',
      mismatched using errcode = '23514';
  end if;
end $$;

-- SECURITY DEFINER so the check always sees the order item, whichever role
-- inserts the line (row-level security never hides it from the check).
create or replace function tcg.enforce_ledger_order_item_owner()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
  item_owner uuid;
begin
  if new.order_item_id is null then
    return new;
  end if;
  select oi.owner_id into item_owner from tcg.order_items oi where oi.id = new.order_item_id;
  if item_owner is null then
    -- Unknown order item: the foreign key reports it.
    return new;
  end if;
  if new.owner_id is distinct from item_owner then
    raise exception 'Ledger line owner does not own order item %', new.order_item_id
      using errcode = '23514';
  end if;
  return new;
end;
$$;

revoke all on function tcg.enforce_ledger_order_item_owner() from public, anon, authenticated;

drop trigger if exists financial_ledger_order_item_owner on tcg.financial_ledger_entries;
create trigger financial_ledger_order_item_owner
  before insert on tcg.financial_ledger_entries
  for each row execute function tcg.enforce_ledger_order_item_owner();

commit;
