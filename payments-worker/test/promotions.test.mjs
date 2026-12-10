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
