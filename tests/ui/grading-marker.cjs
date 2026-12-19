// The worth-grading marker shows what the backend decided; it decides nothing itself.
const {JSDOM}=require('jsdom'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const base=path.resolve(__dirname,'../../backend/app/static');
const dom=new JSDOM('<!doctype html><body></body>',{runScripts:'outside-only'});
vm.runInContext(fs.readFileSync(path.join(base,'grading-marker.js'),'utf8'),dom.getInternalVMContext());
const grading=dom.window.DropRateGrading,money=minor=>(minor<0?'-£':'£')+(Math.abs(minor)/100).toFixed(2);
const grade=(key,asking,sellers,extra={})=>({key,asking_minor:asking,seller_count:sellers,thin:sellers<5,
 expected_sale_minor:asking==null?null:Math.round(asking*.85),net_minor:asking==null?null:30587,gain_minor:asking==null?null:30187,
 listings:asking==null?[]:[{item_id:'1',title:'Pikachu 58/102 PSA 10',url:'https://www.ebay.co.uk/itm/1',delivered_minor:asking}],...extra});
const check={band:'WORTH_GRADING',label:'Worth grading',basis_label:'UK asking prices for graded copies, not sold prices',
 reason:'A PSA 10 clears the raw value, grading cost and fees with margin, and a PSA 9 does not lose money.',
 raw_value_minor:400,raw_value_source:'Estimate · Cardmarket EU guide',thin:false,stale:false,checked_at:'2026-11-29T10:00:00Z',
 assumptions:{grading_cost_minor:3800,selling_fee_bps:1300,asking_discount_bps:1500,min_profit_minor:4000},check_printing:null,
 grades:[grade('PSA 10',46500,6),grade('PSA 9',7000,2,{gain_minor:-120}),grade('BGS 10',null,0),grade('BGS 10 BLACK LABEL',null,0),
  grade('CGC 10',30000,1,{listings:[{item_id:'2',title:'bad link',url:'javascript:alert(1)',delivered_minor:30000}]})]};
let checks=0;
{
 const pill=grading.marker(check);
 assert.equal(pill.textContent,'Worth grading');assert.equal(pill.dataset.band,'WORTH_GRADING');
 assert.ok(pill.classList.contains('is-worth'));assert.match(pill.title,/not sold prices/);
 const thin=grading.marker({...check,band:'ONLY_IF_FLAWLESS',label:'Grade only if flawless',thin:true,check_printing:true});
 assert.equal(thin.textContent,'Grade only if flawless · thin evidence · check the printing');
 assert.ok(thin.classList.contains('is-borderline'));
 for(const band of ['NOT_WORTH_IT','NO_GRADED_LISTINGS','NOT_CHECKED','OUT_OF_DATE','PRINTING_UNSUPPORTED','RAW_VALUE_UNKNOWN'])
  assert.equal(grading.marker({...check,band}),null,band+' adds no marker to a list row');
 assert.equal(grading.marker(null),null);assert.equal(grading.marker(undefined),null);checks++;
}
{
 const panel=grading.panel(check,money),text=panel.textContent;
 assert.equal(panel.dataset.band,'WORTH_GRADING');
 assert.match(text,/Worth grading\?/);assert.match(text,/PSA 10£465\.006 sellers£395\.25£305\.87£301\.87/);
 assert.match(text,/2 sellers · thin/);assert.match(text,/BGS 10No listings found/);
 assert.match(text,/Based on UK asking prices for graded copies, not sold prices\./);
 // Owner decision 19 Dec 2026: the raw value is the figure only; no words name a price source.
 assert.match(text,/Raw value £4\.00 · grading/);assert.match(text,/Listings used/);
 assert.doesNotMatch(text.replace(/delivered · [^£]*/g,''),/Cardmarket|eBay|Estimate/);
 assert.match(text,/grading £38\.00 · selling fees 13% · asking prices reduced by 15%/);
 assert.match(text,/minimum profit £40\.00/);assert.match(text,/Nothing is taken off sale automatically\./);
 assert.ok(panel.querySelector('td.is-loss'),'a losing grade is marked');
 const links=[...panel.querySelectorAll('a')];
 assert.equal(links.length,2,'only real eBay item links become links');
 assert.ok(links.every(link=>/^https:\/\/www\.ebay\.co\.uk\/itm\/\d+$/.test(link.href)&&link.rel==='noopener noreferrer'));
 assert.equal(panel.querySelectorAll('script,img,iframe').length,0);checks++;
}
{
 const warned=grading.panel({...check,check_printing:{label:'Check the printing',reason:'Look-alike versions can sell for very different prices.'}},money);
 assert.match(warned.querySelector('.owner-grading-printing').textContent,/^Check the printing: Look-alike versions/);
 const stale=grading.panel({...check,band:'OUT_OF_DATE',label:'Grading check out of date',stale:true},money);
 assert.match(stale.textContent,/out of date/);assert.ok(stale.querySelector('.owner-grading-band.is-neutral'));
 const empty=grading.panel({band:'NOT_CHECKED',label:'Grading not checked yet',reason:'Graded copies of this card have not been checked yet.',grades:[],assumptions:check.assumptions},money);
 assert.equal(empty.querySelector('table'),null);assert.match(empty.textContent,/Grading not checked yet/);
 assert.equal(grading.panel(null,money),null);checks++;
}
{
 // Titles are text, never markup.
 const hostile=grading.panel({...check,grades:[grade('PSA 10',46500,6,{listings:[{item_id:'9',title:'<img src=x onerror=alert(1)>',url:'https://www.ebay.co.uk/itm/9',delivered_minor:46500}]})]},money);
 assert.equal(hostile.querySelectorAll('img').length,0);assert.match(hostile.textContent,/<img src=x/);checks++;
}
dom.window.close();
console.log(`grading-marker: ${checks} checks passed`);
