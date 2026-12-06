// Founder HQ "Postage labels": every label with its cost; hidden while labels are off and unused.
const {JSDOM}=require("jsdom");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const assert=require("node:assert/strict");
const base=path.join(__dirname,"../../backend/app/static");
const tick=async(n=6)=>{for(let i=0;i<n;i++)await new Promise(resolve=>setImmediate(resolve));};

function fixture(responses){
  const dom=new JSDOM(`<!doctype html><body><section id="founder-orders-section"></section></body>`,
    {url:"https://example.test/",runScripts:"outside-only"});
  const w=dom.window,calls=[],prompts=[],confirms=[];
  const run=code=>vm.runInContext(code,dom.getInternalVMContext());
  w.__api=(url,options={})=>{
    calls.push({url,method:options.method||"GET",body:options.body?JSON.parse(options.body):null});
    const next=responses.shift();
    if(!next)return Promise.resolve({});
    return next.error?Promise.reject(next.error):Promise.resolve(next);
  };
  w.prompt=()=>prompts.shift()??null;
  w.confirm=()=>confirms.shift()??false;
  run(`var state={session:{access_token:"t"}};
       var reloaded=0;
       var reloadDashboard=async function(){reloaded++;};
       async function apiRequest(url,options){return window.__api(url,options);}`);
  run(fs.readFileSync(path.join(base,"founder-labels.js"),"utf8"));
  return {w,d:w.document,run,calls,prompts,confirms,section:()=>w.document.getElementById("founder-labels-section")};
}
const label=(extra={})=>({id:"11111111-1111-4111-8111-111111111111",status:"PURCHASED",who_posts:"SELF",
  required_service:"ROYAL_MAIL_TRACKED",service_label:"Royal Mail Tracked",order_number:"#1009",seller:"Seller A",
  tracking_number:"AB123456789GB",price_ceiling_minor:500,charged_minor:null,cost_recorded:false,
  can_void:true,can_record_cost:true,can_resolve:false,reserved_at:"2026-12-02T10:00:00Z",...extra});
const list=(items,extra={})=>({enabled:true,installed:true,items,waiting:[],
  totals:{bought:items.length,unclear:0,cost_missing:1,net_cost_minor:0},
  today:{labels:1,spend_minor:500,max_labels:10,max_spend_minor:5000},...extra});

(async()=>{
  let checks=0;

  { // Off and never used: the section stays hidden.
    const f=fixture([{enabled:false,installed:false,items:[],waiting:[],totals:null,today:null}]);
    await f.run("reloadDashboard()");
    await tick();
    assert.equal(f.run("reloaded"),1,"the dashboard's own reload still runs");
    assert.equal(f.calls[0].url,"/api/v1/fulfilment/admin/labels?limit=100");
    assert.ok(f.section().classList.contains("hidden"));
    f.w.close();checks++;
  }

  { // Not a founder: nothing is shown.
    const f=fixture([{error:new Error("Platform administrator access required")}]);
    await f.run("reloadDashboard()");
    await tick();
    assert.equal(f.section(),null);
    f.w.close();checks++;
  }

  { // Every label with its cost; the cost is typed from the Shopify bill, in pounds.
    const f=fixture([list([label(),label({id:"22222222-2222-4222-8222-222222222222",status:"UNKNOWN",
        can_void:false,can_record_cost:false,can_resolve:true,tracking_number:null}),
      label({id:"33333333-3333-4333-8333-333333333333",status:"VOIDED",charged_minor:345,cost_recorded:true,
        can_void:false,can_record_cost:false,void_reason:"Wrong size"})]),
      {state:"RECORDED"},list([label({charged_minor:345,cost_recorded:true,can_record_cost:false})])]);
    await f.run("reloadDashboard()");
    await tick();
    assert.ok(!f.section().classList.contains("hidden"));
    const text=f.section().textContent;
    assert.match(text,/Labels in the app are ON\./);
    assert.match(text,/1 still need their cost from the Shopify bill/);
    assert.match(text,/Today: 1 of 10 labels, £5\.00 of £50\.00/);
    const rows=[...f.d.querySelectorAll("#founder-labels-body tr")];
    assert.equal(rows.length,3);
    assert.match(rows[0].textContent,/#1009.*Seller A.*Royal Mail Tracked.*Bought.*AB123456789GB.*Not recorded.*estimate £5\.00/s);
    assert.match(rows[1].textContent,/Unclear - check Shopify/);
    assert.match(rows[2].textContent,/Voided.*Wrong size.*£3\.45.*reversed/s);
    assert.deepEqual([...rows[0].querySelectorAll("button")].map(b=>b.textContent),["Record cost","Record void"]);
    assert.deepEqual([...rows[1].querySelectorAll("button")].map(b=>b.textContent),["Not bought"]);
    assert.equal(rows[2].querySelectorAll("button").length,0);
    f.prompts.push("abc");
    rows[0].querySelector("button").click();
    await tick();
    assert.equal(f.calls.length,1,"a cost that is not money is not sent");
    f.prompts.push("£3.45");
    rows[0].querySelector("button").click();
    await tick();
    assert.deepEqual(f.calls[1],{url:"/api/v1/fulfilment/admin/labels/11111111-1111-4111-8111-111111111111/cost",
      method:"POST",body:{amount_minor:345}});
    assert.match(f.d.getElementById("founder-labels-message").textContent,/£3\.45 recorded against Drop Rate/);
    assert.match(f.d.querySelector("#founder-labels-body tr").textContent,/£3\.45/);
    f.w.close();checks++;
  }

  { // Void: refused while Shopify shows it live; confirmed when Shopify no longer lists it.
    const live=new Error("x");live.detail="Shopify still shows this label as live. Void it in Shopify admin first";
    const gone=new Error("x");gone.detail="Shopify does not list this label. If you have voided it";
    const f=fixture([list([label()]),{error:live},{error:gone},{state:"VOIDED"},list([label({status:"VOIDED",can_void:false})])]);
    await f.run("reloadDashboard()");
    await tick();
    const button=()=>[...f.d.querySelectorAll("#founder-labels-body button")].find(b=>b.textContent==="Record void");
    f.prompts.push("Seller printed the wrong size");
    button().click();
    await tick();
    assert.match(f.d.getElementById("founder-labels-message").textContent,/still shows this label as live/);
    assert.deepEqual(f.calls[1].body,{reason:"Seller printed the wrong size"});
    f.prompts.push("Seller printed the wrong size");f.confirms.push(true);
    button().click();
    await tick();
    assert.deepEqual(f.calls[3].body,{reason:"Seller printed the wrong size",confirm_not_in_shopify:true});
    assert.match(f.d.getElementById("founder-labels-message").textContent,/Void recorded and the cost reversed/);
    f.w.close();checks++;
  }

  { // "Not bought": the app reads Shopify first; a label Shopify has is kept as bought.
    const unclear=label({status:"UNKNOWN",can_void:false,can_record_cost:false,can_resolve:true,tracking_number:null});
    const f=fixture([list([unclear]),{state:"PURCHASED",adopted_from_shopify:true},list([label()]),
      list([unclear]),{state:"FAILED",adopted_from_shopify:false},list([])]);
    await f.run("reloadDashboard()");
    await tick();
    f.prompts.push("Checked Shopify admin");
    f.d.querySelector("#founder-labels-body button").click();
    await tick();
    assert.deepEqual(f.calls[1].body,{outcome:"NOT_BOUGHT",reason:"Checked Shopify admin"});
    assert.match(f.d.getElementById("founder-labels-message").textContent,/kept as bought/);
    await f.run("reloadDashboard()");
    await tick();
    f.prompts.push("Checked Shopify admin");
    f.d.querySelector("#founder-labels-body button").click();
    await tick();
    assert.match(f.d.getElementById("founder-labels-message").textContent,/Shopify shows no label: marked as not bought/);
    f.w.close();checks++;
  }

  { // Cards Drop Rate posts: the founder gets the label with the same one tap.
    const waiting=[{order_item_id:"44444444-4444-4444-8444-444444444444",order_number:"#1010",seller:"Seller B",
      card_name:"Zoro",label:{state:"GET_LABEL",can_get:true,can_print:false}}];
    const f=fixture([list([],{waiting}),{label:{state:"PRINT"}},list([],{waiting:[]})]);
    await f.run("reloadDashboard()");
    await tick();
    const box=f.d.getElementById("founder-labels-waiting");
    assert.match(box.textContent,/Cards Drop Rate posts.*#1010 · Seller B · Zoro/s);
    box.querySelector("button").click();
    await tick();
    assert.deepEqual(f.calls[1],{url:"/api/v1/fulfilment/to-ship/44444444-4444-4444-8444-444444444444/label",method:"POST",body:null});
    f.w.close();checks++;
  }

  assert.doesNotMatch(fs.readFileSync(path.join(base,"founder-labels.js"),"utf8"),/innerHTML|shipping_address|customer_email/);
  console.log(`founder-labels: ${checks} checks passed`);
})().catch(error=>{console.error(error);process.exit(1);});
