/* A delayed GET must not postpone or undo a cashout POST. */
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('templates/rocket.html','utf8').split('<script>')[1].split('</script>')[0];
const nodes=new Map();
function node(id){
 if(!nodes.has(id)){
  const element={dataset:{userId:'42'},style:{setProperty(){}},classList:{add(){},remove(){}},textContent:'',innerHTML:'',querySelectorAll(){return[];}};
  if(id==='participantList'){
   Object.defineProperty(element,'innerHTML',{get(){return this._html||'';},set(html){
    this._html=html;
    const multipliers=[...html.matchAll(/<b>×([^<]+)<\/b>/g)].map(m=>m[1]);
    const payouts=[...html.matchAll(/<div class="participant-payout">([^<]*)/g)].map(m=>m[1]);
    this.rows=multipliers.map((value,index)=>{const multiplierNode={textContent:`×${value}`},payoutNode={textContent:payouts[index]};return{querySelector(selector){return selector==='b'?multiplierNode:payoutNode;}};});
   }});
   element.querySelectorAll=()=>element.rows||[];
  }
  nodes.set(id,element);
 }
 return nodes.get(id);
}
const handlers={}, timers=[], calls=[], frames=[];let pendingRead=null, readCount=0, releasePost=null;
const initial={ok:true,round_id:'r1',phase:'RUNNING',started_at:Date.now()/1000-5,multiplier:2.1,balance:900,bet:{amount:100,status:'ACTIVE'},participants:[{user_id:43,name:'Other',amount:200,status:'ACTIVE',payout:420,multiplier:2.1},{user_id:42,name:'Player 42',amount:100,status:'ACTIVE',payout:210,multiplier:2.1}],history:[]};
function fetch(url,options={}){
 calls.push(url);
 if(url.endsWith('/cashout'))return new Promise(resolve=>{releasePost=()=>resolve({json:async()=>({ok:true,multiplier:2.1,payout:210,balance:1110})});});
 if(++readCount===1)return Promise.resolve({json:async()=>structuredClone(initial)});
 return new Promise(resolve=>{pendingRead=()=>resolve({json:async()=>structuredClone(initial)});});
}
vm.runInNewContext(source,{document:{getElementById:node,hidden:false,addEventListener(k,f){handlers[k]=f;}},window:{addEventListener(){}},fetch,
 AbortController,performance,Date,Number,String,JSON,Math,requestAnimationFrame:fn=>{frames.push(fn);return frames.length;},cancelAnimationFrame(){},
 setTimeout(fn,ms){timers.push({fn,ms});return timers.length;},clearTimeout(){}});
const flush=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
 await flush();
 const poll=timers.find(t=>t.ms===650);assert.ok(poll);
 poll.fn();await flush();assert.ok(pendingRead);
 const pending=node('cashoutBtn').onclick();
 node('cashoutBtn').onclick();
 assert.equal(calls.filter(x=>x.endsWith('/cashout')).length,1,'POST immediately, once, before read finishes');
 assert.equal(node('statusText').textContent,'Confirming cashout…');
 frames.at(-1)(Date.now()+2000);
 assert.ok(Number.parseFloat(node('multiplier').textContent)>2.1,'shared Rocket multiplier keeps rising while cashout is pending');
 assert.equal(node('participantList').rows[1].querySelector('b').textContent,'×2.10',"the user's own multiplier stays frozen while POST is pending");
 assert.ok(node('participantList').rows[1].querySelector('.participant-payout').textContent.includes('$2.10'),'the user’s own dollar amount stays frozen while POST is pending');
 assert.ok(node('participantList').rows[0].querySelector('b').textContent!=='×2.10','other players continue following the shared Rocket');
 assert.ok(!node('participantList').rows[0].querySelector('.participant-payout').textContent.includes('$2.10'),'other players keep their live potential payout');
 releasePost();await pending;
 assert.match(node('betInfo').textContent,/Cash out @ 2.10x/);
 assert.equal(node('balanceValue').textContent,'$11.10');
 assert.equal(node('cashoutBtn').disabled,true);
 frames.at(-1)(Date.now()+5000);
 assert.ok(Number.parseFloat(node('multiplier').textContent)>2.1,'shared Rocket multiplier keeps rising after confirmation');
 assert.equal(node('participantList').rows[1].querySelector('b').textContent,'×2.10',"the cashed-out player's multiplier stays frozen after confirmation");
 assert.ok(node('participantList').rows[1].querySelector('.participant-payout').textContent.includes('$2.10'),'the credited payout remains frozen after confirmation');
 pendingRead();await flush();
 assert.match(node('betInfo').textContent,/Cash out @ 2.10x/,'stale ACTIVE read ignored');
 assert.equal(node('balanceValue').textContent,'$11.10','stale balance ignored');
 assert.ok(!fs.readFileSync('templates/rocket.html','utf8').includes('id="poolValue"'));
 console.log('Rocket delayed-poll cashout: passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
