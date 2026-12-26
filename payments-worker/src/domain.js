import { deliveryEstimate, mexicoDate } from './delivery.js';
export function catalogPrice(b, now=Date.now()) {
  const sale=Number(b.retailOfferPrice),normal=Number(b.retailRegularPrice),end=Date.parse(b.retailOfferExpiresAt||''),start=Date.parse(b.retailOfferStartedAt||'');
  const regular=Number.isFinite(end)&&Number.isFinite(start)&&normal>sale&&sale>0?(now>=start&&now<end?sale:normal):Number(b.price??b.precio),price=Number(b.promotionPrice);
  const positive=value=>Number.isFinite(Number(value))&&Number(value)>0?Number(value):0;
  const sourceCost=positive(b.totalCostMXN)||(!['abebooks','tobeiradeoza'].includes(b.source)&&String(b.currency||'MXN').toUpperCase()==='MXN'&&positive(b.priceOriginalValue)?positive(b.priceOriginalValue)+positive(b.shippingCostMXN):0);
  return b.promotionId==='christmas-2026'&&b.promotionExpiresAt==='2026-12-21T00:00:00-06:00'
    &&now>=Date.parse('2026-12-07T00:00:00-06:00')&&now<Date.parse(b.promotionExpiresAt)
    &&(!sourceCost||price>=sourceCost)&&Number(b.promotionRegularPrice)===regular&&Number.isInteger(price)&&price>0&&price<regular&&price%100===99?price:regular;
}
export class PublicError extends Error {
  constructor(message, status = 400) { super(message); this.status = status; }
}
export function cents(value) {
  if (typeof value !== 'string' && typeof value !== 'number') throw new PublicError('Precio no confirmado.');
  const match = String(value).match(/^(\d+)(?:\.(\d+))?$/);
  if (!match) throw new PublicError('Precio no confirmado.');
  const fraction = (match[2] || '').padEnd(3, '0');
  const n = Number(match[1]) * 100 + Number(fraction.slice(0, 2)) + (Number(fraction[2]) >= 5 ? 1 : 0);
  if (!Number.isSafeInteger(n) || n <= 0 || n > 100000000) throw new PublicError('Precio no confirmado.');
  return n;
}
export const decimal = n => `${Math.floor(n / 100)}.${String(n % 100).padStart(2, '0')}`;
export const uuid = value => typeof value === 'string' && /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/.test(value);
export function validateCustomer(c) {
  const required = ['name', 'email', 'phone', 'street', 'number', 'neighborhood', 'city', 'state', 'postalCode'];
  if (!c || required.some(k => typeof c[k] !== 'string' || !c[k].trim() || c[k].length > 200)) throw new PublicError('Completa tus datos de contacto y entrega.');
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(c.email) || !/^\+?[0-9]{10,15}$/.test(c.phone) || !/^[0-9]{5}$/.test(c.postalCode) || c.country !== 'MX' || c.consent !== true) throw new PublicError('Revisa los datos y confirma la entrega en México.');
  return Object.fromEntries(required.map(k => [k, c[k].trim()]).concat([['country', 'MX'], ['consent', true], ['interior', String(c.interior || '').slice(0, 80)], ['references', String(c.references || '').slice(0, 300)]]));
}
export function quote(ids, documents, expected, clock=new Date()) {
  if (!Array.isArray(ids) || !ids.length || ids.length > 20 || ids.some(id => typeof id !== 'string' || !/^[A-Za-z0-9_-]{1,100}$/.test(id))) throw new PublicError('Selecciona entre 1 y 20 ejemplares.');
  const deliveryBaseDate=mexicoDate(clock);
  const quantities=new Map(); for(const id of ids) quantities.set(id,(quantities.get(id)||0)+1);
  const items = [...quantities].map(([id,quantity]) => {
    const b = documents.get(id);
    if (!b || b.availability === false || Number(b.stock ?? 1) <= 0) throw new PublicError('Un libro ya no está disponible. Actualiza tu selección para continuar.');
    if (/(?:abebooks|tobeira|patricksrarebooks)/i.test(String(b.source||''))) throw new PublicError('Confirma disponibilidad y precio de envío de este libro con la librería antes de pagar.',409);
    return { id, title: String(b.title || b.titulo || 'Libro').slice(0, 200), unitCents: cents(catalogPrice(b)), quantity, imageUrl: String(b.imageUrl || ''), delivery: deliveryEstimate(b.delivery||b.tiempo_entrega,deliveryBaseDate), deliveryBaseDate };
  });
  const totalCents = items.reduce((n, i) => n + i.unitCents*i.quantity, 0);
  if (!Number.isSafeInteger(expected) || totalCents !== expected) throw new PublicError('El precio cambió. Actualiza el carrito y confirma el importe.');
  return { items, totalCents };
}
export function checkoutUrl(value) {
  try { const u = new URL(value); return u.protocol === 'https:' && !u.username && !u.password && ['www.mercadopago.com.mx', 'sandbox.mercadopago.com.mx', 'www.mercadopago.com', 'sandbox.mercadopago.com'].includes(u.hostname); } catch { return false; }
}
export function paymentStatus(order, remote, collector, mode) {
  const sandbox = String(remote.id).startsWith('ORDTST');
  if (remote.id !== order.remoteOrderId || remote.external_reference !== order.id || String(remote.user_id) !== String(collector) || remote.currency !== 'MXN' || sandbox !== (mode === 'test') || order.mode !== mode || cents(remote.total_amount) !== order.totalCents) throw new PublicError('La verificación del pago no coincide con el pedido.', 409);
  if (remote.transactions?.chargebacks?.length) return 'charged_back';
  if (remote.status_detail === 'partially_refunded') return 'partially_refunded';
  if (remote.status === 'refunded') return 'refunded';
  if (remote.status === 'processed' && remote.status_detail === 'accredited') {
    if (cents(remote.total_paid_amount) !== order.totalCents) throw new PublicError('El importe acreditado no coincide.', 409);
    return 'approved';
  }
  return ({ failed: 'rejected', canceled: 'cancelled', expired: 'cancelled' })[remote.status] || 'pending';
}
export function paymentChanges(current, status, timestamp) {
  if (current.paidAt && !['approved', 'refunded', 'partially_refunded', 'charged_back'].includes(status)) return null;
  if (['refunded', 'charged_back'].includes(current.paymentStatus) && status === 'approved') return null;
  if (current.paymentStatus === status && current.paymentId === current.remoteOrderId) return null;
  const changes = { paymentStatus: status, paymentId: current.remoteOrderId, updatedAt: timestamp };
  if (['refunded', 'partially_refunded', 'charged_back'].includes(status)) changes.fulfillmentStatus = 'on_hold';
  if (status === 'approved' && !current.paidAt) Object.assign(changes, { paidAt: timestamp, notificationPending: true, alertSeen: false });
  return changes;
}
const encoder = new TextEncoder();
export async function verifySignature(secret, signature, requestId, identifier, clock = Date.now()) {
  if (!secret || !requestId || !/^ORD[A-Za-z0-9]{5,100}$/.test(identifier || '')) return false;
  const parts = Object.fromEntries((signature || '').split(',').map(v => v.trim().split('=', 2)));
  if (!/^\d{10}(?:\d{3})?$/.test(parts.ts || '') || !/^[a-f0-9]{64}$/i.test(parts.v1 || '')) return false;
  const stamp = Number(parts.ts) * (parts.ts.length === 10 ? 1000 : 1);
  if (Math.abs(clock - stamp) > 900000) return false;
  const key = await crypto.subtle.importKey('raw', encoder.encode(secret), { name: 'HMAC', hash: 'SHA-256' }, false, ['verify']);
  const bytes = Uint8Array.from(parts.v1.match(/../g), v => parseInt(v, 16));
  return crypto.subtle.verify('HMAC', key, bytes, encoder.encode(`id:${identifier.toLowerCase()};request-id:${requestId};ts:${parts.ts};`));
}
