// Seller Hub postage labels: real page, real scripts, every API call mocked.
// One clear state per sold card: Get label / Getting label… / Print label / Problem.
const {JSDOM}=require("jsdom");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const assert=require("node:assert/strict");

const root=path.join(__dirname,"../../backend/app/static");
const tick=async(n=6)=>{for(let i=0;i<n;i++)await new Promise(resolve=>setImmediate(resolve));};
const ID="0dbb6005-7be1-43cf-b872-3ba4a1bdbffe";
const capabilities={carrier_label_purchase:false,dispatch_confirmation:false,shopify_tracking_sync:false,buyer_address_access:false};
const sold=(label)=>({
  order_item_id:ID,order_number:"#1009",order_status:"PAID",inventory_code:"INV-1",card_name:"Uta",
  set_name:"OP06",card_number:"001",net_sale_minor:450,state:"AWAITING_DISPATCH_SETUP",
  blockers:["PHYSICAL_SHIPPER_UNVERIFIED","CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED"],
  can_buy_label:false,can_confirm_dispatched:false,who_posts:"SELF",can_mark_posted:true,posting:{},
  postage_service_label:"Royal Mail Tracked",
  // main's live shape: Shopify lines carry channel SHOPIFY and label null
  // (order_labels.py). The Shopify-bought label has its own key.
  channel:"SHOPIFY",label:null,
  ...(label?{shopify_label:label}:{}),
});
// An eBay line as main sends it: its uploaded label in `label` (order_labels.py).
const ebaySold=(extra={})=>({...sold(),channel:"EBAY",order_number:"12-34567-89012",blockers:[],
  label:{state:"READY",text:"Label ready",tracking_number:"AB123456789GB",carrier:"Royal Mail",
    service:"TRACKED_48",can_print:true},can_mark_posted:true,...extra});
const GET={state:"GET_LABEL",can_get:true,can_print:false};
const PRINT={state:"PRINT",can_get:false,can_print:true,service:"ROYAL_MAIL_TRACKED",
  service_label:"Royal Mail Tracked",carrier:"Royal Mail",tracking_number:"AB123456789GB"};
const problem=(code,message,next_step,can_get=false)=>({state:"PROBLEM",can_get,can_print:false,reason:{code,message,next_step}});
function httpError(status,detail){const error=new Error("refused");error.status=status;error.detail=detail;return error;}

function fixture(item,api={},page={}){
  const html=fs.readFileSync(path.join(root,"owner.html"),"utf8").replace(/<script[^>]*><\/script>/g,"");
  const dom=new JSDOM(html,{url:"https://drop-rate.test/owner",runScripts:"outside-only",pretendToBeVisual:true});
  const w=dom.window,context=dom.getInternalVMContext(),calls=[];
  if(page.labels)w.document.body.dataset.postageLabels="on";   // what the server marks while labels are on
  w.scrollTo=()=>{};
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  w.HTMLDialogElement.prototype.close=function(){this.open=false;};
  // Polling waits 3 seconds in the browser; here it runs on the next turn.
  const realTimeout=w.setTimeout.bind(w);
  w.setTimeout=(fn,ms)=>ms>=3000?realTimeout(fn,0):realTimeout(fn,ms);
  const fetched=[];
  w.fetch=async(url,options)=>{fetched.push({url,options});return {ok:true,blob:async()=>({size:10})};};
  w.URL.createObjectURL=()=>"blob:label";
  w.URL.revokeObjectURL=()=>{};
  const tabs=[];
  w.open=()=>{const tab={opener:w,document:{body:{textContent:""}},replaced:null,closed:false,
    location:{replace(url){tab.replaced=url;}},close(){tab.closed=true;}};tabs.push(tab);return tab;};
  const run=(src)=>vm.runInContext(src,context);
  run(fs.readFileSync(path.join(root,"owner-portal.js"),"utf8").replace(/\ninitialise\(\);\s*$/,""));
  w.__api=async(url,options={})=>{
    const method=options.method||"GET";
    calls.push({url,method,body:options.body?JSON.parse(options.body):null});
    if(url.startsWith("/api/v1/fulfilment/to-ship?"))
      return {total:1,limit:25,offset:0,capabilities,items:[item]};
    if(url===`/api/v1/fulfilment/to-ship/${ID}/label`){
      const handler=method==="POST"?api.post:api.get;
      if(!handler)throw new Error(`Unexpected ${method} ${url}`);
      return handler();
    }
    if(url==="/api/v1/fulfilment/posting-address"){
      if(method==="PUT")return api.put?api.put(JSON.parse(options.body)):{address:JSON.parse(options.body)};
      return {address:api.address||null};
    }
    if(url===`/api/v1/fulfilment/to-ship/${ID}/shopify`)
      return {shopify_connected:true,state:"REVIEW_REQUIRED",blockers:["PHYSICAL_SHIPPER_UNVERIFIED"],
        shipping_address:"BUYER HOME ADDRESS",customer_email:"buyer@example.test"};
    if(url===`/api/v1/fulfilment/to-ship/${ID}/shipping-cost`)
      return {source:"OWNER_NET_POSTAGE_POLICY",currency:"GBP",net_shipping_charge_minor:0,
        shipping_charge_status:"NO_SELLER_CHARGE",automatic:true,purchase_allowed:false};
    throw new Error("Unexpected API call "+url);
  };
  run("apiRequest=window.__api;");
  for(const script of ["order-labels.js","owner-fulfillment.js","owner-fulfill-wizard.js","owner-labels.js"])
    run(fs.readFileSync(path.join(root,script),"utf8"));
  run(`state.session={access_token:"test-owner-token",user:{id:"owner-a"}};
    document.getElementById("owner-portal-view").classList.remove("hidden");
    document.getElementById("owner-auth-view").classList.add("hidden");
    activateOwnerView("sales",false);`);
  w.document.dispatchEvent(new w.Event("hub-ready"));
  const d=w.document;
  return {w,d,calls,fetched,tabs,
    box:()=>d.querySelector(".owner-label-box"),
    button:()=>d.querySelector(".owner-label-box .owner-label-button"),
    posts:()=>calls.filter(c=>c.method==="POST"&&c.url.endsWith("/label")).length,
    text:()=>d.querySelector(".owner-label-box").textContent,
    finish:()=>w.close()};
}

(async()=>{
  let checks=0;

  { // Labels off: the server sends no label state, so the page is exactly as before.
    const f=fixture(sold());
    await tick();
    assert.equal(f.box(),null);
    assert.equal(f.calls.length,1,"no extra request while labels are off");
    assert.match(f.d.querySelector(".owner-dispatch-posting-help").textContent,/Drop Rate emails you the postage label/);
    assert.equal(f.d.querySelectorAll(".owner-dispatch-mark-posted").length,1);
    f.d.querySelector(".owner-dispatch-fulfill").click();
    await tick();
    const wizard=f.d.getElementById("owner-fulfill-print-label");
    assert.equal(wizard.disabled,true);
    assert.equal(wizard.textContent,"Print Shopify shipping label");
    assert.match(f.d.getElementById("owner-fulfill-label-note").textContent,/^The postage label for this order cannot be printed here\.$/);
    assert.equal(f.d.getElementById("owner-fulfill-status").textContent,"Order checked. Your packing slip is ready to print.");
    f.finish();checks++;
  }

  { // An eBay line keeps its uploaded label (order-labels.js); the Shopify label box never draws.
    // Even a stray shopify_label on an eBay line is ignored.
    for(const item of [ebaySold(),ebaySold({shopify_label:GET})]){
      const f=fixture(item);
      await tick();
      assert.equal(f.box(),null,"no Shopify label box on an eBay line");
      assert.equal(f.d.querySelector(".order-label-state").textContent,"Label ready");
      assert.equal(f.calls.filter(c=>c.url.endsWith("/label")).length,0);
      f.finish();checks++;
    }
  }

  { // Labels on, Shopify line: label stays null and shopify_label drives the box.
    const f=fixture(sold(GET));
    await tick();
    assert.equal(f.button().textContent,"Get label");
    assert.equal(f.d.querySelector(".order-label-state"),null,"no eBay label panel on a Shopify line");
    f.finish();checks++;
  }

  { // Get label -> Getting label… -> Print label. Tapping twice asks the server once.
    let release;
    const f=fixture(sold(GET),{post:()=>new Promise(resolve=>{release=()=>resolve({label:PRINT});})});
    await tick();
    assert.equal(f.button().textContent,"Get label");
    assert.equal(f.box().dataset.state,"GET_LABEL");
    assert.match(f.text(),/Drop Rate pays for the label/);
    const first=f.button();
    first.click();first.click();
    await tick();
    assert.equal(f.posts(),1,"a second tap must not ask again");
    assert.equal(f.button().textContent,"Getting label…");
    assert.equal(f.button().disabled,true);
    release();
    await tick();
    assert.equal(f.button().textContent,"Print label");
    assert.equal(f.box().dataset.state,"PRINT");
    assert.match(f.text(),/Tracking AB123456789GB/);
    assert.match(f.text(),/marked as posted for you/);
    // The manual route is still there for a label Drop Rate sent by hand.
    assert.equal(f.d.querySelectorAll(".owner-dispatch-mark-posted").length,1);
    assert.match(f.d.querySelector(".owner-dispatch-posting-help").textContent,/If Drop Rate sent you a label instead/);
    f.finish();checks++;
  }

  { // Print label fetches the document only; it never asks to buy.
    const f=fixture(sold(PRINT),{get:()=>({label:PRINT})});
    await tick();
    f.button().click();
    await tick();
    assert.equal(f.posts(),0,"printing must never buy");
    assert.equal(f.fetched.length,1);
    assert.equal(f.fetched[0].url,`/api/v1/fulfilment/to-ship/${ID}/label/document`);
    assert.equal(f.fetched[0].options.headers.Authorization,"Bearer test-owner-token");
    assert.equal(f.tabs[0].replaced,"blob:label");
    assert.equal(f.tabs[0].opener,null);
    f.button().click();
    await tick();
    assert.equal(f.posts(),0);
    assert.equal(f.fetched.length,2,"reprinting fetches the same label again");
    assert.match(f.text(),/Printing again is free/);
    f.finish();checks++;
  }

  { // The label is still being bought when the page loads: wait, then Print label.
    // The poll runs on 0 ms timers here, so the purchase stays "getting" until
    // the waiting state has been checked; then two more polls and it is ready.
    // (Without the gate a fast runner could finish all polls before the check.)
    let asked=0,released=false;
    const f=fixture(sold({state:"GETTING",can_get:false,can_print:false}),
      {get:()=>(!released||++asked<3?{label:{state:"GETTING",can_get:false,can_print:false}}:{label:PRINT})});
    await tick();
    assert.equal(f.button().disabled,true);
    assert.equal(f.button().textContent,"Getting label…");
    released=true;
    for(let i=0;i<8&&f.box().dataset.state!=="PRINT";i++){await new Promise(r=>setTimeout(r,5));await tick();}
    assert.equal(f.button().textContent,"Print label");
    assert.equal(f.posts(),0);
    f.finish();checks++;
  }

  { // Problem: no posting address yet. The form saves it once, then Get label appears.
    const saved=[];
    const f=fixture(sold(problem("ADDRESS_MISSING","We need the address you post from.","Add your posting address, then tap Get label.")),
      {put:(body)=>{saved.push(body);return {address:body};},get:()=>({label:GET})});
    await tick();
    assert.equal(f.box().dataset.state,"PROBLEM");
    assert.match(f.text(),/Problem: We need the address you post from\./);
    assert.match(f.text(),/Add your posting address, then tap Get label\./);
    assert.equal(f.button(),f.d.querySelector(".owner-label-address button"));
    const form=f.d.querySelector(".owner-label-address");
    form.dispatchEvent(new f.w.Event("submit",{cancelable:true}));
    await tick();
    assert.equal(saved.length,0,"an incomplete address is not sent");
    assert.match(form.textContent,/Fill in your name, address, town and postcode/);
    const values={first_name:"Sam",last_name:"Seller",address1:"1 Seller Road",city:"Leeds",postcode:"LS1 1AA"};
    for(const [name,value] of Object.entries(values))form.querySelector(`[name=${name}]`).value=value;
    form.dispatchEvent(new f.w.Event("submit",{cancelable:true}));
    await tick();
    assert.deepEqual(saved,[{...values,address2:""}]);
    assert.equal(f.button().textContent,"Get label");
    f.finish();checks++;
  }

  { // Problem with nothing to tap: the reason and the next step, and no way to buy.
    const f=fixture(sold(problem("UNCLEAR","We could not confirm whether the label was bought.","Do not buy postage yourself. Check back here shortly.")));
    await tick();
    assert.match(f.text(),/Problem: We could not confirm whether the label was bought\./);
    assert.match(f.text(),/Do not buy postage yourself/);
    assert.equal(f.button(),null);
    assert.equal(f.d.querySelectorAll(".owner-dispatch-mark-posted").length,1,"Mark as posted still works");
    f.finish();checks++;
  }

  { // A failed attempt can be tried again; a refusal shows the server's plain reason.
    const f=fixture(sold(problem("PURCHASE_FAILED","The label could not be bought. Nothing was charged.","Tap Try again.",true)),
      {post:()=>{throw httpError(409,{code:"DAILY_LABEL_LIMIT",message:"Today's limit on labels bought in the app has been reached.",next_step:"Try again tomorrow."});}});
    await tick();
    assert.equal(f.button().textContent,"Try again");
    f.button().click();
    await tick();
    assert.equal(f.posts(),1);
    assert.match(f.text(),/Problem: Today's limit on labels bought in the app has been reached\./);
    assert.match(f.text(),/Try again tomorrow\./);
    assert.equal(f.button(),null);
    f.finish();checks++;
  }

  { // The answer was lost: never claim "not bought"; ask the server what happened.
    let reads=0;
    const f=fixture(sold(GET),{
      post:()=>{throw new Error("network");},
      get:()=>{if(++reads===1)throw new Error("network");return {label:PRINT};}});
    await tick();
    f.button().click();
    await tick();
    assert.equal(f.posts(),1);
    assert.match(f.text(),/We could not reach Drop Rate\./);
    assert.match(f.text(),/A label is never bought twice/);
    assert.equal(f.button().textContent,"Check again");
    f.button().click();
    await tick();
    assert.equal(f.posts(),1,"Check again only reads");
    assert.equal(f.button().textContent,"Print label");
    f.finish();checks++;
  }

  { // The Fulfill dialog's step 3 button follows the same state.
    const f=fixture(sold(GET),{post:()=>({label:PRINT}),get:()=>({label:PRINT})});
    await tick();
    f.d.querySelector(".owner-dispatch-fulfill").click();
    await tick();
    const wizard=f.d.getElementById("owner-fulfill-print-label");
    assert.equal(wizard.textContent,"Get label");
    assert.equal(wizard.disabled,false);
    assert.match(f.d.getElementById("owner-fulfill-label-note").textContent,/Drop Rate pays for the label/);
    assert.doesNotMatch(f.d.getElementById("owner-fulfill-status").textContent,/not available here yet/);
    wizard.click();
    await tick();
    assert.equal(f.posts(),1);
    assert.equal(wizard.textContent,"Print label");
    assert.equal(f.button().textContent,"Print label","the list card follows the dialog");
    wizard.click();
    await tick();
    assert.equal(f.posts(),1);
    assert.equal(f.fetched.length,1);
    // Nothing a mocked Shopify answer carried about the buyer reaches the page.
    assert.doesNotMatch(f.d.body.textContent,/BUYER HOME ADDRESS|buyer@example\.test/);
    f.finish();checks++;
  }

  { // Bought, but only printable from Shopify admin: say so; no dead button.
    const f=fixture(sold({...PRINT,can_print:false,reason:{code:"PRINT_FROM_SHOPIFY",
      message:"This label was bought, but it can only be printed from Shopify admin.",next_step:"Drop Rate will send you the label."}}));
    await tick();
    assert.equal(f.button(),null);
    assert.match(f.text(),/Label bought/);
    assert.match(f.text(),/Drop Rate will send you the label\./);
    f.finish();checks++;
  }

  { // While the app's label is the route, the by-hand form is out of the way; one tap brings it back.
    const f=fixture(sold(GET));
    await tick();
    const card=f.box().closest(".owner-dispatch-item");
    assert.equal(card.dataset.labelRoute,"app");
    const byHand=[...f.box().querySelectorAll(".owner-label-link")].find(b=>b.textContent==="Post without this label");
    byHand.click();
    assert.equal(card.dataset.labelRoute,undefined);
    assert.equal(f.posts(),0,"showing the by-hand route buys nothing");
    f.finish();checks++;
  }

  { // A refusal keeps the by-hand route in view, because that is what the seller needs next.
    const f=fixture(sold({state:"PROBLEM",can_get:true,can_print:false,reason:{code:"SHOPIFY_LABELS_NOT_READY",
      message:"Label buying is not switched on in the Shopify store yet. Nothing was bought.",next_step:"Post this one the usual way."}}));
    await tick();
    assert.equal(f.box().closest(".owner-dispatch-item").dataset.labelRoute,undefined);
    f.finish();checks++;
  }

  { // Labels on, no address yet: Sell asks once before any order needs it; saving removes the prompt.
    let saved=null;
    const f=fixture(sold(GET),{put:body=>{saved=body;return {address:body};}},{labels:true});
    await tick();
    const prompt=f.d.getElementById("owner-posting-address-prompt");
    assert.ok(prompt,"the prompt is at the top of Sell");
    assert.match(prompt.textContent,/Add the address you post from/);
    for(const [name,value] of [["first_name","Sam"],["last_name","Seller"],["address1","1 Test Road"],["city","London"],["postcode","E1 1AA"]])
      prompt.querySelector(`input[name="${name}"]`).value=value;
    prompt.querySelector("form").dispatchEvent(new f.w.Event("submit",{cancelable:true}));
    await tick();
    assert.equal(saved.postcode,"E1 1AA");
    assert.equal(f.d.getElementById("owner-posting-address-prompt"),null);
    assert.equal(f.posts(),0,"saving an address buys nothing");
    f.finish();checks++;
  }

  { // Labels on, address saved: no prompt on Sell; Profile shows it, filled in, to change.
    const f=fixture(sold(GET),{address:{first_name:"Sam",last_name:"Seller",address1:"1 Test Road",address2:"",city:"London",postcode:"E1 1AA"}},{labels:true});
    await tick();
    assert.equal(f.d.getElementById("owner-posting-address-prompt"),null);
    f.d.dispatchEvent(new f.w.CustomEvent("owner-view-changed",{detail:{view:"profile"}}));
    await tick();
    const panel=f.d.getElementById("owner-posting-address-profile");
    assert.ok(panel);
    assert.equal(panel.querySelector('input[name="postcode"]').value,"E1 1AA");
    f.finish();checks++;
  }

  { // Labels off (no mark on the page): Profile asks nothing and shows nothing.
    const f=fixture(sold());
    await tick();
    const before=f.calls.length;
    f.d.dispatchEvent(new f.w.CustomEvent("owner-view-changed",{detail:{view:"profile"}}));
    await tick();
    assert.equal(f.calls.length,before);
    assert.equal(f.d.getElementById("owner-posting-address-profile"),null);
    f.finish();checks++;
  }

  const source=fs.readFileSync(path.join(root,"owner-labels.js"),"utf8");
  assert.doesNotMatch(source,/innerHTML|shipping_address|customer_email|shippingLabelPurchase/);
  console.log(`owner-labels: ${checks} checks passed`);
})().catch(error=>{console.error(error);process.exit(1);});
