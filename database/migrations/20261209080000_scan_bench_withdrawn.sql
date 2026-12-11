-- Scan bench: Back and Undo withdraw a label (9 Dec 2026).
--
-- Labels stay append-only. Withdrawing one is a new row, level WITHDRAWN, that supersedes it (same scan, same
-- founder; the existing guard checks both). A WITHDRAWN row names no card.
-- tcg.recognition_bench_label_current leaves out WITHDRAWN rows, so a withdrawn scan has no current label
-- for that founder: it is back in their queue and out of every count, dispute and report (all of them read
-- this view). Labelling the scan again supersedes the WITHDRAWN row, so each chain stays one line.
--
-- Additive. Rollback (only while no WITHDRAWN row exists):
--   create or replace view tcg.recognition_bench_label_current with (security_invoker = true) as
--     select l.* from tcg.recognition_bench_labels l
--     where not exists (select 1 from tcg.recognition_bench_labels later where later.supersedes_label_id = l.id);
--   alter table tcg.recognition_bench_labels drop constraint recognition_bench_labels_withdrawn_check;
--   alter table tcg.recognition_bench_labels drop constraint recognition_bench_labels_level_check;
--   alter table tcg.recognition_bench_labels add constraint recognition_bench_labels_level_check
--     check (level in ('PRINTING', 'CARD', 'NOT_IN_CATALOGUE', 'CANT_TELL'));

begin;

alter table tcg.recognition_bench_labels drop constraint recognition_bench_labels_level_check;
alter table tcg.recognition_bench_labels add constraint recognition_bench_labels_level_check
    check (level in ('PRINTING', 'CARD', 'NOT_IN_CATALOGUE', 'CANT_TELL', 'WITHDRAWN'));
alter table tcg.recognition_bench_labels add constraint recognition_bench_labels_withdrawn_check
    check (level <> 'WITHDRAWN' or supersedes_label_id is not null);

-- Each founder's current label per scan: their latest one that no later row replaces, unless that is a
-- withdrawal (then the scan has no current label of theirs).
create or replace view tcg.recognition_bench_label_current with (security_invoker = true) as
select l.*
from tcg.recognition_bench_labels l
where l.level <> 'WITHDRAWN'
  and not exists (select 1 from tcg.recognition_bench_labels later
                  where later.supersedes_label_id = l.id);

revoke all on tcg.recognition_bench_label_current from anon, authenticated;
grant select on tcg.recognition_bench_label_current to tcg_api;

commit;
