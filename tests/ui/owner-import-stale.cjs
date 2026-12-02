"use strict";
// Actual Seller Hub DOM/JS with mocked API answers (made-up data, no live login).
// An unfinished import shows its age and two choices: finish it or cancel it.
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
  let status="PREVIEW";
  const created=new Date(Date.now()-(options.ageDays??49)*DAY-3600_000).toISOString();
  w.__fakeApi=async(url,init={})=>{
    const method=init.method||"GET";calls.push({url,method});
    if(url==="/api/v1/owner/imports?limit=8")return {items:[
      {id:staleID,filename:"collectr-oct.csv",adapter:"COLLECTR",source_rows:500,status,created_at:created},
      {id:doneID,filename:"collectr-sep.csv",adapter:"COLLECTR",source_rows:480,status:"COMMITTED",created_at:"2026-09-04T10:00:00Z"},
    ]};
    if(url===`/api/v1/owner/imports/${staleID}/cancel`&&method==="POST"){
      if(options.cancelError)throw options.cancelError;
      const replayed=status==="CANCELLED";status="CANCELLED";
      return {batch_id:staleID,status,replayed,drafts_created:97,drafts_withdrawn:97,
        message:"Import cancelled. 97 draft copies it added were withdrawn; their history is kept."};
    }
    if(url===`/api/v1/owner/imports/${staleID}`)return {batch:{id:staleID,version:4,status,automatic_intake:true,adapter:"COLLECTR",source_rows:500,physical_units:552,filename:"collectr-oct.csv",warnings:[]},
      candidates:[{id:"c1",source_row:2,quantity:1,status:"REVIEW",issues:["catalogue_not_found"],catalogue_id:null,normalized_record:{name:"Made Up Card",product_type:"CARD"}},
        {id:"c2",source_row:3,quantity:1,status:"SKIPPED",issues:[],catalogue_id:"k1",normalized_record:{name:"Paper Dragon",product_type:"CARD",grading_company:"PSA",grade:"10",
          reconciliation:"SNAPSHOT_DELTA",previous_quantity:1,snapshot_quantity:1,delta_quantity:0,
          collectr_details_changed:[{units:1,held_as:{grading_company:null,grade:null,condition:"Near Mint"},now:{grading_company:"PSA",grade:"10"}}]}}]};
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
    assert.match(stale.textContent,/Unfinished · started 7 weeks ago/);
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
    assert.equal(slab.querySelector(".owner-import-status").textContent,"Details changed");
    assert.match(slab.textContent,/1 held copy now graded PSA 10 in Collectr · not a new copy/);
    assert.match(slab.textContent,/Add 0/);
    f.close();checks++;
  }
  {
    const f=fixture();await f.open();
    f.rows()[0].querySelectorAll("button")[1].click();await pause();
    assert.equal(f.calls.filter(c=>c.url.endsWith("/cancel")&&c.method==="POST").length,1);
    assert.match(f.message(),/97 draft copies it added were withdrawn; their history is kept/);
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
    const error=Object.assign(new Error("refused"),{status:409,detail:{drafts_created:97,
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
