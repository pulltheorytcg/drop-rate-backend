from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app import pokemon_catalogue_market as market

NOW = datetime(2026,10,10,tzinfo=timezone.utc)
REF = dict(provider='TCGdex',system_code='POKEMON_TCG',language='English',provider_id='sv01-001',
           set_id='sv01',set_name='Scarlet & Violet',name='Pineco',card_number='001/198',declared_card_count=1)
PRODUCT = dict(idProduct=123,idExpansion=5223,idCategory=51,categoryName='Pokémon Single',name='Pineco [Guard Press]')
BOX = dict(idProduct=456,idExpansion=5223,idCategory=52,categoryName='Pokémon Booster',name='Scarlet & Violet Booster')
PRICE = dict(idProduct=123,idCategory=51,trend=.1,**{'trend-holo':.5})
FX = SimpleNamespace(rate=Decimal('.75'),source='ECB_EURO_REFERENCE_RATES',effective_at=NOW,retrieved_at=NOW)


def test_complete_unowned_checklist_matches_and_retains_source_and_printing_identity():
    matches=market.matched_products([REF],{'123':PRODUCT},{'456':BOX})
    assert matches=={'sv01-001':PRODUCT}
    quotes=market.quotes_for(REF,PRODUCT,PRICE,NOW,FX)
    assert [q['price_gbp_minor'] for q in quotes]==[8,38]
    assert quotes[0]['reference_identity']=={key:REF[key] for key in ('name','set_id','card_number','set_name')}
    assert all(q['physical_valuation_eligible'] is False and q['collector_number_supplied_by_marketplace'] is False for q in quotes)


@pytest.mark.parametrize('label',['Pineco Lv.12 [Guard Press]','Pineco Lv.12'])
def test_numeric_level_metadata_does_not_hide_a_unique_complete_release_card(label):
    product={**PRODUCT,'name':label}
    assert market.matched_products([REF],{'123':product},{'456':BOX})=={'sv01-001':product}
    assert product['name']==label
    assert not market.matched_products([REF],{'123':product,'other':{**product,'idProduct':999,'name':'Pineco Lv.20'}},{'456':BOX})
    assert not market.matched_products([REF,{**REF,'provider_id':'sv01-002','card_number':'002/198'}],{'123':product},{'456':BOX})


@pytest.mark.parametrize('label',['Pineco Lv.X','Pineco LV.X','Pineco Lv.12 (V.1)',
                                  'Pineco (1st Edition) Lv.12','Pineco (205) Lv.12'])
def test_numeric_level_handling_never_removes_card_type_or_printing_evidence(label):
    assert not market.matched_products([REF],{'123':{**PRODUCT,'name':label}},{'456':BOX})


def test_lv_x_matches_only_a_corresponding_lv_x_reference():
    ref={**REF,'name':'Pineco LV.X'}
    product={**PRODUCT,'name':'Pineco Lv.X [Guard Press]'}
    assert market.matched_products([ref],{'123':product},{'456':BOX})=={'sv01-001':product}


def test_delta_species_expansion_retains_printed_symbol_and_ambiguity_guards():
    ref={**REF,'name':'Pineco δ'}
    product={**PRODUCT,'name':'Pineco δ Delta Species [Guard Press]'}
    assert market.matched_products([ref],{'123':product},{'456':BOX})=={'sv01-001':product}
    assert not market.matched_products([REF],{'123':product},{'456':BOX})
    for name in ['Pineco Delta Species','Pineco δ Delta Species (V.1)','Pineco δ Delta Species (1st Edition)']:
        assert not market.matched_products([ref],{'123':{**product,'name':name}},{'456':BOX})
    assert not market.matched_products([ref],{'123':product,'456':{**product,'idProduct':456}},{'456':BOX})


def test_kalos_release_uses_exact_theme_deck_title_and_category():
    ref={**REF,'set_id':'xy0','set_name':'Kalos Starter Set','provider_id':'xy0-1'}
    deck={**BOX,'idCategory':54,'categoryName':'Pokémon Theme Decks','name':'XY Kalos Starter Set: Chespin Theme Deck'}
    assert market.matched_products([ref],{'123':PRODUCT},{'456':deck})=={'xy0-1':PRODUCT}
    for change in [dict(idCategory=52),dict(name='Kalos Starter Set: Chespin Theme Deck'),dict(name='XY Kalos Starter Set: Chespin Theme Deck (JP)')]:
        assert not market.matched_products([ref],{'123':PRODUCT},{'456':{**deck,**change}})
    assert not market.matched_products([ref],{'123':PRODUCT},{'456':deck,'other':{**deck,'idExpansion':999}})
    assert not market.matched_products([{**ref,'set_id':'other'}],{'123':PRODUCT},{'456':deck})


@pytest.mark.parametrize('change',['provider','game','language','wrong_release','wrong_name','regional_release',
    'partial_checklist','unknown_count','duplicate_reference','duplicate_product','duplicate_release',
    'wrong_category','wrong_category_id','version_suffix','edition_suffix','number_suffix','gender'])
def test_ambiguous_partial_or_different_identity_is_not_priced(change):
    ref=deepcopy(REF);product=deepcopy(PRODUCT);box=deepcopy(BOX)
    refs=[ref];products={'123':product};boxes={'456':box}
    if change=='provider':ref['provider']='Unknown'
    if change=='game':ref['system_code']='ONE_PIECE_CARD_GAME'
    if change=='language':ref['language']='Japanese'
    if change=='wrong_release':box['name']='Other Set Booster'
    if change=='wrong_name':product['name']='Charizard [Guard Press]'
    if change=='regional_release':box['name']='Scarlet & Violet (Chinese) Booster'
    if change=='partial_checklist':ref['declared_card_count']=2
    if change=='unknown_count':ref['declared_card_count']=None
    if change=='duplicate_reference':refs.append({**ref,'provider_id':'sv01-201','card_number':'201/198'})
    if change=='duplicate_product':products['789']={**product,'idProduct':789}
    if change=='duplicate_release':boxes['789']={**box,'idProduct':789,'idExpansion':1}
    if change=='wrong_category':product['categoryName']='Pokémon Jumbo'
    if change=='wrong_category_id':product['idCategory']=1621
    if change=='version_suffix':product['name']='Pineco (V.1) [Guard Press]'
    if change=='edition_suffix':product['name']='Pineco (1st Edition) [Guard Press]'
    if change=='number_suffix':product['name']='Pineco (205) [Guard Press]'
    if change=='gender':ref['name']='Nidoran♀';product['name']='Nidoran♂ [Guard Press]'
    assert market.matched_products(refs,products,boxes)=={}


@pytest.mark.parametrize('field,value',[('idProduct',999),('idCategory',52),('trend',0),('trend',-1),('trend',True),('trend','NaN'),('trend',float('inf'))])
def test_invalid_price_or_wrong_category_is_rejected(field,value):
    price={**PRICE,field:value,'trend-holo':None}
    assert market.quotes_for(REF,PRODUCT,price,NOW,FX)==[]


@pytest.mark.asyncio
async def test_daily_pass_reads_entire_catalogue_without_inventory_and_does_not_hold_connection_for_provider(monkeypatch):
    writes=[];opened=0
    class Connection:
        async def fetch(self,sql):
            assert 'inventory' not in sql and 'reference_cards' in sql
            return [REF]
        async def executemany(self,sql,values):writes.extend(values)
    @asynccontextmanager
    async def connection(*args):
        nonlocal opened
        opened+=1
        try:yield Connection()
        finally:opened-=1
    async def download(client,path,**kwargs):
        assert opened==0
        if 'priceGuide' in path:return {'123':PRICE},NOW
        return ({'456':BOX} if 'nonsingles' in path else {'123':PRODUCT}),NOW
    class Provider:
        async def quote(self,**kwargs):
            assert opened==0
            return FX
    monkeypatch.setattr(market,'user_connection',connection)
    monkeypatch.setattr(market,'download',download)
    result=await market.refresh_pokemon_catalogue_prices(object(),uuid4(),Provider())
    assert result==dict(checked=1,matched=1,priced=1,provider_failures=0,inventory_rows_read=0)
    assert len(writes)==1 and writes[0][5:7]==(8,38)


@pytest.mark.asyncio
async def test_export_outage_preserves_existing_cache(monkeypatch):
    async def failed(*args,**kwargs):raise httpx.ReadTimeout('provider unavailable')
    def no_database(*args):raise AssertionError('No write on source failure')
    monkeypatch.setattr(market,'download',failed)
    monkeypatch.setattr(market,'user_connection',no_database)
    result=await market.refresh_pokemon_catalogue_prices(object(),uuid4(),object())
    assert result['provider_failures']==1 and result['priced']==0


# --- Printed gold-star / Delta Rainbow names Cardmarket spells out (14 Dec) ---

EX_REF = {**REF, 'set_id': 'ex10', 'set_name': 'Unseen Forces', 'provider_id': 'ex10-113', 'name': 'Entei ☆'}
EX_BOX = {**BOX, 'name': 'Unseen Forces Booster', 'idExpansion': 1548}
GOLD = {**PRODUCT, 'idExpansion': 1548, 'name': 'Entei Gold Star [Burning Turn | Detonation]'}


@pytest.mark.parametrize('ref_name, product_name', [
    ('Entei ☆', 'Entei Gold Star [Burning Turn | Detonation]'),
    ('Espeon ★', 'Espeon Gold Star [Psychic Rush]'),
    ('Groudon Star', 'Groudon Gold Star [Earth Crush]'),
    ('Charizard ☆ δ', 'Charizard Gold Star δ Delta Species [Rotating Claws | Dark Swirl]'),
    ('δ Rainbow Energy', 'Rainbow Energy Delta'),
])
def test_printed_symbol_names_match_cardmarket_spelling(ref_name, product_name):
    ref = {**EX_REF, 'name': ref_name}
    product = {**GOLD, 'name': product_name}
    assert market.matched_products([ref], {'1': product}, {'b': EX_BOX}) == {'ex10-113': product}
    quote = market.quotes_for(ref, product, {**PRICE, 'idProduct': product['idProduct']}, NOW, FX)[0]
    assert quote['match_basis'] == market.SYMBOL_ALIAS_BASIS
    assert quote['reference_identity']['name'] == ref_name  # printed identity kept
    # Repeatable and pure.
    assert market.matched_products([ref], {'1': product}, {'b': EX_BOX}) == {'ex10-113': product}
    assert product['name'] == product_name and ref['name'] == ref_name


@pytest.mark.parametrize('change', ['plain card in checklist too', 'two gold star products', 'plain ref',
                                    'plain product only', 'star word outside ex era', 'star inside a name',
                                    'other energy', 'gold star of other card'])
def test_printed_symbol_alias_stays_unpriced_when_ambiguous_or_different(change):
    ref = deepcopy(EX_REF); refs = [ref]; products = {'1': deepcopy(GOLD)}
    if change == 'plain card in checklist too':
        refs.append({**ref, 'provider_id': 'ex10-10', 'name': 'Entei'})
    if change == 'two gold star products': products['2'] = {**GOLD, 'idProduct': 124}
    if change == 'plain ref': ref['name'] = 'Entei'
    if change == 'plain product only': products['1']['name'] = 'Entei [Burning Turn]'
    if change == 'star word outside ex era':
        ref.update(name='Entei Star', set_id='pop5', set_name='Unseen Forces')
    if change == 'star inside a name': ref['name'] = 'Star Entei'
    if change == 'other energy':
        ref['name'] = 'δ Rainbow Energy'; products['1']['name'] = 'Rainbow Energy'
    if change == 'gold star of other card': products['1']['name'] = 'Raikou Gold Star [Lightning Turn]'
    assert 'ex10-113' not in market.matched_products(refs, products, {'b': EX_BOX}), change
    assert 'ex10-10' not in market.matched_products(refs, products, {'b': EX_BOX}), change


# --- A Cardmarket file older than the 3-day limit (the 12 Dec file, if still served on 16 Dec) ---

def stale_client():
    import json as _json
    body = _json.dumps({'version': 1, 'createdAt': '2026-12-12T02:41:04+0100',
                        'products': [{'idProduct': 1}]}).encode()
    class Client:
        @asynccontextmanager
        async def stream(self, method, url):
            class Response:
                def raise_for_status(self): return None
                async def aiter_bytes(self): yield body
            yield Response()
    return Client()


@pytest.mark.asyncio
async def test_stale_file_is_refused_with_a_clear_reason_and_no_database_access(monkeypatch):
    from app import sealed_market
    now = datetime(2026, 12, 16, 9, tzinfo=timezone.utc)
    # The real download raises the message the pass recognises.
    with pytest.raises(ValueError) as caught:
        await sealed_market.download(stale_client(), 'productList/products_singles_6.json',
                                     rows_key='products', now=now)
    assert str(caught.value) == market.STALE_FILE_ERROR
    async def stale(*args, **kwargs): raise ValueError(market.STALE_FILE_ERROR)
    def no_database(*args): raise AssertionError('no read or write when the file is stale')
    monkeypatch.setattr(market, 'download', stale)
    monkeypatch.setattr(market, 'user_connection', no_database)
    for _ in range(2):  # repeated runs behave the same
        result = await market.refresh_pokemon_catalogue_prices(object(), uuid4(), object())
        assert result['provider_failures'] == 1 and result['priced'] == 0
        assert result['reason'] == market.STALE_FILE_REASON
        assert result['max_file_age_days'] == 3 and result['existing_prices_untouched'] is True


@pytest.mark.asyncio
async def test_other_bad_data_keeps_its_generic_reason(monkeypatch):
    async def broken(*args, **kwargs): raise ValueError('Invalid bulk guide')
    monkeypatch.setattr(market, 'download', broken)
    result = await market.refresh_pokemon_catalogue_prices(object(), uuid4(), object())
    assert result['reason'] == 'ValueError' and 'existing_prices_untouched' not in result


def test_pokemon_keeps_the_three_day_file_limit():
    import inspect
    source = inspect.getsource(market.refresh_pokemon_catalogue_prices)
    assert 'max_age' not in source and 'GUIDE_FILE_MAX_AGE' not in source
