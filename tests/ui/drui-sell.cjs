// Selling as one area with three tabs (UI-6): drui-sell.js on the real seller page in jsdom, on top of the shell.
// The page is marked the way backend/app/ui_shell.py marks it (tests/test_ui_shell.py covers the marking).
const {JSDOM,VirtualConsole}=require('jsdom');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const base=path.join(__dirname,'../../backend/app/static');
const read=file=>fs.readFileSync(path.join(base,file),'utf8');
const tick=()=>new Promise(resolve=>setTimeout(resolve,30));
const SALES=[
  // Fees and postage recorded: what you receive is final.
  {name:'Swinub',card_number:'106/100',order_number:'1005',source:'EBAY',sold_at:'2026-12-08T10:00:00Z',net_sale_minor:1654,commission_minor:165,platform_fee_minor:97,owner_proceeds_minor:1392,fees_reconciled:true,financials_complete:true},
  // eBay fee recorded, postage cost not yet (the owner's real case, 23 Dec): the amount shows, with a note.
  {name:'Roronoa Zoro',card_number:'OP15-113',order_number:'01-15602-40449',source:'EBAY',sold_at:'2026-12-18T10:00:00Z',net_sale_minor:397,commission_minor:0,platform_fee_minor:104,owner_proceeds_minor:293,fees_reconciled:true,shipping_cost_reconciled:false,financials_complete:false},
  // Not recorded yet: the amount is not shown as what you receive.
  {name:'Mega Charizard X ex',card_number:'223/193',order_number:'1006',source:'SHOPIFY',sold_at:'2026-12-22T10:00:00Z',net_sale_minor:4767,commission_minor:477,owner_proceeds_minor:4290,fees_reconciled:false,financials_complete:false},
];
function fixture({shell=true,sell=true,loadShell=true,loadSell=true,drop=null}={}){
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
  w.Element.prototype.animate=()=>({finished:new Promise(()=>{}),cancel(){}});
  if(shell)doc.body.dataset.druiShell='on';
  if(sell)doc.body.dataset.druiSell='on';
  for(const file of ['hub-session.js','owner-portal.js','workspace-shell.js','collector-worlds.js']){
    run(read(file).replace(/\ninitialise\(\);\s*$/,'\n'));
  }
  run(`state.session={access_token:'fixture',user:{id:'a'}};var calls=[];apiRequest=async(url,options={})=>{calls.push([options.method||'GET',url]);return {items:[],summary:{}};};loadOwnerOverview=loadOwnerInventory=loadOwnerSales=loadOwnerBalance=loadOwnerSettlements=async()=>{};`);
  doc.body.classList.remove('hub-restoring');doc.getElementById('owner-portal-view').classList.remove('hidden');
  run(read('hub-experience.js'));
  if(drop)drop(doc,run);
  if(loadShell)run(read('drui-shell.js'));
  const loadSellNow=()=>run(read('drui-sell.js'));
  if(loadSell)loadSellNow();
  const open=()=>doc.querySelector('[data-owner-view-panel]:not(.hidden)').dataset.ownerViewPanel;
  const tabs=()=>[...doc.querySelectorAll('.drui-sell-tabs .drui-tab')];
  const chosen=()=>tabs().filter(n=>n.getAttribute('aria-selected')==='true').map(n=>n.textContent);
  const go=view=>run(`activateOwnerView(${JSON.stringify(view)},false)`);
  const title=()=>doc.getElementById('owner-page-title').textContent;
  return {w,doc,run,open,tabs,chosen,go,title,loadSellNow,close:()=>w.close()};
}
(async()=>{
  let checks=0;
  { // Three tabs, each opening a screen the page already has; the bar's Sell opens the first.
    const f=fixture();
    assert.equal(f.doc.body.dataset.druiSellReady,'on');
    assert.deepEqual(f.tabs().map(n=>n.textContent),['Orders','For sale','Payouts']);
    assert.equal(f.doc.querySelectorAll('.drui-sell-tabs').length,1);
    assert.ok(f.doc.querySelector('.drui-sell-tabs').hidden,'no tabs outside Selling');
    assert.deepEqual(f.chosen(),[]);
    [...f.doc.querySelectorAll('#drui-bar .drui-bar-item')].find(n=>n.textContent.trim()==='Sell').click();
    assert.equal(f.open(),'sales');assert.deepEqual(f.chosen(),['Orders']);
    assert.equal(f.doc.querySelector('.drui-sell-tabs').hidden,false);
    for(const [index,view,label] of [[1,'selling','For sale'],[2,'balance','Payouts'],[0,'sales','Orders']]){
      f.tabs()[index].click();
      assert.equal(f.open(),view);assert.deepEqual(f.chosen(),[label]);
      assert.equal(f.title(),'Selling');assert.equal(f.doc.querySelector('.owner-page-header').hidden,false,'one title for the area');
      assert.equal(f.doc.getElementById('owner-page-subtitle').textContent,'');
    }
    assert.equal(f.doc.querySelector('#drui-bar [aria-current="page"]').textContent.trim(),'Sell');
    // Leaving Selling puts the tabs away and gives the next screen its own title back.
    f.go('more');assert.ok(f.doc.querySelector('.drui-sell-tabs').hidden);assert.notEqual(f.title(),'Selling');
    f.go('inventory');assert.ok(f.doc.querySelector('.drui-sell-tabs').hidden);
    assert.equal(f.run('calls.length'),0,'the tabs make no request of their own');
    f.close();checks++;
  }
  { // Sale breakdowns sits under Payouts, with a way there and back; the page's Next payout card moves to Orders.
    const f=fixture();
    const payout=f.doc.querySelector('.owner-payout-tracker');
    assert.equal(payout.parentElement.id,'owner-view-sales','the page\'s own card, moved');
    assert.equal(f.doc.querySelectorAll('.owner-payout-tracker').length,1);
    for(const id of ['owner-next-payout-date','owner-next-payout-amount','owner-next-payout-status','owner-next-payout-basis'])assert.ok(payout.querySelector('#'+id),id);
    // The page still writes it: an account with no schedule gets the page's words, not an invented date.
    f.run(`renderOwnerPayoutTracker({next_payout:{status:'MANUAL',amount_minor:0}})`);
    assert.equal(payout.querySelector('#owner-next-payout-date').textContent,'Manual payout');
    f.run(`renderOwnerPayoutTracker({next_payout:{status:'ESTIMATED',amount_minor:4875,scheduled_for:'2026-12-29T09:00:00Z'}})`);
    assert.match(payout.querySelector('#owner-next-payout-amount').textContent,/£48\.75$/);
    f.go('sales');payout.querySelector('button').click();assert.equal(f.open(),'balance');
    f.doc.querySelector('#owner-view-balance .drui-sell-more button').click();
    assert.equal(f.open(),'settlements');assert.deepEqual(f.chosen(),['Payouts']);
    assert.equal(f.doc.querySelector('.drui-sell-tabs').hidden,false);
    f.doc.querySelector('#owner-view-settlements .drui-sell-back button').click();
    assert.equal(f.open(),'balance');
    f.close();checks++;
  }
  { // A sold card: what you receive is shown only when fees are recorded; otherwise words, never an amount.
    const f=fixture();
    f.run(`renderSales(${JSON.stringify(SALES)})`);
    const rows=[...f.doc.querySelectorAll('#owner-sales-body tr')];
    assert.equal(rows[0].children[6].textContent,'£13.92');assert.equal(rows[0].children[7].textContent,'Complete');
    assert.equal(rows[1].children[6].textContent,'£2.93','fee recorded: the amount shows');
    assert.equal(rows[1].children[7].textContent,'Postage cost not recorded yet');
    assert.equal(rows[2].children[6].textContent,'Fees not settled yet');
    assert.ok(!/£42\.90/.test(rows[2].textContent),'with no fee recorded the figure is not shown as what you receive');
    assert.equal(rows[2].children[3].textContent,'£47.67','the sale price itself still shows');
    assert.equal(rows[2].children[7].textContent,'Reconciling');
    f.close();
    // Switch off, or switch on but this script not run: the rows are exactly as before.
    for(const options of [{sell:false},{loadSell:false}]){
      const off=fixture(options);
      off.run(`renderSales(${JSON.stringify(SALES)})`);
      const plain=[...off.doc.querySelectorAll('#owner-sales-body tr')];
      assert.equal(plain[2].children[6].textContent,'£42.90',JSON.stringify(options));assert.equal(plain[1].children[7].textContent,'Reconciling');
      assert.ok(!/Fees not settled yet/.test(off.doc.getElementById('owner-sales-body').textContent));
      off.close();
    }
    checks++;
  }
  { // An order to post keeps its words and gets the "needs" colour; other states are not painted as needing action.
    const f=fixture();
    const list=f.doc.getElementById('owner-dispatch-review')||f.doc.getElementById('owner-view-sales');
    for(const text of ['To post','Posted','On hold','Drop Rate posts','Sold on eBay']){
      const pill=f.doc.createElement('span');pill.className='owner-dispatch-pill';pill.textContent=text;list.append(pill);
    }
    await tick();
    assert.deepEqual([...f.doc.querySelectorAll('.owner-dispatch-pill')].map(n=>[n.textContent,n.dataset.druiSellState]),
      [['To post','needs'],['Posted','done'],['On hold','needs'],['Drop Rate posts','plain'],['Sold on eBay','plain']]);
    f.close();checks++;
  }
  { // Orders tidy: the stock code leaves the line a seller reads (kept as its tooltip); nothing else on the line changes.
    const f=fixture();
    const list=f.doc.getElementById('owner-dispatch-review')||f.doc.getElementById('owner-view-sales');
    const card=(meta,posted)=>{const c=f.doc.createElement('article');c.className='owner-dispatch-item';
      const m=f.doc.createElement('div');m.className='owner-dispatch-meta';m.textContent=meta;c.append(m);
      if(posted!==undefined){const p=f.doc.createElement('p');p.className='owner-dispatch-posted';p.textContent=posted;c.append(p);}
      list.append(c);return c;};
    const a=card('INV-FFD574AADB5D477789D75C4A819E3E13 \u00b7 MEGA Dream ex \u00b7 \u00a347.67','Posted 19 Dec');
    const b=card('151 \u00b7 \u00a36.92','Drop Rate posts this card for you.');
    const c=card('INVENTORY set \u00b7 \u00a31.00');
    await tick();
    assert.equal(a.querySelector('.owner-dispatch-meta').textContent,'MEGA Dream ex \u00b7 \u00a347.67');
    assert.equal(a.querySelector('.owner-dispatch-meta').title,'INV-FFD574AADB5D477789D75C4A819E3E13');
    assert.equal(b.querySelector('.owner-dispatch-meta').textContent,'151 \u00b7 \u00a36.92');
    assert.equal(c.querySelector('.owner-dispatch-meta').textContent,'INVENTORY set \u00b7 \u00a31.00');
    assert.deepEqual([a,b,c].map(n=>n.dataset.druiSellCard),['posted','open','open']);
    const css=read('drui-sell.css');
    assert.match(css,/\.owner-dispatch-blockers\{display:none!important\}/);
    assert.ok(!/\.owner-dispatch-(fulfill|mark-posted|remote-check)[^{]*\{[^}]*display:none/.test(css),'no action is hidden');
    f.close();checks++;
  }
  { // Profile: one Payouts row. Orders and Sale breakdowns are inside Selling; the rows stay in the page, hidden by the stylesheet.
    const f=fixture();
    const css=read('drui-sell.css');
    assert.match(css,/#owner-view-more \.workspace-tool-grid :is\(\[data-owner-jump="sales"\],\[data-owner-jump="settlements"\]\)\{display:none!important\}/);
    assert.ok(f.doc.querySelector('#owner-view-more [data-owner-jump="balance"]'),'Payouts stays on Profile');
    assert.ok(f.doc.querySelector('#owner-view-more [data-owner-jump="channels"]'),'Sales channels stays on Profile');
    // For sale: the page's own button to choose an item still works.
    f.go('selling');f.doc.querySelector('#owner-view-selling [data-owner-selling-start]').click();
    assert.equal(f.open(),'inventory');
    f.close();checks++;
  }
  { // Loaded twice: nothing is drawn twice.
    const f=fixture();f.loadSellNow();
    assert.equal(f.doc.querySelectorAll('.drui-sell-tabs').length,1);
    assert.equal(f.doc.querySelectorAll('.drui-sell-more').length,1);
    assert.equal(f.doc.querySelectorAll('.drui-sell-back').length,1);
    f.close();checks++;
  }
  { // Switch off, shell off, or shell script not run: nothing of this task is drawn and Sell opens the old screen.
    for(const options of [{sell:false},{shell:false},{loadShell:false}]){
      const f=fixture(options);
      assert.equal(f.doc.body.dataset.druiSellReady,undefined,JSON.stringify(options));
      assert.equal(f.doc.querySelector('.drui-sell-tabs,.drui-sell-more,.drui-sell-back'),null);
      assert.equal(f.doc.querySelector('.owner-payout-tracker').parentElement.id,'owner-view-selling');
      const sellButton=[...f.doc.querySelectorAll('#drui-bar .drui-bar-item')].find(n=>n.textContent.trim()==='Sell');
      if(sellButton){sellButton.click();assert.equal(f.open(),'selling');}
      f.close();
    }
    checks++;
  }
  { // Fail closed: the switch is on but this script did not run, or a part it needs is missing.
    const unrun=fixture({loadSell:false});
    assert.equal(unrun.doc.body.dataset.druiSellReady,undefined);
    [...unrun.doc.querySelectorAll('#drui-bar .drui-bar-item')].find(n=>n.textContent.trim()==='Sell').click();
    assert.equal(unrun.open(),'selling','Sell still opens the screen the shell opens');
    unrun.close();
    for(const gone of ['#owner-view-sales','#owner-view-balance','#owner-view-settlements','.owner-page-header']){
      const f=fixture({drop:doc=>doc.querySelector(gone).remove()});
      assert.equal(f.doc.body.dataset.druiSellReady,undefined,gone);
      assert.equal(f.doc.querySelector('.drui-sell-tabs,.drui-sell-more,.drui-sell-back'),null,gone);
      f.close();
    }
    checks++;
  }
  console.log(`drui-sell: ${checks} checks passed`);
})().catch(error=>{console.error(error);process.exit(1);});
