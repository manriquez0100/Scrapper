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
export function quote(ids, documents, expected) {
  if (!Array.isArray(ids) || !ids.length || ids.length > 20 || new Set(ids).size !== ids.length || ids.some(id => typeof id !== 'string' || !/^[A-Za-z0-9_-]{1,100}$/.test(id))) throw new PublicError('Selecciona entre 1 y 20 libros distintos.');
  const items = ids.map(id => {
    const b = documents.get(id);
    if (!b || b.availability === false || Number(b.stock ?? 1) <= 0 || b.priceIncludesShipping !== true) throw new PublicError('Un libro requiere confirmar disponibilidad o envío. Escríbenos antes de pagar.');
    return { id, title: String(b.title || b.titulo || 'Libro').slice(0, 200), unitCents: cents(b.price ?? b.precio), quantity: 1, imageUrl: String(b.imageUrl || ''), delivery: String(b.delivery || b.tiempo_entrega || 'Por confirmar') };
  });
  const totalCents = items.reduce((n, i) => n + i.unitCents, 0);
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
