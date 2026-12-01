-- Read-only export of the cards build_index.py needs (Pokemon and One Piece with a verified picture).
-- Run in batches through the Supabase SQL tool; each batch's text result is saved to a file and
-- turned into the CSV build_index.py reads. ref_key is computed afterwards exactly as the backend does
-- ('r:' || md5(provider \x1f system_code \x1f language \x1f provider_id)).
set local statement_timeout = '15s';
set local default_transaction_read_only = on;
select count(*) n,
       string_agg(concat_ws(chr(9), r.provider, r.system_code, r.language, r.provider_id,
                            r.card_number, m.object_key, m.content_sha256,
                            replace(r.name, chr(9), ' '), replace(s.name, chr(9), ' ')),
                  chr(10) order by r.provider_id) rows
from tcg.reference_cards r
join tcg.reference_sets s using (provider, system_code, language, set_id)
join tcg.reference_image_mirrors m using (provider, system_code, language, provider_id)
where m.status = 'VERIFIED'
  and r.system_code = :system_code and r.language = :language
  and m.object_key like 'drop-rate/private-media/%';
