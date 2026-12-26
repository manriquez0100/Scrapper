import test from 'node:test';import assert from 'node:assert/strict';
import {storefrontStats} from '../src/storefront_stats.js';
import {Firestore} from '../src/firestore.js';
import {makeWorker} from '../src/index.js';
const fixture=()=>{let count=7,total=5493,sellers=493;const reads=[];return {reads,shippedBookUnits:async()=>12,set:(sales,books,vendors=sellers)=>{count=sales;total=books;sellers=vendors;},get:async path=>{reads.push(path);return path.endsWith('storefront_metrics/public')?{historicalTitlesFound:750}:path.endsWith('sales_ledger_stats/all')?{count,profitCents:999,customer:'PRIVATE'}:{total,sellerCount:sellers,availableTitleCount:77};}};};
test('both figures read Firebase aggregates and change without a build; owner requested multiplier remains 103',async()=>{
 const db=fixture();assert.deepEqual(await storefrontStats(db,'live','new-stats',1000),{titlesFound:757,booksReviewed:565779,sellersConsulted:493,availableTitles:77,booksShipped:12});
 db.set(8,5494,494);assert.deepEqual(await storefrontStats(db,'live','new-stats',2000),{titlesFound:757,booksReviewed:565779,sellersConsulted:493,availableTitles:77,booksShipped:12});
 assert.deepEqual(await storefrontStats(db,'live','new-stats',901001),{titlesFound:758,booksReviewed:565882,sellersConsulted:494,availableTitles:77,booksShipped:12});assert.equal(db.reads.length,6);
 await storefrontStats(db,'test','new-stats',901001);assert.ok(db.reads.includes('test_storefront_metrics/public'));assert.ok(db.reads.includes('test_sales_ledger_stats/all'));
});
test('missing, failed and corrupt counters remain independently absent, without a fictional historical fallback',async()=>{
 assert.deepEqual(await storefrontStats({get:async()=>null},'live','missing-v2'),{titlesFound:null,booksReviewed:null,sellersConsulted:null,availableTitles:null,booksShipped:null});
 const db={get:async path=>{if(path.includes('metrics'))throw new Error('quota');return path.includes('manifest')?{total:100}:{count:2};}};
 assert.deepEqual(await storefrontStats(db,'live','partial-v2'),{titlesFound:null,booksReviewed:10300,sellersConsulted:null,availableTitles:null,booksShipped:null});
 for(const value of [-1,1.5,'12',Infinity,Number.MAX_SAFE_INTEGER]){
  const result=await storefrontStats({get:async path=>path.includes('metrics')?{historicalTitlesFound:value}:path.includes('manifest')?{total:value}:{count:value}},'live','invalid-v2-'+value);
  assert.equal(result.titlesFound,null);assert.equal(result.booksReviewed,null);assert.equal(result.sellersConsulted,null);
 }
});
test('simultaneous visitors share one in-flight read of each aggregate',async()=>{
 const db=fixture();const values=await Promise.all([storefrontStats(db,'live','parallel-v2'),storefrontStats(db,'live','parallel-v2')]);assert.equal(db.reads.length,3);assert.ok(values.every(v=>v.titlesFound===757));
});
test('HTTP exposes only aggregate numbers; private sales remain protected',async()=>{
 const db=fixture(),env={MP_MODE:'live',FIREBASE_PROJECT_ID:'http-v2',ALLOWED_ORIGINS:'https://shop.example.test'};
 const worker=makeWorker({serviceFactory:()=>({db})});const r=await worker.fetch(new Request('https://worker.test/storefront/stats',{headers:{Origin:'https://shop.example.test'}}),env);
 assert.equal(r.status,200);assert.deepEqual(await r.json(),{titlesFound:757,booksReviewed:565779,sellersConsulted:493,availableTitles:77,booksShipped:12});assert.equal((await worker.fetch(new Request('https://worker.test/admin/sales'),env)).status,401);
});

test('shipped count sums copies only for in-transit and delivered sales',async()=>{
 const db=new Firestore({FIREBASE_PROJECT_ID:'test'});
 db.call=async(path,body)=>{
  assert.equal(path,':runAggregationQuery');
  const {structuredQuery,aggregations}=body.structuredAggregationQuery;
  assert.deepEqual(structuredQuery.from,[{collectionId:'test_sales_ledger'}]);
  const {op,value}=structuredQuery.where.fieldFilter;
  assert.equal(op,'IN');
  assert.deepEqual(value.arrayValue.values.map(i=>i.stringValue),['en_envio','entregado']);
  assert.deepEqual(aggregations,[{alias:'units',sum:{field:{fieldPath:'quantity'}}}]);
  return [{result:{aggregateFields:{units:{integerValue:'19'}}}}];
 };
 assert.equal(await db.shippedBookUnits('test_sales_ledger'),19);
});
test('a failed shipped read does not hide stock or seller totals',async()=>{
 const db=fixture();db.shippedBookUnits=()=>{throw Error('offline')};
 const stats=await storefrontStats(db,'live','partial-stock-v3');
 assert.equal(stats.availableTitles,77);assert.equal(stats.sellersConsulted,493);assert.equal(stats.booksShipped,null);
});
test('without a composite index, only shipment quantities are read; no partial totals',async()=>{
 const db=new Firestore({FIREBASE_PROJECT_ID:'test'});
 let full=false;
 db.call=async(path,body)=>{
  if(path===':runAggregationQuery') throw Error('index missing');
  assert.equal(path,':runQuery');
  assert.deepEqual(body.structuredQuery.select,{fields:[{fieldPath:'quantity'}]});
  assert.equal(body.structuredQuery.where.fieldFilter.field.fieldPath,'status');
  const rows=[{document:{fields:{quantity:{integerValue:'3'}}}},{document:{}}];
  return full?Array(501).fill(rows[0]):rows;
 };
 assert.equal(await db.shippedBookUnits('sales_ledger'),4);
 full=true;
 assert.equal(await db.shippedBookUnits('sales_ledger'),null);
});
test('the historical shipment baseline adds to the dispatched copies, never to other metrics',async()=>{
 const db={get:async()=>({historicalBooksShipped:739}),shippedBookUnits:async()=>13};
 assert.equal((await storefrontStats(db,'live','historical-shipment')).booksShipped,752);
 db.shippedBookUnits=async()=>0;
 assert.equal((await storefrontStats(db,'live','historical-no-sales')).booksShipped,739);
 db.shippedBookUnits=async()=>{throw Error('offline')};
 assert.equal((await storefrontStats(db,'live','historical-offline')).booksShipped,null);
});