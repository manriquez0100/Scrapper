import test from 'node:test';
import assert from 'node:assert/strict';
import {catalogPrice,quote} from '../src/domain.js';
const b={title:'Libro',price:899,stock:1,promotionId:'christmas-2026',promotionRegularPrice:899,promotionPrice:799,promotionExpiresAt:'2026-12-21T00:00:00-06:00'};
test('seasonal price is authoritative, expires and ignores changed bases',()=>{
 const active=Date.parse('2026-12-20T23:59:59-06:00');
 assert.equal(catalogPrice(b,active),799);
 assert.equal(catalogPrice(b,Date.parse(b.promotionExpiresAt)),899);
 assert.equal(catalogPrice({...b,price:999},active),999);
 assert.equal(catalogPrice({...b,totalCostMXN:850},active),899);
 assert.equal(catalogPrice({...b,promotionPrice:800},active),899);
 const old=Date.now;Date.now=()=>active;
 try{assert.equal(quote(['b'],new Map([['b',b]]),79900).totalCents,79900);assert.throws(()=>quote(['b'],new Map([['b',b]]),69900));}finally{Date.now=old;}
});
test('marketplace introductory offers use the stored sale, then the actual own regular price',()=>{
 const active=Date.parse('2026-12-12T18:00:00Z'),end=Date.parse('2026-12-19T18:00:00Z');
 for(const source of ['amazon','mercadolibre','valhalla']){
  const own={title:'Libro',source,price:700,stock:1,totalCostMXN:500,retailOfferPrice:700,retailRegularPrice:800,retailOfferStartedAt:new Date(active).toISOString(),retailOfferExpiresAt:new Date(end).toISOString()};
  assert.equal(catalogPrice(own,active),700);assert.equal(catalogPrice(own,end),800);
  const old=Date.now;Date.now=()=>active;
  try{assert.equal(quote(['b'],new Map([['b',own]]),70000).totalCents,70000);assert.throws(()=>quote(['b'],new Map([['b',own]]),80000));}finally{Date.now=old;}
  Date.now=()=>end;
  try{assert.equal(quote(['b'],new Map([['b',own]]),80000).totalCents,80000);assert.throws(()=>quote(['b'],new Map([['b',own]]),70000));}finally{Date.now=old;}
 }
});
