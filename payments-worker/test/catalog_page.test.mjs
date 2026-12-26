import {test} from 'node:test';
import assert from 'node:assert/strict';
import {catalogPage} from '../src/catalog_page.js';

const params={page:1,query:'historia',selection:1,order:'price-asc',shelf:'all',filters:{},likedIds:[]};
test('20 results, shared index, refresh only the changed bucket, no customer data',async()=>{
  const a='a_'+'1'.repeat(24),b='b_'+'2'.repeat(24),c='b_'+'3'.repeat(24);
  let revision=1;
  const calls=[];
  const db={get:async path=>{
    const key=path.split('/').at(-1);
    calls.push(key);
    if(key==='manifest')return {revision:'v'+revision,total:43,buckets:[a,revision===1?b:c]};
    const start=key===a?0:20;
    return {entries:Object.fromEntries(Array.from({length:start?23:20},(_,i)=>['id'+(start+i),
      {title:'Historia '+(start+i),price:43-start-i,text:'NOT_PUBLIC',category:'Libros'}]))};
  }};
  const [first,second]=await Promise.all([catalogPage(db,'test-pages',params,1),catalogPage(db,'test-pages',{...params,page:2},1)]);
  assert.equal(calls.length,3);
  assert.equal(first.ids[0],'id42');
  assert.equal(first.ids.length,20);
  assert.equal(second.ids.length,20);
  assert.equal(new Set([...first.ids,...second.ids]).size,40);
  assert.ok(!JSON.stringify(first).includes('NOT_PUBLIC'));
  const last=await catalogPage(db,'test-pages',{...params,page:3},5000);
  assert.equal(last.ids.length,3);
  assert.equal(calls.length,3);
  revision++;
  await catalogPage(db,'test-pages',params,62000);
  assert.deepEqual(calls.slice(3),['manifest',c]);
});
test('no false empty search if the index is incomplete',async()=>{
  const db={get:async()=>({revision:'v1',total:1,buckets:[]})};
  await assert.rejects(catalogPage(db,'incomplete',params),/incompleto/);
  await assert.rejects(catalogPage(db,'incomplete',{...params,page:0}),/inválida/);
});
