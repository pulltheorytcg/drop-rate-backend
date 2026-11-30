"""Disposable PostgreSQL: ASKING_DISPLAY_SQL returns what it did before plan 20 WP-A part 2.

Part 2 reorders the asking lookup (page cards, then their set groups, then each
card's own asking row by key, group check last) without changing any rule.
This runs the previous statement (kept verbatim below) and the new one, and the
UK/EU model query derived from each, on a fixture covering every rule: an exact
match, a twin printing that changes the group count, an expired row, a wrong
identity, a "012/100" card number, a digital set, a mismatched matching
evidence, too few sellers, a card with no ask and an unknown key.
Uses the pinned PGlite runtime; never a production DSN or provider.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.reference_asking_display import ASKING_DISPLAY_SQL
from app.uk_eu_reference_display import MODEL_DISPLAY_SQL
from catalogue_r2_cache_postgres import PGliteConnection
from shared_reference_fixture import install_reference_schema
from shared_reference_postgres import SCHEMA

# The statement as it was at c0dc88b3 (before plan 20 WP-A part 2).
LEGACY_ASKING_DISPLAY_SQL = r'''with wanted as materialized (
 select * from jsonb_to_recordset($1::jsonb) as x(
   key text,provider text,system_code text,language text,provider_id text)
),
r as materialized (
 select w.key,card.* from wanted w
 join tcg.reference_cards card using(provider,system_code,language,provider_id)
 where exists (select 1 from tcg.reference_asking_prices cached
   where (cached.provider,cached.system_code,cached.language,cached.provider_id)=
     (card.provider,card.system_code,card.language,card.provider_id))
)
select r.key,a.*,jsonb_build_object('provider_variant',r.evidence->'provider_variant','variant_title_terms',r.evidence->'variant_title_terms','set_title_terms',r.evidence->'set_title_terms','set_name',r.evidence->'set_name') as current_matching_reference_evidence,
 asking_groups.reference_group_count as current_reference_group_count,
 jsonb_build_object('name',r.name,'set_id',r.set_id,
 'card_number',r.card_number,'set_name',s.name,'finish',r.finish,'rarity',r.rarity) as current_identity
from r join tcg.reference_sets s using(provider,system_code,language,set_id)
left join (
 select other.provider,other.system_code,other.language,other.set_id,
   regexp_replace(lower(regexp_replace(regexp_replace(split_part(other.card_number,'/',1),'_p[0-9]+$','','i'),'[^[:alnum:]]','','g')),'^0+([0-9])','\1') as number_alias,count(*)::integer as reference_group_count
 from tcg.reference_cards other join (
   select distinct provider,system_code,language,set_id from r
 ) asking_sets using(provider,system_code,language,set_id)
 group by other.provider,other.system_code,other.language,other.set_id,regexp_replace(lower(regexp_replace(regexp_replace(split_part(other.card_number,'/',1),'_p[0-9]+$','','i'),'[^[:alnum:]]','','g')),'^0+([0-9])','\1')
) asking_groups on (asking_groups.provider,asking_groups.system_code,asking_groups.language,asking_groups.set_id)=
 (r.provider,r.system_code,r.language,r.set_id) and asking_groups.number_alias=regexp_replace(lower(regexp_replace(regexp_replace(split_part(r.card_number,'/',1),'_p[0-9]+$','','i'),'[^[:alnum:]]','','g')),'^0+([0-9])','\1')
left join tcg.reference_asking_prices a
 on (a.provider,a.system_code,a.language,a.provider_id)=(r.provider,r.system_code,r.language,r.provider_id)
 and a.reference_identity=jsonb_build_object('name',r.name,'set_id',r.set_id,
   'card_number',r.card_number,'set_name',s.name,'finish',r.finish,'rarity',r.rarity)
 and a.evidence->'matching_reference_evidence'=jsonb_build_object('provider_variant',r.evidence->'provider_variant','variant_title_terms',r.evidence->'variant_title_terms','set_title_terms',r.evidence->'set_title_terms','set_name',r.evidence->'set_name')
 and a.evidence->'reference_group_count'=to_jsonb(asking_groups.reference_group_count)
 and a.method_version='EBAY_UK_RAW_ASK_V1' and a.currency='GBP'
 and a.evidence->>'source'='EBAY_OFFICIAL_BROWSE'
 and a.evidence->>'shipping_basis'='ITEM_PLUS_SHIPPING'
 and a.evidence->>'shipping_context'='CONFIGURED_SHOP_POSTCODE_BENCHMARK'
 and a.evidence->>'condition'='Near Mint'
 and a.evidence->>'finish' in ('Normal','Holo','Reverse Holo','Foil','Parallel','Alt Art','Manga')
 and a.estimate_minor>0 and a.estimate_high_minor>=a.estimate_minor
 and a.listing_count>=3 and a.seller_count>=3 and a.seller_count<=a.listing_count
 and a.observed_at<=$2::timestamptz and a.observed_at>=$2::timestamptz-interval '3 days'
 and a.expires_at>$2::timestamptz and a.expires_at<=a.observed_at+interval '3 days'
 and not ((r.provider='TCGdex' and r.system_code='POKEMON_TCG'
 and r.language='English' and (r.set_id,s.name) in (('A1','Genetic Apex'),('P-A','Promos-A'),('A1a','Mythical Island'),('A2','Space-Time Smackdown'),('A2a','Triumphant Light'),('A2b','Shining Revelry'),('A3','Celestial Guardians'),('A3a','Extradimensional Crisis'),('A3b','Eevee Grove'),('A4','Wisdom of Sea and Sky'),('A4a','Secluded Springs'),('B1','Mega Rising'),('B1a','Crimson Blaze'),('B2','Fantastical Parade'),('B2a','Paldean Wonders'))))
where a.provider_id is not null'''


# uk_eu_reference_display builds its query from the display query this way.
def model_from(display_sql):
    return display_sql.replace(
        "select r.key,a.*,", "select r.key,a.*,a.snapshot_id as source_snapshot_id,r.evidence as reference_evidence,"
        "coalesce(m.quotes,'[]'::jsonb) as market_quotes,"
        "coalesce(b.quotes,'[]'::jsonb) as catalogue_quotes,"
    ).replace(
        "where a.provider_id is not null",
        "left join tcg.reference_market_prices m on (m.provider,m.system_code,m.language,m.provider_id)="
        "(r.provider,r.system_code,r.language,r.provider_id)\n"
        "left join tcg.reference_catalogue_prices b on (b.provider,b.system_code,b.language,b.provider_id)="
        "(r.provider,r.system_code,r.language,r.provider_id)\n"
        "where a.provider_id is not null",
    )


def _rows(records):
    return sorted(json.dumps(dict(record), sort_keys=True, default=str) for record in records)


async def main():
    db = await PGliteConnection.open()
    try:
        await db.execute(SCHEMA)
        await install_reference_schema(db)
        now = datetime.now(timezone.utc)
        sets = (("s1", "Set One"), ("s2", "Set Two"), ("A1", "Genetic Apex"))
        for set_id, name in sets:
            await db.execute("insert into tcg.reference_sets values('TCGdex','POKEMON_TCG','English',$1,$2,current_date-30)",
                             set_id, name)
        set_names = dict(sets)

        def matching(set_id):
            return {"provider_variant": "normal", "variant_title_terms": [],
                    "set_title_terms": [set_names[set_id].lower()], "set_name": set_names[set_id]}

        async def card(pid, set_id, number, finish="Normal", rarity="Common", name="Fixture"):
            await db.execute("""insert into tcg.reference_cards(provider,system_code,language,provider_id,set_id,name,
                card_number,rarity,finish,evidence) values('TCGdex','POKEMON_TCG','English',$1,$2,$3,$4,$5,$6,$7::jsonb)""",
                pid, set_id, name, number, rarity, finish, json.dumps(matching(set_id)))
            return dict(name=name, set_id=set_id, card_number=number, set_name=set_names[set_id],
                        finish=finish, rarity=rarity)

        async def ask(pid, identity, set_id, *, groups=1, sellers=4, observed=None, evidence_change=None):
            observed = observed or now - timedelta(hours=2)
            evidence = {"source": "EBAY_OFFICIAL_BROWSE", "shipping_basis": "ITEM_PLUS_SHIPPING",
                        "shipping_context": "CONFIGURED_SHOP_POSTCODE_BENCHMARK", "condition": "Near Mint",
                        "finish": identity["finish"], "matching_reference_evidence": matching(set_id),
                        "reference_group_count": groups}
            evidence.update(evidence_change or {})
            await db.execute("""insert into tcg.reference_asking_prices values('TCGdex','POKEMON_TCG','English',$1,$2,
                $3::jsonb,1000,1400,'GBP',6,$4,$5,$5,$6,'EBAY_UK_RAW_ASK_V1',$7::jsonb)""",
                pid, uuid4(), json.dumps(identity), sellers, observed, observed + timedelta(days=3), json.dumps(evidence))

        exact = await card("c1", "s1", "001")
        await ask("c1", exact, "s1")
        twin = await card("c2", "s1", "002")
        twin_holo = await card("c2b", "s1", "002", finish="Holo")
        await ask("c2", twin, "s1", groups=1)        # stale: the set has two "002" printings
        await ask("c2b", twin_holo, "s1", groups=2)  # current count: shown
        expired = await card("c3", "s2", "010")
        await ask("c3", expired, "s2", observed=now - timedelta(days=5))
        wrong = await card("c4", "s2", "011")
        await ask("c4", dict(wrong, rarity="Rare"), "s2")
        slash = await card("c5", "s2", "012/100")
        await ask("c5", slash, "s2")
        digital = await card("c6", "A1", "001")
        await ask("c6", digital, "A1")
        await card("c7", "s1", "003")
        other_terms = await card("c8", "s1", "004")
        await ask("c8", other_terms, "s1",
                  evidence_change={"matching_reference_evidence": {**matching("s1"), "set_name": "Other"}})
        few = await card("c9", "s2", "013")
        await ask("c9", few, "s2", sellers=2)
        await db.execute("""insert into tcg.reference_market_prices
            values('TCGdex','POKEMON_TCG','English','c1','[{"q": 1}]'::jsonb)""")

        keys = [{"key": "k:" + pid, "provider": "TCGdex", "system_code": "POKEMON_TCG", "language": "English",
                 "provider_id": pid}
                for pid in ("c1", "c2", "c2b", "c3", "c4", "c5", "c6", "c7", "c8", "c9", "missing")]
        assert MODEL_DISPLAY_SQL == model_from(ASKING_DISPLAY_SQL)
        checked = 0
        for new_sql, old_sql in ((ASKING_DISPLAY_SQL, LEGACY_ASKING_DISPLAY_SQL),
                                 (MODEL_DISPLAY_SQL, model_from(LEGACY_ASKING_DISPLAY_SQL))):
            for when in (now, now + timedelta(days=4)):
                for page in (keys, keys[:3], [], keys[4:6]):
                    new = _rows(await db.fetch(new_sql, json.dumps(page), when))
                    old = _rows(await db.fetch(old_sql, json.dumps(page), when))
                    assert new == old, (page, when, new, old)
                    checked += 1
            shown = await db.fetch(new_sql, json.dumps(keys), now)
            assert sorted(row["key"] for row in shown) == ["k:c1", "k:c2b", "k:c5"], [row["key"] for row in shown]
            assert {row["key"]: row["current_reference_group_count"] for row in shown}["k:c2b"] == 2
        model = {row["key"]: dict(row) for row in await db.fetch(MODEL_DISPLAY_SQL, json.dumps(keys), now)}
        quotes = model["k:c1"]["market_quotes"]
        assert (json.loads(quotes) if isinstance(quotes, str) else quotes) == [{"q": 1}]
        print(f"PASS: asking display and UK/EU model queries identical to the previous statement in {checked} "
              "page/clock cases; exact, twin group, expired, wrong identity, slash number, digital, evidence, "
              "sellers, no ask, unknown key")
    finally:
        await db.close()


if __name__ == '__main__':
    asyncio.run(main())
