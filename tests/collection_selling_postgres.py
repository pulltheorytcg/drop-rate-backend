"""Extend disposable seller PostgreSQL suite: collecting vs selling remain separate."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from fastapi import HTTPException
from app import owner_inventory as api
from app import quick_sell as qs

async def verify_collection_selling(db,pool,request,user,access,foreign):
    root=Path(__file__).resolve().parents[1]
    for name in ('202609230016_harden_inventory_physical_state.sql','202609240005_inventory_physical_state_separation.sql'):
        await db.execute((root/'database/migrations'/name).read_text())
    card,raw,other,slab,approved=[uuid4() for _ in range(5)]
    await db.execute("insert into tcg.catalogue_products(id,identity_key,product_type,game,name,set_name,card_number,variant,rarity,language) values($1,'listing-fixture','CARD','One Piece','Fixture card','Fixture set','OP99-001','','C','Japanese')",card)
    await db.execute("insert into tcg.catalogue_product_profiles(catalogue_id,system_code,identity_status) values($1,'ONE_PIECE_CARD_GAME','VERIFIED')",card)
    await db.executemany("insert into tcg.inventory_items(id,owner_id,catalogue_id,inventory_code,status,sale_intent,language,grading_company,grade) values($1,$2,$3,$4,$5,'PERSONAL_COLLECTION','Japanese',$6,$7)",[(raw,access['owner_id'],card,'INV-LIST-RAW','DRAFT',None,None),(other,foreign,card,'INV-LIST-OTHER','DRAFT',None,None),(slab,access['owner_id'],card,'INV-LIST-SLAB','DRAFT','PSA','10'),(approved,access['owner_id'],card,'INV-LIST-APPROVED','APPROVED',None,None)])
    before=await db.fetch('select * from tcg.inventory_items where id=any($1::uuid[]) order by id',[raw,other,slab,approved])
    # Plan 18 WP-A (owner decision 29 Nov 2026, "Auto approve all"): a seller's
    # card sent from the listing form is sold by the one-tap rules. Nothing is
    # parked in INSPECTION, and no Drop Rate check is needed at any value.
    # This suite's hand-built schema has no owner-scoped storage locations or
    # shipping-profile writes; those are covered by the quick-sell suites.
    place=uuid4();await db.execute('insert into tcg.storage_locations(id,active) values($1,true)',place)
    await db.execute('grant update(storage_location_id,source_record,language) on tcg.inventory_items to tcg_api')
    off=SimpleNamespace(shopify_seller_sync_enabled=False,shopify_publish_enabled=False)
    def source(row):
        value=row['source_record'];return json.loads(value) if isinstance(value,str) else (value or {})
    with patch.object(api,'request_shopify_sync',return_value=False), \
         patch.object(qs,'request_shopify_sync',return_value=False), \
         patch.object(qs,'get_settings',return_value=off), \
         patch.object(qs,'_dispatch_location',AsyncMock(return_value=place)), \
         patch.object(qs,'ensure_default_shipping_profile',AsyncMock(return_value=None)), \
         patch.dict(os.environ,{'TCG_SELLER_LISTING_CHECK_ENABLED':'false'}):
        for identifier,payload,status in ((raw,qs.SellRequest(version=1,store_price_minor=1000,condition='Mint-ish'),422),(raw,qs.SellRequest(version=1,store_price_minor=1000,condition='Lightly Played'),422),(raw,qs.SellRequest(version=9,store_price_minor=1000,condition='Near Mint'),409),(other,qs.SellRequest(version=1,store_price_minor=1000,condition='Near Mint'),404)):
            try:await qs.sell(identifier,payload,request,user,access);raise AssertionError('Invalid/foreign/stale condition request accepted')
            except HTTPException as e:assert e.status_code==status,str(e)
        assert await db.fetch('select * from tcg.inventory_items where id=any($1::uuid[]) order by id',[raw,other,slab,approved])==before
        # Merely recording a price must not change intent, condition or approval.
        await api.selling_price(raw,api.SellingPrice(version=1,store_price_minor=1200),request,user,access)
        row=await db.fetchrow('select * from tcg.inventory_items where id=$1',raw)
        assert row['sale_intent']=='PERSONAL_COLLECTION' and row['status']=='DRAFT' and row['condition'] is None and row['version']==2
        # 24-G: the old listing form no longer sells cards; a stale page is told to refresh.
        try:await api.approval_request(raw,api.ListingRequest(version=2,store_price_minor=1200),request,user,access);raise AssertionError('Card sold through the old listing form')
        except HTTPException as e:assert e.status_code==410 and 'refresh' in str(e.detail).lower()
        assert (await db.fetchrow('select * from tcg.inventory_items where id=$1',raw))['version']==2
        # No condition chosen: an ungraded seller card sells as Near Mint.
        result=await qs.sell(raw,qs.SellRequest(version=2,store_price_minor=1200),request,user,access)
        row=await db.fetchrow('select * from tcg.inventory_items where id=$1',raw)
        assert row['condition']=='Near Mint' and row['store_price_minor']==1200 and row['version']==3
        assert row['status']=='APPROVED' and row['sale_intent']=='FOR_SALE' and row['identity_confirmed']
        assert row['storage_location_id']==place
        assert source(row)['quick_sell']['identity_basis']=='SELLER_CONFIRMED_UNDER_LIMIT'
        assert result['state']=='QUEUED','Listing was falsely reported live'
        try:await qs.sell(raw,qs.SellRequest(version=2,store_price_minor=1000,condition='Near Mint'),request,user,access);raise AssertionError('Stale update accepted')
        except HTTPException as e:assert e.status_code==409
        assert await db.fetchrow('select * from tcg.inventory_items where id=$1',raw)==row
        # 14 Dec 2026 (Sell on a grouped row): several copies of one card are each sold as their own unit, with
        # their own version. Sending a copy's sale again with the version it had changes nothing (no second
        # sale, no other copy touched); another owner's copy of the same card is not found.
        twin_a,twin_b,twin_c,twin_x=uuid4(),uuid4(),uuid4(),uuid4()
        await db.executemany("insert into tcg.inventory_items(id,owner_id,catalogue_id,inventory_code,status,sale_intent,language) values($1,$2,$3,$4,'DRAFT','PERSONAL_COLLECTION','Japanese')",[(twin_a,access['owner_id'],card,'INV-TWIN-A'),(twin_b,access['owner_id'],card,'INV-TWIN-B'),(twin_c,access['owner_id'],card,'INV-TWIN-C'),(twin_x,foreign,card,'INV-TWIN-X')])
        for twin in (twin_a,twin_b):
            result=await qs.sell(twin,qs.SellRequest(version=1,store_price_minor=1300,condition='Near Mint'),request,user,access)
            assert result['state']=='QUEUED' and str(result['item']['id'])==str(twin)
        sold=await db.fetch('select * from tcg.inventory_items where id=any($1::uuid[]) order by id',[twin_a,twin_b,twin_c,twin_x])
        assert {r['id']:(r['status'],r['sale_intent'],r['store_price_minor'],r['version']) for r in sold}=={
            twin_a:('APPROVED','FOR_SALE',1300,2),twin_b:('APPROVED','FOR_SALE',1300,2),
            twin_c:('DRAFT','PERSONAL_COLLECTION',None,1),twin_x:('DRAFT','PERSONAL_COLLECTION',None,1)}
        for identifier,status in ((twin_a,409),(twin_b,409),(twin_x,404)):
            try:await qs.sell(identifier,qs.SellRequest(version=1,store_price_minor=1300,condition='Near Mint'),request,user,access);raise AssertionError('Second press or foreign copy accepted')
            except HTTPException as e:assert e.status_code==status
        assert await db.fetch('select * from tcg.inventory_items where id=any($1::uuid[]) order by id',[twin_a,twin_b,twin_c,twin_x])==sold
        result=await qs.sell(slab,qs.SellRequest(version=1,store_price_minor=6000),request,user,access)
        row=await db.fetchrow('select * from tcg.inventory_items where id=$1',slab)
        assert row['status']=='APPROVED' and row['sale_intent']=='FOR_SALE' and row['identity_confirmed'] and row['condition'] is None
        assert source(row)['quick_sell']['identity_basis']=='SELLER_CONFIRMED_AUTO_APPROVED' and result['state']=='QUEUED'
        assert await db.fetchval("select count(*) from tcg.inventory_items where status='INSPECTION' and id=any($1::uuid[])",[raw,slab,approved])==0
        # 14 Dec 2026: a card with no language is asked for it (the game's languages, Korean last), not refused.
        # Korean is answered plainly and writes nothing; a tapped language is saved with the sale; another
        # owner's card is not found; a second press with the old version changes nothing.
        blank,nolang,theirs=uuid4(),uuid4(),uuid4()
        await db.execute("insert into tcg.catalogue_products(id,identity_key,product_type,game,name,set_name,card_number,variant,rarity,language) values($1,'listing-fixture-no-language','CARD','One Piece','No language card','Fixture set','OP99-002','','C',null)",blank)
        await db.execute("insert into tcg.catalogue_product_profiles(catalogue_id,system_code,identity_status) values($1,'ONE_PIECE_CARD_GAME','VERIFIED')",blank)
        await db.executemany("insert into tcg.inventory_items(id,owner_id,catalogue_id,inventory_code,status,sale_intent,language) values($1,$2,$3,$4,'DRAFT','PERSONAL_COLLECTION',null)",[(nolang,access['owner_id'],blank,'INV-LIST-NOLANG'),(theirs,foreign,blank,'INV-LIST-NOLANG-OTHER')])
        untouched=await db.fetch('select * from tcg.inventory_items where id=any($1::uuid[]) order by id',[nolang,theirs])
        try:await qs.sell(nolang,qs.SellRequest(version=1,store_price_minor=1500),request,user,access);raise AssertionError('Sold with no language')
        except HTTPException as e:assert e.status_code==422 and e.detail=={'state':'BLOCKED','reasons':['Which language?'],'needs':'language','languages':['Japanese','Korean']},e.detail
        try:await qs.sell(nolang,qs.SellRequest(version=1,store_price_minor=1500,language='Korean'),request,user,access);raise AssertionError('Korean card sold')
        except HTTPException as e:assert e.status_code==409 and e.detail==qs.KOREAN_KEEP_NOT_SELL
        try:await qs.sell(theirs,qs.SellRequest(version=1,store_price_minor=1500,language='Japanese'),request,user,access);raise AssertionError('Foreign card sold')
        except HTTPException as e:assert e.status_code==404
        assert await db.fetch('select * from tcg.inventory_items where id=any($1::uuid[]) order by id',[nolang,theirs])==untouched
        result=await qs.sell(nolang,qs.SellRequest(version=1,store_price_minor=1500,language='Japanese'),request,user,access)
        row=await db.fetchrow('select * from tcg.inventory_items where id=$1',nolang)
        assert result['state']=='QUEUED' and row['language']=='Japanese' and row['status']=='APPROVED' and row['sale_intent']=='FOR_SALE' and row['version']==2 and row['store_price_minor']==1500
        try:await qs.sell(nolang,qs.SellRequest(version=1,store_price_minor=1500,language='Japanese'),request,user,access);raise AssertionError('Second press accepted')
        except HTTPException as e:assert e.status_code==409
        assert await db.fetchrow('select * from tcg.inventory_items where id=$1',nolang)==row
        assert (await db.fetchrow('select * from tcg.inventory_items where id=$1',raw))['language']=='Japanese','a recorded language is untouched'
        # Review fix: a copy marked "Unknown" on a printing whose language is known is not asked and cannot be
        # sold in another language: the printing's language (Japanese here) is used and written to the copy.
        marked=uuid4()
        await db.execute("insert into tcg.inventory_items(id,owner_id,catalogue_id,inventory_code,status,sale_intent,language) values($1,$2,$3,'INV-LIST-UNKNOWN','DRAFT','PERSONAL_COLLECTION','Unknown')",marked,access['owner_id'],card)
        result=await qs.sell(marked,qs.SellRequest(version=1,store_price_minor=1500,language='English'),request,user,access)
        row=await db.fetchrow('select * from tcg.inventory_items where id=$1',marked)
        assert result['state']=='QUEUED' and row['language']=='Japanese' and row['sale_intent']=='FOR_SALE'
    assert await db.fetchrow('select * from tcg.inventory_items where id=$1',other)==next(r for r in before if r['id']==other)
    print('PASS: restricted-role seller listing is approved by the one-tap rules with condition/price/intent written atomically; nothing waits in INSPECTION; foreign/invalid/stale requests are refused; price-only save stays personal. No real publication.')
