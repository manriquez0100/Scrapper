import test from 'node:test';import assert from 'node:assert/strict';
import {enqueueSearch,searchStatus,searchContact,searchBooks,searchPush} from '../src/search_queue.js';
import {makeWorker} from '../src/index.js';
class DB{
  constructor(){this.rows=new Map();this.version=0;this.commits=0;}
  async get(path){return structuredClone(this.rows.get(path)||null);}
  write(path,data,condition,merge=false){return {path,data,condition,merge};}
  async call(_,body){
    if(body.structuredAggregationQuery){
      const query=body.structuredAggregationQuery.structuredQuery;
      const filters=query.where.compositeFilter.filters;
      const statuses=filters[0].fieldFilter.value.arrayValue.values.map(value=>value.stringValue);
      const cutoff=Date.parse(filters[1].fieldFilter.value.timestampValue);
      const compare=filters[1].fieldFilter.op==='GREATER_THAN'?(value=>value>cutoff):(value=>value<cutoff);
      const count=[...this.rows].filter(([path,row])=>path.startsWith(query.from[0].collectionId+'/')&&statuses.includes(row.status)&&compare(Date.parse(row.createdAt))).length;
      return [{result:{aggregateFields:{ahead:{integerValue:String(count)}}}}];
    }
    for(const w of body.writes){const old=this.rows.get(w.path);if(w.condition?.exists===false&&old||w.condition?.updateTime&&old?._updateTime!==w.condition.updateTime)throw Object.assign(new Error('conflict'),{status:409});}
    for(const w of body.writes)this.rows.set(w.path,{...(w.merge?this.rows.get(w.path):{}),...structuredClone(w.data),_updateTime:String(++this.version)});
    this.commits++;
  }
}
const env={MP_MODE:'test',ADMIN_TOKEN:'search-fixture-secret'.repeat(3),STORE_URL:'https://shop.example.test',FIREBASE_PROJECT_ID:'fixture',ALLOWED_ORIGINS:'https://shop.example.test'};
const id=()=>crypto.randomUUID();
test('private FIFO status counts only older active requests',async()=>{
  const db=new DB(),start=new Date('2026-12-19T12:00:00Z');
  const first=await enqueueSearch(db,'a',{query:'Primer libro',attemptId:id()},env,start);
  const second=await enqueueSearch(db,'b',{query:'Segundo libro',attemptId:id()},env,new Date(start.getTime()+1000));
  const third=await enqueueSearch(db,'c',{query:'Tercer libro',attemptId:id()},env,new Date(start.getTime()+2000));
  assert.equal((await searchStatus(db,first,'test')).queueAhead,0);
  assert.equal((await searchStatus(db,third,'test')).queueAhead,2);
  db.rows.get('test_search_queue/'+first.requestId).status='terminado';
  assert.equal((await searchStatus(db,third,'test')).queueAhead,1);
  db.rows.get('test_search_queue/'+second.requestId).status='en_proceso';
  assert.equal((await searchStatus(db,third,'test')).queueAhead,1);
  const fourth=await enqueueSearch(db,'d',{query:'Cuarto libro',attemptId:id()},env,new Date(start.getTime()+3000));
  assert.equal((await searchStatus(db,third,'test')).queueAhead,1,'una solicitud nueva no retrasa a las anteriores');
  db.rows.get('test_search_queue/'+third.requestId).status='en_proceso';
  assert.equal((await searchStatus(db,third,'test')).queueAhead,undefined);
  const original=db.call.bind(db);
  db.call=(path,body)=>body.structuredAggregationQuery?Promise.reject(new Error('Index building')):original(path,body);
  const waiting=await searchStatus(db,fourth,'test');
  assert.equal(waiting.status,'pendiente');
  assert.equal(waiting.queueAhead,undefined);
});
test('push consent is tied to the private request and creates one completed-search notice',async()=>{
  const db=new DB(),requestId=id();
  const row=await enqueueSearch(db,'owner',{query:'Libro raro',attemptId:requestId},env);
  const token='fcm:'+('x'.repeat(120));
  const access={requestId,token:row.token,pushToken:token,consent:true};
  await assert.rejects(searchPush(db,{...access,token:'0'.repeat(64)},'test'));
  await searchPush(db,access,'test');
  assert.equal(db.rows.get('test_search_queue/'+requestId).pushToken,token);
  db.rows.set('test_search_queue/'+requestId,{...db.rows.get('test_search_queue/'+requestId),status:'terminado'});
  await searchPush(db,{...access,pushToken:'fcm:'+('y'.repeat(120))},'test');
  assert.equal(db.rows.get('test_search_push_outbox/'+requestId).status,'pendiente');
  const count=db.commits;
  await searchPush(db,{...access,pushToken:'fcm:'+('y'.repeat(120))},'test');
  assert.equal(db.commits,count);
});
test('retries, reload attempts and concurrent submissions share one durable request and quota increment',async()=>{
  const db=new DB(),attemptId=id(),clock=new Date();
  const results=await Promise.all([enqueueSearch(db,'owner',{query:' Diccionario  infernal ',attemptId},env,clock),enqueueSearch(db,'owner',{query:'Diccionario infernal',attemptId},env,clock)]);
  assert.equal(results[0].requestId,results[1].requestId);assert.equal(results[0].token,results[1].token);assert.equal(db.commits,1);
  const reload=await enqueueSearch(db,'owner',{query:'DICCIONARIO INFERNAL',attemptId:id()},env,clock);assert.equal(reload.requestId,attemptId);assert.equal(db.commits,1);
  assert.equal((await db.get('test_search_queue_limits/owner')).count,1);assert.equal([...db.rows.keys()].filter(p=>p.startsWith('test_search_queue/')).length,1);
  await assert.rejects(enqueueSearch(db,'owner',{query:'Otro título',attemptId},env,clock),e=>e.status===409);
});
test('private link works without login on another device and never exposes contact, token digest or source failures',async()=>{
  const db=new DB(),row=await enqueueSearch(db,'owner',{query:'Libro raro',attemptId:id()},env);
  await searchContact(db,{...row,phone:'4771234567',consent:true},'test');
  const worker=makeWorker({serviceFactory:()=>({db})});
  const request=data=>new Request('https://worker.test/search/status',{method:'POST',headers:{'Content-Type':'application/json',Origin:'https://shop.example.test'},body:JSON.stringify(data)});
  const response=await worker.fetch(request({requestId:row.requestId,token:row.token}),env);assert.equal(response.status,200);
  const body=await response.json();assert.equal(body.contactRegistered,true);assert.ok(!JSON.stringify(body).includes('4771234567'));assert.ok(!('token' in body));assert.ok(!('statusTokenHash' in body));assert.ok(!('ownerId' in body));
  const wrong=await worker.fetch(request({requestId:row.requestId,token:'a'.repeat(64)}),env);assert.equal(wrong.status,404);
  await assert.rejects(searchStatus(db,{requestId:row.requestId,token:row.token},'live'),e=>e.status===404);
});
test('optional consent is per request and subscribing to a completed request creates only one notice',async()=>{
  const db=new DB(),row=await enqueueSearch(db,'owner',{query:'Historia de México',attemptId:id()},env);
  await assert.rejects(searchContact(db,{...row,phone:'4771234567',consent:false},'test'));
  const path='test_search_queue/'+row.requestId;db.rows.get(path).status='terminado';
  await searchContact(db,{...row,phone:'4771234567',consent:true},'test');await searchContact(db,{...row,phone:'4771234567',consent:true},'test');
  const notices=[...db.rows].filter(([path])=>path.startsWith('test_search_queue_notices/'));assert.equal(notices.length,1);assert.equal(notices[0][1].requestId,row.requestId);assert.equal(notices[0][1].consentVersion,'search-result-only-v1');
  assert.equal(db.commits,2);assert.equal((await db.get(path)).notificationStatus,'pendiente');
});
test('quota errors do not erase requests; search results expose only the verified IDs and public book fields',async()=>{
  const db=new DB();let row;
  for(let i=0;i<50;i++)row=await enqueueSearch(db,'owner',{query:'Libro raro '+i,attemptId:id()},env);
  await assert.rejects(enqueueSearch(db,'owner',{query:'Libro número 51',attemptId:id()},env),e=>e.status===429&&/50 búsquedas/.test(e.message));
  assert.equal([...db.rows.keys()].filter(p=>p.startsWith('test_search_queue/')).length,50);
  db.rows.get('test_search_queue/'+row.requestId).resultIds=['b1'];db.rows.set('test_books/b1',{title:'Raro',price:499,costCents:10000,customerPhone:'PRIVATE',condition:'Nuevo'});
  const result=await searchBooks(db,row,'test');assert.equal(result.books[0].id,'b1');assert.equal(result.books[0].price,499);assert.ok(!JSON.stringify(result).includes('PRIVATE'));assert.ok(!('costCents' in result.books[0]));
});
