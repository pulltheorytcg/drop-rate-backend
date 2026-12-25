-- Daily social posts v1: the immutable post record and its one approval decision
-- (docs/DAILY_SOCIAL_POSTING.md, docs/SOCIAL_POST_RECORD.md). Additive and backend-only:
-- nothing here changes inventory, ownership, prices, settlements or the ledger.
-- Same security shape as 20261004133308_marketing_specialists_v1.sql: forced RLS, rows limited
-- to the acting active platform admin, narrow column grants to tcg_api only, no UPDATE, DELETE
-- or TRUNCATE, and an immutability trigger (SECURITY INVOKER).
-- Rollback, only while both tables are still empty (decisions are approval history and are kept
-- otherwise): drop table tcg.social_post_decisions; drop table tcg.social_posts;
-- drop function tcg.social_post_history_guard();
create table tcg.social_posts (
    id uuid primary key default gen_random_uuid(),
    created_by uuid not null references auth.users(id),
    post_date date not null,
    revision integer not null check (revision between 1 and 1000),
    post_type text not null check (post_type in ('new_in_stock','weekly_movers','chase_card_spotlight',
        'release_radar','collector_know_how','community_question','behind_the_scenes')),
    content jsonb not null check (jsonb_typeof(content) = 'object' and octet_length(content::text) <= 262144),
    content_sha256 text not null check (content_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz not null default now(),
    check (content->>'post_type' = post_type),
    unique (created_by, post_date, revision),
    unique (created_by, content_sha256),
    -- Target of the decision's foreign key: a decision names the exact snapshot and its owner.
    unique (id, content_sha256, created_by)
);
create table tcg.social_post_decisions (
    id uuid primary key default gen_random_uuid(),
    post_id uuid not null unique,
    content_sha256 text not null check (content_sha256 ~ '^[0-9a-f]{64}$'),
    decision text not null check (decision in ('APPROVED','REJECTED')),
    decided_by uuid not null references auth.users(id),
    note text not null default '' check (length(note) <= 1000),
    decided_at timestamptz not null default now(),
    -- The hash must be the post's own hash, and only the post's founder decides it.
    foreign key (post_id, content_sha256, decided_by) references tcg.social_posts(id, content_sha256, created_by)
);
create index social_posts_actor_date on tcg.social_posts(created_by, post_date desc, revision desc);

alter table tcg.social_posts enable row level security;
alter table tcg.social_posts force row level security;
alter table tcg.social_post_decisions enable row level security;
alter table tcg.social_post_decisions force row level security;
revoke all on tcg.social_posts, tcg.social_post_decisions from public, anon, authenticated;
grant select on tcg.social_posts, tcg.social_post_decisions to tcg_api;
grant insert(created_by,post_date,revision,post_type,content,content_sha256) on tcg.social_posts to tcg_api;
grant insert(post_id,content_sha256,decision,decided_by,note) on tcg.social_post_decisions to tcg_api;
create policy social_posts_read on tcg.social_posts for select to tcg_api
    using (created_by = tcg.current_user_id() and tcg.is_platform_admin());
create policy social_posts_insert on tcg.social_posts for insert to tcg_api
    with check (created_by = tcg.current_user_id() and tcg.is_platform_admin());
create policy social_post_decisions_read on tcg.social_post_decisions for select to tcg_api
    using (decided_by = tcg.current_user_id() and tcg.is_platform_admin());
create policy social_post_decisions_insert on tcg.social_post_decisions for insert to tcg_api
    with check (decided_by = tcg.current_user_id() and tcg.is_platform_admin()
        and exists (select 1 from tcg.social_posts p
                    where p.id = post_id and p.content_sha256 = social_post_decisions.content_sha256
                      and p.created_by = tcg.current_user_id()));

create function tcg.social_post_history_guard() returns trigger
language plpgsql security invoker set search_path = pg_catalog, tcg as $$
begin
    raise exception using errcode = '55000', message = 'Social post history is immutable';
end;
$$;
revoke all on function tcg.social_post_history_guard() from public, anon, authenticated;
grant execute on function tcg.social_post_history_guard() to tcg_api;
create trigger social_posts_immutable before update or delete on tcg.social_posts
    for each row execute function tcg.social_post_history_guard();
create trigger social_posts_no_truncate before truncate on tcg.social_posts
    for each statement execute function tcg.social_post_history_guard();
create trigger social_post_decisions_immutable before update or delete on tcg.social_post_decisions
    for each row execute function tcg.social_post_history_guard();
create trigger social_post_decisions_no_truncate before truncate on tcg.social_post_decisions
    for each statement execute function tcg.social_post_history_guard();
