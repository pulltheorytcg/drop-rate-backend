// The stored "price shown" that orders highest value first (backend/app/catalogue_shown_prices.py,
// shown_figure) must be the figure the browse tile shows. Both read the same rows:
// tests/fixtures/catalogue_shown_price_cases.json (tests/test_catalogue_shown_prices.py checks the
// Python side against the same expectations).
const {JSDOM}=require('jsdom');
const fs=require('node:fs');
const path=require('node:path');
const assert=require('node:assert/strict');
const read=name=>fs.readFileSync(path.join(__dirname,'../../backend/app/static/'+name),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const fixture=JSON.parse(fs.readFileSync(path.join(__dirname,'../fixtures/catalogue_shown_price_cases.json'),'utf8'));
const resolve=value=>Array.isArray(value)?value.map(resolve):value&&typeof value==='object'
  ?('$hours_ago' in value?new Date(Date.now()-value.$hours_ago*3600000).toISOString()
    :Object.fromEntries(Object.entries(value).map(([k,v])=>[k,resolve(v)]))):value;
const firstAmount=text=>{const m=/£([0-9,]+\.[0-9]{2})/.exec(text);return m?Math.round(Number(m[1].replace(/,/g,''))*100):null;};
(async()=>{
 const cases=fixture.cases.filter(c=>!c.python_only);
 const items=cases.map((c,i)=>({key:'r:'+String(i).padStart(32,'0'),name:'Card '+i,game:'Pokemon',system_code:'POKEMON_TCG',
   set_name:'Set',set_id:'S',language:'English',card_number:String(i),owned_quantity:0,...resolve(c.row)}));
 const dom=new JSDOM('',{runScripts:'outside-only',url:'https://example.test',pretendToBeVisual:true});const w=dom.window;
 w.HTMLDialogElement.prototype.showModal=function(){this.open=true;};w.HTMLDialogElement.prototype.close=function(){this.open=false;};
 w.eval(read('reference-value-display.js'));w.eval(read('catalogue-title-art.js'));w.eval(read('catalogue-browser.js'));
 const games=[{game:'Pokemon',system_code:'POKEMON_TCG',languages:['English']}];
 const client={owner:'account-a',active:()=>true,request:async(url)=>{
  if(url.includes('/catalogue-browser/saved'))return {keys:[]};
  if(url.endsWith('/games'))return {items:games};
  if(url.includes('/products?'))return {items,has_more:false,sort:'value_desc'};
  return {};}};
 const browser=new w.DropRateCatalogue.Browser({client,navigate:()=>{},scan:()=>{},graded:()=>{},afterSave:async()=>{}});
 await browser.open();browser.pickGame(games[0]);await tick();await tick();
 let checked=0;
 cases.forEach((c,i)=>{
  const tile=browser.find('[data-price-key="'+items[i].key+'"]');
  assert.ok(tile,c.name+': tile rendered');
  assert.equal(firstAmount(tile.textContent),c.expected,c.name+': tile shows '+tile.textContent);
  checked++;
 });
 browser.destroy();w.close();
 console.log('Catalogue shown price parity: '+checked+' rows match.');
})().catch(error=>{console.error(error);process.exitCode=1;});
