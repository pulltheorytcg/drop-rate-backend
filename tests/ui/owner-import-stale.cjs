"use strict";
// Actual Seller Hub DOM/JS with mocked API answers (made-up data, no live login).
// An unfinished import shows its age and two choices: finish it or cancel it.
// A held ungraded card now graded is labelled as a probable match with a choice.
const assert=require("node:assert/strict");
const {JSDOM}=require("jsdom");
const fs=require("node:fs"),vm=require("node:vm"),path=require("node:path");
const root=path.join(__dirname,"../../backend/app/static");
const pause=async()=>{for(let i=0;i<8;i++)await new Promise(resolve=>setImmediate(resolve));};
const staleID="5c0f0d3e-5d5b-4d43-9a43-0f6ad1f0b0a1",doneID="0a7a6b4e-37c8-4a7c-9d3e-2b7d7c6b1f11";
const DAY=86_400_000;

function fixture(options={}){
  const dom=new JSDOM(fs.readFileSync(path.join(root,"owner.html"),"utf8"),{url:"https://drop-rate.test/owner",runScripts:"outside-only",pretendToBeVisual:true});
  const w=dom.window,doc=w.document,context=dom.getInternalVMContext(),calls=[];
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  w.HTMLDialogElement.prototype.close=function(){this.open=false;};
  w.confirm=()=>options.confirm!==false;
  let status="PREVIEW",newCopy=false;
  const created=new Date(Date.now()-(options.ageDays??30)*DAY-3600_000).toISOString();
  w.__fakeApi=async(url,init={})=>{
    const method=init.method||"GET";calls.push({url,method});
    if(url==="/api/v1/owner/imports?limit=8")return {items:[
      {id:staleID,filename:"collectr-older.csv",adapter:"COLLECTR",source_rows:12,status,created_at:created},
      {id:doneID,filename:"collectr-first.csv",adapter:"COLLECTR",source_rows:10,status:"COMMITTED",created_at:"2026-01-05T10:00:00Z"},
    ]};
    if(url===`/api/v1/owner/imports/${staleID}/cancel`&&method==="POST"){
      if(options.cancelError)throw options.cancelError;
      const replayed=status==="CANCELLED";status="CANCELLED";
      return {batch_id:staleID,status,replayed,drafts_created:3,drafts_withdrawn:3,
        message:"Import cancelled. 3 draft copies it added were withdrawn; their history is kept."};
    }
    if(url===`/api/v1/owner/imports/${staleID}/candidates/c2/new-copy`&&method==="POST"){
      calls.newCopyBody=init.body;newCopy=true;
      return {batch_id:staleID,version:5,status:"PREVIEW",created_count:1,candidate:{id:"c2"}};
    }
    if(url===`/api/v1/owner/imports/${staleID}`)return {batch:{id:staleID,version:4,status,automatic_intake:true,adapter:"COLLECTR",source_rows:12,physical_units:15,filename:"collectr-older.csv",warnings:[]},
      candidates:[{id:"c1",source_row:2,quantity:1,status:"REVIEW",issues:["catalogue_not_found"],catalogue_id:null,normalized_record:{name:"Made Up Card",product_type:"CARD"}},
        {id:"c2",source_row:3,quantity:1,status:newCopy?"COMMITTED":"SKIPPED",issues:[],catalogue_id:"k1",normalized_record:{name:"Paper Dragon",product_type:"CARD",grading_company:"PSA",grade:"10",
          reconciliation:"SNAPSHOT_DELTA",previous_quantity:newCopy?0:1,snapshot_quantity:1,delta_quantity:newCopy?1:0,
          collectr_details_changed:[{units:1,held_as:{grading_company:null,grade:null,condition:"Near Mint"},now:{grading_company:"PSA",grade:"10"}}],
          ...(newCopy?{collectr_details_choice:{choice:"NEW_COPY",units:1}}:{})}}]};
    throw new Error("Unexpected request "+method+" "+url);
  };
  w.__inventoryRefreshed=0;
  vm.runInContext("async function apiRequest(url,init){return window.__fakeApi(url,init)};async function loadOwnerInventory(){window.__inventoryRefreshed++};async function loadOwnerOverview(){};",context);
  vm.runInContext(fs.readFileSync(path.join(root,"owner-imports.js"),"utf8"),context);
  return {w,doc,calls,close:()=>w.close(),
    open:async()=>{doc.getElementById("owner-import-trigger").click();doc.querySelector('[data-owner-import-adapter="COLLECTR"]').click();await pause();},
    rows:()=>[...doc.querySelectorAll(".owner-import-history-row")],
    message:()=>doc.getElementById("owner-import-message").textContent};
}

(async()=>{
  let checks=0;
  {
    const f=fixture();await f.open();
    const [stale,done]=f.rows();
    assert.ok(stale.classList.contains("is-unfinished"));
    assert.match(stale.textContent,/Unfinished · started 4 weeks ago/);
    assert.match(stale.textContent,/cancel it: copies it added are withdrawn/);
    assert.deepEqual([...stale.querySelectorAll("button")].map(b=>b.textContent),["Finish import","Cancel import"]);
    assert.equal(done.querySelectorAll("button").length,0);assert.match(done.textContent,/Completed/);
    f.close();checks++;
  }
  {
    const f=fixture({ageDays:3});await f.open();
    assert.match(f.rows()[0].textContent,/started 3 days ago/);f.close();checks++;
  }
  {
    const f=fixture();await f.open();
    f.rows()[0].querySelectorAll("button")[0].click();await pause();
    assert.ok(f.calls.some(c=>c.url===`/api/v1/owner/imports/${staleID}`&&c.method==="GET"),"Finish opens the import for review");
    assert.equal(f.calls.some(c=>c.url.endsWith("/cancel")),false);
    assert.equal(f.doc.getElementById("owner-import-preview-section").hidden,false);
    const filter=f.doc.getElementById("owner-import-filter");filter.value="ALL";filter.dispatchEvent(new f.w.Event("change"));await pause();
    const slab=[...f.doc.querySelectorAll(".owner-import-row")].find(r=>/Paper Dragon/.test(r.textContent));
    assert.equal(slab.querySelector(".owner-import-status").textContent,"Probably the same card, now graded");
    assert.match(slab.textContent,/1 held ungraded copy of this card is gone from Collectr and this PSA 10 slab appeared/);
    assert.match(slab.textContent,/If instead you sold the ungraded copy and bought this slab, treat it as a new copy/);
    assert.match(slab.textContent,/Add 0/);
    const choice=[...slab.querySelectorAll("button")];
    assert.deepEqual(choice.map(b=>b.textContent),["Same card, now graded","Treat as a new copy"]);
    assert.equal(choice[0].getAttribute("aria-pressed"),"true","The match is the default");
    // Choosing a new copy asks the API, then shows the honest outcome.
    choice[1].click();await pause();
    assert.equal(f.calls.filter(c=>c.url.endsWith("/candidates/c2/new-copy")&&c.method==="POST").length,1);
    assert.deepEqual(JSON.parse(f.calls.newCopyBody),{version:4});
    filter.value="ALL";filter.dispatchEvent(new f.w.Event("change"));await pause();
    const after=[...f.doc.querySelectorAll(".owner-import-row")].find(r=>/Paper Dragon/.test(r.textContent));
    assert.equal(after.querySelector(".owner-import-status").textContent,"Imported");
    assert.match(after.textContent,/Treated as a new copy\. 1 held ungraded copy of this card is no longer in Collectr/);
    assert.match(after.textContent,/Add 1/);
    assert.equal([...after.querySelectorAll("button")].some(b=>b.textContent==="Treat as a new copy"),false);
    f.close();checks++;
  }
  {
    const f=fixture({confirm:false});await f.open();
    f.rows()[0].querySelectorAll("button")[0].click();await pause();
    const filter=f.doc.getElementById("owner-import-filter");filter.value="ALL";filter.dispatchEvent(new f.w.Event("change"));await pause();
    const slab=[...f.doc.querySelectorAll(".owner-import-row")].find(r=>/Paper Dragon/.test(r.textContent));
    [...slab.querySelectorAll("button")][1].click();await pause();
    assert.equal(f.calls.some(c=>c.url.endsWith("/new-copy")),false,"Declining keeps the match and sends nothing");
    f.close();checks++;
  }
  {
    const f=fixture();await f.open();
    f.rows()[0].querySelectorAll("button")[1].click();await pause();
    assert.equal(f.calls.filter(c=>c.url.endsWith("/cancel")&&c.method==="POST").length,1);
    assert.match(f.message(),/3 draft copies it added were withdrawn; their history is kept/);
    assert.ok(f.w.__inventoryRefreshed>=1,"Inventory refreshed after cancel");
    const [cancelled]=f.rows();
    assert.equal(cancelled.querySelectorAll("button").length,0);assert.match(cancelled.textContent,/Cancelled/);
    f.close();checks++;
  }
  {
    const f=fixture({confirm:false});await f.open();
    f.rows()[0].querySelectorAll("button")[1].click();await pause();
    assert.equal(f.calls.some(c=>c.url.endsWith("/cancel")),false,"Declining the confirmation sends nothing");
    f.close();checks++;
  }
  {
    const error=Object.assign(new Error("refused"),{status:409,detail:{drafts_created:3,
      blocking_copies:[{inventory_code:"INV-MADEUP1",status:"SOLD",sale_intent:"FOR_SALE"}]}});
    const f=fixture({cancelError:error});await f.open();
    f.rows()[0].querySelectorAll("button")[1].click();await pause();
    assert.match(f.message(),/cannot be cancelled.*INV-MADEUP1 \(sold\).*Nothing was changed/);
    assert.match(f.rows()[0].textContent,/Unfinished/);
    f.close();checks++;
  }
  {
    const f=fixture({cancelError:Object.assign(new Error("not set up"),{status:503})});await f.open();
    f.rows()[0].querySelectorAll("button")[1].click();await pause();
    assert.match(f.message(),/not available yet/);f.close();checks++;
  }
  console.log(`owner import stale preview: ${checks} checks passed`);
})().catch(error=>{console.error(error);process.exit(1);});
