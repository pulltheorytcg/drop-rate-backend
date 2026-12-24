// The collect screens (UI-4): drui-collect.js on the real seller page in jsdom, on top of the shell.
// The page is marked the way backend/app/ui_shell.py marks it (tests/test_ui_shell.py covers the marking).
const {JSDOM,VirtualConsole}=require('jsdom');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const base=path.join(__dirname,'../../backend/app/static');
const read=file=>fs.readFileSync(path.join(base,file),'utf8');
const tick=()=>new Promise(resolve=>setTimeout(resolve,30));
const ITEMS=[
  {id:'1',name:'Umbreon VMAX',game:'Pokémon',set_name:'Evolving Skies',card_number:'215/203',language:'English',status:'DRAFT',sale_intent:'PERSONAL_COLLECTION',market_value_minor:85000,product_type:'CARD'},
  {id:'2',name:'Kaido',game:'One Piece',set_name:'OP17',card_number:'OP17-063',language:'Japanese',status:'DRAFT',sale_intent:'PERSONAL_COLLECTION',market_value_minor:null,product_type:'CARD'},
  // Asked to sell, not yet on sale: its state is not "In collection" and must stay visible.
  {id:'3',name:'Eevee',game:'Pokémon',set_name:'Crimson Haze',card_number:'078/066',language:'Japanese',status:'DRAFT',sale_intent:'SELL',market_value_minor:6150,product_type:'CARD'},
];
function fixture({shell=true,collect=true,loadShell=true,loadCollect=true,drop=null}={}){
  const html=read('owner.html').replace(/<script\b[^>]*>[\s\S]*?<\/script>/g,'');
  const virtualConsole=new VirtualConsole();virtualConsole.on('jsdomError',error=>console.error(error));
  const dom=new JSDOM(html,{url:'https://example.test/owner',runScripts:'outside-only',pretendToBeVisual:true,virtualConsole});
  const w=dom.window,doc=w.document,ctx=dom.getInternalVMContext();
  const run=source=>vm.runInContext(source,ctx);
  w.scrollTo=()=>{};w.fetch=async()=>({ok:true,json:async()=>({items:[],summary:{}})});
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  w.HTMLDialogElement.prototype.close=function(){this.open=false;};
  w.matchMedia=()=>({matches:false,addEventListener(){}});
  w.Element.prototype.animate=()=>({finished:new Promise(()=>{}),cancel(){}});
  if(shell)doc.body.dataset.druiShell='on';
  if(collect)doc.body.dataset.druiCollect='on';
  for(const file of ['hub-session.js','owner-portal.js','workspace-shell.js','collector-worlds.js']){
    run(read(file).replace(/\ninitialise\(\);\s*$/,'\n'));
  }
  run(`state.session={access_token:'fixture',user:{id:'a'}};var calls=[];apiRequest=async(url,options={})=>{calls.push([options.method||'GET',url]);return {items:[],summary:{}};};loadOwnerOverview=loadOwnerChannels=async()=>{};
       var filterCalls=[];loadOwnerInventory=async()=>{filterCalls.push({game:state.inventory.game,grading:state.inventory.grading});};`);
  doc.body.classList.remove('hub-restoring');doc.getElementById('owner-portal-view').classList.remove('hidden');
  run(read('hub-experience.js'));
  const cameras=[];w.ownerRecognitionLaunchCamera=()=>cameras.push(1);
  if(drop)drop(doc,run);
  if(loadShell)run(read('drui-shell.js'));
  const loadCollectNow=()=>run(read('drui-collect.js'));
  if(loadCollect)loadCollectNow();
  const open=()=>doc.querySelector('[data-owner-view-panel]:not(.hidden)').dataset.ownerViewPanel;
  const quick=()=>[...doc.querySelectorAll('.drui-collect-quick .drui-filter')];
  const pressed=()=>quick().filter(n=>n.getAttribute('aria-pressed')==='true').map(n=>n.textContent);
  return {w,doc,run,open,quick,pressed,cameras,loadCollectNow,close:()=>w.close()};
}
(async()=>{
  let checks=0;
  { // Summary: Scan and Search are the two ways to add, one main button.
    const f=fixture();
    assert.equal(f.doc.body.dataset.druiCollectReady,'on');
    const actions=[...f.doc.querySelectorAll('#owner-view-overview .drui-collect-actions button')];
    assert.deepEqual(actions.map(n=>n.textContent),['Scan an item','Search and add']);
    assert.deepEqual(actions.map(n=>n.className),['drui-button drui-button--main','drui-button drui-button--second']);
    assert.equal(f.doc.querySelectorAll('#owner-view-overview .drui-button--main').length,1,'one main button on the screen');
    // No "Welcome back, <name>" line on the first screen (owner, 23 Dec); the name stays on Profile.
    assert.match(read('drui-collect.css'),/#owner-view-overview \.collector-greeting\{display:none!important\}/);
    assert.ok(f.doc.querySelector('.drui-profile-who'),'the account name is still on Profile');
    actions[0].click();assert.equal(f.open(),'scan');assert.equal(f.cameras.length,1,'Scan an item opens the camera, as the Scan tab does');
    f.run("activateOwnerView('overview',false)");actions[1].click();assert.equal(f.open(),'search');
    f.close();checks++;
  }
  { // Summary rows: each shows its value in words when there is none; "In collection" is not repeated on every row.
    const f=fixture();
    f.run(`renderOverviewLatestInventory(${JSON.stringify(ITEMS)})`);
    const rows=[...f.doc.querySelectorAll('#owner-overview-latest .owner-latest-card')];
    assert.deepEqual(rows.map(r=>r.querySelector('.drui-collect-latest-value').textContent),['£850.00','No price yet','£61.50']);
    assert.ok(rows[1].querySelector('.drui-collect-latest-value').classList.contains('drui-value--missing'));
    assert.ok(!/£0/.test(rows[1].textContent),'a missing value is never shown as £0');
    assert.deepEqual(rows.map(r=>r.querySelector('.owner-latest-copy small').classList.contains('drui-collect-plain-state')),[true,true,false]);
    assert.ok(rows.every(r=>r.querySelector('.drui-collect-latest-value').hidden),'shown by the stylesheet only once the script has run');
    assert.match(read('drui-collect.css'),/\.drui-collect-latest-value\{display:block!important/);
    assert.match(rows[2].querySelector('.owner-latest-copy small').textContent,/^Not on sale yet/);
    // The collection card says the same words, and its "Not on sale yet" label is not the one the stylesheet hides.
    f.run(`renderInventoryCards(${JSON.stringify(ITEMS)})`);
    const cards=[...f.doc.querySelectorAll('#owner-inventory-grid .owner-inventory-card')];
    assert.equal(cards[1].querySelector('.owner-card-prices strong').textContent,'No price yet');
    assert.deepEqual(cards.map(c=>c.querySelector('.owner-status-pill').getAttribute('aria-label')==='In collection'),[true,true,false]);
    f.close();
    // Without the switch the rows are exactly as before: no value element, the state shown.
    const off=fixture({collect:false});
    off.run(`renderOverviewLatestInventory(${JSON.stringify(ITEMS)})`);
    assert.equal(off.doc.querySelector('.drui-collect-latest-value'),null);
    assert.ok([...off.doc.querySelectorAll('.owner-latest-copy small')].every(n=>!n.hidden&&!n.className));
    off.run(`renderInventoryCards(${JSON.stringify(ITEMS)})`);
    assert.equal(off.doc.querySelectorAll('#owner-inventory-grid .owner-card-prices strong')[1].textContent,'Value pending');
    off.close();checks++;
  }
  { // The waiting-orders notice the page already draws gets a "To post" label, and still opens Orders.
    const f=fixture();
    f.doc.getElementById('owner-dispatch-count').textContent='2';await tick();
    const item=f.doc.querySelector('#owner-view-overview .hub-attention-item');
    assert.ok(item,'the page drew its notice');
    assert.equal(item.querySelector('.drui-tag').textContent,'To post');
    assert.equal(item.querySelectorAll('.drui-tag').length,1);
    item.click();assert.equal(f.open(),'sales');
    f.doc.getElementById('owner-dispatch-count').textContent='0';await tick();
    assert.equal(f.doc.querySelector('#owner-view-overview .hub-attention-item'),null,'no orders, no row');
    f.close();checks++;
  }
  { // Collection: quick filters drive the page's own filter; nothing else is called.
    const f=fixture();
    f.run("state.inventory.facets={games:['Pokémon','One Piece','Naruto','Lorcana','Digimon','Magic'],languages:['English']};updateCollectionControls()");await tick();
    const names=()=>f.quick().map(n=>n.textContent);
    assert.deepEqual(names(),['All','Pokémon','One Piece','Naruto','Lorcana','Graded']);
    assert.deepEqual(f.pressed(),['All']);
    f.quick()[2].click();await tick();
    assert.equal(f.run('state.inventory.game'),'One Piece');assert.deepEqual(f.pressed(),['One Piece']);
    f.quick().find(n=>n.textContent==='Graded').click();await tick();
    assert.equal(f.run('state.inventory.grading'),'GRADED');assert.deepEqual(f.pressed(),['One Piece','Graded']);
    f.quick().find(n=>n.textContent==='One Piece').click();await tick();
    assert.equal(f.run('state.inventory.game'),'','pressing the chosen game again clears it');
    f.quick()[0].click();await tick();
    assert.equal(f.run('state.inventory.grading'),'');assert.deepEqual(f.pressed(),['All']);
    // A game chosen in the Filter sheet that is not among the first few still shows as pressed.
    f.run("window.DropRateCollection.setFilters({game:'Magic'})");await tick();
    assert.deepEqual(f.pressed(),['Magic']);assert.ok(names().includes('Magic'));
    assert.ok(f.run('filterCalls.length')>=5);
    assert.equal(f.run('calls.filter(c=>c[0]!=="GET").length'),0,'no write is made');
    // The quick filters sit directly under the search row.
    assert.equal(f.doc.querySelector('.owner-inventory-toolbar').nextElementSibling.className,'drui-collect-quick');
    f.close();checks++;
  }
  { // Grid or list, and Refresh: the same buttons, moved into the Filter sheet, still working.
    const f=fixture();
    f.run("updateCollectionControls()");await tick();
    const view=f.doc.querySelector('#owner-collection-filter-dialog .drui-collect-view');
    assert.ok(view,'moved once the page has built its sheet');
    assert.equal(f.doc.querySelector('.owner-inventory-toolbar .owner-layout-toggle'),null);
    assert.equal(f.doc.querySelector('.owner-inventory-toolbar #owner-inventory-refresh'),null);
    assert.equal(view.querySelectorAll('[data-owner-inventory-layout]').length,2);
    assert.equal(view.querySelector('#owner-inventory-refresh').textContent.trim(),'Refresh');
    f.run("updateCollectionControls()");await tick();
    assert.equal(f.doc.querySelectorAll('.drui-collect-view').length,1,'moved once');
    assert.equal(f.doc.querySelectorAll('#owner-inventory-refresh').length,1);
    f.close();checks++;
  }
  { // Search and add: the old menu's other routes are one press away, without a third copy of Scan and Search.
    const f=fixture();
    const other=f.doc.querySelector('#owner-view-search .drui-collect-other');
    assert.equal(f.doc.getElementById('owner-view-search').lastElementChild,other);
    other.querySelector('button').click();
    const sheet=f.doc.getElementById('hub-add-dialog');assert.equal(sheet.open,true);
    const rows=[...sheet.querySelectorAll('.hub-add-choice')];
    const shown=rows.filter(n=>!n.hidden).map(n=>n.querySelector('strong').textContent);
    assert.ok(rows.length>shown.length,'Scan and Search are hidden in this sheet');
    assert.ok(!shown.includes('Scan an item')&&!shown.includes('Search the catalogue'));
    assert.ok(shown.length>=1,'the other routes are still offered: '+shown.join(', '));
    // Opened from anywhere else (an empty collection's "Add an item"), the sheet is whole again.
    sheet.close();f.doc.dispatchEvent(new f.w.CustomEvent('hub:add-requested',{detail:{source:'collection'}}));
    assert.ok([...sheet.querySelectorAll('.hub-add-choice')].every(n=>!n.hidden));
    f.close();checks++;
  }
  { // Loaded twice: nothing is drawn twice.
    const f=fixture();f.loadCollectNow();
    assert.equal(f.doc.querySelectorAll('.drui-collect-actions').length,1);
    assert.equal(f.doc.querySelectorAll('.drui-collect-quick').length,1);
    assert.equal(f.doc.querySelectorAll('.drui-collect-other').length,1);
    f.close();checks++;
  }
  { // Switch off, shell off, or shell script not run: the collect script does nothing.
    for(const options of [{collect:false},{shell:false},{loadShell:false}]){
      const f=fixture(options);
      assert.equal(f.doc.body.dataset.druiCollectReady,undefined,JSON.stringify(options));
      assert.equal(f.doc.querySelector('.drui-collect-actions,.drui-collect-quick,.drui-collect-other'),null);
      assert.ok(f.doc.querySelector('.owner-inventory-toolbar .owner-layout-toggle'),'the toolbar is untouched');
      f.close();
    }
    checks++;
  }
  { // Fail closed: if a part of the page this script relies on is missing, it marks nothing and changes nothing.
    for(const gone of ['.collector-hero-actions','.owner-inventory-toolbar','#owner-view-search']){
      const f=fixture({drop:doc=>doc.querySelector(gone).remove()});
      assert.equal(f.doc.body.dataset.druiCollectReady,undefined,gone);
      assert.equal(f.doc.querySelector('.drui-collect-actions,.drui-collect-quick,.drui-collect-other'),null,gone);
      f.close();
    }
    checks++;
  }
  { // The stylesheet waits for the ready mark, defines no button or tag of its own, and the script adds no inline style.
    const css=read('drui-collect.css').replace(/\/\*[\s\S]*?\*\//g,'');
    const top=prelude=>prelude.split(/,(?![^()]*\))/);
    for(const prelude of css.match(/[^{}]+(?=\{)/g))for(const selector of top(prelude)){
      const s=selector.trim();if(!s||s.startsWith('@'))continue;
      assert.match(s,/^body[^ ]*\[data-drui-collect-ready="on"\]/,`every rule waits for the ready mark: ${s}`);
    }
    assert.ok(!/\.drui-(button|tag)/.test(css),'shared buttons and tags are styled only in dr-ui.css');
    const js=read('drui-collect.js');
    for(const banned of ['.style.','style=','innerHTML','fetch(','apiRequest','localStorage','sessionStorage'])assert.ok(!js.includes(banned),banned);
    checks++;
  }
  { // Weekly movers: no coverage box above the list (owner, 24 Dec); with no movers the box stays and says why.
    const f=fixture();
    assert.match(read('drui-collect.css'),/#owner-weekly-movers \.owner-empty-inline:not\(:only-child\)\{display:none!important\}/);
    const summary={status:'READY',owned_item_count:592,current_value_item_count:3,current_value_product_count:2,comparable_item_count:3,stale_item_count:12,needs_details_item_count:1};
    const mover={name:'Sakazuki',quantity:2,condition:'Near Mint',current_value:'0.72',change_pct:'30.91',change_value:'0.17'};
    f.run(`renderOwnerInsightList('owner-weekly-movers',${JSON.stringify([mover])},true,${JSON.stringify(summary)})`);
    const list=f.doc.getElementById('owner-weekly-movers');
    assert.equal(list.querySelectorAll('.owner-insight-row').length,1);
    assert.equal(list.querySelectorAll('.owner-empty-inline:not(:only-child)').length,1,'the box is the one the rule hides');
    f.run(`renderOwnerInsightList('owner-weekly-movers',[],true,${JSON.stringify({...summary,status:'WAITING_FOR_HISTORY'})})`);
    assert.equal(list.querySelectorAll('.owner-empty-inline:not(:only-child)').length,0,'with no movers the rule does not match');
    assert.match(list.querySelector('.owner-empty-inline:only-child strong').textContent,/Not enough weekly history/);
    f.run(`renderOwnerInsightList('owner-top-valued-cards',[],false)`);
    assert.match(f.doc.querySelector('#owner-top-valued-cards .owner-empty-inline:only-child').textContent,/No valuation data yet/,'other empty boxes untouched');
    f.close();checks++;
  }
  { // Item screen tidy (24 Dec): light confirmation, channels as rows. Nothing that acts is hidden.
    const css=read('drui-collect.css');
    const rule=sel=>{const at=css.indexOf(sel+'{');assert.ok(at>=0,sel);return css.slice(at,css.indexOf('}',at));};
    // Quantity is a stepper: minus, number, plus. The page's own two buttons, never hidden, still named for screen readers.
    assert.match(rule('.owner-item-quantity > button:first-of-type::before'),/content:"\+"/);
    assert.match(rule('.owner-item-quantity > button:last-of-type:not(:first-of-type)::before'),/content:"\\2212"/);
    assert.match(rule('.owner-item-quantity > button:last-of-type:not(:first-of-type)'),/order:1/);
    assert.match(rule('.owner-item-quantity > button'),/width:44px!important;[^}]*height:44px!important/,'touch size');
    assert.match(rule('.owner-item-quantity > .owner-item-quantity-value'),/order:2/);
    const inv=read('owner-inventory.js');
    assert.ok(inv.includes('add.setAttribute("aria-label", "Add another copy")')&&inv.includes('remove.setAttribute("aria-label", "Remove this copy")'));
    assert.match(rule('.owner-item-confirmation-actions > button.danger'),/background:var\(--drui-danger\)/);
    assert.match(rule('.owner-item-confirmation'),/background:var\(--drui-tag-needs-bg\)/);
    // Hidden: only the two lines that repeat the channel's own state. Never a button.
    const hidden=css.split('\n').filter(line=>/owner-item-channel[^{]*\{display:none/.test(line));
    assert.equal(hidden.length,1);
    assert.match(hidden[0],/\.owner-item-channel-availability,[^{]*\.owner-item-channel-footnote\{display:none!important\}$/);
    assert.ok(!/\.owner-item-(channel-action|confirmation-actions|quantity > button)[^{]*\{[^}]*display:none/.test(css));
    // The removal question still names the exact copy (owner-inventory.cjs holds that); its request is unchanged.
    const page=read('owner-inventory.js');
    assert.match(page,/Remove \$\{item\.inventory_code\} from your collection/);
    assert.ok(page.includes('apiRequest(`/api/v1/owner/inventory/${item.id}/withdraw`'));
    checks++;
  }
  console.log(`drui-collect: ${checks} checks passed`);
})().catch(error=>{console.error(error);process.exit(1);});
