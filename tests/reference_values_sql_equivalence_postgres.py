"""Disposable PostgreSQL: REFERENCE_VALUES_SQL returns exactly what it did before plan 20 WP-A.

WP-A moved ``tcg.cardmarket_reference_current`` out of the DISTINCT ON query so
it runs only on the kept rows. This compares the new statement with the
previous inline statement (kept verbatim below) on a fixture with deep history,
a latest row whose quote is no longer cached behind an older row whose quote
is, sold and guide rows side by side, a vetoed mapping and a card with no value.
Uses the pinned PGlite runtime; never a production DSN or provider.
"""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.inventory_reference_values import REFERENCE_VALUES_SQL
from catalogue_r2_cache_postgres import PGliteConnection
from shared_reference_fixture import install_reference_schema
from shared_reference_postgres import SCHEMA

# The statement as it was at 7fcc504a (function evaluated on every history row), plus guide_role (12 Dec 2026).
LEGACY_REFERENCE_VALUES_SQL = """
select distinct on(s.catalogue_id,s.basis_condition,s.basis_language,s.grading_company,s.grade,s.seal_status,s.evidence->>'method')
 s.id as snapshot_id,s.catalogue_id,s.basis_condition,s.basis_language,
 s.grading_company,s.grade,s.seal_status,s.market_value_minor,s.recommended_retail_minor,s.confidence,
 s.evidence_checked_at,s.oldest_sale_at,s.calculated_at,s.algorithm_version,
 s.evidence->>'method' as method,s.evidence->>'limitation' as limitation,
 s.evidence->>'input_sale_count' as input_sale_count,
 s.evidence->'comps' as comps,
 s.evidence->>'book_identity_digest' as book_identity_digest,
 s.evidence->'reference' as guide_reference,
 s.evidence->'quote'->>'valuation_role' as guide_role,  -- the one column added since (12 Dec 2026)
 case when s.evidence->>'method'='CATALOGUE_CARDMARKET_V1'
      then tcg.cardmarket_reference_current(s.evidence) else true end as reference_current
from tcg.catalogue_market_snapshots s
join tcg.catalogue_products p on p.id=s.catalogue_id
where s.catalogue_id=any($1::uuid[])
 and s.identity_digest=md5(concat_ws(chr(31),p.product_type,p.game,p.name,p.set_name,p.card_number,p.variant,p.rarity,p.language))
 and s.evidence->>'method' in ('CATALOGUE_EBAY_V4','CATALOGUE_CARDMARKET_V1')
 and s.evidence_checked_at<=$2 and s.calculated_at<=$2
 and not exists(select 1 from tcg.market_source_mappings m
   where m.catalogue_id=p.id and m.source=case when s.evidence->>'method'='CATALOGUE_EBAY_V4' then 'EBAY' else 'CARDMARKET' end
   and m.match_status in ('REVIEW','REJECTED'))
 and (s.evidence->>'method'<>'CATALOGUE_CARDMARKET_V1' or not exists(
   select 1 from tcg.provider_catalogue_mappings m where m.catalogue_id=p.id
   and m.provider_language=s.basis_language and m.match_status in ('REVIEW','REJECTED')))
order by s.catalogue_id,s.basis_condition,s.basis_language,s.grading_company,s.grade,s.seal_status,s.evidence->>'method',
 s.evidence_checked_at desc,s.calculated_at desc,s.id
"""


def _rows(records):
    return sorted((dict(record) for record in records), key=lambda row: str(row['snapshot_id']))


async def main():
    db = await PGliteConnection.open()
    try:
        await db.execute(SCHEMA)
        await install_reference_schema(db)
        now = datetime.now(timezone.utc)
        await db.execute("insert into tcg.reference_sets values('Cardmarket','POKEMON_TCG','English','fixture','Fixture set',current_date-30)")

        async def insert(row):
            await db.execute("insert into tcg.catalogue_market_snapshots select * from "
                             "jsonb_populate_record(null::tcg.catalogue_market_snapshots,$1::jsonb)", row)

        async def card(number):
            catalogue = uuid4()
            await db.execute("insert into tcg.catalogue_products values($1,'CARD','Pokemon','Synthetic','Fixture set',$2,'Normal','Common','English')",
                             catalogue, number)
            await db.execute("""insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,card_number,rarity)
                values('Cardmarket','POKEMON_TCG','English',$1,'fixture','Synthetic',$2,'Common')""", f'fixture-{number}', number)
            digest = await db.fetchval("""select md5(concat_ws(chr(31),product_type,game,name,set_name,
                card_number,variant,rarity,language)) from tcg.catalogue_products where id=$1""", catalogue)
            return catalogue, digest

        def guide(catalogue, digest, number, days_ago, price):
            checked = now - timedelta(days=days_ago, hours=1)
            reference = dict(provider='Cardmarket', system_code='POKEMON_TCG', reference_language='English',
                             provider_id=f'fixture-{number}', set_id='fixture')
            quote = dict(source='CARDMARKET_BULK_SINGLES', finish='Normal', source_field='trend',
                         product_id=f'fixture-{number}', original_currency='EUR', fx_source='ECB_EURO_REFERENCE_RATES',
                         reference_printing_id=f'fixture-{number}', reference_rarity='Common',
                         reference_identity=dict(name='Synthetic', set_id='fixture', card_number=number, set_name='Fixture set'),
                         price_gbp_minor=price, observed_at=checked.isoformat())
            return dict(id=str(uuid4()), catalogue_id=str(catalogue), identity_digest=digest, basis_key='guide-normal',
                        basis_condition=None, basis_language='English', grading_company=None, grade=None, seal_status=None,
                        market_value_minor=price, recommended_retail_minor=price + 100, confidence=0.5,
                        algorithm_version='drop-rate-market-v4', oldest_sale_at=None,
                        evidence_checked_at=checked.isoformat(), calculated_at=(checked + timedelta(minutes=10)).isoformat(),
                        calculation_day=checked.date().isoformat(), evidence_digest=str(uuid4()),
                        evidence=dict(method='CATALOGUE_CARDMARKET_V1', input_sale_count=0,
                                      valuation_kind='REFERENCE_ESTIMATE', source='CARDMARKET',
                                      ruleset_revision='fixture-v1', reference=reference, quote=quote))

        def sold(row, days_ago, price, condition='Near Mint'):
            checked = now - timedelta(days=days_ago, hours=2)
            result = deepcopy(row)
            result.update(id=str(uuid4()), basis_key=f'raw-{condition}', basis_condition=condition, market_value_minor=price,
                          oldest_sale_at=(checked - timedelta(days=5)).isoformat(),
                          evidence_checked_at=checked.isoformat(), calculated_at=(checked + timedelta(minutes=5)).isoformat(),
                          calculation_day=checked.date().isoformat(), evidence_digest=str(uuid4()),
                          evidence=dict(method='CATALOGUE_EBAY_V4', input_sale_count=5, source='EBAY_GB', limitation='fixture'))
            return result

        # A: deep history; only the latest guide quote is in today's cache.
        a, a_digest = await card('001')
        a_rows = [guide(a, a_digest, '001', days, 1000 + days) for days in range(0, 40)]
        await db.execute("insert into tcg.reference_market_prices values('Cardmarket','POKEMON_TCG','English','fixture-001',$1::jsonb)",
                         [a_rows[0]['evidence']['quote']])
        a_rows += [sold(a_rows[0], days, 1500 + days) for days in range(0, 20)]
        a_rows += [sold(a_rows[0], days, 900 + days, 'Damaged') for days in (3, 30)]
        # B: the latest guide's quote is no longer cached; an older one still is.
        b, b_digest = await card('002')
        b_rows = [guide(b, b_digest, '002', days, 2000 + days) for days in range(0, 15)]
        await db.execute("insert into tcg.reference_market_prices values('Cardmarket','POKEMON_TCG','English','fixture-002',$1::jsonb)",
                         [b_rows[5]['evidence']['quote']])
        # C: no market history at all. D: guide vetoed by a REVIEW mapping, sold kept.
        c, _ = await card('003')
        d, d_digest = await card('004')
        d_rows = [guide(d, d_digest, '004', days, 3000) for days in range(0, 5)]
        d_rows.append(sold(d_rows[0], 1, 3100))
        await db.execute("insert into tcg.market_source_mappings values($1,'CARDMARKET','REVIEW')", d)
        # E: a row recorded after "now" must not be selected by either statement.
        e, e_digest = await card('005')
        e_future = guide(e, e_digest, '005', 0, 4000)
        e_future['calculated_at'] = (now + timedelta(hours=1)).isoformat()
        for row in a_rows + b_rows + d_rows + [e_future]:
            await insert(row)

        ids = [a, b, c, d, e]
        legacy = _rows(await db.fetch(LEGACY_REFERENCE_VALUES_SQL, ids, now))
        current = _rows(await db.fetch(REFERENCE_VALUES_SQL, ids, now))
        assert current == legacy, 'WP-A query must return the same rows and values as before'
        by_card = {(str(row['catalogue_id']), row['method'], row['basis_condition']): row for row in current}
        assert len(current) == len(by_card) == 5, by_card.keys()
        assert by_card[(str(a), 'CATALOGUE_CARDMARKET_V1', None)]['reference_current'] is True
        assert by_card[(str(a), 'CATALOGUE_CARDMARKET_V1', None)]['snapshot_id'] == a_rows[0]['id']
        assert by_card[(str(b), 'CATALOGUE_CARDMARKET_V1', None)]['reference_current'] is False, \
            'An older cached quote must not make the latest, uncached guide current'
        assert by_card[(str(a), 'CATALOGUE_EBAY_V4', 'Near Mint')]['reference_current'] is True
        assert (str(d), 'CATALOGUE_CARDMARKET_V1', None) not in by_card
        assert (str(d), 'CATALOGUE_EBAY_V4', 'Near Mint') in by_card
        assert not any(row['catalogue_id'] in (c, e) or str(row['catalogue_id']) in (str(c), str(e)) for row in current)
        assert set(current[0]) == set(legacy[0]) and 'evidence' not in current[0], 'No extra column is returned'
        print('PASS: REFERENCE_VALUES_SQL identical to the previous statement on deep history, uncached latest guide, '
              'sold and guide rows, vetoed mapping, empty card and future rows')
    finally:
        await db.close()


if __name__ == '__main__':
    asyncio.run(main())
