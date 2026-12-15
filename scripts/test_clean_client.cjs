/* Quantity editing and lost-response recovery must preserve the exact cleaning batch. */
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const nodes=new Map(),handlers=new Map(),calls=[],delays=[];
function node(id){if(!nodes.has(id))nodes.set(id,{textContent:'',value:'',disabled:false,open:false,addEventListener(type,fn){handlers.set(`${id}:${type}`,fn);},showModal(){this.open=true;},close(){this.open=false;},blur(){}});return nodes.get(id);}
node('cleanInitialJob').textContent='null';
const count=node('quantity'),checkbox=node('select');count.value='1';count.max='3';checkbox.checked=true;
const card={dataset:{id:'card',refund:'80',name:'test',rarity:'Common'},querySelector(selector){return selector==='.clean-count'?count:checkbox;}};
const extraCount=node('extraQuantity'),extraCheckbox=node('extraSelect');extraCount.value='20';extraCount.max='20';extraCheckbox.checked=false;
const extraCard={dataset:{id:'other',refund:'80',name:'other',rarity:'Common'},querySelector(selector){return selector==='.clean-count'?extraCount:extraCheckbox;}};
const titles=[];let waitTicks=0;
let startFailed=false,stepFailed=false,stored=null,reloaded=false,inFlight=0,maxInFlight=0;
vm.runInNewContext(fs.readFileSync('static/js/clean.js','utf8'),{
 document:{getElementById:node,querySelectorAll:()=>[card,extraCard],activeElement:count},window:{addEventListener(){}},
 location:{reload(){reloaded=true;}},crypto:{randomUUID:()=> 'synthetic-batch-1234'},confirm:()=>true,
 AbortController,JSON,Number,String,Math,Array,Error,
 setTimeout(fn,ms){if(ms!==15000){delays.push(ms);setImmediate(fn);}return{};},clearTimeout(){},
 async fetch(url,options){
   maxInFlight=Math.max(maxInFlight,++inFlight);
   const body=JSON.parse(options.body);calls.push(body);titles.push(node('cleanProgressTitle').textContent);
   try{
     if(body.action==='start'){
       if(!startFailed){startFailed=true;throw new Error('offline');}
       stored={status:'waiting',position:1,id:body.job_id,items:body.selected.map(char_id=>({char_id})),done:0,total_refund:0,results:[]};
     }else if(waitTicks++ < 2){
       if(waitTicks===2){stored.status='processing';stored.position=0;}
     }else if(body.index===stored.done){
       stored.done++;stored.total_refund+=80;stored.results.push({status:'cleaned',refund:80});
       if(!stepFailed){stepFailed=true;throw new Error('response lost after commit');}
     }
     return{ok:true,status:200,json:async()=>({ok:true,job:structuredClone(stored)})};
   }finally{inFlight--;}
 }
});
(async()=>{
 count.max='150';count.value='150';handlers.get('quantity:input')();assert.equal(count.value,'100');
 extraCheckbox.checked=true;handlers.get('extraSelect:change')();assert.equal(extraCheckbox.checked,false);
 count.value='90';handlers.get('quantity:input')();extraCheckbox.checked=true;handlers.get('extraSelect:change')();assert.equal(extraCount.value,'10');
 extraCount.value='20';handlers.get('extraQuantity:input')();assert.equal(extraCount.value,'10');
 assert.equal(node('cleanSummary').textContent,'100 cards · $80.00');
 extraCheckbox.checked=false;handlers.get('extraSelect:change')();count.max='3';
 count.value='';handlers.get('quantity:input')();assert.equal(count.value,'');assert.equal(node('cleanSubmit').disabled,true);
 count.value='2';handlers.get('quantity:input')();assert.equal(count.value,'2');assert.equal(node('cleanSummary').textContent,'2 cards · $1.60');
 count.value='99';handlers.get('quantity:input')();assert.equal(count.value,'3');assert.equal(node('cleanSummary').textContent,'3 cards · $2.40');
 count.value='';handlers.get('quantity:blur')();assert.equal(count.value,'1');
 count.value='2';handlers.get('quantity:input')();node('cleanSubmit').onclick();
 for(let i=0;i<50&&!reloaded;i++)await new Promise(resolve=>setImmediate(resolve));
 assert.equal(reloaded,true);assert.equal(node('cleanProgress').open,false);
 assert.equal(node('cleanPercent').textContent,'100%');assert.equal(stored.total_refund,160);
 assert.deepEqual(calls.map(b=>b.action==='start'?'start':b.index),['start','start',0,0,0,0,1]);
 assert.deepEqual(calls[0],calls[1]);assert.deepEqual(calls[4],calls[5]);assert.ok(titles.includes('Wait a moment'));assert.ok(titles.includes('Processing…'));assert.equal(maxInFlight,1);
 assert.deepEqual(delays,[1000,1000,700]); // Only two network retries and the completion display; no per-card delay.
 assert.ok(!fs.readFileSync('templates/clean.html','utf8').includes('cleanRetry'));
 console.log('Clean client: 100-copy aggregate cap, editable quantities, waiting transition, automatic recovery, exact step replay passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
