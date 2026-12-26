import test from 'node:test';
import assert from 'node:assert/strict';
import {receiveMetaWebhook,verifyMetaSubscription} from '../src/meta_webhook.js';

const env={META_PAGE_ID:'367726907539324',META_APP_SECRET:'app-secret-for-test',META_VERIFY_TOKEN:'verify-secret-for-test'};
class DB{
  rows=new Map();
  write(path,data,condition){return {path,data,condition};}
  async call(_,payload){
    if(payload.writes.some(write=>write.condition?.exists===false&&this.rows.has(write.path)))throw Object.assign(new Error('conflict'),{status:409});
    for(const write of payload.writes)this.rows.set(write.path,write.data);
  }
}
async function signedRequest(payload,signature=true){
  const body=JSON.stringify(payload);
  const key=await crypto.subtle.importKey('raw',new TextEncoder().encode(env.META_APP_SECRET),{name:'HMAC',hash:'SHA-256'},false,['sign']);
  const bytes=new Uint8Array(await crypto.subtle.sign('HMAC',key,new TextEncoder().encode(body)));
  const digest=Array.from(bytes,v=>v.toString(16).padStart(2,'0')).join('');
  return new Request('https://worker.example/facebook/webhook',{method:'POST',headers:{'x-hub-signature-256':'sha256='+(signature?digest:'0'.repeat(64))},body});
}
test('Meta verification returns only a valid challenge',async()=>{
  const good=new URL('https://worker.example/facebook/webhook?hub.mode=subscribe&hub.verify_token=verify-secret-for-test&hub.challenge=12345');
  assert.equal(await verifyMetaSubscription(good,env).text(),'12345');
  good.searchParams.set('hub.verify_token','wrong');
  assert.throws(()=>verifyMetaSubscription(good,env),{status:403});
});
test('signed messages are durable and duplicate deliveries do not write twice',async()=>{
  const db=new DB(),payload={object:'page',entry:[{id:env.META_PAGE_ID,messaging:[
    {sender:{id:'123456'},recipient:{id:env.META_PAGE_ID},timestamp:1700000000000,message:{mid:'m_1',text:'Busco un libro'}},
    {sender:{id:'123456'},recipient:{id:env.META_PAGE_ID},timestamp:1700000001000,message:{mid:'m_2',text:'Edición en español'}},
    {sender:{id:env.META_PAGE_ID},recipient:{id:'123456'},message:{mid:'m_3',is_echo:true,text:'Respuesta'}},
  ]}]};
  assert.deepEqual(await receiveMetaWebhook(await signedRequest(payload),env,db),{ok:true,received:2,created:2});
  assert.equal(db.rows.size,2);
  assert.deepEqual(await receiveMetaWebhook(await signedRequest(payload),env,db),{ok:true,received:2,created:0});
  assert.equal(db.rows.size,2);
  assert.deepEqual([...db.rows.values()].map(row=>row.text),['Busco un libro','Edición en español']);
});
test('invalid signature never stores customer messages',async()=>{
  const db=new DB();
  await assert.rejects(receiveMetaWebhook(await signedRequest({object:'page',entry:[]},false),env,db),{status:403});
  assert.equal(db.rows.size,0);
});
