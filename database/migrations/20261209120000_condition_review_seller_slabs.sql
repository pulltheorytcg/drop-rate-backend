-- 11 Dec 2026: a founder can verify a SELLER's graded slab.
--
-- The founder condition review (backend/app/condition_review.py) now finds a
-- graded card held by an active seller (consignor), not only the founder's own
-- stock. Without this, a seller's slab could never reach VERIFIED_GRADED and so
-- could never list on Shopify. Its audit row (tcg.condition_review_events) is
-- written under the seller's owner_id, which the existing policies only allow
-- for the reviewer's own accounts.
--
-- These two policies let the roster-verified platform admin (is_platform_admin)
-- write and read that audit row for a seller's graded card only, as itself.
-- No role, membership, grant, inventory rule, decision or publication rule
-- changes. Raw seller cards are not opened up.
begin;

create policy platform_admin_seller_slab_review_inserts
on tcg.condition_review_events for insert to tcg_api
with check (
    (select tcg.is_platform_admin())
    and created_by_user_id=(select tcg.current_user_id())
    and exists (
        select 1
        from tcg.inventory_items i
        join tcg.owners o on o.id=i.owner_id
        where i.id=condition_review_events.inventory_id
          and i.owner_id=condition_review_events.owner_id
          and o.owner_type='CONSIGNOR' and o.active
          and nullif(btrim(i.grading_company),'') is not null
          and nullif(btrim(i.grade),'') is not null
    )
);

create policy platform_admin_seller_slab_review_reads
on tcg.condition_review_events for select to tcg_api
using (
    (select tcg.is_platform_admin())
    and exists (
        select 1
        from tcg.inventory_items i
        join tcg.owners o on o.id=i.owner_id
        where i.id=condition_review_events.inventory_id
          and i.owner_id=condition_review_events.owner_id
          and o.owner_type='CONSIGNOR' and o.active
          and nullif(btrim(i.grading_company),'') is not null
          and nullif(btrim(i.grade),'') is not null
    )
);

commit;
