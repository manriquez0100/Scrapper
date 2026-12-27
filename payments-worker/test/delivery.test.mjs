import test from 'node:test';
import assert from 'node:assert/strict';
import {deliveryEstimate,mexicoDate} from '../src/delivery.js';
import {quote} from '../src/domain.js';
test('business days become fixed Spanish dates on the server quote',()=>{
  const q=quote(['a'],new Map([['a',{price:899,delivery:'17 to 48 business days'}]]),89900,new Date('2026-12-10T18:00:00Z'));
  assert.equal(q.items[0].delivery,'Del 6 de enero de 2027 al 19 de febrero de 2027');
  assert.equal(q.items[0].deliveryBaseDate,'2026-12-10');
  assert.equal(q.totalCents,89900);
  assert.equal(deliveryEstimate('1 business day','2026-12-11'),'Del 16 de diciembre de 2026 al 17 de diciembre de 2026');
  assert.equal(mexicoDate(new Date('2026-12-11T02:00:00Z')),'2026-12-10');
});
