import test from 'node:test';
import assert from 'node:assert/strict';
import { recoverAffiliate } from '../src/affiliates.js';
import { makeWorker } from '../src/index.js';

const saved={ownerId:'original-session',name:'María López',nameKey:'maria lopez',email:'maria@example.test',phone:'+524771234567',code:'LEER5',active:true};
function fixture(profiles=[saved]){
  const calls=[];
  const matches=(row,filter)=>filter.compositeFilter?filter.compositeFilter.filters.some(f=>matches(row,f)):row[filter.fieldFilter.field.fieldPath]===filter.fieldFilter.value.stringValue;
  const db={
    async get(path){calls.push({path});return path==='affiliate_codes/LEER5'?{ownerId:'original-session'}:path==='affiliates/original-session'?profiles[0]:null;},
    async query(collection,filter,order,limit){calls.push({collection,filter,order,limit});assert.equal(collection,'affiliates');assert.equal(limit,6);assert.equal(order,null);return profiles.filter(p=>matches(p,filter)).slice(0,limit);},
  };
  return {db,calls};
}
test('another browser can retrieve a public code by exact email, normalized phone, name or code without changing ownership',async()=>{
  const f=fixture();
  for(const [kind,value] of [['email',' MARIA@example.test '],['phone','477 123 4567'],['phone','+52 4771234567'],['name','  MARIA   LOPEZ  '],['code','leer5']]){
    const result=await recoverAffiliate(f.db,{kind,value});
    assert.deepEqual(result,{name:saved.name,code:saved.code});
    assert.deepEqual(Object.keys(result).sort(),['code','name']);
  }
  assert.equal(saved.ownerId,'original-session');
  assert.equal(saved.phone,'+524771234567');
});
test('legacy names work without migration and ambiguous or inactive registrations are not guessed',async()=>{
  const legacy={...saved};delete legacy.nameKey;
  assert.equal((await recoverAffiliate(fixture([legacy]).db,{kind:'name',value:'María López'})).code,'LEER5');
  await assert.rejects(recoverAffiliate(fixture([legacy]).db,{kind:'name',value:'MARIA LOPEZ'}),e=>e.status===404);
  await assert.rejects(recoverAffiliate(fixture([saved,{...saved,code:'OTRO'}]).db,{kind:'name',value:saved.name}),e=>e.status===409);
  await assert.rejects(recoverAffiliate(fixture([{...saved,active:false}]).db,{kind:'email',value:saved.email}),e=>e.status===404);
  await assert.rejects(recoverAffiliate(fixture().db,{kind:'email',value:'missing@example.test'}),e=>e.status===404);
});
test('invalid input never scans profiles or accepts arbitrary fields',async()=>{
  const f=fixture();
  for(const data of [{kind:'email',value:'bad'},{kind:'phone',value:'12'},{kind:'name',value:'Ma'},{kind:'name',value:'x'.repeat(121)},{kind:'ownerId',value:'original-session'},{kind:'code',value:'../x'},null])await assert.rejects(recoverAffiliate(f.db,data));
  assert.equal(f.calls.length,0);
});
test('HTTP recovery authenticates, preserves privacy and limits repeated lookups without Firebase writes',async()=>{
  const f=fixture();
  const env={FIREBASE_PROJECT_ID:'recovery-fixture',FIREBASE_API_KEY:'fixture',ALLOWED_ORIGINS:'https://shop.example.test'};
  const worker=makeWorker({serviceFactory:()=>({db:f.db}),http:async()=>Response.json({users:[{localId:'new-recovery-session'}]})});
  const request=auth=>new Request('https://worker.test/affiliates/recover',{method:'POST',headers:{Origin:'https://shop.example.test','Content-Type':'application/json',...(auth?{Authorization:'Bearer '+'r'.repeat(30)}:{})},body:JSON.stringify({kind:'email',value:saved.email})});
  assert.equal((await worker.fetch(request(false),env)).status,401);
  for(let i=0;i<10;i++){
    const r=await worker.fetch(request(true),env);assert.equal(r.status,200);
    assert.equal(r.headers.get('Cache-Control'),'no-store');
    assert.deepEqual(await r.json(),{name:saved.name,code:saved.code});
  }
  const queries=f.calls.length;
  assert.equal((await worker.fetch(request(true),env)).status,429);
  assert.equal(f.calls.length,queries);
});
