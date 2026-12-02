-- eBay fee pass: remember what happened when each eBay order was last checked
-- (review of PR #1204, findings B and D).
--
-- Without this, the hourly pass took the 25 oldest eBay orders without a
-- confirmed fee every hour. A refunded or cancelled order is "left for a
-- person" and never gets a fee, so it came back every hour; 25 of them stopped
-- every newer sale from ever getting its fee. With this table the pass:
--   * backs off an order that needs a person or has no fee yet (1h, 2h, 4h ...
--     up to 24h), stops after a bounded number of tries and raises a founder
--     alert (Action Required, category CHANNEL);
--   * takes never-checked orders first, then the least recently checked, so a
--     new sale is always reached;
--   * re-reads a recorded fee once a day for 30 days so a later change by eBay
--     is seen (an adjusting ledger row while the money is unreleased, a founder
--     alert after release).
--
-- Additive only: one new table, nothing else changes. The backend works
-- before this is applied (newest orders first, no re-reading of recorded
-- fees) and starts using it as soon as it exists.
--
-- Rollback (if never needed): drop table tcg.ebay_fee_checks;

begin;

create table tcg.ebay_fee_checks (
    order_id uuid primary key references tcg.orders(id),
    last_status text not null
        check (last_status in ('WAITING','REVIEW','FETCH_FAILED','RECORDED')),
    reason text not null default '',
    attempts integer not null default 0 check (attempts >= 0),
    last_checked_at timestamptz,
    next_check_at timestamptz,
    given_up_at timestamptz,
    last_rechecked_at timestamptz,
    next_recheck_at timestamptz,
    recheck_status text
        check (recheck_status is null
               or recheck_status in ('UNCHANGED','ADJUSTED','CHANGED_AFTER_RELEASE','REFUND_HANDLED',
                                     'REFUND_NOT_RECORDED','WAITING','REVIEW','FETCH_FAILED')),
    recheck_stopped_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create index ebay_fee_checks_next_check_idx
    on tcg.ebay_fee_checks(next_check_at) where given_up_at is null;

alter table tcg.ebay_fee_checks enable row level security;

create policy admin_access on tcg.ebay_fee_checks
    for all to postgres
    using (true)
    with check (true);

-- Only Drop Rate (a platform admin) reads or writes these; sellers never see them.
create policy platform_admin_only on tcg.ebay_fee_checks
    for all to tcg_api
    using (tcg.is_platform_admin())
    with check (tcg.is_platform_admin());

revoke all on tcg.ebay_fee_checks from anon, authenticated;
grant select, insert, update on tcg.ebay_fee_checks to tcg_api;
revoke delete on tcg.ebay_fee_checks from tcg_api;

commit;
