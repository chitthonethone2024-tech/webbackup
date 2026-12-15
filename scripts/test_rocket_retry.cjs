/* Transient cashout responses preserve the personal result while the shared Rocket keeps rising. */
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const source = fs.readFileSync('templates/rocket.html', 'utf8').split('<script>')[1].split('</script>')[0];
const nodes = new Map(), timers = [], frames = [], payloads = [];
function node(id) {
  if (!nodes.has(id)) nodes.set(id, {dataset:{userId:'42'},style:{setProperty(){}},classList:{add(){},remove(){}},textContent:'',innerHTML:'',querySelectorAll(){return [];}});
  return nodes.get(id);
}
const initial = {ok:true, round_id:'retry-round', phase:'RUNNING', started_at:Date.now()/1000-5,
  multiplier:2.1, balance:900, bet:{amount:100,status:'ACTIVE'}, participants:[], history:[]};
vm.runInNewContext(source, {
  document:{getElementById:node,hidden:false,addEventListener(){}}, window:{addEventListener(){}},
  async fetch(url, options={}) {
    if (!url.endsWith('/cashout')) return {status:200,json:async()=>structuredClone(initial)};
    payloads.push(JSON.parse(options.body));
    return payloads.length === 1 ? {status:503,json:async()=>({ok:false,error:'Busy'})} :
      {status:200,json:async()=>({ok:true,multiplier:2.13,payout:213,balance:1113})};
  },
  AbortController,performance,Date,Number,String,JSON,Math,
  requestAnimationFrame(fn){frames.push(fn);return frames.length;},cancelAnimationFrame(){},
  setTimeout(fn,ms){timers.push({fn,ms});return timers.length;},clearTimeout(){}
});
(async()=>{
  await new Promise(resolve=>setImmediate(resolve));
  const done=node('cashoutBtn').onclick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(node('statusText').textContent,/Reconnecting/);
  assert.equal(node('cashoutBtn').disabled,true);
  frames.at(-1)(Date.now()+4000);
  assert.ok(Number.parseFloat(node('multiplier').textContent)>2.1);
  const retry=timers.find(t=>t.ms===500);assert.ok(retry);retry.fn();
  await done;
  assert.deepEqual(payloads,[{round_id:'retry-round'},{round_id:'retry-round'}]);
  assert.ok(Number.parseFloat(node('multiplier').textContent)>2.1);
  assert.equal(node('balanceValue').textContent,'$11.13');
  frames.at(-1)(Date.now()+8000);
  assert.ok(Number.parseFloat(node('multiplier').textContent)>2.13);
  assert.match(node('betInfo').textContent,/Cash out @ 2.13x/);
  console.log('Rocket transient retry; personal cashout fixed, shared flight continues: passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
