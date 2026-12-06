// eBay postage labels: seller "Label ready / Print label / Label on its way"
// and the founder "Add label" control. Real DOM event flow; every network call
// is mocked and no label bytes or buyer details may reach the page text.
const {JSDOM}=require("jsdom");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const assert=require("node:assert/strict");

const root=path.join(__dirname,"../../backend/app/static");
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const settle=async()=>{for(let i=0;i<6;i++)await tick();};
const ITEM="0dbb6005-7be1-43cf-b872-3ba4a1bdbffe";
const BUYER="Private Buyer, 1 Secret Street";
const disabled={carrier_label_purchase:false,dispatch_confirmation:false,shopify_tracking_sync:false,buyer_address_access:false};
const readyLabel={state:"READY",text:"Label ready",tracking_number:"AB123456789GB",carrier:"Royal Mail",
  service:"ROYAL_MAIL_TRACKED_48",service_label:"Royal Mail Tracked 48",content_type:"application/pdf",can_print:true};
const ebayItem=(extra={})=>({
  order_item_id:ITEM,order_number:"12-34567-89012",order_status:"PAID",channel:"EBAY",
  inventory_code:"INV-EBAY-1",card_name:"Monkey.D.Luffy",set_name:"Romance Dawn",card_number:"001",
  net_sale_minor:692,blockers:["PHYSICAL_SHIPPER_UNVERIFIED","CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED"],
  state:"AWAITING_DISPATCH_SETUP",who_posts:"SELF",post_by:"2026-12-04",post_overdue:false,
  posting:{},can_mark_posted:true,can_add_tracking:false,label:readyLabel,
  money:{stage:"WAITING_DELIVERY",label:"Held until 7 days after delivery"},...extra,
});
const shopifyItem={
  order_item_id:"1dbb6005-7be1-43cf-b872-3ba4a1bdbffe",order_number:"#1009",order_status:"PAID",channel:"SHOPIFY",
  inventory_code:"INV-SHOP-1",card_name:"Shop card",net_sale_minor:1000,label:null,
  blockers:["PHYSICAL_SHIPPER_UNVERIFIED","CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED"],
  who_posts:"SELF",post_by:"2026-12-04",posting:{},can_mark_posted:true,can_add_tracking:false,
};

function seller(items,{labelResponse}={}){
  const html=fs.readFileSync(path.join(root,"owner.html"),"utf8").replace(/<script[^>]*><\/script>/g,"");
  const dom=new JSDOM(html,{url:"https://drop-rate.test/owner",runScripts:"outside-only",pretendToBeVisual:true});
  const w=dom.window,context=dom.getInternalVMContext();
  const run=(src)=>vm.runInContext(src,context);
  const calls={api:[],fetch:[],opened:[],posted:[]};
  w.scrollTo=()=>{};
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  w.HTMLDialogElement.prototype.close=function(){this.open=false;};
  w.URL.createObjectURL=()=>"blob:https://drop-rate.test/label-1";
  w.URL.revokeObjectURL=()=>{};
  w.open=(url,target)=>{
    const tab={closed:false,replaced:null,location:{replace(next){tab.replaced=next;}},close(){tab.closed=true;}};
    calls.opened.push({url,target,tab});
    return tab;
  };
  w.fetch=async(url,options={})=>{
    calls.fetch.push({url:String(url),options});
    if(String(url).endsWith("/label"))return labelResponse();
    return {ok:true,status:200,json:async()=>({})};
  };
  run(fs.readFileSync(path.join(root,"owner-portal.js"),"utf8").replace(/\ninitialise\(\);\s*$/,""));
  w.__api=async(url,options)=>{
    calls.api.push(url);
    if(/\/posted$/.test(url)){calls.posted.push(JSON.parse(options.body));return {state:"POSTED"};}
    if(url.startsWith("/api/v1/fulfilment/to-ship?"))
      return {total:items.length,limit:25,offset:0,capabilities:disabled,items};
    throw new Error("Unexpected API call "+url);
  };
  run("apiRequest=window.__api;");
  run(fs.readFileSync(path.join(root,"order-labels.js"),"utf8"));
  run(fs.readFileSync(path.join(root,"owner-fulfillment.js"),"utf8"));
  run(`state.session={access_token:"seller-token",user:{id:"owner-a"}};
    document.getElementById("owner-portal-view").classList.remove("hidden");
    document.getElementById("owner-auth-view").classList.add("hidden");
    activateOwnerView("sales",false);`);
  w.document.dispatchEvent(new w.Event("hub-ready"));
  return {w,calls,list:()=>w.document.getElementById("owner-dispatch-list"),finish:()=>w.close()};
}

function founder(){
  const dom=new JSDOM(`<!doctype html><body><div id="actions"></div><p id="msg"></p></body>`,
    {url:"https://drop-rate.test/app",runScripts:"outside-only",pretendToBeVisual:true});
  const w=dom.window,context=dom.getInternalVMContext();
  const run=(src)=>vm.runInContext(src,context);
  const calls={api:[],reloads:0,notes:[],confirms:0};
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  w.HTMLDialogElement.prototype.close=function(){this.open=false;};
  w.confirm=()=>{calls.confirms++;return true;};
  run(`var state={session:{access_token:"founder-token"}};var apiRequest=(...a)=>window.__api(...a);`);
  w.__api=async(url,options={})=>{
    calls.api.push({url,method:options.method,body:options.body?JSON.parse(options.body):null});
    if(w.__apiError)throw new Error(w.__apiError);
    if(options.method==="DELETE")return {state:"REMOVED"};
    return w.__apiResult||{state:"ATTACHED",service_warning:null};
  };
  run(fs.readFileSync(path.join(root,"order-labels.js"),"utf8"));
  const render=(item)=>{
    const host=w.document.getElementById("actions");
    host.replaceChildren(...w.DropRateOrderLabels.founderControls(item,
      async()=>{calls.reloads++;},(text,kind)=>calls.notes.push({text,kind})));
    return host;
  };
  const choose=(dialog,bytes,name="eBay label for "+BUYER+".pdf",type="application/pdf")=>{
    const file=new w.File([bytes],name,{type});
    Object.defineProperty(dialog.querySelector('input[type="file"]'),"files",{value:[file],configurable:true});
  };
  const submit=(dialog)=>dialog.querySelector("form").dispatchEvent(new w.Event("submit",{cancelable:true,bubbles:true}));
  return {w,calls,render,choose,submit,finish:()=>w.close()};
}

const blobResponse=(w)=>({ok:true,status:200,blob:async()=>new w.Blob(["%PDF-1.7 "+BUYER],{type:"application/pdf"})});

(async()=>{
  let checks=0;
  { // Seller: label ready -> Label ready, Print label, post-by date, Mark as posted; no Shopify controls.
    let f;f=seller([ebayItem()],{labelResponse:()=>blobResponse(f.w)});
    await settle();
    const text=f.list().textContent;
    assert.match(text,/Label ready/);
    assert.match(text,/Post by Fri,? 4 Dec/);
    assert.match(text,/Royal Mail Tracked 48 · Tracking AB123456789GB/);
    assert.match(text,/eBay order 12-34567-89012/);
    assert.match(text,/Sold on eBay/);
    assert.doesNotMatch(text,/Requires review|custody not verified|Label on its way|emails you the postage label/);
    assert.equal(f.list().querySelectorAll(".owner-dispatch-remote-check,.owner-dispatch-fulfill").length,0);
    const print=f.list().querySelector(".order-label-print-button");
    assert.equal(print.textContent,"Print label");
    const mark=f.list().querySelector(".owner-dispatch-mark-posted");
    assert.equal(mark.textContent,"Mark as posted");
    assert.equal(f.list().querySelector(".owner-dispatch-posting-form input").hidden,true);
    assert.equal(f.calls.fetch.filter(c=>c.url.endsWith("/label")).length,0,"the label is not fetched until asked for");

    // Print label: the tab opens during the tap, then is pointed at the file itself.
    print.click();
    assert.equal(f.calls.opened.length,1,"tab must open synchronously so phones do not block it");
    await settle();
    const call=f.calls.fetch.find(c=>c.url.endsWith("/label"));
    assert.equal(call.url,`/api/v1/fulfilment/to-ship/${ITEM}/label`);
    assert.equal(call.options.headers.Authorization,"Bearer seller-token");
    assert.equal(call.options.cache,"no-store");
    assert.equal(f.calls.opened[0].tab.replaced,"blob:https://drop-rate.test/label-1");
    const links=[...f.list().querySelectorAll(".order-label-link")];
    assert.deepEqual(links.map(a=>a.textContent),["Open label","Download label"]);
    assert.equal(links[1].getAttribute("download"),"postage-label.pdf");
    assert.match(f.list().textContent,/show the QR code at the Post Office/);
    assert.doesNotMatch(f.w.document.documentElement.outerHTML,/Private Buyer|Secret Street/);
    assert.equal(f.w.localStorage.length+f.w.sessionStorage.length,0,"nothing about the label is stored");

    // Then the existing Mark as posted, with no typed tracking (the label has it).
    f.list().querySelector(".owner-dispatch-posting-form")
      .dispatchEvent(new f.w.Event("submit",{cancelable:true,bubbles:true}));
    await settle();
    assert.deepEqual(f.calls.posted,[{}]);
    f.finish();checks++;
  }
  { // Seller: no label yet -> "Label on its way", not an error, nothing to tap.
    const f=seller([ebayItem({label:{state:"WAITING",text:"Label on its way",can_print:false},can_mark_posted:false})]);
    await settle();
    const text=f.list().textContent;
    assert.match(text,/Label on its way/);
    assert.match(text,/Post by Fri,? 4 Dec/);
    assert.match(text,/You do not need to do anything yet/);
    assert.doesNotMatch(text,/error|failed|could not|Label ready/i);
    assert.equal(f.list().querySelectorAll(".order-label-print-button,.owner-dispatch-mark-posted").length,0);
    f.finish();checks++;
  }
  { // Seller: overdue wording; pop-up blocked still leaves a usable link.
    let f;f=seller([ebayItem({post_overdue:true})],{labelResponse:()=>blobResponse(f.w)});
    f.w.open=()=>null;
    await settle();
    assert.match(f.list().textContent,/Overdue: post by Fri,? 4 Dec/);
    f.list().querySelector(".order-label-print-button").click();
    await settle();
    assert.match(f.list().textContent,/Tap Open label/);
    assert.equal(f.list().querySelector(".order-label-link").getAttribute("href"),"blob:https://drop-rate.test/label-1");
    f.finish();checks++;
  }
  { // Seller: the server refuses -> its plain message, the blank tab is closed, the button works again.
    const f=seller([ebayItem()],{labelResponse:()=>({ok:false,status:404,
      json:async()=>({detail:"There is no label for this card yet."})})});
    await settle();
    const print=f.list().querySelector(".order-label-print-button");
    print.click();
    await settle();
    assert.match(f.list().textContent,/There is no label for this card yet\./);
    assert.equal(f.calls.opened[0].tab.closed,true);
    assert.equal(print.disabled,false);
    assert.equal(f.list().querySelectorAll(".order-label-link").length,0);
    f.finish();checks++;
  }
  { // Seller: delivered card -> label no longer printable; Shopify rows are untouched.
    const f=seller([ebayItem({label:{...readyLabel,can_print:false}}),shopifyItem]);
    await settle();
    const cards=[...f.list().querySelectorAll(".owner-dispatch-item")];
    assert.equal(cards.length,2);
    assert.equal(cards[0].querySelectorAll(".order-label-print-button").length,0);
    assert.equal(cards[1].querySelectorAll(".order-label-panel").length,0);
    assert.match(cards[1].textContent,/Requires review/);
    assert.match(cards[1].textContent,/Sender \/ custody not verified/);
    assert.match(cards[1].textContent,/Drop Rate emails you the postage label/);
    assert.equal(cards[1].querySelectorAll(".owner-dispatch-remote-check").length,1);
    assert.equal(cards[1].querySelector(".owner-dispatch-posting-form input").hidden,false);
    f.finish();checks++;
  }
  { // Founder: Shopify rows and rows without label data get no label controls.
    const f=founder();
    assert.equal(f.render({order_item_id:ITEM,channel:"SHOPIFY",label:null}).childNodes.length,0);
    assert.equal(f.render({order_item_id:ITEM,channel:"EBAY"}).childNodes.length,0);
    f.finish();checks++;
  }
  { // Founder: Add label -> checks, then one PUT with the file, tracking and service; no file name is sent.
    const f=founder();
    const item={order_item_id:ITEM,channel:"EBAY",order_number:"12-34567-89012",card_name:"Monkey.D.Luffy",
      label:{state:"WAITING",text:"Label on its way"},can_add_label:true,can_remove_label:false};
    const host=f.render(item);
    assert.match(host.textContent,/No label yet/);
    const add=host.querySelector(".order-label-add");
    assert.equal(add.textContent,"Add label");
    assert.equal(host.querySelectorAll(".order-label-print-button,.order-label-remove").length,0);
    add.click();
    const dialog=f.w.document.querySelector("dialog.order-label-dialog");
    assert.equal(dialog.open,true);
    assert.match(dialog.textContent,/Buy the label in eBay Seller Hub/);
    const message=()=>dialog.querySelector(".order-label-message").textContent;
    f.submit(dialog);await settle();
    assert.equal(message(),"Choose the label file.");
    f.choose(dialog,new Uint8Array(5000001));
    f.submit(dialog);await settle();
    assert.equal(message(),"Choose a label file up to 5 MB.");
    f.choose(dialog,"%PDF-1.7 "+BUYER);
    dialog.querySelector('input[name="label-tracking"]').value="bad!";
    f.submit(dialog);await settle();
    assert.match(message(),/Enter the tracking number from the label/);
    dialog.querySelector('input[name="label-tracking"]').value=" AB123456789GB ";
    const service=dialog.querySelector("select");
    service.value="OTHER_TRACKED";
    service.dispatchEvent(new f.w.Event("change"));
    f.submit(dialog);await settle();
    assert.equal(message(),"Enter the carrier for this label.");
    assert.equal(f.calls.api.length,0,"nothing is sent until the form is complete");
    service.value="ROYAL_MAIL_TRACKED_48";
    service.dispatchEvent(new f.w.Event("change"));
    f.w.__apiResult={state:"ATTACHED",service_warning:"This card sold for over £75, so it should go by Royal Mail Special Delivery."};
    f.submit(dialog);await settle();await settle();
    assert.equal(f.calls.api.length,1);
    const sent=f.calls.api[0];
    assert.equal(sent.url,`/api/v1/fulfilment/admin/${ITEM}/label`);
    assert.equal(sent.method,"PUT");
    assert.deepEqual(Object.keys(sent.body).sort(),["file_base64","service","tracking_number"]);
    assert.equal(sent.body.tracking_number,"AB123456789GB");
    assert.equal(sent.body.service,"ROYAL_MAIL_TRACKED_48");
    assert.equal(Buffer.from(sent.body.file_base64,"base64").toString(),"%PDF-1.7 "+BUYER);
    assert.doesNotMatch(JSON.stringify({...sent.body,file_base64:""}),/Private Buyer|\.pdf/);
    assert.equal(f.w.document.querySelector("dialog.order-label-dialog"),null,"dialog closes after saving");
    assert.equal(f.calls.reloads,1);
    // The service warning is shown, and it does not stop the save.
    assert.equal(f.calls.notes.length,1);
    assert.match(f.calls.notes[0].text,/Label saved\..*Special Delivery/);
    f.finish();checks++;
  }
  { // Founder: a refused upload keeps the form open with the server's plain message.
    const f=founder();
    f.render({order_item_id:ITEM,channel:"EBAY",label:{state:"WAITING"},can_add_label:true})
      .querySelector(".order-label-add").click();
    const dialog=f.w.document.querySelector("dialog.order-label-dialog");
    f.choose(dialog,"not a label","x.txt","text/plain");
    dialog.querySelector('input[name="label-tracking"]').value="AB123456789GB";
    f.w.__apiError="Choose the label as a PDF, PNG or JPEG file.";
    f.submit(dialog);await settle();await settle();
    assert.equal(dialog.querySelector(".order-label-message").textContent,"Choose the label as a PDF, PNG or JPEG file.");
    assert.equal(dialog.open,true);
    assert.equal(dialog.querySelector(".order-label-save").disabled,false);
    assert.equal(f.calls.reloads,0);
    dialog.querySelector(".order-label-cancel").click();
    assert.equal(f.w.document.querySelector("dialog.order-label-dialog"),null);
    f.finish();checks++;
  }
  { // Founder: label attached -> status, warning, Replace, Print and Remove.
    const f=founder();
    const host=f.render({order_item_id:ITEM,channel:"EBAY",can_add_label:true,can_remove_label:true,
      label:{...readyLabel,service_warning:"This card sold for over £75, so it should go by Royal Mail Special Delivery."}});
    assert.match(host.textContent,/Label ready · Royal Mail Tracked 48 · AB123456789GB/);
    assert.match(host.querySelector(".order-label-warning").textContent,/Special Delivery/);
    assert.equal(host.querySelector(".order-label-add").textContent,"Replace label");
    assert.equal(host.querySelector(".order-label-print-button").textContent,"Print label");
    host.querySelector(".order-label-remove").click();
    await settle();
    assert.equal(f.calls.confirms,1);
    assert.deepEqual(f.calls.api.map(c=>[c.method,c.url]),[["DELETE",`/api/v1/fulfilment/admin/${ITEM}/label`]]);
    assert.equal(f.calls.reloads,1);
    assert.deepEqual(f.calls.notes,[{text:"Label removed.",kind:"success"}]);
    f.finish();checks++;
  }
  { // Founder: delivered order -> label still shown, but no Add / Replace.
    const f=founder();
    const host=f.render({order_item_id:ITEM,channel:"EBAY",can_add_label:false,can_remove_label:true,label:readyLabel});
    assert.equal(host.querySelectorAll(".order-label-add").length,0);
    assert.equal(host.querySelectorAll(".order-label-print-button").length,1);
    f.finish();checks++;
  }
  { // Source rules: text only, no console output, no storage, no label bytes kept by the page code.
    const source=fs.readFileSync(path.join(root,"order-labels.js"),"utf8");
    for(const forbidden of ["innerHTML","console.","localStorage","sessionStorage","document.cookie"])
      assert.equal(source.includes(forbidden),false,forbidden);
    checks++;
  }
  console.log(`eBay postage labels: ${checks} DOM scenarios passed.`);
})().catch((error)=>{console.error(error);process.exit(1);});
