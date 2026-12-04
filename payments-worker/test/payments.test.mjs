import test from 'node:test';
import assert from 'node:assert/strict';
import { cents, quote, verifySignature, paymentChanges, paymentStatus } from '../src/domain.js';
import { Payments } from '../src/service.js';
import { makeWorker } from '../src/index.js';
import { encodeField, decodeField } from '../src/firestore.js';

const id = 'b2437a39-c20d-4744-b4db-8ed840e2b4b7';
const customer = { name: 'APRO Sandbox', email: 'qa@example.test', phone: '+12025550100', street: 'Prueba', number: '123', neighborhood: 'Centro', city: 'CDMX', state: 'CDMX', postalCode: '06000', country: 'MX', consent: true };
const env = { MP_MODE: 'test', MP_ENABLED: 'true', MP_ACCESS_TOKEN: 'test-fixture', STORE_URL: 'https://shop.example.test', FIREBASE_PROJECT_ID: 'fixture', FIREBASE_API_KEY: 'fixture', ALLOWED_ORIGINS: 'https://shop.example.test', ADMIN_TOKEN: 'a'.repeat(64), MP_WEBHOOK_SECRET: 'secret' };
class Memory {
  constructor() { this.docs = new Map([['mp_cloud_checkout_requests/owner', { ownerId: 'owner', orderId: id, bookIds: ['book'], expectedCents: 12345, customer, status: 'queued' }]]); }
  async get(path) { return this.docs.get(path) || null; }
  async books() { return new Map([['book', { title: 'Libro', price: '123.45', priceIncludesShipping: true, stock: 1 }]]); }
  async createOrder(order, jobPath, job) { if (this.docs.has('mp_orders/' + order.id)) throw Object.assign(new Error(), { status: 409 }); this.docs.set('mp_orders/' + order.id, order); this.docs.set(jobPath, job); }
  async change(path, update) { const before = await this.get(path); assert.ok(before); const changes = update(before); if (changes) this.docs.set(path, { ...before, ...changes }); return this.get(path); }
  async set(path, values) { this.docs.set(path, { ...this.docs.get(path), ...values }); }
  async query(collection) { return [...this.docs.entries()].filter(([path]) => path.startsWith(collection + '/')).map(([path, doc]) => ({ ...doc, id: path.split('/').at(-1) })); }
}
function fixture() {
  const db = new Memory(); const requests = [];
  let remote = { id: 'ORDTST123456', external_reference: id, user_id: '99', currency: 'MXN', total_amount: '123.45', total_paid_amount: '123.45', status: 'processed', status_detail: 'accredited' };
  const service = new Payments(env, db, async (url, options) => {
    requests.push({ url, options });
    if (url.endsWith('/users/me')) return Response.json({ id: 99, tags: ['test_user'] });
    if (url.endsWith('/v1/orders')) return Response.json({ id: remote.id, checkout_url: 'https://www.mercadopago.com.mx/checkout/v1/redirect?order_id=' + remote.id });
    return Response.json(remote);
  });
  return { db, service, requests, get remote() { return remote; }, set remote(value) { remote = value; } };
}
test('exact cents, published prices, stock, duplicate IDs and price changes', () => {
  assert.equal(cents('479.005'), 47901); assert.equal(cents('10'), 1000);
  for (const value of ['NaN', '-1', Infinity, 0, true]) assert.throws(() => cents(value));
  const books = new Map([['a', { price: 100, priceIncludesShipping: true, stock: 1 }]]);
  assert.equal(quote(['a'], books, 10000).totalCents, 10000);
  assert.throws(() => quote(['a', 'a'], books, 20000));
  assert.throws(() => quote(['a'], books, 9999));
  for (const shipping of [false, null, undefined]) { books.get('a').priceIncludesShipping = shipping; assert.equal(quote(['a'], books, 10000).totalCents, 10000); }
  books.get('a').stock = 0; assert.throws(() => quote(['a'], books, 10000));
  books.get('a').stock = 1; books.get('a').availability = false; assert.throws(() => quote(['a'], books, 10000));
});
test('prepare uses durable UUID idempotency and a single persisted order', async () => {
  const { service, db, requests } = fixture();
  await service.prepare('owner', id); await service.prepare('owner', id);
  const created = requests.filter(r => r.url.endsWith('/v1/orders'));
  assert.equal(created.length, 1); assert.equal(created[0].options.headers['X-Idempotency-Key'], id);
  assert.equal(JSON.parse(created[0].options.body).total_amount, '123.45');
  assert.equal((await db.get('mp_cloud_checkout_requests/owner')).status, 'ready');
  assert.equal((await db.get('mp_orders/' + id)).processor, 'cloudflare');
  await assert.rejects(service.prepare('other', id), /Solicitud/);
});
test('remote accreditation creates one event; refund cannot be undone by stale approval', async () => {
  const f = fixture(); await f.service.prepare('owner', id);
  await f.service.reconcile(id, { force: true });
  const paid = await f.db.get('mp_orders/' + id); assert.equal(paid.paymentStatus, 'approved'); assert.equal(paid.notificationPending, true);
  await f.service.reconcile(id, { force: true }); assert.equal((await f.db.get('mp_orders/' + id)).paidAt, paid.paidAt);
  f.remote = { ...f.remote, status: 'refunded' }; await f.service.reconcile(id, { force: true });
  f.remote = { ...f.remote, status: 'processed' }; await f.service.reconcile(id, { force: true });
  assert.equal((await f.db.get('mp_orders/' + id)).paymentStatus, 'refunded');
  await assert.rejects(f.service.fulfill(id, { status: 'preparing' }), /revisión/);
});
test('mismatched amount, currency, merchant, environment and buyer are rejected', async () => {
  const f = fixture(); await f.service.prepare('owner', id); const order = await f.db.get('mp_orders/' + id);
  for (const patch of [{ total_paid_amount: '1' }, { total_amount: '1' }, { currency: 'USD' }, { user_id: 'other' }, { external_reference: 'other' }, { id: 'ORDLIVE123456' }]) assert.throws(() => paymentStatus(order, { ...f.remote, ...patch }, '99', 'test'));
  assert.equal(paymentStatus(order, { ...f.remote, status: 'action_required', status_detail: 'waiting_capture' }, '99', 'test'), 'pending');
  await assert.rejects(f.service.reconcile(id, { owner: 'other' }), /encontrado/);
});
test('fulfillment requires verified payment, valid transition and tracking', async () => {
  const f = fixture(); await f.service.prepare('owner', id);
  await assert.rejects(f.service.fulfill(id, { status: 'shipped', carrier: 'QA', tracking: '123' }), /Transición/);
  await f.service.fulfill(id, { status: 'preparing' });
  await assert.rejects(f.service.fulfill(id, { status: 'shipped' }), /paquetería/);
  await f.service.fulfill(id, { status: 'shipped', carrier: 'QA', tracking: '123' });
  assert.equal((await f.db.get('mp_orders/' + id)).fulfillmentStatus, 'shipped');
});
test('HMAC accepts only correct and recent signed resource IDs', async () => {
  const ts = String(Date.now()), resource = 'ORDTST123456', rid = 'req';
  const key = await crypto.subtle.importKey('raw', new TextEncoder().encode('secret'), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  const sig = Buffer.from(await crypto.subtle.sign('HMAC', key, new TextEncoder().encode(`id:${resource.toLowerCase()};request-id:${rid};ts:${ts};`))).toString('hex');
  assert.equal(await verifySignature('secret', `ts=${ts},v1=${sig}`, rid, resource), true);
  assert.equal(await verifySignature('wrong', `ts=${ts},v1=${sig}`, rid, resource), false);
  assert.equal(await verifySignature('secret', `ts=${ts},v1=${sig}`, rid, resource, Date.now() + 1000000), false);
});
test('HTTP guards admin APIs, CORS, missing auth and invalid webhooks', async () => {
  const f = fixture(); const worker = makeWorker({ serviceFactory: () => f.service });
  assert.equal((await worker.fetch(new Request('https://worker.test/admin/orders'), env)).status, 401);
  assert.equal((await worker.fetch(new Request('https://worker.test/admin/orders', { headers: { Authorization: 'Bearer wrong' } }), env)).status, 401);
  assert.equal((await worker.fetch(new Request('https://worker.test/payments/prepare', { method: 'POST', headers: { Origin: 'https://evil.test' } }), env)).status, 403);
  assert.equal((await worker.fetch(new Request('https://worker.test/payments/prepare', { method: 'POST' }), env)).status, 401);
  assert.equal((await worker.fetch(new Request('https://worker.test/payments/webhook?data.id=ORDTST123456', { method: 'POST' }), env)).status, 401);
  assert.equal((await worker.fetch(new Request('https://worker.test/admin/orders', { headers: { Authorization: 'Bearer ' + env.ADMIN_TOKEN } }), env)).status, 200);
});
test('authenticated customer can prepare only their durable request', async () => {
  const f = fixture(); const worker = makeWorker({ serviceFactory: () => f.service, http: async () => Response.json({ users: [{ localId: 'owner' }] }) });
  const req = new Request('https://worker.test/payments/prepare', { method: 'POST', headers: { Origin: 'https://shop.example.test', Authorization: 'Bearer ' + 't'.repeat(30), 'Content-Type': 'application/json' }, body: JSON.stringify({ orderId: id, totalCents: 1, paymentStatus: 'approved' }) });
  const response = await worker.fetch(req, env); assert.equal(response.status, 200); assert.equal(response.headers.get('Access-Control-Allow-Origin'), 'https://shop.example.test');
  assert.equal((await f.db.get('mp_orders/' + id)).totalCents, 12345); assert.equal((await f.db.get('mp_orders/' + id)).paymentStatus, 'pending');
});
test('Firestore fields preserve timestamps, exact integer cents and nested deliveries', () => {
  const value = { total: 12345, paid: true, customer, items: [{ title: 'Libro', unitCents: 12345 }], createdAt: new Date('2026-12-04T00:00:00Z') };
  const decoded = decodeField(encodeField(value)); assert.equal(decoded.total, 12345); assert.equal(decoded.createdAt, value.createdAt.toISOString()); assert.deepEqual(decoded.customer, customer);
  assert.equal(paymentChanges({ paymentStatus: 'approved', paidAt: 'once', paymentId: 'same', remoteOrderId: 'same' }, 'approved', 'now'), null);
});
