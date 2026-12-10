import test from 'node:test';
import assert from 'node:assert/strict';
import {storefrontStats} from '../src/storefront_stats.js';
import {makeWorker} from '../src/index.js';
test('public found-title count adds 750 to the real ledger aggregate without reading sales or disclosing private amounts',async()=>{
  const reads=[];let count=12;
  const db={get:async path=>{reads.push(path);return {count,profitCents:123456,customerName:'Private fixture',email:'private@example.test'};}};
  assert.deepEqual(await storefrontStats(db,'live','stats-fixture',1000),{titlesFound:762});
  count=13;assert.deepEqual(await storefrontStats(db,'live','stats-fixture',2000),{titlesFound:762});assert.equal(reads.length,1);
  assert.deepEqual(await storefrontStats(db,'live','stats-fixture',61001),{titlesFound:763});
  assert.deepEqual(reads,['sales_ledger_stats/all','sales_ledger_stats/all']);
  await storefrontStats(db,'test','stats-fixture',61001);assert.equal(reads.at(-1),'test_sales_ledger_stats/all');
});
test('missing summaries preserve the historical minimum and corrupt counts never become marketing numbers',async()=>{
  assert.deepEqual(await storefrontStats({get:async()=>null},'live','missing-summary'),{titlesFound:750});
  for(const count of [-1,1.5,'12',Infinity,Number.MAX_SAFE_INTEGER])await assert.rejects(storefrontStats({get:async()=>({count})},'live','invalid-'+count),e=>e.status===503);
});
test('simultaneous visitors share one in-flight aggregate read',async()=>{
  let reads=0;const db={get:async()=>{reads++;return {count:8};}};
  const values=await Promise.all([storefrontStats(db,'live','parallel-count'),storefrontStats(db,'live','parallel-count')]);
  assert.equal(reads,1);assert.ok(values.every(v=>v.titlesFound===758));
});
test('HTTP exposes only a public count with CORS while all sales administration stays private',async()=>{
  const env={MP_MODE:'live',FIREBASE_PROJECT_ID:'http-stats',ALLOWED_ORIGINS:'https://shop.example.test'};
  const worker=makeWorker({serviceFactory:()=>({db:{get:async path=>{assert.equal(path,'sales_ledger_stats/all');return {count:5,costCents:987654,profitCents:12345};}}})});
  const response=await worker.fetch(new Request('https://worker.test/storefront/stats',{headers:{Origin:'https://shop.example.test'}}),env);
  assert.equal(response.status,200);assert.deepEqual(await response.json(),{titlesFound:755});
  assert.equal(response.headers.get('Access-Control-Allow-Origin'),'https://shop.example.test');
  assert.equal((await worker.fetch(new Request('https://worker.test/admin/sales'),env)).status,401);
});
