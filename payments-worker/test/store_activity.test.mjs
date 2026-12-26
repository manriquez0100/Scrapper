import test from 'node:test';
import assert from 'node:assert/strict';
import {recordStoreActivity,storeActivityReport} from '../src/store_activity.js';
import {recordCatalogEvent,catalogAnalytics} from '../src/catalog_analytics.js';
import {makeWorker} from '../src/index.js';
const id='57d07720-3668-4b2d-aa8b-d82c796c5ff0',other='57d07720-3668-4b2d-aa8b-d82c796c5ff1',clock=new Date('2026-12-12T22:00:00Z');
test('HTTP activity ingestion requires identity; reports require private admin access',async()=>{
  const calls=[];
  const worker=makeWorker({serviceFactory:()=>({db:{query:async collection=>{calls.push(collection);return [];}}}),http:async()=>Response.json({users:[{localId:'activity-user'}]})});
  const env={FIREBASE_PROJECT_ID:'activity-fixture',FIREBASE_API_KEY:'fixture',ALLOWED_ORIGINS:'https://shop.example.test',ADMIN_TOKEN:'private-admin'.repeat(4)};
  const publicRequest=new Request('https://worker.test/catalog/activity',{method:'POST',headers:{Origin:'https://shop.example.test','Content-Type':'application/json'},body:'{}'});
  assert.equal((await worker.fetch(publicRequest,env)).status,401);
  const report=new Request('https://worker.test/admin/catalog/activity',{headers:{Origin:'https://shop.example.test',Authorization:'Bearer '+'a'.repeat(30)}});
  assert.equal((await worker.fetch(report,env)).status,401);
  const combined=await worker.fetch(new Request('https://worker.test/admin/catalog/analytics',{headers:{Authorization:'Bearer '+env.ADMIN_TOKEN}}),env);
  assert.equal(combined.status,200);assert.deepEqual((await combined.json()).activity.sessions,[]);
  assert.equal(calls.includes('mp_orders'),false,'browse-only reports do not read purchases');
});
test('activity batches are atomic, idempotent and sandbox isolated; no form or financial data is stored',async()=>{
  let writes,commits=0;
  const db={write:(path,values,condition,merge)=>({path,values,condition,merge}),get:async()=>({}),call:async(_,body)=>{if(commits++)throw Object.assign(new Error('duplicate'),{status:409});writes=body.writes;}};
  const data={batchId:id,sessionId:id,startedAt:clock.toISOString(),device:'mobile',referral:'facebook',phone:'SECRET',events:[{action:'ui_click',page:'book',control:'cart_add',at:clock.toISOString(),customer:'SECRET',card:'SECRET',href:'SECRET'},{action:'checkout_requested',page:'cart',orderId:id}]};
  assert.deepEqual(await recordStoreActivity(db,'owner',data,clock,'test'),{ok:true,duplicate:false});
  assert.equal(writes.length,2);assert.match(writes[0].path,/^test_store_activity_batches\//);assert.deepEqual(writes[0].condition,{exists:false});
  assert.equal(JSON.stringify(writes).includes('SECRET'),false);assert.equal(writes[1].merge,true);
  assert.ok(writes[1].updateTransforms.some(v=>v.fieldPath==='controls.cart_add'&&v.increment.integerValue==='1'));
  assert.ok(writes[1].updateTransforms.some(v=>v.fieldPath==='orderIds'));
  assert.deepEqual(await recordStoreActivity(db,'owner',data,clock,'test'),{ok:true,duplicate:true});
  await assert.rejects(recordStoreActivity(db,'owner',{...data,events:Array(21).fill(data.events[0])}));
  await assert.rejects(recordStoreActivity(db,'owner',{...data,events:[{action:'payment_approved',page:'cart'}]}));
});
test('layout cohort and searched-title path are retained without extra writes',async()=>{
  let writes;
  const db={write:(path,values,condition,merge)=>({path,values,condition,merge}),call:async(_,body)=>{writes=body.writes;}};
  await recordStoreActivity(db,'owner',{batchId:id,sessionId:id,variant:'editorial',events:[
    {action:'layout_exposure',page:'home'},
    {action:'book_open',page:'book',bookId:'book-1',query:'Pájaro espino',bookTitle:'El pájaro espino'},
    {action:'cart_add',page:'book',bookId:'book-1',query:'Pájaro espino'},
  ]},clock);
  assert.equal(writes.length,2);
  assert.equal(writes[1].values.variant,'editorial');
  assert.equal(writes[0].values.events[1].query,'Pájaro espino');
  const report=await storeActivityReport({query:async collection=>collection==='store_activity_sessions'?[{sessionId:id,variant:'editorial',counts:{book_open:1,cart_add:1}}]:collection==='store_activity_batches'?[{id,sessionId:id,events:writes[0].values.events}]:[]});
  assert.equal(report.variants.find(row=>row.variant==='editorial').cartRate,100);
  assert.equal(report.searchJourneys[0].bookOpens,1);
});
test('developer activity uses its own sessions, batches and report',async()=>{
 const writes=[],queries=[];
 const db={write:(path,values)=>({path,values}),call:async(_,body)=>writes.push(...body.writes),query:async collection=>{queries.push(collection);return [];}};
 await recordStoreActivity(db,'owner',{batchId:id,sessionId:id,events:[{action:'page_view',page:'home'}]},clock,'developer');
 assert.deepEqual(writes.map(write=>write.path),['developer_store_activity_batches/owner_'+id,'developer_store_activity_sessions/owner_'+id]);
 await storeActivityReport(db,'developer');
 assert.deepEqual(queries,['developer_store_activity_sessions','developer_store_activity_batches']);
});
test('conversion requires a real approved order with matching owner, environment and session time; report redacts fields',async()=>{
  const sessions=[{sessionId:id,ownerId:'owner',startedAt:clock.toISOString(),lastAt:clock.toISOString(),orderIds:[id],counts:{ui_click:2,checkout_ready:1},controls:{cart_add:1},customer:'SECRET'},
    {sessionId:other,ownerId:'another',startedAt:clock.toISOString(),orderIds:[id],counts:{checkout_ready:1}}];
  const order={id,ownerId:'owner',mode:'live',createdAt:clock.toISOString(),paymentStatus:'approved',customer:'SECRET'};
  const calls=[];
  const db={query:async(collection,_,orderBy,limit)=>{calls.push({collection,limit});return collection==='store_activity_sessions'?sessions:collection==='mp_orders'?[order]:[{id,sessionId:id,events:[{action:'checkout_ready',page:'cart',at:clock.toISOString(),orderId:id,customer:'SECRET'}]}];}};
  let report=await storeActivityReport(db);assert.equal(report.funnel.find(v=>v.stage==='paid').count,1);assert.equal(report.sessions[1].paid,false);assert.equal(report.funnel.find(v=>v.stage==='paid').percent,50);
  assert.equal(JSON.stringify(report).includes('SECRET'),false);assert.equal('orderId' in report.events[0],false);assert.deepEqual(calls.map(v=>v.limit),[100,30,100]);
  order.paymentReview=true;report=await storeActivityReport(db);assert.equal(report.funnel.find(v=>v.stage==='paid').count,0);
  order.paymentReview=false;order.mode='test';report=await storeActivityReport(db);assert.equal(report.funnel.find(v=>v.stage==='paid').count,0);
  order.mode='live';order.createdAt='2026-11-01T00:00:00Z';report=await storeActivityReport(db);assert.equal(report.funnel.find(v=>v.stage==='paid').count,0);
});
test('deep search attempts retain origin and accepted/rejected counts without being confused with catalog searches',async()=>{
  const batches=[];const db={write:(path,values)=>({path,values}),call:async(_,body)=>batches.push(body.writes)};
  await recordCatalogEvent(db,'owner',{eventId:id,kind:'search',query:'Diccionario infernal',origin:'deep',outcome:'rejected'},clock);
  assert.equal(batches[0][0].values.origin,'deep');assert.equal(batches[0][0].values.outcome,'rejected');
  const fields=batches[0][1].updateTransforms.map(v=>v.fieldPath);assert.ok(fields.includes('deepCount'));assert.ok(fields.includes('deepRejectedCount'));assert.ok(!fields.includes('catalogCount'));
  const report=await catalogAnalytics({query:async(collection,_,orderBy)=>orderBy[0].field.fieldPath==='lastDeepSearchedAt'?[{query:'Diccionario infernal',deepCount:2,deepAcceptedCount:1,deepRejectedCount:1}]:[]});
  assert.deepEqual(report.deepSearches.map(v=>[v.count,v.accepted,v.rejected]),[[2,1,1]]);
});
