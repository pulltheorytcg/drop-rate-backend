// Seller Hub dispatch review: real DOM event flow; all Shopify API calls mocked.
const {JSDOM}=require("jsdom");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const assert=require("node:assert/strict");

const root=path.join(__dirname,"../../backend/app/static");
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const pending=()=>{
  let resolve,reject;
  const promise=new Promise((ok,no)=>{resolve=ok;reject=no;});
  return {promise,resolve,reject};
};
const disabled={
  carrier_label_purchase:false,
  dispatch_confirmation:false,
  shopify_tracking_sync:false,
  buyer_address_access:false,
};
const paidItem={
  order_item_id:"0dbb6005-7be1-43cf-b872-3ba4a1bdbffe",
  order_number:"#1009",order_status:"PAID",
  inventory_code:"INV-OP17-EXAMPLE",card_name:"OP17 Booster Pack",
  set_name:"World's Strongest Warriors",card_number:null,net_sale_minor:1000,
  blockers:["PHYSICAL_SHIPPER_UNVERIFIED","CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED"],
  state:"AWAITING_DISPATCH_SETUP",can_buy_label:false,can_confirm_dispatched:false,
};
const result=(items=[],total=items.length)=>({
 total,limit:25,offset:0,capabilities:disabled,items,
});
function fixture(handler=async()=>result()){
  const html=fs.readFileSync(path.join(root,"owner.html"),"utf8")
    .replace(/<script[^>]*><\/script>/g,"");
  const dom=new JSDOM(html,{
    url:"https://drop-rate.test/owner",runScripts:"outside-only",pretendToBeVisual:true,
  });
  const w=dom.window,context=dom.getInternalVMContext(),requests=[];
  w.scrollTo=()=>{};
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  w.HTMLDialogElement.prototype.close=function(){this.open=false;};
  w.fetch=async()=>({ok:true,json:async()=>({})});
  const run=(src)=>vm.runInContext(src,context);
  const portal=fs.readFileSync(path.join(root,"owner-portal.js"),"utf8")
    .replace(/\ninitialise\(\);\s*$/,"");
  run(portal);
  const posted=[];
  w.__mockDispatchApi=async(url,options)=>{
    requests.push(url);
    if(/^\/api\/v1\/fulfilment\/to-ship\/[a-f0-9-]+\/posted$/i.test(url)){
      posted.push({url,method:options&&options.method,body:JSON.parse((options&&options.body)||"{}")});
      return {state:"POSTED"};
    }
    if(url==="/api/v1/fulfilment/shopify-status")
      return {store_connected:true,shopify_fulfilment_read_access:true,shop:"Drop Rate",carrier_label_purchase:false};
    if(/^\/api\/v1\/fulfilment\/to-ship\/[a-f0-9-]+\/packing-slip$/i.test(url))
      return {
        source:"SHOPIFY_ADMIN_ORDER",document_type:"OWNER_PACKING_SLIP",
        order_number:"#1009",customer_personal_data_included:false,
        ship_to:null,item_count:1,
        items:[{title:"Booster Pack OP17",sku:"DR-OP17",inventory_id:"INV-OWNER-COPY",quantity:"1"}],
        notice:"Pack only your allocated items.",
      };
    if(/^\/api\/v1\/fulfilment\/to-ship\/[a-f0-9-]+\/shipping-cost$/i.test(url))
      return {
        source:"OWNER_NET_POSTAGE_POLICY",currency:"GBP",
        net_shipping_charge_minor:0,
        shipping_charge_status:"NO_SELLER_CHARGE",
        automatic:true,purchase_allowed:false,
        customer_email:"must not be printed",shipping_address:"private",
      };
    if(/^\/api\/v1\/fulfilment\/to-ship\/[a-f0-9-]+\/shopify$/i.test(url))
      return {
        shopify_connected:true,state:"REVIEW_REQUIRED",
        blockers:["PHYSICAL_SHIPPER_UNVERIFIED","SHOPIFY_LABEL_QUOTE_AND_PURCHASE_JOURNAL_PENDING"],
        can_buy_label:false,can_confirm_dispatched:false,
        shipping_address:"must not be shown",customer_email:"must not be shown",
      };
    if(!url.startsWith("/api/v1/fulfilment/to-ship?"))
      throw new Error("Unexpected API call "+url);
    return handler(url);
  };
  run("apiRequest=window.__mockDispatchApi;");
  run(fs.readFileSync(path.join(root,"owner-fulfillment.js"),"utf8"));
  run(fs.readFileSync(path.join(root,"owner-fulfill-wizard.js"),"utf8"));
  run(`state.session={access_token:"test-owner-token",user:{id:"owner-a"}};
    document.getElementById("owner-portal-view").classList.remove("hidden");
    document.getElementById("owner-auth-view").classList.add("hidden");
    activateOwnerView("sales",false);`);
  w.document.dispatchEvent(new w.Event("hub-ready"));
  return {
    w,requests,run,posted,
    list:()=>w.document.getElementById("owner-dispatch-list"),
    status:()=>w.document.getElementById("owner-dispatch-message").textContent,
    finish:()=>w.close(),
  };
}
(async()=>{
  let checks=0;
  {
    const f=fixture();
    await tick();await tick();
    assert.equal(f.requests.length,1);
    assert.match(f.list().textContent,/No paid Shopify order items/);
    assert.match(f.status(),/Carrier labels are not yet connected/);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-item").length,0);
    assert.equal(f.w.document.querySelectorAll(".owner-dispatch-item button").length,0);
    f.finish();checks++;
  }
  {
    const f=fixture(async()=>result([{
      ...paidItem,card_name:"<script>alert('x')</script>",
      customer_email:"buyer@example.test",shipping_address:"Private buyer home",
    }]));
    await tick();await tick();
    assert.equal(f.list().querySelectorAll(".owner-dispatch-item").length,1);
    assert.equal(f.list().querySelectorAll("script").length,0);
    assert.match(f.list().textContent,/<script>alert\('x'\)<\/script>/);
    assert.match(f.list().textContent,/Sender \/ custody not verified/);
    assert.doesNotMatch(f.list().textContent,/buyer@example.test|Private buyer home/);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-remote-check").length,1);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-fulfill").length,1);
    assert.equal(f.list().querySelectorAll("button:not(.owner-dispatch-remote-check):not(.owner-dispatch-fulfill)").length,0);
    f.finish();checks++;
  }
  {
    const outstanding=pending();
    const f=fixture(()=>outstanding.promise);
    f.run('activateOwnerView("inventory",false)');
    outstanding.resolve(result([paidItem]));
    await tick();await tick();
    assert.equal(f.list().querySelectorAll(".owner-dispatch-item").length,0,
      "Response from left-behind Sales view must not render");
    f.finish();checks++;
  }
  {
    let calls=0;
    const f=fixture(async()=>{
      calls++;
      if(calls===1)return result([paidItem],26);
      return result([{...paidItem,inventory_code:"INV-SECOND"}],26);
    });
    await tick();await tick();
    f.w.document.getElementById("owner-dispatch-next").click();
    await tick();await tick();
    assert.equal(f.requests.length,2);
    assert.match(f.requests[1],/offset=25/);
    assert.match(f.list().textContent,/INV-SECOND/);
    f.finish();checks++;
  }
  {
    const f=fixture(async()=>{throw new Error("Private provider failure and buyer info");});
    await tick();await tick();
    assert.match(f.status(),/Unable to verify dispatch/);
    assert.doesNotMatch(f.status(),/Private provider|buyer info/);
    f.finish();checks++;
  }
  {
    const f=fixture(async()=>result([paidItem]));
    await tick();await tick();
    const button=f.list().querySelector(".owner-dispatch-remote-check");
    assert.equal(button.textContent,"Check Shopify");
    button.click();await tick();await tick();
    assert.match(f.list().textContent,/Shopify checked/);
    assert.match(f.list().textContent,/No label purchased/);
    assert.doesNotMatch(f.list().textContent,/must not be shown/);
    assert.ok(f.requests.some(x=>x.endsWith("/shopify") && x.includes(paidItem.order_item_id)));
    f.finish();checks++;
  }
  {
    const f=fixture();
    await tick();await tick();
    f.w.document.getElementById("owner-dispatch-shopify-check").click();
    await tick();await tick();
    assert.match(f.w.document.getElementById("owner-dispatch-shopify-status").textContent,/Shopify connected/);
    assert.match(f.w.document.getElementById("owner-dispatch-shopify-status").textContent,/Label purchases still require/);
    assert.ok(f.requests.includes("/api/v1/fulfilment/shopify-status"));
    f.finish();checks++;
  }
  {
    const f=fixture(async()=>result([paidItem]));
    await tick();await tick();
    const card=f.list().querySelector(".owner-dispatch-item");
    card.querySelector(".owner-dispatch-fulfill").click();
    await tick();await tick();
    const modal=f.w.document.getElementById("owner-fulfill-dialog");
    assert.equal(modal.open,true);
    assert.match(modal.textContent,/Prepare #1009/);
    const packing=f.w.document.getElementById("owner-fulfill-print-packing");
    assert.equal(packing.disabled,false,"Paid Shopify items should allow verified packing slip printing");
    assert.equal(f.w.document.getElementById("owner-fulfill-shipping-figures").textContent,
      "Net shipping charge£0.00");
    assert.match(f.w.document.getElementById("owner-fulfill-shipping-status").textContent,
      /No seller postage charge applies/);
    assert.doesNotMatch(f.w.document.getElementById("owner-fulfill-shipping-figures").textContent,
      /Customer paid|Your allocated|Actual postage|private|must not be printed/);
    assert.equal(f.w.document.getElementById("owner-fulfill-print-label").disabled,true);
    assert.equal(f.w.document.getElementById("owner-fulfill-confirm").disabled,true);
    f.w.document.getElementById("owner-fulfill-close").click();
    assert.equal(modal.open,false);
    f.finish();checks++;
  }
  {
    const f=fixture(async()=>result([{...paidItem,order_status:"PARTIALLY_REFUNDED"}]));
    await tick();await tick();
    f.list().querySelector(".owner-dispatch-fulfill").click();
    await tick();await tick();
    assert.equal(f.w.document.getElementById("owner-fulfill-print-packing").disabled,true);
    assert.equal(f.w.document.getElementById("owner-fulfill-print-label").disabled,true);
    assert.equal(f.w.document.getElementById("owner-fulfill-confirm").disabled,true);
    f.finish();checks++;
  }
  {
    const f=fixture(async()=>result([paidItem]));
    await tick();await tick();
    const popup=new JSDOM("<!doctype html><html><head></head><body></body></html>", {
      url:"about:blank",pretendToBeVisual:true
    });
    let printed=0;
    popup.window.print=()=>{printed++;};
    f.w.open=()=>popup.window;
    f.list().querySelector(".owner-dispatch-fulfill").click();
    await tick();await tick();
    assert.equal(f.w.document.getElementById("owner-fulfill-print-packing").disabled,false);
    f.w.document.getElementById("owner-fulfill-print-packing").click();
    await tick();await tick();
    // The slip's styling is a linked stylesheet (the CSP blocks injected <style>); print waits for it.
    const sheet=popup.window.document.querySelector('link[rel="stylesheet"]');
    assert.ok(sheet && /\/assets\/packing-slip\.css/.test(sheet.href),"The slip links its stylesheet");
    assert.equal(popup.window.document.querySelectorAll("style,[style]").length,0,"No injected styles");
    sheet.dispatchEvent(new popup.window.Event("load"));
    await tick();await tick();
    assert.equal(printed,1,"A valid Shopify slip must invoke browser print");
    assert.match(popup.window.document.body.textContent,/Booster Pack OP17/);
    assert.match(popup.window.document.body.textContent,/INV-OWNER-COPY/);
    assert.doesNotMatch(popup.window.document.body.textContent,/private|secret|other seller/i);
    assert.ok(f.requests.some(url=>url.endsWith("/packing-slip")));
    assert.equal(f.w.document.getElementById("owner-fulfill-print-label").disabled,true);
    popup.window.close();f.finish();checks++;
  }
  {
    const pendingSlip=pending();
    const f=fixture(async()=>result([paidItem]));
    await tick();await tick();
    f.w.open=()=>({
      document:{body:{textContent:""},head:{},title:""},
      close:()=>{},focus:()=>{},print:()=>{}
    });
    f.list().querySelector(".owner-dispatch-fulfill").click();
    await tick();await tick();
    f.w.document.getElementById("owner-fulfill-close").click();
    assert.equal(f.w.document.getElementById("owner-fulfill-dialog").open,false);
    assert.equal(f.w.document.getElementById("owner-fulfill-print-label").disabled,true);
    f.finish();checks++;
  }
  {
    // Plan 16 WP-C1 (option b): a sold card the seller posts themselves.
    let calls=0;
    const f=fixture(async()=>{calls++;return result([{...paidItem,who_posts:"SELF",can_mark_posted:true,
      can_add_tracking:false,posting:{posted_at:null}}]);});
    await tick();await tick();
    const form=f.list().querySelector(".owner-dispatch-posting-form");
    assert.ok(form,"a postable card shows the posting form");
    assert.match(f.list().textContent,/Drop Rate emails you the postage label/);
    const button=form.querySelector(".owner-dispatch-mark-posted");
    assert.equal(button.textContent,"Mark as posted");
    const input=form.querySelector("input");
    input.value="<b>bad";
    form.dispatchEvent(new f.w.Event("submit",{cancelable:true}));
    await tick();
    assert.equal(f.posted.length,0,"malformed tracking never reaches the server");
    assert.match(form.textContent,/Check the tracking number/);
    input.value=" AB 1234 5678 9GB ";
    form.dispatchEvent(new f.w.Event("submit",{cancelable:true}));
    await tick();await tick();await tick();
    assert.equal(f.posted.length,1);
    assert.equal(f.posted[0].method,"POST");
    assert.match(f.posted[0].url,new RegExp(paidItem.order_item_id+"/posted$"));
    assert.deepEqual(f.posted[0].body,{tracking_number:"AB 1234 5678 9GB"});
    assert.equal(calls,2,"the list reloads after posting");
    f.finish();checks++;
  }
  {
    const f=fixture(async()=>result([{...paidItem,who_posts:"SELF",can_mark_posted:false,can_add_tracking:false,
      posting:{posted_at:"2026-11-30T10:00:00Z",tracking_number:"AB123456789GB",
        tracking_url:"https://www.royalmail.com/track-your-item#/tracking-results/AB123456789GB",
        delivered_at:null}}]));
    await tick();await tick();
    assert.match(f.list().textContent,/Posted 30 Nov · Tracking AB123456789GB/);
    assert.match(f.list().textContent,/Waiting for delivery/);
    const link=f.list().querySelector(".owner-dispatch-posted a");
    assert.equal(link.rel,"noopener noreferrer");
    assert.match(link.href,/^https:\/\/www\.royalmail\.com\//);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-posting-form").length,0);
    f.finish();checks++;
  }
  {
    // Plan 16 automation: carrier stage, expected date, tracking history and the money line.
    const f=fixture(async()=>result([{...paidItem,who_posts:"SELF",can_mark_posted:false,can_add_tracking:false,
      posting:{posted_at:"2026-11-30T10:00:00Z",tracking_number:"AB123456789GB",tracking_url:null,delivered_at:null},
      delivery:{stage:"IN_TRANSIT",label:"In transit",detail:null,problem:false},
      estimated_delivery_at:"2026-12-03T12:00:00Z",
      timeline:[{status:"IN_TRANSIT",label:"In transit",happened_at:"2026-12-01T09:30:00Z"},
                {status:"<img src=x onerror=alert(1)>",label:"<img src=x onerror=alert(1)>",happened_at:"2026-11-30T18:00:00Z"}],
      money:{stage:"WAITING_DELIVERY",label:"Held until 7 days after delivery",available_on:null}}]));
    await tick();await tick();
    assert.match(f.list().textContent,/In transit · expected 3 Dec/);
    assert.match(f.list().textContent,/Tracking history \(2\)/);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-timeline li").length,2);
    assert.equal(f.list().querySelectorAll("img").length,0,"carrier text is never parsed as HTML");
    assert.match(f.list().textContent,/Your money: Held until 7 days after delivery/);
    f.finish();checks++;
  }
  {
    const f=fixture(async()=>result([{...paidItem,who_posts:"SELF",can_mark_posted:false,can_add_tracking:false,
      posting:{posted_at:"2026-11-30T10:00:00Z",tracking_number:"AB123456789GB",tracking_url:null,delivered_at:"2026-12-02T12:00:00Z"},
      delivery:{stage:"DELIVERED",label:"Delivered",detail:"confirmed by the carrier",problem:false},
      money:{stage:"HELD",label:"Available on 9 Dec",available_on:"2026-12-09"}}]));
    await tick();await tick();
    assert.match(f.list().textContent,/Delivered 2 Dec \(confirmed by the carrier\)/);
    assert.match(f.list().textContent,/Your money: Available on 9 Dec/);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-money.is-held").length,1);
    f.finish();checks++;
  }
  {
    const f=fixture(async()=>result([{...paidItem,who_posts:"SELF",can_mark_posted:false,can_add_tracking:true,
      posting:{posted_at:"2026-11-30T10:00:00Z",tracking_number:null,tracking_url:"javascript:alert(1)",
        delivered_at:"2026-12-02T12:00:00Z"}}]));
    await tick();await tick();
    assert.match(f.list().textContent,/Delivered 2 Dec/);
    assert.equal(f.list().querySelectorAll("a").length,0,"no link without an https tracking URL");
    const form=f.list().querySelector(".owner-dispatch-posting-form");
    assert.equal(form.querySelector("button").textContent,"Add tracking");
    form.dispatchEvent(new f.w.Event("submit",{cancelable:true}));
    await tick();
    assert.equal(f.posted.length,0,"adding tracking needs a number");
    f.finish();checks++;
  }
  {
    const f=fixture(async()=>result([{...paidItem,who_posts:"DROP_RATE",can_mark_posted:false,
      can_add_tracking:false,posting:{posted_at:null}}]));
    await tick();await tick();
    assert.match(f.list().textContent,/Drop Rate posts this card for you/);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-posting-form").length,0);
    f.finish();checks++;
  }
  {
    // Owner rules: post within 2 working days; Special Delivery over £75.
    const f=fixture(async()=>result([
      {...paidItem,order_item_id:"1dbb6005-7be1-43cf-b872-3ba4a1bdbffe",who_posts:"SELF",can_mark_posted:true,
        post_by:"2026-12-03",post_overdue:false,postage_service_label:"Royal Mail Tracked",posting:{posted_at:null}},
      {...paidItem,order_item_id:"2dbb6005-7be1-43cf-b872-3ba4a1bdbffe",who_posts:"SELF",can_mark_posted:true,
        post_by:"2026-11-27",post_overdue:true,postage_service_label:"Royal Mail Special Delivery",
        posting:{posted_at:null}},
    ]));
    await tick();await tick();
    const lines=[...f.list().querySelectorAll(".owner-dispatch-deadline")].map(n=>n.textContent);
    assert.deepEqual(lines,["Post by Thu 3 Dec · Royal Mail Tracked",
      "Overdue: post by Fri 27 Nov · Royal Mail Special Delivery"]);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-deadline.is-overdue").length,1);
    f.finish();checks++;
  }
  console.log("Seller dispatch review: "+checks+" DOM scenarios passed.");
})().catch(error=>{console.error(error);process.exitCode=1;});
