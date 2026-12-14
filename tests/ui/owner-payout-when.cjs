// Seller Payouts: no Withdraw button. The card says when the money is paid (cut list 14 Dec 2026, item 1).
const {JSDOM}=require("jsdom");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const assert=require("node:assert/strict");

const root=path.join(__dirname,"../../backend/app/static");
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const source=fs.readFileSync(path.join(root,"owner-portal.js"),"utf8");
const page=fs.readFileSync(path.join(root,"owner.html"),"utf8");

function fixture(nextPayout){
  const dom=new JSDOM(page.replace(/<script[^>]*><\/script>/g,""),
    {url:"https://drop-rate.test/owner",runScripts:"outside-only",pretendToBeVisual:true});
  const w=dom.window,context=dom.getInternalVMContext(),requests=[];
  w.scrollTo=()=>{};
  w.alert=w.confirm=w.prompt=()=>{throw new Error("no browser pop-ups");};
  const run=(src)=>vm.runInContext(src,context);
  run(source.replace(/\ninitialise\(\);\s*$/,""));
  w.__api=async(url,options)=>{
    requests.push({url,method:(options&&options.method)||"GET"});
    if(url==="/api/v1/owner/finance/summary")
      return {available_to_withdraw_minor:1250,pending_minor:300,reserved_payout_minor:0,paid_out_minor:0,
        sales_revenue_minor:0,commission_minor:0,commission_bps:1000,lifetime_owner_proceeds_minor:0,
        financials_complete:true,next_payout:nextPayout};
    throw new Error("Unexpected API call "+url);
  };
  run("apiRequest=window.__api;");
  return {w,run,requests,card:()=>w.document.getElementById("owner-available-balance").closest("article"),
    when:()=>w.document.getElementById("owner-payout-when").textContent};
}

(async()=>{
  let checks=0;
  {
    // Nothing is left of the button, its confirm step or its request.
    for(const gone of ["owner-withdraw","Tap again to confirm","withdrawAvailable","renderWithdrawButton","Requested from the seller app"]){
      assert.ok(!source.includes(gone),"owner-portal.js still has "+gone);
      assert.ok(!page.includes(gone),"owner.html still has "+gone);
    }
    assert.ok(!/method:\s*"POST"[^}]*\n?[^}]*owner\/finance\/payouts|owner\/finance\/payouts",\s*\{/.test(source),
      "the seller page never posts a payout request");
    checks++;
  }
  {
    // A seller: paid automatically, said in the card, with money available and no button to press.
    const f=fixture({status:"AUTOMATIC",amount_minor:1250,scheduled_for:null,amount_basis:"AUTOMATIC_AFTER_DELIVERY"});
    await f.run("loadOwnerFinanceSummary()");await tick();
    assert.equal(f.w.document.getElementById("owner-available-balance").textContent,"£12.50");
    assert.match(f.when(),/automatically 7 days after the buyer receives each card/);
    assert.equal(f.card().querySelectorAll("button").length,0,"no button in the available-money card");
    assert.ok(![...f.w.document.querySelectorAll("button")].some(b=>/withdraw/i.test(b.textContent)),"no Withdraw button anywhere");
    assert.ok(f.requests.every(r=>r.method==="GET"),"loading the page only reads");
    checks++;
  }
  {
    // An account with a dated payout sees the date; one with none is told so.
    const dated=fixture({status:"REQUESTED",amount_minor:1250,scheduled_for:"2026-12-18T09:00:00Z",amount_basis:"SCHEDULED_REQUEST"});
    await dated.run("loadOwnerFinanceSummary()");await tick();
    assert.match(dated.when(),/^Next payout: 18 Dec 2026/);
    const manual=fixture({status:"MANUAL",amount_minor:1250,scheduled_for:null,amount_basis:"CURRENT_AVAILABLE_BALANCE"});
    await manual.run("loadOwnerFinanceSummary()");await tick();
    assert.equal(manual.when(),"No payout date is set for this account.");
    assert.equal(manual.card().querySelectorAll("button").length,0);
    checks++;
  }
  console.log("Seller payout wording: "+checks+" DOM scenarios passed.");
})().catch(error=>{console.error(error);process.exitCode=1;});
