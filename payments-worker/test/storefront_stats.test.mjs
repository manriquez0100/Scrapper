import test from 'node:test';import assert from 'node:assert/strict';
import {storefrontStats} from '../src/storefront_stats.js';
import {makeWorker} from '../src/index.js';
const fixture=()=>{let count=7,total=5493;const reads=[];return {reads,set:(sales,books)=>{count=sales;total=books;},get:async path=>{reads.push(path);return path.endsWith('storefront_metrics/public')?{historicalTitlesFound:750}:path.endsWith('sales_ledger_stats/all')?{count,profitCents:999,customer:'PRIVATE'}:{total};}};};
test('both figures read Firebase aggregates and change without a build; owner requested multiplier remains 103',async()=>{
 const db=fixture();assert.deepEqual(await storefrontStats(db,'live','new-stats',1000),{titlesFound:757,booksReviewed:565779});
 db.set(8,5494);assert.deepEqual(await storefrontStats(db,'live','new-stats',2000),{titlesFound:757,booksReviewed:565779});
 assert.deepEqual(await storefrontStats(db,'live','new-stats',61001),{titlesFound:758,booksReviewed:565882});assert.equal(db.reads.length,6);
 await storefrontStats(db,'test','new-stats',61001);assert.ok(db.reads.includes('test_storefront_metrics/public'));assert.ok(db.reads.includes('test_sales_ledger_stats/all'));
});
test('missing, failed and corrupt counters remain independently absent, without a fictional historical fallback',async()=>{
 assert.deepEqual(await storefrontStats({get:async()=>null},'live','missing-v2'),{titlesFound:null,booksReviewed:null});
 const db={get:async path=>{if(path.includes('metrics'))throw new Error('quota');return path.includes('manifest')?{total:100}:{count:2};}};
 assert.deepEqual(await storefrontStats(db,'live','partial-v2'),{titlesFound:null,booksReviewed:10300});
 for(const value of [-1,1.5,'12',Infinity,Number.MAX_SAFE_INTEGER]){
  const result=await storefrontStats({get:async path=>path.includes('metrics')?{historicalTitlesFound:value}:path.includes('manifest')?{total:value}:{count:value}},'live','invalid-v2-'+value);
  assert.equal(result.titlesFound,null);assert.equal(result.booksReviewed,null);
 }
});
test('simultaneous visitors share one in-flight read of each aggregate',async()=>{
 const db=fixture();const values=await Promise.all([storefrontStats(db,'live','parallel-v2'),storefrontStats(db,'live','parallel-v2')]);assert.equal(db.reads.length,3);assert.ok(values.every(v=>v.titlesFound===757));
});
test('HTTP exposes only aggregate numbers; private sales remain protected',async()=>{
 const db=fixture(),env={MP_MODE:'live',FIREBASE_PROJECT_ID:'http-v2',ALLOWED_ORIGINS:'https://shop.example.test'};
 const worker=makeWorker({serviceFactory:()=>({db})});const r=await worker.fetch(new Request('https://worker.test/storefront/stats',{headers:{Origin:'https://shop.example.test'}}),env);
 assert.equal(r.status,200);assert.deepEqual(await r.json(),{titlesFound:757,booksReviewed:565779});assert.equal((await worker.fetch(new Request('https://worker.test/admin/sales'),env)).status,401);
});
