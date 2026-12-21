/* 21 Dec 2026 (owner decision): a graded card with no real slab photo is DRAWN as a slab in the app, and a slab shows
   its own value. Real scripts in jsdom; the network is a fake.
   A. slab-frame.js alone: what it draws, and that it never throws or invents a grade.
   B. The collection and item picture (owner-inventory.js): drawn only when the server says so; a real photo wins.
   C. A raw card's page: "See it graded" is a view only.
   D. The scanner: a slab's sheet and tile are drawn and priced from GET /grading-certificates/slab-view; switched off
      (the route fails) nothing changes. */
const {JSDOM}=require('jsdom'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const base=path.join(__dirname,'../../backend/app/static'),read=name=>fs.readFileSync(path.join(base,name),'utf8');
const tick=()=>new Promise(r=>setImmediate(r));
async function settle(){for(let i=0;i<20;i++)await tick();await new Promise(r=>setTimeout(r,5));for(let i=0;i<20;i++)await tick();}
const frameSource=read('slab-frame.js');
let checks=0;

// ---- A. the drawing itself -------------------------------------------------------------------
{
 const dom=new JSDOM('<body></body>',{runScripts:'outside-only'}),w=dom.window,d=w.document;w.eval(frameSource);
 const frame=w.DropRateSlabFrame;
 const img=d.createElement('img'),box=frame.frame(img,{grader:'psa',grade:' 10 ',name:'Charizard V'});
 assert.equal(box.className,'dr-slab-frame');assert.equal(box.dataset.grader,'PSA');assert.equal(box.dataset.grade,'10');
 assert.equal(box.querySelector('.dr-slab-grader').textContent,'PSA');assert.equal(box.querySelector('.dr-slab-grade').textContent,'10');
 assert.equal(box.querySelector('.dr-slab-name').textContent,'Charizard V');
 assert.equal(box.querySelector('.dr-slab-note').textContent,'Illustration','every drawn slab says it is an illustration');
 assert.match(box.title,/illustration, not a photo of this slab/);
 assert.equal(box.querySelector('.dr-slab-window').firstChild,img,'the picture given is the picture shown');
 assert.equal(box.querySelectorAll('img').length,1,'no picture is added: no logo, no generated image');
 assert.equal(box.querySelector('[style]'),null,'page furniture from the stylesheet only (style-src self)');
 assert.equal(frame.frame(d.createElement('img'),{grader:'BGS',grade:'10 black label'}).dataset.longGrade,'true');
 // Nothing to draw: no grader, no grade, markup in either, or nothing to frame. The picture is left as it was.
 for(const info of [null,{},{grader:'PSA'},{grade:'10'},{grader:'<b>',grade:'10'},{grader:'PSA',grade:'<10>'},{grader:'PSA',grade:''}]){
  const same=d.createElement('img');assert.equal(frame.frame(same,info),same,JSON.stringify(info));
  const host=d.createElement('div');host.append(d.createElement('img'));
  assert.equal(frame.dress(host,info),false);assert.equal(host.children.length,1);assert.equal(host.className,'');
 }
 assert.equal(frame.frame(null,{grader:'PSA',grade:'10'}),null);assert.equal(frame.dress(null,{grader:'PSA',grade:'10'}),false);
 // dress keeps the host and its contents; undress restores them exactly; dressing twice never nests.
 const host=d.createElement('div');host.className='owner-card-thumb';const placeholder=d.createElement('span'),art=d.createElement('img');
 host.append(placeholder,art);
 assert.equal(frame.dress(host,{grader:'PSA',grade:'9',name:'X'}),true);
 assert.ok(host.classList.contains('owner-card-thumb')&&host.classList.contains('dr-slab-host'));
 assert.equal(host.dataset.slabIllustration,'PSA 9');assert.equal(art.closest('.dr-slab-window')!==null,true);
 assert.equal(frame.dress(host,{grader:'CGC',grade:'10',name:'X'}),true);
 assert.equal(host.querySelectorAll('.dr-slab-frame').length,1);assert.equal(host.dataset.slabIllustration,'CGC 10');
 assert.equal(frame.undress(host),true);
 assert.deepEqual([...host.children],[placeholder,art]);assert.equal(host.className,'owner-card-thumb');
 assert.equal(host.dataset.slabIllustration,undefined);assert.equal(frame.undress(host),false);
 // Grade choices: only what the server offered, Raw first; a view only.
 const money=m=>'£'+(m/100).toFixed(2),picked=[];
 const choices=[{key:'RAW',label:'Raw',value_minor:400},{key:'PSA 10',label:'PSA 10',grading_company:'PSA',grade:'10',value_minor:46500},
  {key:'PSA 9',label:'PSA 9',grading_company:'PSA',grade:'9',value_minor:null,reason:'fewer than three sellers'}];
 for(const bad of [null,{},{grade_choices:{view_only:false,choices}},{grade_choices:{view_only:true,choices:choices.slice(1)}},
  {grade_choices:{view_only:true,choices:[choices[0]]}},{grade_choices:{view_only:true,choices:'x'}}])
  assert.equal(frame.choices(bad,{money}),null,JSON.stringify(bad));
 const panel=frame.choices({grade_choices:{view_only:true,illustration:true,choices}},{money,pick:c=>picked.push(c.key)});
 const buttons=[...panel.querySelectorAll('button')];
 assert.deepEqual(buttons.map(b=>b.textContent),['Raw£4.00','PSA 10£465.00','PSA 9No slab price yet']);
 assert.deepEqual(buttons.map(b=>b.getAttribute('aria-pressed')),['true','false','false']);
 assert.equal(buttons[2].title,'fewer than three sellers');assert.ok(buttons.every(b=>b.type==='button'));
 buttons[1].click();
 assert.deepEqual(buttons.map(b=>b.getAttribute('aria-pressed')),['false','true','false']);
 assert.match(panel.querySelector('[role="status"]').textContent,/^Shown as PSA 10: £465\.00\. A view only: this copy is still recorded as ungraded\.$/);
 buttons[2].click();assert.match(panel.textContent,/Shown as PSA 9: no slab price yet\./);
 buttons[0].click();assert.equal(panel.querySelector('[role="status"]').textContent,'');
 assert.deepEqual(picked,['PSA 10','PSA 9','RAW']);
 // Owner decision 19 Dec 2026: a price is the figure only, no source named.
 assert.doesNotMatch(panel.textContent,/eBay|Cardmarket|asking|sellers/i);
 w.close();checks++;
}

// ---- B and C. collection picture and item page --------------------------------------------------
const id='d715b0e9-b3c4-451b-a909-5fa233f8a0e5',artPath=`/api/v1/owner/inventory/${id}/reference-image?slab_illustration=1`;
const card={id,catalogue_id:'catalogue',inventory_code:'INV-SLAB',version:3,status:'DRAFT',sale_intent:'KEEP',product_type:'CARD',
 game:'Pokemon',language:'English',name:'Charizard V',set_name:'Darkness Ablaze',card_number:'019/189',variant:'Holofoil',quantity:1};
const slab={...card,grading_company:'PSA',grade:'10',certificate_number:'62398872',
 slab_illustration:{grading_company:'PSA',grade:'10',art_path:artPath,note:'Illustration · not a photo of this slab',use:'APP_DISPLAY_ONLY_NOT_LISTING_MEDIA'}};
function hub({withFrame=true}={}){
 const dom=new JSDOM(read('owner.html').replace(/<script[^>]*><\/script>/g,''),{url:'https://example.test/owner',runScripts:'outside-only',pretendToBeVisual:true});
 const w=dom.window,run=s=>vm.runInContext(s,dom.getInternalVMContext()),calls=[],fetched=[];
 w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};w.HTMLDialogElement.prototype.close=function(){this.open=false;};
 w.scrollTo=()=>{};w.URL.createObjectURL=()=>'blob:art';w.URL.revokeObjectURL=()=>{};
 let answer=()=>({ok:true,status:200,headers:{get:()=>null},blob:async()=>({type:'image/webp',size:1000})});
 w.fetch=async(url,options)=>{fetched.push({url,options});return answer(url);};
 for(const name of ['hub-session.js','reference-value-display.js','inventory-groups.js'])run(read(name));
 if(withFrame)run(frameSource);
 run(read('owner-inventory.js'));run(read('owner-portal.js').replace(/\ninitialise\(\);\s*$/,''));
 run(`state.session={access_token:'secret-session',user:{id:'seller-a'}};loadOwnerOverview=loadOwnerChannels=loadOwnerInsights=loadOwnerInventory=async()=>{};`);
 let current=slab;
 w.testRequest=async(url,options={})=>{calls.push({url,...options});return {item:current,copies:[current]};};run('apiRequest=window.testRequest');
 return {w,calls,fetched,setAnswer:f=>{answer=f;},setItem:x=>{current=x;},open:()=>w.DropRateInventory.open(current),finish:()=>w.close()};
}
(async()=>{
 // Drawn: the card's own picture from our owner route, with the session; inside a drawn case; never the slab-photo route.
 {
  const f=hub(),picture=f.w.DropRateInventory.image(slab,'owner-card-thumb');
  f.w.document.body.append(picture);await settle();
  assert.deepEqual(f.fetched.map(c=>c.url),[artPath]);
  assert.equal(f.fetched[0].options.headers.Authorization,'Bearer secret-session');
  assert.ok(picture.classList.contains('owner-card-thumb')&&picture.classList.contains('dr-slab-host'));
  const frame=picture.querySelector('.dr-slab-frame'),img=picture.querySelector('img');
  assert.equal(frame.dataset.grader+' '+frame.dataset.grade,'PSA 10');assert.equal(img.closest('.dr-slab-window')!==null,true);
  assert.equal(img.getAttribute('src'),'blob:art');
  assert.match(img.alt,/^Charizard V drawn as a PSA 10 slab · illustration, not a photo of this slab$/);
  assert.match(picture.textContent,/Illustration/);
  f.finish();checks++;
 }
 // The grader's own photo comes first (owner, 21 Dec: "we should always have a PSA slab unless PSA don't have a
 // picture"): asked through our route; when it loads nothing is drawn; when the grader has none the drawing shows.
 {
  const graderPath='/api/v1/grading-certificates/official-picture?provider=PSA&certificate=62398872&side=FRONT';
  const withGrader={...slab,slab_grader_picture_path:graderPath};
  const f=hub(),picture=f.w.DropRateInventory.image(withGrader,'owner-card-thumb');
  f.w.document.body.append(picture);await settle();
  assert.deepEqual(f.fetched.map(c=>c.url),[graderPath]);assert.equal(f.fetched[0].options.cache,'default');
  assert.equal(picture.querySelector('.dr-slab-frame'),null,"a real photo is never put in a drawn case");
  assert.equal(picture.dataset.graderPicture,'PSA');assert.equal(picture.querySelector('img').alt,"Charizard V · PSA's photo of this slab");
  f.finish();
  const g=hub();g.setAnswer(url=>url===graderPath?{ok:false,status:404}:{ok:true,status:200,headers:{get:()=>null},blob:async()=>({type:'image/webp',size:1000})});
  const fallback=g.w.DropRateInventory.image(withGrader,'owner-card-thumb');g.w.document.body.append(fallback);await settle();
  assert.deepEqual(g.fetched.map(c=>c.url),[graderPath,artPath]);
  assert.ok(fallback.querySelector('.dr-slab-frame img'));assert.equal(fallback.dataset.graderPicture,undefined);
  g.finish();
  // Only our own route, only for this slab's grader; anything else is ignored.
  for(const bad of ['https://evil.test/a.png','/api/v1/grading-certificates/official-picture?provider=ACE&certificate=62398872&side=FRONT',
    graderPath+'&x=1','/api/v1/grading-certificates/official-picture?provider=BGS&certificate=62398872&side=FRONT']){
   const h=hub(),p=h.w.DropRateInventory.image({...slab,slab_grader_picture_path:bad},'owner-card-thumb');h.w.document.body.append(p);await settle();
   assert.deepEqual(h.fetched.map(c=>c.url),[artPath],bad);h.finish();
  }
  // The slab's page: the caption follows what is actually shown, and the grader's photo is not shown twice.
  const i=hub();i.setItem(withGrader);await i.open();await settle();
  const figure=i.w.document.querySelector('.owner-item-hero figure');
  assert.equal(figure.querySelector('figcaption').textContent,"PSA's photo of this slab, from its certificate record");
  assert.equal(figure.querySelector('.dr-slab-frame'),null);assert.equal(i.w.document.querySelector('.owner-grader-picture'),null);
  assert.equal(i.fetched.filter(c=>c.url===graderPath).length,1);
  i.finish();checks++;
 }
 // No usable card picture (none sent, a path for another copy, or the route fails): still the drawn case, saying so.
 for(const [change,answer,asked] of [[{art_path:null},null,0],[{art_path:artPath.replace(id,'00000000-0000-4000-8000-000000000000')},null,0],
   [{},()=>({ok:false,status:404}),1],[{},()=>({ok:true,status:200,headers:{get:()=>null},blob:async()=>({type:'text/html',size:10})}),1]]){
  const f=hub();if(answer)f.setAnswer(answer);
  const picture=f.w.DropRateInventory.image({...slab,slab_illustration:{...slab.slab_illustration,...change}},'owner-card-thumb');
  f.w.document.body.append(picture);await settle();
  assert.equal(f.fetched.length,asked);assert.ok(f.fetched.every(c=>c.url===artPath),'only our own path for this exact copy');
  assert.equal(picture.querySelector('img'),null);assert.ok(picture.querySelector('.dr-slab-frame'));
  assert.match(picture.textContent,/No card picture/);assert.doesNotMatch(picture.textContent,/Slab photo required/);
  f.finish();checks++;
 }
 // A real photo of the slab always wins; nothing is drawn over it even if a stale payload carries the drawing.
 {
  const f=hub(),picture=f.w.DropRateInventory.image({...slab,card_image_scope:'INVENTORY_ITEM',card_image_capture_context:'GRADED_SLAB',
   card_image_rights_tier:'FIRST_PARTY_CAPTURE',card_image_source_type:'FOUNDER_UPLOAD',image_url:'https://cdn.shopify.com/my-slab.png'},'owner-card-thumb');
  f.w.document.body.append(picture);await settle();
  assert.equal(picture.querySelector('.dr-slab-frame'),null);assert.equal(picture.querySelector('img').src,'https://cdn.shopify.com/my-slab.png');
  assert.equal(f.fetched.length,0);f.finish();checks++;
 }
 // Not drawn: the server sent no drawing (switch off), the grader or grade is missing, a raw card, or the script is absent.
 for(const [item,options] of [[{...slab,slab_illustration:undefined},{}],[{...slab,slab_illustration:{...slab.slab_illustration,grade:''}},{}],
   [slab,{withFrame:false}]]){
  const f=hub(options);f.setAnswer(()=>({ok:false,status:404}));
  const picture=f.w.DropRateInventory.image(item,'owner-card-thumb');f.w.document.body.append(picture);await settle();
  assert.deepEqual(f.fetched.map(c=>c.url),[`/api/v1/inventory/${id}/image`],'exactly what the screen asked for before');
  assert.equal(picture.querySelector('.dr-slab-frame'),null);assert.match(picture.textContent,/Slab photo required/);
  f.finish();checks++;
 }
 {
  const f=hub(),picture=f.w.DropRateInventory.image({...card,slab_illustration:slab.slab_illustration},'owner-card-thumb');
  f.w.document.body.append(picture);await settle();
  assert.equal(picture.querySelector('.dr-slab-frame'),null,'a raw card is never drawn as a slab by the collection');
  f.finish();checks++;
 }
 // The slab's own page: drawn, and the caption says what it is and that selling needs a real photo.
 {
  const f=hub();await f.open();await settle();
  const figure=f.w.document.querySelector('.owner-item-hero figure');
  assert.ok(figure.querySelector('.owner-item-art .dr-slab-frame'));
  assert.equal(figure.querySelector('figcaption').textContent,'Illustration of this PSA 10 slab · not a photo. Add your own slab photo before selling.');
  assert.equal(f.w.document.querySelector('.dr-grade-choices'),null,'a slab is not offered other grades');
  f.finish();checks++;
 }
 // C. A raw card's page: choose PSA 10 and it is shown as one; Raw puts it back. Nothing is saved.
 {
  const f=hub(),raw={...card,condition:'Near Mint',market_value_minor:400,reference_image_path:`/api/v1/owner/inventory/${id}/reference-image`,
   grade_choices:{view_only:true,illustration:true,choices:[{key:'RAW',label:'Raw',status:'VALUE',value_minor:400},
    {key:'PSA 10',label:'PSA 10',grading_company:'PSA',grade:'10',status:'VALUE',value_minor:46500,seller_count:6},
    {key:'CGC 10',label:'CGC 10',grading_company:'CGC',grade:'10',status:'NO_LISTINGS',value_minor:null,seller_count:0,reason:'No slab price yet'}]}};
  f.setItem(raw);await f.open();await settle();
  const d=f.w.document,figure=d.querySelector('.owner-item-hero figure'),own=figure.querySelector('figcaption').textContent;
  const panel=d.querySelector('.dr-grade-choices');assert.ok(panel);assert.equal(figure.querySelector('.dr-slab-frame'),null);
  const before=d.querySelector('.owner-item-content').textContent.replace(panel.textContent,'');
  panel.querySelector('[data-grade-choice="PSA 10"]').click();
  const frame=figure.querySelector('.owner-item-art > .dr-slab-frame');
  assert.equal(frame.dataset.grader+' '+frame.dataset.grade,'PSA 10');assert.ok(frame.querySelector('img'),'the card picture moved into the case');
  assert.equal(figure.querySelector('figcaption').textContent,'Shown as PSA 10 · illustration, not a photo of your card');
  assert.match(panel.textContent,/Shown as PSA 10: £465\.00\. A view only: this copy is still recorded as ungraded\./);
  panel.querySelector('[data-grade-choice="CGC 10"]').click();
  assert.equal(figure.querySelector('.dr-slab-frame').dataset.grader,'CGC');assert.equal(figure.querySelectorAll('.dr-slab-frame').length,1);
  panel.querySelector('[data-grade-choice="RAW"]').click();
  assert.equal(figure.querySelector('.dr-slab-frame'),null);assert.equal(figure.querySelector('figcaption').textContent,own);
  assert.ok(figure.querySelector('.owner-item-art > img'));
  assert.equal(d.querySelector('.owner-item-content').textContent.replace(panel.textContent,''),before,"the copy's own value and details never changed");
  assert.ok(f.calls.every(c=>!c.method||c.method==='GET'),'looking at a grade saves nothing');
  // With the picture switch off the value is still shown, without a drawing.
  f.finish();
  const g=hub();g.setItem({...raw,grade_choices:{...raw.grade_choices,illustration:false}});await g.open();await settle();
  g.w.document.querySelector('[data-grade-choice="PSA 10"]').click();
  assert.equal(g.w.document.querySelector('.owner-item-hero .dr-slab-frame'),null);
  assert.match(g.w.document.querySelector('.dr-grade-choices').textContent,/Shown as PSA 10: £465\.00/);
  g.finish();checks++;
 }

 // ---- D. the scanner -------------------------------------------------------------------------
 const scannerSource=read('scanner-flow.js'),priceSource=read('reference-value-display.js');
 const CARD='11111111-1111-4111-8111-111111111111';
 const SLAB={recognition_run_id:'slab-run-1',normalized_provider:'PSA',normalized_certificate:'12345678',normalized_grade:'10',conflicts:[],
  observation:{grader:'PSA',certificate_number:'12345678',grade:'10',card_name:'Eevee',card_number:'078',set_name:'SV5a',language:'Japanese'},
  catalogue_label:{card_name:'Eevee',card_number:'078',set_name:'SV5a',language:'Japanese'},catalogue_search_seed:'078'};
 const ROW={key:'c:'+CARD,catalogue_id:CARD,product_type:'CARD',game:'Pokemon',name:'Eevee',set_name:'SV5a',card_number:'078/066',
  variant:'Holofoil',language:'Japanese',system_code:'POKEMON_TCG',source_kind:'CATALOGUE',market_value_minor:250};
 async function slabSheet(view,{withFrame=true,on=true}={}){
  const dom=new JSDOM('<button id="launch">Scan</button>',{url:'https://example.test',runScripts:'outside-only',pretendToBeVisual:true}),w=dom.window;
  w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};w.HTMLDialogElement.prototype.close=function(){this.open=false;};
  w.HTMLMediaElement.prototype.play=async()=>{};w.URL.createObjectURL=()=>'blob:preview';w.URL.revokeObjectURL=()=>{};w.fetch=async()=>({ok:false});
  w.eval(priceSource);if(withFrame)w.eval(frameSource);w.eval(scannerSource);
  const calls=[];
  const scanner=new w.DropRateScanner.Scanner({role:'seller',session:()=>({access_token:'t',user:{id:'account-a'}}),
   scanSettings:async()=>({scan_settings:on===null?{}:{slab_view:on}}),
   request:async(url,options={})=>{calls.push({url,...options});
    if(url.endsWith('/grading-certificates/scan'))return SLAB;
    if(url.includes('/slab-suggestions?'))return {items:[ROW]};
    if(url.includes('/grading-certificates/slab-view?'))return view();
    return {};},afterSave:async()=>{},viewInventory:()=>{}});
  scanner.setMode('GRADED');await scanner.recognise('data:image/jpeg;base64,AA==');await settle();
  scanner.openDetails(scanner.items[0]);await settle();
  return {w,scanner,calls,views:()=>calls.filter(c=>c.url.includes('/slab-view?')),sheet:()=>scanner.details,finish:()=>{scanner.destroy();w.close();}};
 }
 // Switched on: one read for this exact card, grader and grade; the sheet and tile are drawn and priced.
 {
  const f=await slabSheet(async()=>({illustration:true,value:{status:'VALUE',value_minor:46500,seller_count:6}}));
  assert.equal(f.views().length,1,'asked once, however often the screen redraws');
  const url=new URL('https://example.test'+f.views()[0].url);
  assert.deepEqual([url.searchParams.get('catalogue_id'),url.searchParams.get('grading_company'),url.searchParams.get('grade')],[CARD,'PSA','10']);
  assert.ok(!f.views()[0].method||f.views()[0].method==='GET');
  const art=f.sheet().querySelector('[data-slab-art="true"]');
  assert.equal(art.querySelector('.dr-slab-frame').dataset.grade,'10');
  assert.equal(art.closest('figure').querySelector('figcaption').textContent,'Illustration · not a photo of your slab');
  assert.equal(f.sheet().querySelector('.dr-scan-result-value').textContent,'£465.00',"the slab's own value, never the raw card's £2.50");
  const yours=[...f.sheet().querySelectorAll('.dr-scan-photo-pair figure')][0];
  assert.equal(yours.querySelector('.dr-slab-frame'),null,'the photo you took is never drawn over');
  f.scanner.closeDetails();f.scanner.setView?.('review');await settle();
  f.scanner.renderDetails?.();f.scanner.render();await settle();
  assert.equal(f.views().length,1);
  f.finish();checks++;
 }
 // No slab price: the picture is still drawn and the sheet says there is no value for this grade.
 {
  const f=await slabSheet(async()=>({illustration:true,value:{status:'FEW_LISTINGS',value_minor:null,seller_count:2}}));
  assert.ok(f.sheet().querySelector('[data-slab-art="true"] .dr-slab-frame'));
  assert.equal(f.sheet().querySelector('.dr-scan-result-value').textContent,'No value yet for this grade');
  f.finish();checks++;
 }
 // Value only (picture switch off), malformed value, and the route failing (both switches off): nothing is drawn.
 for(const [view,options,value] of [[async()=>({illustration:false,value:{status:'VALUE',value_minor:46500}}),{},'£465.00'],
   [async()=>({illustration:'yes',value:{status:'VALUE',value_minor:'46500'}}),{},'No value yet for this grade'],
   [async()=>{throw new Error('Not found');},{},'No value yet for this grade'],
   [async()=>({illustration:true,value:null}),{withFrame:false},'No value yet for this grade']]){
  const f=await slabSheet(view,options);
  assert.equal(f.sheet().querySelector('.dr-slab-frame'),null);
  assert.equal(f.sheet().querySelector('.dr-scan-result-value').textContent,value);
  assert.match(f.sheet().querySelector('.dr-scan-photo-pair').textContent,/Card art · not slab photo/);
  assert.equal(f.views().length,1,'a refused read is not asked again');
  f.finish();checks++;
 }
 // Switched off on the server (or an older server that says nothing): the scanner asks nothing and draws nothing.
 for(const on of [false,null,'true']){
  const f=await slabSheet(async()=>({illustration:true,value:{status:'VALUE',value_minor:46500}}),{on});
  assert.equal(f.views().length,0,'nothing is asked while the slab view is off');
  assert.equal(f.sheet().querySelector('.dr-slab-frame'),null);
  assert.equal(f.sheet().querySelector('.dr-scan-result-value').textContent,'No value yet for this grade');
  f.finish();checks++;
 }
 console.log(`slab-frame: ${checks} checks passed`);
})().catch(error=>{console.error(error);process.exit(1);});
