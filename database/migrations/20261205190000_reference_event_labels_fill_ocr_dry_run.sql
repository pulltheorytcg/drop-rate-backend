-- Fill tcg.reference_card_event_labels with the 56 positive labels from the read-only
-- picture dry run of 5 Dec 2026 (benchmark deployment c0d6ac21; lead-approved).
--
-- Only positive labels: PARTICIPATION 33, CHAMPION 13, FINALIST 5, WINNER 5. A picture
-- the dry run found no event text on (460) gets no label: that is "not known", never
-- "not an event". Dry run on production before this file: 56 proposed, 56 match a
-- library row (provider Punk Records, One Piece, same language and printing id),
-- 0 unmatched, no printing id with two roles.
--
-- Guarded: the table must exist (20261205170000); only rows matching a library row
-- are written; an existing label is never overwritten (on conflict do nothing).
-- source = 'OFFICIAL_PICTURE_OCR' (the table's check allows only OFFICIAL_PICTURE_OCR and
-- FOUNDER; the first gate run of this file failed on a run-tag source and wrote nothing). The
-- run is this file: deployment c0d6ac21, 5 Dec 2026. These are the first OFFICIAL_PICTURE_OCR rows.
--
-- Rollback: delete from tcg.reference_card_event_labels where source = 'OFFICIAL_PICTURE_OCR';

begin;

do $$
begin
  if to_regclass('tcg.reference_card_event_labels') is null then
    raise exception 'reference_card_event_labels is missing: apply 20261205170000 first';
  end if;
end $$;

insert into tcg.reference_card_event_labels (provider, system_code, language, provider_id, event_role, label, source)
select r.provider, r.system_code, r.language, r.provider_id, p.event_role, p.label, 'OFFICIAL_PICTURE_OCR'
from (values
  ('EB01-003_p4', 'English', 'CHAMPION', 'Event Champion'),
  ('EB01-043_p3', 'English', 'CHAMPION', 'Event Champion'),
  ('EB01-043_p6', 'English', 'CHAMPION', 'Event Champion'),
  ('EB02-019_p2', 'English', 'WINNER', 'Event Winner'),
  ('OP01-015_p1', 'English', 'PARTICIPATION', 'Regionals'),
  ('OP02-063_p1', 'English', 'PARTICIPATION', 'Regionals'),
  ('OP06-110_p1', 'English', 'PARTICIPATION', 'Regionals'),
  ('OP07-021_p4', 'English', 'CHAMPION', 'Event Champion'),
  ('OP07-021_p6', 'English', 'PARTICIPATION', 'Regionals'),
  ('OP07-021_p7', 'English', 'CHAMPION', 'Regionals Champion'),
  ('OP07-047_p3', 'English', 'PARTICIPATION', 'Regionals'),
  ('OP07-047_p4', 'English', 'CHAMPION', 'Regionals Champion'),
  ('OP07-053_p2', 'English', 'PARTICIPATION', 'Championship'),
  ('OP07-053_p4', 'English', 'WINNER', 'Event Winner'),
  ('OP07-066_p2', 'English', 'FINALIST', 'Event Finalist'),
  ('OP07-080_p1', 'English', 'PARTICIPATION', 'Championship'),
  ('OP07-091_p1', 'English', 'PARTICIPATION', 'Regionals'),
  ('OP07-109_p4', 'English', 'FINALIST', 'Event Finalist'),
  ('OP09-027_p3', 'English', 'WINNER', 'Event Winner'),
  ('OP09-106_p1', 'English', 'PARTICIPATION', 'Regional'),
  ('OP09-106_p2', 'English', 'PARTICIPATION', 'Regionals'),
  ('OP09-106_p3', 'English', 'CHAMPION', 'Event Champion'),
  ('OP09-106_p4', 'English', 'PARTICIPATION', 'Regionals'),
  ('OP09-106_p5', 'English', 'PARTICIPATION', 'Regionals'),
  ('OP09-106_p6', 'English', 'CHAMPION', 'Regionals Champion'),
  ('OP09-108_p2', 'English', 'WINNER', 'Event Winner'),
  ('OP10-033_p1', 'English', 'PARTICIPATION', 'Championship'),
  ('OP10-033_p2', 'English', 'FINALIST', 'Event Finalist'),
  ('OP10-092_p2', 'English', 'FINALIST', 'Event Finalist'),
  ('P-001_p5', 'English', 'PARTICIPATION', 'Regionals'),
  ('P-003_p1', 'English', 'PARTICIPATION', 'Regionals'),
  ('P-041_p1', 'English', 'PARTICIPATION', 'Regionals'),
  ('P-078_p2', 'English', 'CHAMPION', 'Event Champion'),
  ('P-078_p3', 'English', 'PARTICIPATION', 'Regionals'),
  ('P-078_p4', 'English', 'PARTICIPATION', 'Regional'),
  ('P-078_p5', 'English', 'CHAMPION', 'Regional Champion'),
  ('P-079_p2', 'English', 'PARTICIPATION', 'Championship'),
  ('P-085_p2', 'English', 'CHAMPION', 'Event Champion'),
  ('P-089_p1', 'English', 'PARTICIPATION', 'Offline'),
  ('P-089_p2', 'English', 'CHAMPION', 'Offline Champion'),
  ('ST01-012_p6', 'English', 'WINNER', 'Event Winner'),
  ('ST01-015_p1', 'English', 'PARTICIPATION', 'Regionals'),
  ('ST03-008_p3', 'English', 'PARTICIPATION', 'Regionals'),
  ('ST17-003_p2', 'English', 'FINALIST', 'Event Finalist'),
  ('ST21-015_p2', 'English', 'CHAMPION', 'Event Champion'),
  ('OP02-096_p3', 'Japanese', 'PARTICIPATION', 'Championship'),
  ('OP02-099_p4', 'Japanese', 'PARTICIPATION', 'Championship'),
  ('OP02-114_p3', 'Japanese', 'PARTICIPATION', 'Championship'),
  ('OP03-112_p3', 'Japanese', 'PARTICIPATION', 'Championship'),
  ('OP03-123_p2', 'Japanese', 'PARTICIPATION', 'Championship'),
  ('OP05-091_p3', 'Japanese', 'PARTICIPATION', 'Championship'),
  ('P-001_p2', 'Japanese', 'PARTICIPATION', 'Championship'),
  ('ST03-008_p1', 'Japanese', 'PARTICIPATION', 'Championship'),
  ('ST10-006_p2', 'Japanese', 'PARTICIPATION', 'Championship'),
  ('ST10-010_p2', 'Japanese', 'PARTICIPATION', 'Championship'),
  ('ST10-013_p2', 'Japanese', 'PARTICIPATION', 'Championship')
) as p(provider_id, language, event_role, label)
join tcg.reference_cards r
  on r.provider = 'Punk Records' and r.system_code = 'ONE_PIECE_CARD_GAME'
 and r.language = p.language and r.provider_id = p.provider_id
on conflict (provider, system_code, language, provider_id) do nothing;

commit;
