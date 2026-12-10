import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {affiliatePhoto,registerAffiliate,recoverAffiliate,resolveAffiliate,updateAffiliatePhoto,publicAffiliate} from '../src/affiliates.js';
import {makeWorker} from '../src/index.js';
const jpeg=fs.readFileSync(new URL('./fixtures/affiliate-avatar.jpg',import.meta.url));
const photo='data:image/jpeg;base64,'+jpeg.toString('base64');
const profile={name:'Creadora QA',email:'qa@example.test',phone:'4771234567',code:'LEER5',consent:true,termsVersion:'referrals-v2',photoDataUrl:photo};
function fixture(){
  const rows=new Map(),writes=[];
  return {rows,writes,db:{get:async path=>rows.get(path)||null,createAffiliate:async(owner,row)=>{rows.set('affiliates/'+owner,row);rows.set('affiliate_codes/'+row.code,{ownerId:owner});},set:async(path,data)=>{writes.push({path,data});rows.set(path,{...rows.get(path),...data});},query:async()=>[...rows].filter(([path])=>path.startsWith('affiliates/')).map(([,row])=>row)}};
}
test('photo validation rejects remote URLs, SVGs, broken JPEGs, excessive dimensions and oversized input',()=>{
  assert.equal(affiliatePhoto(photo),photo);assert.equal(affiliatePhoto(undefined),'');
  for(const value of ['https://example.test/photo.jpg','data:image/svg+xml;base64,PHN2Zz4=','data:image/jpeg;base64,AA==','data:image/jpeg;base64,'+'A'.repeat(48000),null])assert.throws(()=>affiliatePhoto(value));
  const big=Buffer.from(jpeg);const sof=big.indexOf(Buffer.from([255,192]));assert.ok(sof>0);big.writeUInt16BE(2048,sof+7);
  assert.throws(()=>affiliatePhoto('data:image/jpeg;base64,'+big.toString('base64')));
});
test('registration and public-code retrieval preserve the photo while payment attribution omits it',async()=>{
  const f=fixture();const created=await registerAffiliate(f.db,'creator',profile);
  assert.equal(created.photoDataUrl,photo);assert.equal(f.rows.get('affiliates/creator').photoDataUrl,photo);
  assert.equal((await recoverAffiliate(f.db,{kind:'code',value:'LEER5'})).photoDataUrl,photo);
  assert.deepEqual(await resolveAffiliate(f.db,'LEER5','buyer'),{name:profile.name,code:profile.code});
  assert.equal(publicAffiliate({...profile,photoDataUrl:'broken'},true).photoDataUrl,undefined);
});
test('only the authenticated profile owner may persist or remove its photo; unchanged photos do not write again',async()=>{
  const f=fixture();await registerAffiliate(f.db,'creator',{...profile,photoDataUrl:''});
  await assert.rejects(updateAffiliatePhoto(f.db,'other',{ownerId:'creator',photoDataUrl:photo}),e=>e.status===403);
  assert.equal((await updateAffiliatePhoto(f.db,'creator',{photoDataUrl:photo})).photoDataUrl,photo);
  assert.equal(f.writes.length,1);await updateAffiliatePhoto(f.db,'creator',{photoDataUrl:photo});assert.equal(f.writes.length,1);
  await assert.rejects(updateAffiliatePhoto(f.db,'creator',{}));
  assert.equal((await updateAffiliatePhoto(f.db,'creator',{photoDataUrl:''})).photoDataUrl,undefined);
  assert.equal(f.rows.get('affiliates/creator').photoDataUrl,'');assert.equal(f.writes.length,2);
});
test('HTTP accepts a compressed photo above 8KB only on affiliate upload routes, and reads it back',async()=>{
  const f=fixture(),env={FIREBASE_PROJECT_ID:'photo-fixture',ALLOWED_ORIGINS:'https://shop.example.test'};
  const worker=makeWorker({serviceFactory:()=>({db:f.db}),http:async()=>Response.json({users:[{localId:'creator-photo'}]})});
  const comment=Buffer.alloc(9004);comment[0]=255;comment[1]=254;comment.writeUInt16BE(9002,2);
  const largePhoto='data:image/jpeg;base64,'+Buffer.concat([jpeg.subarray(0,2),comment,jpeg.subarray(2)]).toString('base64');assert.ok(largePhoto.length>8192);
  const req=(path,data,auth=true)=>new Request('https://worker.test'+path,{method:'POST',headers:{'Content-Type':'application/json',...(auth?{Authorization:'Bearer '+'p'.repeat(30)}:{})},body:JSON.stringify(data)});
  assert.equal((await worker.fetch(req('/affiliates/photo',{photoDataUrl:photo},false),env)).status,401);
  const registered=await worker.fetch(req('/affiliates/register',{...profile,photoDataUrl:largePhoto}),env);assert.equal(registered.status,200);
  assert.equal((await registered.json()).photoDataUrl,largePhoto);
  const own=await (await worker.fetch(req('/affiliates/me',{}),env)).json();assert.equal(own.affiliate.photoDataUrl,largePhoto);
  const changed=await worker.fetch(req('/affiliates/photo',{photoDataUrl:photo}),env);assert.equal(changed.status,200);
  assert.equal((await changed.json()).photoDataUrl,photo);
  assert.equal((await worker.fetch(req('/affiliates/register',{...profile,photoDataUrl:'A'.repeat(70000)}),env)).status,413);
  assert.equal((await worker.fetch(req('/affiliates/recover',{kind:'name',value:'A'.repeat(9000)}),env)).status,413);
});
