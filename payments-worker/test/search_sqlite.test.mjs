import assert from 'node:assert/strict';
import test from 'node:test';
import {DatabaseSync} from 'node:sqlite';
import {Mailbox,SearchMailbox} from '../src/search_sqlite.js';
import {enqueueSearch,searchStatus,searchContact,searchPush} from '../src/search_queue.js';
import {makeWorker} from '../src/index.js';

const env={STORE_URL:'https://example.org',MP_MODE:'live',ADMIN_TOKEN:'test-secret-'.repeat(4)};
function storage(){
  const sqlite=new DatabaseSync(':memory:');
  return {
    sql:{exec:(sql,...args)=>sqlite.prepare(sql).all(...args)},
    transactionSync(fn){
      sqlite.exec('BEGIN IMMEDIATE');
      try{const result=fn();sqlite.exec('COMMIT');return result;}
      catch(error){sqlite.exec('ROLLBACK');throw error;}
    }
  };
}
const request=query=>({query,attemptId:crypto.randomUUID()});
test('SQLite FIFO, private links, durable idempotence, push and late consent',async()=>{
  const store=storage(),db=new Mailbox(store,'live');
  const data=request('La feria');
  const first=await enqueueSearch(db,'a',data,env,new Date(1000));
  const second=await enqueueSearch(db,'b',request('La feria'),env,new Date(3000));
  assert.equal((await searchStatus(db,second,'live')).queueAhead,1);
  const restart=new Mailbox(store,'live');
  assert.equal((await enqueueSearch(restart,'a',data,env)).token,first.token);
  const page=restart.changes(0);
  assert.equal(page.rows.length,2);
  assert.ok(!('statusTokenHash' in page.rows[0]));
  await assert.rejects(searchStatus(restart,{...first,token:'0'.repeat(64)},'live'),{status:404});
  await searchPush(restart,{...first,pushToken:'x'.repeat(100),consent:true},'live');
  const update={requestId:first.requestId,patch:{status:'terminado',resultIds:['book'],progress:100,outcome:'found'}};
  restart.update(update);
  restart.update(update);
  await searchContact(restart,{...first,phone:'5555555555',consent:true},'live');
  assert.equal(restart.query('search_push_outbox').length,1);
  assert.equal(restart.changes(page.cursor).rows.length,1);
  assert.equal((await searchStatus(restart,second,'live')).queueAhead,0);
  assert.equal((await searchStatus(restart,first,'live')).notificationStatus,'pendiente');
  restart.update({requestId:first.requestId,patch:{notificationStatus:'avisado'}});
  assert.equal((await searchStatus(restart,first,'live')).notificationStatus,'avisado');
});
test('A legacy private URL survives import and a later backfill cannot reopen an item',async()=>{
  const source=new Mailbox(storage(),'live'),db=new Mailbox(storage(),'live');
  const row=await enqueueSearch(source,'a',request('Solaris'),env);
  const records=[{kind:'search_queue',id:row.requestId,data:source.get('search_queue/'+row.requestId)}];
  db.importRows(records);
  assert.equal((await searchStatus(db,row,'live')).status,'pendiente');
  db.update({requestId:row.requestId,patch:{status:'cancelado'}});
  db.importRows(records);
  db.update({requestId:row.requestId,patch:{status:'en_proceso'}});
  assert.equal((await searchStatus(db,row,'live')).status,'cancelado');
});
test('HTTP uses SQLite only and enforces admin authentication',async()=>{
  const instance=new SearchMailbox({storage:storage()},env);
  const binding={idFromName:x=>x,get:()=>({fetch:(url,init)=>instance.fetch(new Request(url,init))})};
  const worker=makeWorker({serviceFactory(){throw Error('Unexpected Firestore access');}});
  const post=(path,data,auth='')=>worker.fetch(new Request('https://example.org/'+path,{method:'POST',
    headers:{'Content-Type':'application/json',Authorization:'Bearer '+auth},body:JSON.stringify(data)}),{...env,SEARCH_MAILBOX:binding});
  const access=await enqueueSearch(instance.db,'a',request('Pedro Páramo'),env);
  assert.equal((await post('search/status',access)).status,200);
  assert.equal((await post('search/sync',{})).status,404);
  assert.equal((await post('admin/search/sync',{})).status,401);
  const page=await post('admin/search/sync',{mode:'live',updates:[],after:0},env.ADMIN_TOKEN);
  assert.equal((await page.json()).rows.length,1);
});
