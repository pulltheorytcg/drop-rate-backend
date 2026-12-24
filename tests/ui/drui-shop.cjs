// The in-app Shop (UI-9): drui-shop.js on the real seller page in jsdom, on top of the shell.
const {JSDOM,VirtualConsole}=require('jsdom');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const base=path.join(__dirname,'../../backend/app/static');
const read=file=>fs.readFileSync(path.join(base,file),'utf8');
const tick=()=>new Promise(resolve=>setTimeout(resolve,30));
function fixture({shell=true,shop=true,loadShell=true,loadShop=true,api=null}={}){
  const html=read('owner.html').replace(/<script\b[^>]*>[\s\S]*?<\/script>/g,'');
  const virtualConsole=new VirtualConsole();virtualConsole.on('jsdomError',error=>console.error(error));
  const dom=new JSDOM(html,{url:'https://example.test/owner',runScripts:'outside-only',pretendToBeVisual:true,virtualConsole});
  const w=dom.window,doc=w.document,ctx=dom.getInternalVMContext();
  const run=source=>vm.runInContext(source,ctx);
  w.scrollTo=()=>{};w.fetch=async()=>({ok:true,json:async()=>({items:[],summary:{}})});
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  w.HTMLDialogElement.prototype.close=function(){this.open=false;};
  w.matchMedia=()=>({matches:false,addEventListener(){}});
  // jsdom runs queued frames after close() and trips over the closed window; nothing here needs a frame.
  w.requestAnimationFrame=()=>0;w.cancelAnimationFrame=()=>{};
  // Windows the page opens: each records where it was sent and whether it was closed.
  w.__tabs=[];w.__noWindow=false;
  w.open=(url,target)=>{if(w.__noWindow)return null;const tab={first:url,target,went:null,closed:false,opener:w,location:{replace(to){tab.went=to;}},close(){tab.closed=true;}};w.__tabs.push(tab);return tab;};
  w.Element.prototype.animate=()=>({finished:new Promise(()=>{}),cancel(){}});
  if(shell)doc.body.dataset.druiShell='on';
  if(shop)doc.body.dataset.druiShop='on';
  for(const file of ['hub-session.js','owner-portal.js','workspace-shell.js','collector-worlds.js']){
    run(read(file).replace(/\ninitialise\(\);\s*$/,'\n'));
  }
  run(`state.session={access_token:'fixture',user:{id:'a'}};var calls=[];apiRequest=async(url,options={})=>{calls.push([options.method||'GET',url]);return {items:[],summary:{}};};loadOwnerOverview=loadOwnerInventory=loadOwnerSales=loadOwnerBalance=loadOwnerSettlements=async()=>{};`);
  doc.body.classList.remove('hub-restoring');doc.getElementById('owner-portal-view').classList.remove('hidden');
  run(read('hub-experience.js'));
  if(loadShell)run(read('drui-shell.js'));
  w.__api=api||(async()=>({items:[]}));w.__gone=[];run(`var shopCalls=[];var __old=apiRequest;apiRequest=async(url,options={})=>{if(url.startsWith('/api/v1/shop/')){shopCalls.push([options.method||'GET',url,options.body||'']);return window.__api(url,options);}return __old(url,options);};`);
  if(loadShop)run(read('drui-shop.js'));
  const open=()=>doc.querySelector('[data-owner-view-panel]:not(.hidden)').dataset.ownerViewPanel;
  const tabs=()=>[...doc.querySelectorAll('.drui-sell-tabs .drui-tab')];
  const chosen=()=>tabs().filter(n=>n.getAttribute('aria-selected')==='true').map(n=>n.textContent);
  const go=view=>run(`activateOwnerView(${JSON.stringify(view)},false)`);
  const title=()=>doc.getElementById('owner-page-title').textContent;
  return {w,doc,run,open,go,close:()=>w.close()};
}
const ITEMS=[
  {variant_id:'5',handle:'eevee',name:'Eevee 078/066',detail:'Crimson Haze',game:'Pokémon',language:'Japanese',condition:null,grade:'PSA 10',price_minor:6150,image:'https://cdn.shopify.com/a.webp?v=1&width=360'},
  {variant_id:'6',handle:'kid',name:'Kid & Killer EB01-003',detail:'Promotion card',game:'One Piece',language:'English',condition:'Near Mint',grade:null,price_minor:2000,image:null},
  {variant_id:'7',handle:'moltres',name:'Moltres 014/094',detail:'Phantasmal Flames',game:'Pokémon',language:'English',condition:'Near Mint',grade:null,price_minor:100,image:null},
];
const names=f=>[...f.doc.querySelectorAll('.drui-shop-item .drui-shop-name')].map(n=>n.textContent);
const openShop=async f=>{f.doc.querySelector('[data-drui-bar="shop"]').click();await tick();};
(async()=>{
  let checks=0;
  { // Without its own switch there is no Shop: no bar item, no screen, no request.
    const f=fixture({shop:false});
    assert.equal(f.doc.querySelector('[data-drui-bar="shop"]'),null);
    assert.equal(f.doc.getElementById('owner-view-shop'),null);
    assert.equal(f.doc.body.dataset.druiShopReady,undefined);
    assert.equal(f.run('shopCalls.length'),0);
    f.close();
    const noShell=fixture({shell:false,loadShell:false});
    assert.equal(noShell.doc.getElementById('owner-view-shop'),null);
    noShell.close();checks++;
  }
  { // Shop on the bar opens the Shop screen, lists what the server sent, and leaves when another area opens.
    const f=fixture({api:async()=>({items:ITEMS,store:'https://droprate.co.uk'})});
    assert.deepEqual([...f.doc.querySelectorAll('#drui-bar [data-drui-bar]')].map(n=>n.dataset.druiBar),['collection','shop','search','scan','sell','profile']);
    assert.equal(f.run('shopCalls.length'),0,'nothing is read until Shop is opened');
    await openShop(f);
    assert.equal(f.open(),'shop');
    assert.equal(f.doc.querySelector('#drui-bar [aria-current="page"]').dataset.druiBar,'shop');
    assert.deepEqual(names(f),ITEMS.map(i=>i.name));
    assert.equal(f.doc.querySelector('.drui-shop-count').textContent,'3 items in stock');
    assert.deepEqual([...f.doc.querySelectorAll('.drui-shop-filters .drui-filter')].map(n=>n.textContent),['All','One Piece','Pokémon','Graded']);
    assert.deepEqual([...f.doc.querySelector('.drui-shop-item').querySelectorAll('.drui-tag')].map(n=>n.textContent),['JP','PSA 10']);
    assert.equal(f.doc.querySelectorAll('.drui-shop-item img').length,1);
    f.go('overview');
    assert.equal(f.open(),'overview');
    assert.ok(f.doc.getElementById('owner-view-shop').classList.contains('hidden'));
    assert.equal(f.doc.querySelector('#drui-bar [aria-current="page"]').dataset.druiBar,'collection');
    f.close();checks++;
  }
  { // Search and filters narrow the list; nothing matching says so.
    const f=fixture({api:async()=>({items:ITEMS,store:'https://droprate.co.uk'})});
    await openShop(f);
    const chip=text=>[...f.doc.querySelectorAll('.drui-filter')].find(n=>n.textContent===text);
    chip('Graded').click();assert.deepEqual(names(f),['Eevee 078/066']);
    chip('One Piece').click();assert.deepEqual(names(f),['Kid & Killer EB01-003']);
    chip('All').click();
    const search=f.doc.querySelector('.drui-shop-search');
    search.value='flames 014';search.dispatchEvent(new f.w.Event('input'));assert.deepEqual(names(f),['Moltres 014/094']);
    search.value='zzz';search.dispatchEvent(new f.w.Event('input'));assert.deepEqual(names(f),[]);
    assert.match(f.doc.querySelector('.drui-shop-status').textContent,/Nothing matches/);
    f.close();checks++;
  }
  { // Basket: Add and remove, a running total, then Shopify's own checkout link from the server.
    let went=null;
    const f=fixture({api:async(url,options)=>url.endsWith('/listings')?{items:ITEMS,store:'https://droprate.co.uk'}:{checkout_url:'https://droprate.co.uk/cart/5:1,6:1',item_count:2,total_minor:8150}});
    f.run('__assign=null');
    await openShop(f);
    const foot=f.doc.querySelector('.drui-shop-checkout'),pay=foot.querySelector('.drui-button--main');
    assert.equal(foot.hidden,true);
    const adds=()=>[...f.doc.querySelectorAll('.drui-shop-add')];
    adds()[0].click();adds()[1].click();adds()[2].click();adds()[2].click();
    assert.equal(foot.hidden,false);assert.equal(pay.textContent,'Checkout · 2 items · £81.50');
    assert.deepEqual(adds().map(n=>n.textContent),['Added','Added','Add']);
    // The page asks for the link and nothing else is posted anywhere.
    pay.click();await tick();
    assert.deepEqual(JSON.parse(f.run('JSON.stringify(shopCalls)')).filter(c=>c[0]==='POST'),[['POST','/api/v1/shop/checkout','{"variant_ids":["5","6"]}']]);
    // Checkout opens in its own window, blank first and then the store's cart; the app stays on its own page.
    assert.equal(f.w.__tabs.length,1);
    assert.deepEqual([f.w.__tabs[0].first,f.w.__tabs[0].target,f.w.__tabs[0].went,f.w.__tabs[0].opener,f.w.__tabs[0].closed],['about:blank','_blank','https://droprate.co.uk/cart/5:1,6:1',null,false]);
    assert.equal(f.w.location.href,'https://example.test/owner');
    const waiting=foot.querySelector('.drui-shop-waiting'),again=waiting.querySelector('a');
    assert.equal(waiting.hidden,false);assert.equal(pay.hidden,true);
    assert.equal(again.getAttribute('href'),'https://droprate.co.uk/cart/5:1,6:1');assert.equal(again.rel,'noopener noreferrer');
    // "Keep shopping" brings the Checkout button back with the basket as it was.
    [...waiting.querySelectorAll('button')].find(n=>n.textContent==='Keep shopping').click();
    assert.equal(waiting.hidden,true);assert.equal(pay.hidden,false);assert.equal(again.hasAttribute('href'),false);
    assert.equal(pay.textContent,'Checkout · 2 items · £81.50');
    f.close();checks++;
  }
  { // The browser gives no window: no error, the panel shows, and the plain link is the way in.
    const f=fixture({api:async url=>url.endsWith('/listings')?{items:ITEMS,store:'https://droprate.co.uk'}:{checkout_url:'https://droprate.co.uk/cart/5:1'}});
    await openShop(f);
    f.w.__noWindow=true;
    f.doc.querySelector('.drui-shop-add').click();
    f.doc.querySelector('.drui-shop-checkout .drui-button--main').click();await tick();
    const waiting=f.doc.querySelector('.drui-shop-waiting');
    assert.equal(waiting.hidden,false);
    assert.equal(waiting.querySelector('a').getAttribute('href'),'https://droprate.co.uk/cart/5:1');
    assert.match(f.doc.querySelector('.drui-shop-status').textContent,/Open checkout again/);
    f.close();checks++;
  }
  { // "I've finished": the server is asked again. Sold cards leave the basket; unsold ones stay, and nothing is claimed.
    let sold=false;
    const f=fixture({api:async url=>{if(url.endsWith('/listings'))return {items:sold?ITEMS.slice(1):ITEMS,store:'https://droprate.co.uk'};if(sold)throw new Error('Some items in your basket have just sold. They have been removed.');return {checkout_url:'https://droprate.co.uk/cart/5:1'};}});
    await openShop(f);
    f.doc.querySelector('.drui-shop-add').click();
    const pay=f.doc.querySelector('.drui-shop-checkout .drui-button--main');
    pay.click();await tick();
    const waiting=f.doc.querySelector('.drui-shop-waiting');
    const finish=()=>[...waiting.querySelectorAll('button')].find(n=>n.textContent==="I've finished").click();
    finish();await tick();await tick();
    assert.equal(waiting.hidden,true);
    assert.match(f.doc.querySelector('.drui-shop-status').textContent,/basket is still here/);
    assert.equal(pay.textContent,'Checkout · 1 item · £61.50');
    pay.click();await tick();sold=true;finish();await tick();await tick();
    assert.match(f.doc.querySelector('.drui-shop-status').textContent,/have sold were taken out/);
    assert.equal(f.doc.querySelector('.drui-shop-checkout').hidden,true);
    assert.deepEqual(names(f),['Kid & Killer EB01-003','Moltres 014/094']);
    f.close();checks++;
  }
  { // A link that is not the store's cart is never opened; the basket stays.
    const f=fixture({api:async url=>url.endsWith('/listings')?{items:ITEMS,store:'https://droprate.co.uk'}:{checkout_url:'https://evil.example/cart/5:1'}});
    await openShop(f);
    f.doc.querySelector('.drui-shop-add').click();
    f.doc.querySelector('.drui-shop-checkout .drui-button--main').click();await tick();await tick();
    assert.match(f.doc.querySelector('.drui-shop-status').textContent,/could not be opened/);
    assert.equal(f.doc.querySelector('.drui-shop-checkout').hidden,false);
    // The blank window is closed without ever being sent anywhere, and no checkout-open panel shows.
    assert.deepEqual([f.w.__tabs.length,f.w.__tabs[0].went,f.w.__tabs[0].closed],[1,null,true]);
    assert.equal(f.doc.querySelector('.drui-shop-waiting').hidden,true);
    f.close();checks++;
  }
  { // An item that sold while in the basket: refused, removed from the basket, and said plainly.
    let listed=ITEMS;
    const f=fixture({api:async url=>{if(url.endsWith('/listings'))return {items:listed,store:'https://droprate.co.uk'};listed=ITEMS.slice(1);throw new Error('Some items in your basket have just sold. They have been removed.');}});
    await openShop(f);
    const adds=[...f.doc.querySelectorAll('.drui-shop-add')];adds[0].click();adds[1].click();
    f.doc.querySelector('.drui-shop-checkout .drui-button--main').click();await tick();await tick();
    assert.match(f.doc.querySelector('.drui-shop-status').textContent,/just sold and were removed/);
    assert.deepEqual(names(f),['Kid & Killer EB01-003','Moltres 014/094']);
    assert.equal(f.doc.querySelector('.drui-shop-checkout .drui-button--main').textContent,'Checkout · 1 item · £20.00');
    f.close();checks++;
  }
  { // The store cannot be read: the message shows, no cards, no checkout. Bad rows from the server are not drawn.
    const down=fixture({api:async()=>{throw new Error("The shop can't be reached right now. Try again shortly.");}});
    await openShop(down);
    assert.match(down.doc.querySelector('.drui-shop-status').textContent,/can't be reached/);
    assert.equal(down.doc.querySelectorAll('.drui-shop-item').length,0);assert.equal(down.doc.querySelector('.drui-shop-checkout').hidden,true);
    down.close();
    const odd=fixture({api:async()=>({items:[null,{variant_id:5,price_minor:100},{variant_id:'8',price_minor:0},{variant_id:'9',price_minor:'1'},ITEMS[2]]})});
    await openShop(odd);
    assert.deepEqual(names(odd),['Moltres 014/094']);
    odd.close();checks++;
  }
  { // Names from the store are text, never markup.
    const f=fixture({api:async()=>({items:[{...ITEMS[0],name:'<img src=x onerror=alert(1)>',detail:'<b>x</b>'}]})});
    await openShop(f);
    assert.equal(f.doc.querySelector('.drui-shop-name').textContent,'<img src=x onerror=alert(1)>');
    assert.equal(f.doc.querySelectorAll('.drui-shop-item img').length,1);assert.equal(f.doc.querySelector('.drui-shop-item b'),null);
    f.close();checks++;
  }
  console.log(`drui-shop: ${checks} checks passed`);
})().catch(error=>{console.error(error);process.exit(1);});
