// Cut list 14 Dec 2026, item 6: the old desktop scan panel is gone. The hub has one scanner (scanner-flow.js),
// opened by owner-scan-launch.js, and a computer with no camera chooses a photo inside it.
// All camera media is stubbed; nothing is recognised or saved.
const {JSDOM}=require('jsdom');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const assert=require('node:assert/strict');

const root=path.resolve(__dirname,'../../backend/app/static');
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const page=fs.readFileSync(path.join(root,'owner.html'),'utf8');
const launcher=fs.readFileSync(path.join(root,'owner-scan-launch.js'),'utf8');

function fixture({mobile=false,status={configured:true,vision_model:'test'}}={}){
 const dom=new JSDOM(page.replace(/<script[^>]*><\/script>/g,''),{url:'https://drop-rate.test/owner',runScripts:'outside-only',pretendToBeVisual:true});
 const w=dom.window,ctx=dom.getInternalVMContext();
 w.scrollTo=()=>{};
 if(mobile)w.matchMedia=query=>({matches:query.includes('max-width: 900px'),media:query,addListener(){},removeListener(){}});
 w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};
 w.HTMLDialogElement.prototype.close=function(){this.open=false;};
 w.HTMLMediaElement.prototype.play=async()=>{};
 w.fetch=async()=>({ok:true,json:async()=>({})});
 const run=code=>vm.runInContext(code,ctx);
 // The page's own scan scripts, by the names the page itself lists.
 const listed=[...page.matchAll(/<script src="\/assets\/([^"?]+)/g)].map(match=>match[1]);
 assert.ok(listed.includes('owner-scan-launch.js')&&listed.includes('scanner-flow.js'));
 assert.ok(listed.indexOf('scanner-flow.js')<listed.indexOf('owner-scan-launch.js'),'the scanner loads before its launcher');
 for(const filename of ['hub-session.js','owner-portal.js','scanner-flow.js','owner-scan-launch.js'])
  run(fs.readFileSync(path.join(root,filename),'utf8').replace(/\ninitialise\(\);\s*$/,''));
 run(`state.session={access_token:'owner-token',user:{id:'seller-a'}};
      document.getElementById('owner-portal-view').classList.remove('hidden');
      document.getElementById('owner-auth-view').classList.add('hidden');`);
 w.__status=status;w.__requests=[];
 run(`apiRequest=async(path)=>{window.__requests.push(path);
   if(path==='/api/v1/recognition/status'){if(window.__status.fails)throw new Error(window.__status.fails);return window.__status;}
   return {};};`);
 return {w,run,
  nav:()=>w.document.querySelector('.owner-nav-item[data-owner-view="scan"]'),
  open:()=>w.document.getElementById('owner-mobile-open-scanner'),
  message:()=>w.document.getElementById('owner-scan-message').textContent,
  scanner:()=>w.dropRateScanner,
  camera:getUserMedia=>Object.defineProperty(w.navigator,'mediaDevices',{configurable:true,value:getUserMedia?{getUserMedia}:undefined}),
  finish:()=>{w.dropRateScanner?.destroy();w.close();}};
}
const failing=name=>async()=>{const error=new Error(name);error.name=name;throw error;};

(async()=>{
 let checks=0;
 {
  // The old panel, its form and its script are gone; nothing in the page or the launcher still names them.
  assert.equal(fs.existsSync(path.join(root,'owner-recognition.js')),false,'owner-recognition.js is removed');
  assert.ok(!page.includes('owner-recognition.js'));
  const scan=page.slice(page.indexOf('id="owner-view-scan"'),page.indexOf('id="owner-view-inventory"'));
  assert.deepEqual([...scan.matchAll(/ id="([^"]+)"/g)].map(match=>match[1]),
    ['owner-mobile-scan-heading','owner-mobile-open-scanner','owner-scan-message'],'Scan is one entry card');
  assert.equal((scan.match(/<button/g)||[]).length,1,'one way in: Open scanner');
  assert.equal((scan.match(/<form|<select|<input/g)||[]).length,0,'no second scan form');
  for(const gone of ['owner-scan-intake','owner-scan-condition','owner-scan-language','owner-scan-price','owner-scan-who','Who posts it when it sells',
    'owner-scan-add-sell','Add and sell','owner-batch-','Sell all','£50 or more','owner-scan-file','Recognise card','owner-slab-','owner-scan-mode','Step 3']){
   assert.ok(!page.includes(gone),'owner.html still has '+gone);
   assert.ok(!launcher.includes(gone),'owner-scan-launch.js still has '+gone);
  }
  // No other script still reaches for the old panel.
  for(const name of fs.readdirSync(root).filter(file=>file.endsWith('.js'))){
   const source=fs.readFileSync(path.join(root,name),'utf8');
   assert.doesNotMatch(source,/owner-scan-(intake|condition|language|price|who|add|file|run|result|video|open-camera)|owner-batch-|owner-slab-|ownerBatch[A-Z]|ownerSlab[A-Z]|ownerScanStopCamera|ownerScanSubmitIntake/,name);
  }
  // DROP_RATE posting (the INSPECTION queue nobody watches) can no longer be chosen from Scan.
  assert.ok(!/DROP_RATE/.test(launcher));
  checks++;
 }
 {
  // A computer with no camera: the scanner still opens, says so, and offers a photo inside the same flow.
  const f=fixture();f.camera(failing('NotFoundError'));
  f.nav().click();await tick();await tick();
  const scanner=f.scanner();
  assert.equal(scanner.dialog.open,true,'the one scanner opens on a computer');
  assert.match(scanner.dialog.textContent,/No camera was found on this device\. Choose a photo below to scan\./);
  const gallery=scanner.find('[data-action="gallery"]'),file=scanner.find('.dr-scan-file');
  assert.equal(gallery.disabled,false,'Choose a photo is available');
  assert.equal(file.type,'file');assert.match(file.accept,/image\/jpeg/);
  let chooser=0;file.click=()=>chooser++;
  gallery.click();
  assert.equal(chooser,1,'Choose a photo opens the file chooser');
  let uploaded=0;scanner.upload=async()=>{uploaded++;};
  file.dispatchEvent(new f.w.Event('change'));
  assert.equal(uploaded,1,'the chosen photo goes to the scanner itself, not to a second form');
  assert.equal(f.w.document.querySelectorAll('#owner-view-scan input[type="file"]').length,0);
  f.finish();checks++;
 }
 {
  // A browser with no camera support at all, and a refused permission: same scanner, same photo choice.
  for(const camera of [null,failing('NotAllowedError')]){
   const f=fixture();f.camera(camera);
   f.run("activateOwnerView('scan',false)");f.open().click();await tick();await tick();
   assert.equal(f.scanner().dialog.open,true);
   assert.equal(f.scanner().find('[data-action="gallery"]').disabled,false);
   assert.match(f.scanner().dialog.textContent,/choose a photo|Choose a photo|Upload|upload/);
   f.finish();
  }
  checks++;
 }
 {
  // A phone keeps the live camera only (no photo chooser), as before.
  const f=fixture({mobile:true});f.camera(failing('NotFoundError'));
  f.run("activateOwnerView('scan',false)");f.open().click();await tick();await tick();
  assert.equal(f.scanner().dialog.open,true);
  assert.equal(f.scanner().find('[data-action="gallery"]').disabled,true);
  f.finish();checks++;
 }
 {
  // Scanning switched off on the server: the button is disabled and says why; a failed check leaves it usable.
  const off=fixture({status:{configured:false}});
  off.run("activateOwnerView('scan',false)");await tick();await tick();
  assert.equal(off.open().disabled,true);
  assert.equal(off.message(),'Scanning is temporarily unavailable. Your collection is unaffected.');
  off.finish();
  const failed=fixture({status:{fails:'Could not reach Drop Rate.'}});
  failed.run("activateOwnerView('scan',false)");await tick();await tick();
  assert.equal(failed.open().disabled,false);
  assert.equal(failed.message(),'Could not reach Drop Rate.');
  failed.finish();
  const fine=fixture();
  fine.run("activateOwnerView('scan',false)");await tick();await tick();
  assert.equal(fine.open().disabled,false);assert.equal(fine.message(),'');
  assert.deepEqual(fine.w.__requests,['/api/v1/recognition/status'],'entering Scan asks one question');
  fine.finish();checks++;
 }
 {
  // Removing the old panel's styles must not take shared dark-theme rules with it (review of this change found
  // six shared premium-hub rules deleted because each also listed a scan-only class). Each still-used selector
  // below must sit in a premium-hub rule that sets the named property.
  const theme=fs.readFileSync(path.join(root,'premium-hub.css'),'utf8').replace(/\/\*[\s\S]*?\*\//g,'');
  const rules=[...theme.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(match=>({selector:match[1].replace(/\s+/g,' '),body:match[2]}));
  const styled=(selector,property)=>rules.some(rule=>new RegExp('(^|[\\s,(>])'+selector.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')+'(?![\\w-])').test(rule.selector)
    &&rule.selector.includes('premium-hub')&&rule.body.includes(property));
  for(const [selector,property] of [
    ['.owner-primary-action','--hub-action'],['.owner-header-action.primary','--hub-action'],['.collector-primary','--hub-action'],
    ['.owner-import-primary','--hub-action'],['.owner-item-dialog button.primary','--hub-action'],['.modal .primary-button','--hub-action'],
    ['.founder-workspace .primary-button','--hub-action'],['.business-button:not(.secondary)','--hub-action'],
    ['.owner-panel','--hub-panel'],['.inventory-panel','--hub-panel'],['.owner-channel-card','--hub-panel'],['.owner-payout-tracker','--hub-panel'],
    ['.owner-book-scanner','--hub-panel'],['.intake-methods article','--hub-panel'],
    ['.owner-panel-heading p','--hub-muted'],['.owner-section-header p','--hub-muted'],
    ['.owner-book-actions','background'],['.owner-channel-metrics > div','background'],
    ['.owner-item-art','--hub-art'],['.owner-book-cover','--hub-art'],['.owner-book-cover span','--hub-art-ink'],
    ['.owner-global-message.error','#ffb5b5'],['.business-message.is-error','#ffb5b5'],['.owner-import-message.is-success','#a1e8c3'],
  ])assert.ok(styled(selector,property),'premium-hub.css no longer styles '+selector+' ('+property+')');
  // And no rule in the three trimmed files was left with an empty list or a name from the removed panel.
  for(const name of ['premium-hub.css','owner-portal.css','owner-quick-sell.css']){
   const css=fs.readFileSync(path.join(root,name),'utf8');
   assert.doesNotMatch(css,/:is\(\s*\)|,\s*\{|\{\s*\}|,\s*,/,name+' has an empty selector or rule');
   assert.doesNotMatch(css.replace(/owner-scan-(privacy|no-camera|message)/g,''),/owner-scan-|owner-batch-|owner-slab-/,name+' still styles the removed panel');
   assert.equal((css.match(/\{/g)||[]).length,(css.match(/\}/g)||[]).length,name+' braces balance');
  }
  checks++;
 }
 console.log('Seller scan launcher: '+checks+' removal, no-camera photo, phone and unavailable scenarios passed.');
})().catch(error=>{console.error(error);process.exitCode=1;});
