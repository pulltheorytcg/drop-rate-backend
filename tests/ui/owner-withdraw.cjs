// Seller Payouts: the Withdraw button (plan 16 WP-C4.1). Two taps, seller-safe endpoint, no pop-ups.
const {JSDOM}=require("jsdom");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const assert=require("node:assert/strict");

const root=path.join(__dirname,"../../backend/app/static");
const tick=()=>new Promise(resolve=>setImmediate(resolve));

function fixture(){
  const html=fs.readFileSync(path.join(root,"owner.html"),"utf8").replace(/<script[^>]*><\/script>/g,"");
  const dom=new JSDOM(html,{url:"https://drop-rate.test/owner",runScripts:"outside-only",pretendToBeVisual:true});
  const w=dom.window,context=dom.getInternalVMContext(),requests=[];
  w.scrollTo=()=>{};
  w.alert=w.confirm=w.prompt=()=>{throw new Error("no browser pop-ups");};
  const run=(src)=>vm.runInContext(src,context);
  run(fs.readFileSync(path.join(root,"owner-portal.js"),"utf8").replace(/\ninitialise\(\);\s*$/,""));
  const state={available:1250,fail:null};
  w.__api=async(url,options)=>{
    requests.push({url,method:options&&options.method,body:options&&options.body?JSON.parse(options.body):null});
    if(url==="/api/v1/owner/finance/payouts"&&options&&options.method==="POST"){
      if(state.fail) throw new Error(state.fail);
      state.available=0;
      return {payout:{status:"REQUESTED"}};
    }
    if(url==="/api/v1/owner/finance/summary")
      return {available_to_withdraw_minor:state.available,pending_minor:0,reserved_payout_minor:1250,paid_out_minor:0,
        sales_revenue_minor:0,commission_minor:0,commission_bps:1000,lifetime_owner_proceeds_minor:0,financials_complete:true};
    if(url==="/api/v1/owner/finance/payouts") return {items:[]};
    throw new Error("Unexpected API call "+url);
  };
  run("apiRequest=window.__api;");
  return {w,run,requests,state,button:()=>w.document.getElementById("owner-withdraw"),
    message:()=>w.document.getElementById("owner-withdraw-message").textContent};
}

(async()=>{
  let checks=0;
  {
    const f=fixture();
    f.run("renderWithdrawButton(0)");
    assert.ok(f.button().classList.contains("hidden"),"nothing to withdraw: no button");
    f.run("renderWithdrawButton(1250)");
    assert.ok(!f.button().classList.contains("hidden"));
    assert.equal(f.button().textContent,"Withdraw £12.50");
    f.button().click();await tick();
    assert.equal(f.requests.length,0,"the first tap only asks to confirm");
    assert.equal(f.button().textContent,"Tap again to confirm £12.50");
    f.button().click();await tick();await tick();await tick();
    const post=f.requests.find(r=>r.method==="POST");
    assert.deepEqual(post,{url:"/api/v1/owner/finance/payouts",method:"POST",
      body:{amount_minor:1250,notes:"Requested from the seller app"}});
    assert.equal(f.requests.filter(r=>r.method==="POST").length,1);
    assert.match(f.message(),/Requested/);
    assert.ok(f.button().classList.contains("hidden"),"balance refreshed to £0 hides the button");
    assert.ok(!f.requests.some(r=>r.url.startsWith("/api/v1/finance/")),"seller-safe endpoint only");
    checks++;
  }
  {
    const f=fixture();
    f.state.fail="Payout request exceeds available balance";
    f.run("renderWithdrawButton(1250)");
    f.button().click();f.button().click();await tick();await tick();
    assert.match(f.message(),/exceeds available balance/);
    assert.equal(f.button().disabled,false);
    assert.equal(f.button().textContent,"Withdraw £12.50","a failed request starts the two taps again");
    checks++;
  }
  console.log("Seller withdraw: "+checks+" DOM scenarios passed.");
})().catch(error=>{console.error(error);process.exitCode=1;});
