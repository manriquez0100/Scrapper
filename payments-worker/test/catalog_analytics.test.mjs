import test from 'node:test';import assert from 'node:assert/strict';
import {recordCatalogEvent,catalogAnalytics} from '../src/catalog_analytics.js';
import {catalogPrice,quote} from '../src/domain.js';
const eventId='57d07720-3668-4b2d-aa8b-d82c796c5ff0';
test('views atomically create a dedupe event and increment only viewCount, preserving catalog price and contents',async()=>{
 let writes,commits=0;
 const db={get:async path=>path.startsWith('books/')?{price:499}:commits?{}:null,write:(path,values,condition,merge)=>({path,values,condition,merge}),call:async(path,body)=>{if(commits++)throw Object.assign(new Error('duplicate'),{status:409});writes=body.writes;}};
 assert.deepEqual(await recordCatalogEvent(db,'owner',{eventId,kind:'view',bookId:'book'}),{ok:true,duplicate:false});
 assert.equal(writes.length,2);assert.equal(writes[1].path,'books/book');assert.deepEqual(writes[1].values,{});
 assert.deepEqual(writes[1].condition,{exists:true});assert.equal(writes[1].updateTransforms[0].fieldPath,'viewCount');
 assert.deepEqual(await recordCatalogEvent(db,'owner',{eventId,kind:'view',bookId:'book'}),{ok:true,duplicate:true});
});
test('searches aggregate normalized text but retain the actual submitted title; no keystroke or empty events',async()=>{
 const batches=[];const db={write:(path,values)=>({path,values}),call:async(path,body)=>batches.push(body.writes)};
 await recordCatalogEvent(db,'owner',{eventId,kind:'search',query:'  Blanco   Nocturno  '});
 await recordCatalogEvent(db,'owner',{eventId,kind:'search',query:'blanco nocturno'});
 assert.equal(batches[0][1].path,batches[1][1].path);assert.equal(batches[0][0].values.query,'Blanco Nocturno');
 assert.equal(batches[0][1].updateTransforms[0].fieldPath,'count');
 await assert.rejects(recordCatalogEvent(db,'owner',{eventId,kind:'search',query:''}));
});
test('private report is bounded and excludes customers, supplier costs and payment data',async()=>{
 const report=await catalogAnalytics({query:async collection=>collection==='books'?[{id:'b',title:'Libro',viewCount:5,source:'buscalibre',sourcePrice:500,customer:'private'}]:[{query:'Raros',count:3,ownerId:'private'}]});
 assert.equal(report.books[0].views,5);assert.equal(report.searches[0].count,3);assert.equal(JSON.stringify(report).includes('private'),false);assert.equal(JSON.stringify(report).includes('sourcePrice'),false);
});
test('developer views and searches stay outside customer counters and use separate reports',async()=>{
 const writes=[],queries=[];
 const db={get:async()=>({title:'Libro',source:'amazon'}),write:(path,values,condition,merge)=>({path,values,condition,merge}),call:async(_,body)=>writes.push(...body.writes),query:async collection=>{queries.push(collection);return [];}};
 await recordCatalogEvent(db,'owner',{eventId,kind:'view',bookId:'book'},new Date(),'developer');
 await recordCatalogEvent(db,'owner',{eventId,kind:'search',query:'Libro'},new Date(),'developer');
 assert.equal(writes[1].path,'developer_catalog_book_views/book');
 assert.match(writes[3].path,/^developer_catalog_searches\//);
 assert.ok(writes.filter(write=>write.path.startsWith('developer_catalog_events/')).length===2);
 await catalogAnalytics(db,'developer');
 assert.deepEqual(queries,['developer_catalog_book_views','developer_catalog_searches','developer_catalog_searches']);
});
test('checkout charges the offer before expiry and the regular retail price at the exact end, never the supplier cost',()=>{
 const b={price:499,source:'buscalibre',retailRegularPrice:1067,retailOfferPrice:499,retailOfferStartedAt:'2026-12-12T18:00:00Z',retailOfferExpiresAt:'2026-12-19T18:00:00Z'};
 assert.equal(catalogPrice(b,Date.parse('2026-12-19T17:59:59Z')),499);
 assert.equal(catalogPrice(b,Date.parse(b.retailOfferExpiresAt)),1067);
});
