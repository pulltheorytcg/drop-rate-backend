-- Event labels: pass-2 winner detections, one founder check, and the participation audit
-- (5 Dec 2026, lead-approved).
--
-- Pass 2 of the picture dry run (deployment 5892693f) read the logo areas enlarged. Its check
-- picture EB01-003_p3 came out PARTICIPATION though the picture says FINALIST: a missed winner
-- word makes a winner card look like participation. So:
--
-- 1. Add only pass 2's new winner-word detections (English), both checked by eye on the official
--    picture: OP05-037_p2 WINNER, ST10-008_p2 WINNER. None of pass 2's extra PARTICIPATION rows.
-- 2. EB01-003_p3 = FINALIST ("Regionals Finalist"), source FOUNDER: checked by eye on the
--    official picture (REGIONALS stamp with FINALIST below it).
-- 3. Audit of the existing PARTICIPATION labels where a wrong one could do harm (a number with
--    another _pN sibling that has no label or a winner-type label): 26 pictures checked by eye
--    (15 English, 11 Japanese). 7 English ones are winner-type cards and their PARTICIPATION
--    label is deleted here:
--      OP07-021_p6, OP07-047_p3, OP09-106_p2, OP09-106_p5, P-078_p4, P-089_p1  (FINALIST printed)
--      OP10-033_p1                                                            ("Top Player" printed)
--    The other 19 show the event stamp with no winner word and stay.
--
-- Guarded: the table must exist; inserts join a library row and never overwrite; the delete
-- touches only OFFICIAL_PICTURE_OCR PARTICIPATION rows of these 7 printing ids.
--
-- Rollback: delete from tcg.reference_card_event_labels where provider = 'Punk Records'
--   and language = 'English' and provider_id in ('OP05-037_p2','ST10-008_p2','EB01-003_p3');
--   the 7 deleted rows come back by re-running their lines of 20261205190000.

begin;

do $$
begin
  if to_regclass('tcg.reference_card_event_labels') is null then
    raise exception 'reference_card_event_labels is missing: apply 20261205170000 first';
  end if;
end $$;

delete from tcg.reference_card_event_labels
where provider = 'Punk Records' and system_code = 'ONE_PIECE_CARD_GAME' and language = 'English'
  and source = 'OFFICIAL_PICTURE_OCR' and event_role = 'PARTICIPATION'
  and provider_id in ('OP07-021_p6', 'OP07-047_p3', 'OP09-106_p2', 'OP09-106_p5', 'OP10-033_p1',
                      'P-078_p4', 'P-089_p1');

insert into tcg.reference_card_event_labels (provider, system_code, language, provider_id, event_role, label, source)
select r.provider, r.system_code, r.language, r.provider_id, p.event_role, p.label, p.source
from (values
  ('OP05-037_p2', 'English', 'WINNER', 'Event Winner', 'OFFICIAL_PICTURE_OCR'),
  ('ST10-008_p2', 'English', 'WINNER', 'Event Winner', 'OFFICIAL_PICTURE_OCR'),
  ('EB01-003_p3', 'English', 'FINALIST', 'Regionals Finalist', 'FOUNDER')
) as p (provider_id, language, event_role, label, source)
join tcg.reference_cards r
  on r.provider = 'Punk Records' and r.system_code = 'ONE_PIECE_CARD_GAME'
 and r.language = p.language and r.provider_id = p.provider_id
on conflict (provider, system_code, language, provider_id) do nothing;

commit;
