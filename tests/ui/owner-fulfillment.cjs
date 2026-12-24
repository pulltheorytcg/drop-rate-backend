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
function fixture(handler=async()=>result(),setup={}){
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
        blockers:setup.remoteBlockers||["PHYSICAL_SHIPPER_UNVERIFIED","SHOPIFY_LABEL_QUOTE_AND_PURCHASE_JOURNAL_PENDING"],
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
    activateOwnerView("sales",false);
    state.access={business_allowed:${setup.founder===true}};`);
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
    assert.equal(f.list().textContent,"No orders to post right now.");
    assert.equal(f.status(),"When one of your cards sells, it appears here.");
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
    assert.doesNotMatch(f.list().textContent,/buyer@example.test|Private buyer home/);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-remote-check").length,0,"sellers get no Check Shopify button");
    assert.equal(f.list().querySelectorAll(".owner-dispatch-fulfill").length,1);
    assert.equal(f.list().querySelectorAll("button:not(.owner-dispatch-fulfill)").length,0);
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
    assert.equal(f.status(),"Could not load your orders. Press Refresh, or sign in again.");
    assert.doesNotMatch(f.status(),/Private provider|buyer info/);
    f.finish();checks++;
  }
  {
    // Founders keep the per-order Shopify check and its technical reasons.
    const f=fixture(async()=>result([paidItem]),{founder:true});
    await tick();await tick();
    assert.match(f.list().textContent,/Sender \/ custody not verified/);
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
    // Founders keep "Verify Shopify"; it is shown to them only.
    const f=fixture(async()=>result(),{founder:true});
    await tick();await tick();
    assert.ok(!f.w.document.getElementById("owner-dispatch-shopify-check").classList.contains("hidden"));
    assert.ok(!f.w.document.getElementById("owner-dispatch-shopify-status").classList.contains("hidden"));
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
  {
    // Cut list 14 Dec 2026, item 2. A seller: no "Verify Shopify", no "Check Shopify", no technical
    // reasons, no stale "not available yet" wording. An order with nothing wrong shows no problem line.
    const f=fixture(async()=>result([{...paidItem,who_posts:"SELF",can_mark_posted:true,posting:{posted_at:null}}]));
    await tick();await tick();
    const d=f.w.document;
    const verify=d.getElementById("owner-dispatch-shopify-check");
    assert.ok(verify.classList.contains("hidden"),"Verify Shopify is hidden from sellers");
    assert.ok(d.getElementById("owner-dispatch-shopify-status").classList.contains("hidden"));
    verify.click();await tick();
    assert.ok(!f.requests.includes("/api/v1/fulfilment/shopify-status"),"a hidden button asks nothing");
    const panel=d.getElementById("owner-dispatch-review");
    const shown=[...panel.querySelectorAll("*")].filter(n=>!n.closest(".hidden")&&!n.children.length).map(n=>n.textContent).join(" | ");
    assert.doesNotMatch(shown,/not available|not yet|Verify Shopify|Check Shopify|custody|Requires review|allocated|dispatch review|[A-Z]{4,}_[A-Z_]{3,}/);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-problem,.owner-dispatch-blockers").length,0);
    assert.equal(f.list().querySelector(".owner-dispatch-pill").textContent,"To post");
    assert.equal(f.status(),"Each sold card below says what to do next.");
    f.finish();checks++;
  }
  {
    // Every reason code a seller can be sent gives exactly one plain sentence, with no code in it.
    const source=fs.readFileSync(path.join(root,"owner-fulfillment.js"),"utf8");
    const codes=[...source.slice(source.indexOf("const reasonLabels"),source.indexOf("const standingReasons")).matchAll(/^\s+([A-Z_]+):/gm)].map(m=>m[1]);
    assert.equal(codes.length,22,"the founder list still names every reason");
    const f=fixture();
    await tick();await tick();
    const say=f.w.DropRateOrderProblems.sellerSentence;
    const standing=["PHYSICAL_SHIPPER_UNVERIFIED","CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED","SHOPIFY_LABEL_QUOTE_AND_PURCHASE_JOURNAL_PENDING"];
    assert.equal(say(standing),"","reasons true of every order ask nothing of the seller");
    assert.equal(say([]),"");assert.equal(say(null),"");
    const sentences=new Set();
    for(const code of [...codes,"EBAY_ALLOCATION_INCOMPLETE","SHOPIFY_ORDER_NOT_FOUND","SHOPIFY_CHECK_UNAVAILABLE","A_CODE_ADDED_LATER"]){
      if(standing.includes(code)) continue;
      const sentence=say([...standing,code]);
      assert.ok(sentence.length>30,code+" has a sentence");
      assert.doesNotMatch(sentence,/[A-Z]{3,}_[A-Z]|Shopify|fulfil|allocation|custody|verification|review/,code+" is in plain words");
      assert.match(sentence,/Do not post|contact Drop Rate|try again/,code+" says what to do");
      sentences.add(sentence);
    }
    assert.equal(sentences.size,6,"six plain sentences replace the technical list");
    assert.match(say(["SHOPIFY_ORDER_CANCELLED","SHOPIFY_ORDER_PAYMENT_NOT_VERIFIED"]),/cancelled or refunded/,"the most serious reason wins");
    f.finish();checks++;
  }
  {
    // A refunded order: the seller sees one sentence and "On hold"; a founder also sees the technical lines.
    const refunded={...paidItem,order_status:"REFUNDED",state:"REVIEW_REQUIRED",
      blockers:["ORDER_REFUND_REVIEW_REQUIRED","SHOPIFY_ALLOCATION_INCOMPLETE",...paidItem.blockers]};
    const seller=fixture(async()=>result([refunded]));
    await tick();await tick();
    const problems=seller.list().querySelectorAll(".owner-dispatch-problem");
    assert.equal(problems.length,1,"one sentence, however many reasons");
    assert.equal(problems[0].textContent,"This order has been cancelled or refunded. Do not post the card. If you have already posted it, contact Drop Rate.");
    assert.equal(seller.list().querySelector(".owner-dispatch-pill").textContent,"On hold");
    assert.equal(seller.list().querySelectorAll(".owner-dispatch-blockers").length,0);
    seller.finish();
    const founder=fixture(async()=>result([refunded]),{founder:true});
    await tick();await tick();
    assert.equal(founder.list().querySelectorAll(".owner-dispatch-problem").length,1);
    assert.deepEqual([...founder.list().querySelectorAll(".owner-dispatch-blockers li")].map(n=>n.textContent),
      ["Refund review needed","Shopify item allocation requires review","Sender / custody not verified","Label and tracking connection pending"]);
    founder.finish();checks++;
  }
  {
    // The order dialog: a seller sees one sentence (or none); a founder keeps the technical list.
    const open=async(options)=>{
      const f=fixture(async()=>result([paidItem]),options);
      await tick();await tick();
      f.list().querySelector(".owner-dispatch-fulfill").click();
      await tick();await tick();
      return {f,lines:[...f.w.document.querySelectorAll("#owner-fulfill-blockers li")].map(n=>n.textContent),
        text:f.w.document.getElementById("owner-fulfill-dialog").textContent};
    };
    const fine=await open({});
    assert.deepEqual(fine.lines,[]);
    assert.match(fine.text,/Order checked\. Your packing slip is ready to print\./);
    assert.doesNotMatch(fine.text,/not available here yet|platform review/);
    fine.f.finish();
    const held=await open({remoteBlockers:["PHYSICAL_SHIPPER_UNVERIFIED","SHOPIFY_ORDER_PAYMENT_NOT_VERIFIED","FULFILMENT_ORDER_NOT_UNIQUE"]});
    assert.deepEqual(held.lines,["The buyer's payment has not gone through yet. Do not post the card until this message has gone."]);
    assert.match(held.text,/This order is on hold\. Nothing can be printed or posted yet\./);
    assert.equal(held.f.w.document.getElementById("owner-fulfill-print-packing").disabled,true);
    held.f.finish();
    const founder=await open({founder:true});
    assert.deepEqual(founder.lines,["Your physical shipping location needs verification.","The actual carrier cost and purchase record must be verified."]);
    founder.f.finish();checks++;
  }
  { // Posted orders leave "To post": the heading counts only what is still to post (owner, 24 Dec).
    const posted=(n,extra={})=>({...paidItem,order_item_id:`0dbb6005-7be1-43cf-b872-3ba4a1bdbf0${n}`,order_number:`#20${n}`,blockers:[],
      posting:{posted_at:"2026-12-20T10:00:00+00:00",carrier:"Royal Mail",tracking_number:`YD00000000${n}GB`},...extra});
    const waiting={...paidItem,blockers:[],order_number:"#3001"};
    const count=f=>f.w.document.getElementById("owner-dispatch-count").textContent;
    const top=f=>[...f.list().children].filter(node=>node.matches(".owner-dispatch-item"));
    const group=f=>f.list().querySelector("details.owner-dispatch-posted-group");
    // One still to post, four posted.
    let f=fixture(async()=>({...result([waiting,posted(1),posted(2),posted(3),posted(4,{channel:"EBAY"})],5),to_post:1}));
    await tick();await tick();
    assert.equal(count(f),"1");
    assert.equal(top(f).length,1);assert.match(top(f)[0].textContent,/#3001/);
    assert.equal(group(f).open,false,"posted orders start closed");
    assert.equal(group(f).querySelector("summary").textContent,"Posted · 4 orders");
    assert.equal(group(f).querySelectorAll(".owner-dispatch-item").length,4);
    assert.equal(f.status(),"Each sold card below says what to do next.");
    f.finish();
    // Everything posted: nothing to post, and the count is 0 (so the Collection chip goes away).
    f=fixture(async()=>({...result([posted(1)],1),to_post:0}));
    await tick();await tick();
    assert.equal(count(f),"0");assert.equal(top(f).length,0);
    assert.match(f.list().querySelector(".owner-dispatch-empty").textContent,/No orders to post right now/);
    assert.equal(group(f).querySelector("summary").textContent,"Posted · 1 order");
    assert.equal(f.status(),"Nothing to post right now.");
    f.finish();
    // An older server answer with no to_post, or a bad one, falls back to the full count: never a low number by mistake.
    for(const bad of [undefined,-1,"1",1.5,null]){
      f=fixture(async()=>({...result([waiting,posted(1)],2),to_post:bad}));
      await tick();await tick();
      assert.equal(count(f),"2",String(bad));
      assert.equal(top(f).length,1);assert.equal(group(f).querySelectorAll(".owner-dispatch-item").length,1);
      f.finish();
    }
    // A count larger than the total is capped.
    f=fixture(async()=>({...result([waiting],1),to_post:9}));
    await tick();await tick();
    assert.equal(count(f),"1");assert.equal(group(f),null);
    f.finish();checks++;
  }
  console.log("Seller dispatch review: "+checks+" DOM scenarios passed.");
})().catch(error=>{console.error(error);process.exitCode=1;});
