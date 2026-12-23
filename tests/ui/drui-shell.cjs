// The light app shell (UI-3): drui-shell.js on the real seller page in jsdom.
// The page is marked the way backend/app/ui_shell.py marks it (tests/test_ui_shell.py covers the marking).
const {JSDOM,VirtualConsole}=require('jsdom');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const base=path.join(__dirname,'../../backend/app/static');
const tick=()=>new Promise(resolve=>setTimeout(resolve,30));
const shellSource=fs.readFileSync(path.join(base,'drui-shell.js'),'utf8');
function fixture({shell=true,shop=false,start=null,drop=null,loadShell=true}={}){
  const html=fs.readFileSync(path.join(base,'owner.html'),'utf8').replace(/<script\b[^>]*>[\s\S]*?<\/script>/g,'');
  // The page's own sign-out leaves for the sign-in page; jsdom cannot navigate and says so. That one notice is expected.
  const virtualConsole=new VirtualConsole();const left=[];
  virtualConsole.on('jsdomError',error=>{if(/Not implemented: navigation/.test(error.message))left.push(1);else console.error(error);});
  const dom=new JSDOM(html,{url:'https://example.test/owner',runScripts:'outside-only',pretendToBeVisual:true,virtualConsole});
  const w=dom.window,doc=w.document,ctx=dom.getInternalVMContext();
  const run=source=>vm.runInContext(source,ctx);
  w.scrollTo=()=>{};w.fetch=async()=>({ok:true,json:async()=>({items:[],summary:{}})});
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  w.HTMLDialogElement.prototype.close=function(){this.open=false;};
  w.matchMedia=()=>({matches:false,addEventListener(){}});
  w.Element.prototype.animate=()=>({finished:new Promise(()=>{}),cancel(){}});
  if(shell)doc.body.dataset.druiShell='on';
  if(shop)doc.body.dataset.druiShop='on';
  for(const file of ['hub-session.js','owner-portal.js','workspace-shell.js','collector-worlds.js']){
    run(fs.readFileSync(path.join(base,file),'utf8').replace(/\ninitialise\(\);\s*$/,'\n'));
  }
  run(`state.session={access_token:'fixture',user:{id:'a'}};apiRequest=async()=>({items:[],summary:{}});loadOwnerInventory=loadOwnerOverview=loadOwnerChannels=async()=>{};`);
  doc.body.classList.remove('hub-restoring');doc.getElementById('owner-portal-view').classList.remove('hidden');
  run(fs.readFileSync(path.join(base,'hub-experience.js'),'utf8'));
  const cameras=[];w.ownerRecognitionLaunchCamera=()=>cameras.push(1);
  if(start)run(`activateOwnerView(${JSON.stringify(start)},false)`);
  if(drop)drop(doc,run);
  const loadShellNow=()=>run(shellSource);
  if(loadShell)loadShellNow();
  const open=()=>doc.querySelector('[data-owner-view-panel]:not(.hidden)').dataset.ownerViewPanel;
  const bar=()=>[...doc.querySelectorAll('.drui-bar-item')];
  const current=()=>bar().filter(n=>n.getAttribute('aria-current')==='page').map(n=>n.textContent.trim());
  const press=label=>bar().find(n=>n.textContent.trim()===label).click();
  return {w,doc,run,open,bar,current,press,cameras,left,loadShellNow,close:()=>w.close()};
}
(async()=>{
  let checks=0;
  { // The bar: four items, in the brief's order, each opening an existing view.
    const f=fixture();
    assert.equal(f.doc.body.dataset.druiShellReady,'on');
    assert.deepEqual(f.bar().map(n=>n.textContent.trim()),['Collection','Search','Scan','Sell','Profile']);
    assert.equal(f.doc.getElementById('drui-bar').getAttribute('aria-label'),'Main');
    assert.equal(f.doc.getElementById('drui-bar').parentElement.id,'owner-portal-view','the bar is inside the signed-in view');
    assert.deepEqual(f.current(),['Collection']);
    f.press('Sell');assert.equal(f.open(),'selling');assert.deepEqual(f.current(),['Sell']);
    f.press('Profile');assert.equal(f.open(),'more');assert.deepEqual(f.current(),['Profile']);
    assert.equal(f.cameras.length,0);
    f.press('Scan');assert.equal(f.open(),'scan');assert.deepEqual(f.current(),['Scan']);
    assert.equal(f.cameras.length,1,'Scan on the bar opens the camera the way the old Scan tab did');
    f.press('Collection');assert.equal(f.open(),'overview');assert.deepEqual(f.current(),['Collection']);
    assert.equal(f.w.location.pathname+f.w.location.hash,'/owner');
    f.close();checks++;
  }
  { // Shop is drawn second only when the page carries UI-9's marker, and opens nothing of this task's.
    const f=fixture({shop:true});
    assert.deepEqual(f.bar().map(n=>n.textContent.trim()),['Collection','Shop','Search','Scan','Sell','Profile']);
    let asked=0;f.doc.addEventListener('drui-shop-requested',()=>asked++);
    f.press('Shop');assert.equal(asked,1);assert.equal(f.open(),'overview');assert.deepEqual(f.current(),['Collection']);
    f.close();checks++;
  }
  { // Every existing view marks the right bar item, however it was opened.
    const f=fixture();
    const home={overview:'Collection',inventory:'Collection',search:'Search',scan:'Scan',selling:'Sell',sales:'Sell',
      balance:'Sell',channels:'Sell',settlements:'Sell',more:'Profile',profile:'Profile',settings:'Profile'};
    for(const [view,label] of Object.entries(home)){
      f.run(`activateOwnerView(${JSON.stringify(view)},false)`);
      assert.equal(f.open(),view);assert.deepEqual(f.current(),[label],view);
    }
    // The founders view is refused to an account without it, exactly as before, and lands under Profile.
    f.run("activateOwnerView('founders',false)");assert.equal(f.open(),'settings');assert.deepEqual(f.current(),['Profile']);
    f.run("activateOwnerView('nonsense',false)");assert.equal(f.open(),'overview');assert.deepEqual(f.current(),['Collection']);
    f.close();checks++;
  }
  { // Every destination is still reachable by pressing things: bar, Profile rows, and the page's own links.
    const f=fixture();
    const reached=new Set([f.open()]);
    for(const label of ['Scan','Sell','Profile']){f.press(label);reached.add(f.open());}
    const profile=f.doc.getElementById('owner-view-more');
    const rows=[...profile.querySelectorAll('.workspace-tool-grid button')].map(n=>n.dataset.ownerJump);
    assert.deepEqual(rows.sort(),['balance','channels','profile','sales','selling','settings','settlements']);
    for(const view of ['sales','balance','channels','settlements','profile','settings']){
      f.press('Profile');
      profile.querySelector(`.workspace-tool-grid [data-owner-jump="${view}"]`).click();
      assert.equal(f.open(),view);reached.add(view);
    }
    f.press('Collection');
    f.doc.querySelector('#owner-view-overview [data-owner-jump="inventory"]').click();assert.equal(f.open(),'inventory');reached.add('inventory');
    f.press('Collection');
    // The page's own "Search & add" is removed at load by collector-worlds.js, so the shell adds one to the summary.
    assert.equal(f.doc.querySelector('[data-owner-jump="search"]'),null);
    const search=f.doc.querySelector('#owner-view-overview .collector-hero-actions #drui-search-add');
    assert.equal(search.textContent,'Search and add');search.click();assert.equal(f.open(),'search');reached.add('search');
    assert.deepEqual([...reached].sort(),['balance','channels','inventory','more','overview','profile','sales','scan','search','selling','settings','settlements']);
    f.close();checks++;
  }
  { // Profile: who is signed in, the storefront link, and Sign out pressing the page's own button.
    const f=fixture();
    f.doc.getElementById('owner-portal-name').textContent='Sample Seller';
    f.doc.getElementById('owner-portal-email').textContent='seller@example.test';
    await tick();
    const who=f.doc.querySelector('.drui-profile-who');
    assert.equal(who.querySelector('strong').textContent,'Sample Seller');assert.equal(who.querySelector('span').textContent,'seller@example.test');
    f.press('Profile');
    assert.equal(f.doc.getElementById('owner-page-title').textContent,'Profile');
    assert.equal(f.doc.querySelector('.owner-page-header').hidden,false);
    f.run("activateOwnerView('profile',false)");assert.equal(f.doc.getElementById('owner-page-title').textContent,'Your account');
    f.run("activateOwnerView('balance',false)");assert.equal(f.doc.getElementById('owner-page-title').textContent,'Payouts');
    f.press('Profile');
    const store=f.doc.querySelector('.drui-profile-store');
    assert.equal(store.href,'https://droprate.co.uk/');assert.equal(store.target,'_blank');assert.equal(store.rel,'noopener noreferrer');
    const backs=[...f.doc.querySelectorAll('.workspace-back')].map(n=>n.textContent.trim());
    assert.ok(backs.includes('Profile')&&!backs.includes('Account & tools'),String(backs));
    let pressed=0;const own=f.doc.getElementById('owner-logout-button');own.addEventListener('click',()=>pressed++);
    const leave=f.doc.getElementById('drui-sign-out');
    assert.equal(leave.textContent,'Sign out');assert.equal(leave.parentElement.id,'owner-view-more');assert.equal(leave.type,'button');
    leave.click();assert.equal(pressed,1,'Sign out presses the page\'s own sign-out button');
    assert.equal(f.left.length,1,'and the page\'s own handler then leaves for the sign-in page');
    assert.equal(f.doc.querySelectorAll('#owner-logout-button').length,1);
    // A signed-out page shows no one.
    f.doc.getElementById('owner-portal-name').textContent='';f.doc.getElementById('owner-portal-email').textContent='';
    await tick();
    assert.equal(who.querySelector('strong').textContent,'');assert.equal(who.querySelector('span').textContent,'');
    f.close();checks++;
  }
  { // Opened on a deep link: the bar starts on that view's item.
    const f=fixture({start:'balance'});
    assert.equal(f.open(),'balance');assert.deepEqual(f.current(),['Sell']);
    f.close();checks++;
  }
  { // A sheet that locks the old navigation locks the bar too.
    const f=fixture();const old=f.doc.querySelector('.owner-sidebar'),bar=f.doc.getElementById('drui-bar');
    assert.equal(Boolean(bar.inert),false);
    old.inert=true;old.setAttribute('inert','');await tick();assert.equal(bar.inert,true);
    old.inert=false;old.removeAttribute('inert');await tick();assert.equal(bar.inert,false);
    f.close();checks++;
  }
  { // Loaded twice (a retry): still one bar, one Sign out, one storefront link.
    const f=fixture();f.loadShellNow();f.loadShellNow();
    assert.equal(f.doc.querySelectorAll('#drui-bar').length,1);assert.equal(f.doc.querySelectorAll('#drui-sign-out').length,1);
    assert.equal(f.doc.querySelectorAll('.drui-profile-store').length,1);assert.equal(f.doc.querySelectorAll('#drui-search-add').length,1);assert.equal(f.doc.querySelectorAll('.drui-profile-who').length,1);
    f.close();checks++;
  }
  { // Switch off: the script, even if it were loaded, changes nothing and the old navigation is whole.
    const f=fixture({shell:false});
    assert.equal(f.doc.getElementById('drui-bar'),null);assert.equal(f.doc.body.dataset.druiShellReady,undefined);
    assert.equal(f.doc.getElementById('drui-sign-out'),null);assert.equal(f.doc.getElementById('drui-search-add'),null);
    assert.deepEqual([...f.doc.querySelectorAll('.owner-nav-item')].map(n=>n.dataset.ownerView),['overview','inventory','scan','search','selling']);
    f.run("activateOwnerView('more',false)");assert.equal(f.doc.getElementById('owner-page-title').textContent,'More');
    f.close();checks++;
  }
  { // Fail closed: if a part of the page it needs is missing, it draws nothing and never marks the page ready,
    // so the stylesheet leaves the old navigation showing.
    for(const drop of [doc=>doc.getElementById('owner-logout-button').remove(),doc=>doc.getElementById('owner-view-more').remove(),
      (_doc,run)=>run('activateOwnerView=undefined')]){
      const f=fixture({drop});
      assert.equal(f.doc.body.dataset.druiShellReady,undefined);assert.equal(f.doc.getElementById('drui-bar'),null);
      f.close();checks++;
    }
  }
  { // Nothing in the stylesheet applies before the ready mark, and the script adds no inline styles.
    const css=fs.readFileSync(path.join(base,'drui-shell.css'),'utf8').replace(/\/\*[\s\S]*?\*\//g,'');
    const hides=css.match(/[^{}]*\{[^}]*display:none[^}]*\}/g)||[];
    assert.ok(hides.length>=1);
    const top=prelude=>prelude.split(/,(?![^()]*\))/);   // commas between selectors, not those inside :is(...)
    for(const rule of hides)for(const selector of top(rule.split('{')[0]))assert.match(selector,/\[data-drui-shell-ready="on"\]/,selector);
    for(const prelude of css.match(/[^{}]+(?=\{)/g))for(const selector of top(prelude)){
      const s=selector.trim();if(!s||s.startsWith('@'))continue;
      assert.match(s,/^(html:has\(> )?body[^ ]*\[data-drui-shell-ready="on"\]/,`every rule waits for the ready mark: ${s}`);
    }
    assert.ok(!/style\s*=|cssText|createElement\(\s*["']style/.test(shellSource));
    checks++;
  }
  console.log(`drui-shell: ${checks} checks passed`);
})().catch(error=>{console.error(error);process.exit(1);});
