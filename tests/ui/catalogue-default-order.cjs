// Owner decision 19 Dec 2026: browsing a game shows the highest value first.
// The page sends no order until the person picks one; the server answers with
// the order it applied, and the page shows that as the current order.
const {JSDOM}=require('jsdom');
const fs=require('node:fs');
const path=require('node:path');
const assert=require('node:assert/strict');
const read=name=>fs.readFileSync(path.join(__dirname,'../../backend/app/static/'+name),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const card={key:'x:'+'a'.repeat(64),name:'Black Lotus',game:'Magic: The Gathering',system_code:'MAGIC_THE_GATHERING',set_name:'Alpha',set_id:'LEA',language:'English',product_type:'CARD',card_number:'232',owned_quantity:0,market_value_minor:2824665,metadata_only:true};
const games=[{game:'Magic: The Gathering',system_code:'MAGIC_THE_GATHERING',languages:['English']}];
function fixture(handler){
 const dom=new JSDOM('',{runScripts:'outside-only',url:'https://example.test',pretendToBeVisual:true});const w=dom.window;
 w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};w.HTMLDialogElement.prototype.close=function(){this.open=false;};
 w.eval(read('reference-value-display.js'));w.eval(read('catalogue-title-art.js'));w.eval(read('catalogue-browser.js'));
 const calls=[];
 const client={owner:'account-a',active:()=>true,request:async(url,options={})=>{
  if(url.includes('/catalogue-browser/saved'))return {keys:[]};
  calls.push({url,...options});return url.endsWith('/games')?{items:games}:handler(url);}};
 const browser=new w.DropRateCatalogue.Browser({client,navigate:()=>{},scan:()=>{},graded:()=>{},afterSave:async()=>{}});
 const products=()=>calls.filter(call=>call.url.includes('/products?')).map(call=>new URL(call.url,'https://example.test').searchParams);
 return {browser,w,calls,products,finish:()=>{browser.destroy();w.close();}};
}
(async()=>{
 let checks=0;
 for(const applied of ['value_desc','newest']){
  // Switch on (value_desc) and switch off (newest): the page follows the server.
  const f=fixture(async()=>({items:[card],has_more:false,sort:applied}));
  await f.browser.open();f.browser.pickGame(games[0]);await tick();
  assert.ok(f.products().length>0);
  assert.equal(f.products().at(-1).has('sort'),false,'No order is sent until the person chooses one');
  const filters=f.browser.find('[data-action="filters-visible"]');
  const label={value_desc:/current order Value: high to low/,newest:/current order Newest first/}[applied];
  assert.match(filters.getAttribute('aria-label'),label);
  filters.click();
  const control=f.browser.sheet.querySelector('[data-filter="sort"]');
  assert.equal(control.value,applied,'The sort control shows the order in use');
  // Showing results without touching the control still sends no order.
  [...f.browser.sheet.querySelectorAll('button')].find(b=>b.textContent==='Show results').click();await tick();
  assert.equal(f.products().at(-1).has('sort'),false);
  // Every other order stays available, and a chosen one is sent as before.
  for(const order of ['newest','name','name_desc','oldest','number','value_asc','value_desc']){
   filters.click();const select=f.browser.sheet.querySelector('[data-filter="sort"]');
   assert.ok([...select.options].some(option=>option.value===order),order+' stays available');
   select.value=order;select.dispatchEvent(new f.w.Event('change'));
   [...f.browser.sheet.querySelectorAll('button')].find(b=>b.textContent==='Show results').click();await tick();
   assert.equal(f.products().at(-1).get('sort'),order);
  }
  f.finish();checks++;
 }
 {
  // An older server that names no order: the page keeps saying newest first.
  const f=fixture(async()=>({items:[card],has_more:false}));
  await f.browser.open();f.browser.pickGame(games[0]);await tick();
  assert.match(f.browser.find('[data-action="filters-visible"]').getAttribute('aria-label'),/current order Newest first/);
  f.finish();checks++;
 }
 console.log('Catalogue default order: '+checks+' scenarios passed.');
})().catch(error=>{console.error(error);process.exitCode=1;});
