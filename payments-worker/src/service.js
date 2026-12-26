import { PublicError, cents, decimal, uuid, validateCustomer, quote, checkoutUrl, paymentStatus, paymentChanges } from './domain.js';
import { Firestore } from './firestore.js';
import { resolveAffiliate, AFFILIATE_COMMISSION_CENTS, AFFILIATE_TERMS } from './affiliates.js';
let merchantCache;
export class Payments {
  constructor(env, db = new Firestore(env), http = (input, options) => fetch(input, options)) { this.env = env; this.db = db; this.http = http; }
  get jobsCollection() { return `mp_cloud_jobs_${this.env.MP_MODE}`; }
  async api(path, body, headers = {}) {
    if (!this.env.MP_ACCESS_TOKEN) throw new PublicError('El servicio de pagos aún no está configurado.', 503);
    const r = await this.http('https://api.mercadopago.com' + path, { method: body ? 'POST' : 'GET', headers: { Authorization: 'Bearer ' + this.env.MP_ACCESS_TOKEN, 'Content-Type': 'application/json', ...headers }, body: body ? JSON.stringify(body) : undefined, signal: AbortSignal.timeout(20000) });
    if (!r.ok) throw new PublicError('Mercado Pago no respondió correctamente. Reintenta.', 502);
    return r.json();
  }
  async merchant() {
    if (merchantCache?.token === this.env.MP_ACCESS_TOKEN && merchantCache.expires > Date.now()) return merchantCache.id;
    const me = await this.api('/users/me');
    if (!['live', 'test'].includes(this.env.MP_MODE) || Boolean(me.tags?.includes('test_user')) !== (this.env.MP_MODE === 'test')) throw new PublicError('Las credenciales no corresponden al entorno de pagos.', 503);
    merchantCache = { token: this.env.MP_ACCESS_TOKEN, id: String(me.id), expires: Date.now() + 300000 };
    return merchantCache.id;
  }
  async prepare(owner, id) {
    if (this.env.MP_ENABLED !== 'true') throw new PublicError('Los pagos directos aún no están habilitados.', 503);
    if (!uuid(id)) throw new PublicError('Pedido inválido.');
    await this.merchant();
    const path = 'mp_cloud_checkout_requests/' + owner;
    const request = await this.db.get(path);
    if (!request || request.ownerId !== owner || request.orderId !== id) throw new PublicError('Solicitud no encontrada para esta sesión.', 404);
    let order = await this.db.get('mp_orders/' + id);
    if (request.status === 'error') throw new PublicError(request.message || 'Revisa los datos del pedido.');
    try {
      if (!order) {
        const customer = validateCustomer(request.customer);
        // Validate IDs before constructing document paths.
        if (!Array.isArray(request.bookIds) || request.bookIds.length > 20 || request.bookIds.some(v => typeof v !== 'string' || !/^[A-Za-z0-9_-]{1,100}$/.test(v))) throw new PublicError('Selección de libros inválida.');
        const quoted = quote(request.bookIds, await this.db.books(request.bookIds), request.expectedCents);
        const affiliate = await resolveAffiliate(this.db, request.affiliateCode, owner, customer);
        order = { id, ownerId: owner, ...quoted, customer, createdAt: new Date(), currency: 'MXN', paymentStatus: 'pending', fulfillmentStatus: 'new', mode: this.env.MP_MODE, processor: 'cloudflare', alertSeen: false };
        if (affiliate) order.affiliate = { ...affiliate, commissionCents: AFFILIATE_COMMISSION_CENTS, termsVersion: AFFILIATE_TERMS };
        try { await this.db.createOrder(order, this.jobsCollection + '/' + id, { orderId: id, ownerId: owner, nextCheckAt: new Date(Date.now() + 300000), createdAt: new Date() }); }
        catch (e) { if (e.status !== 409) throw e; order = await this.db.get('mp_orders/' + id); }
      }
      if (!order || order.ownerId !== owner || order.mode !== this.env.MP_MODE || order.processor !== 'cloudflare') throw new PublicError('El pedido pertenece a otra sesión o entorno.', 409);
      if (!order.remoteOrderId) {
        const url = new URL(this.env.STORE_URL);
        if (url.protocol !== 'https:') throw new PublicError('La dirección pública de la tienda requiere HTTPS.', 503);
        const returnUrl = `${url.origin}${url.pathname.replace(/\/$/, '')}/?pedido=${id}`;
        const remote = await this.api('/v1/orders', { type: 'online', processing_mode: 'manual', total_amount: decimal(order.totalCents), external_reference: id, expiration_time: 'PT30M', payer: { email: order.customer.email }, items: order.items.map(i => ({ external_code: i.id, title: i.title, unit_price: decimal(i.unitCents), quantity: i.quantity })), config: { online: { success_url: returnUrl, failure_url: returnUrl, pending_url: returnUrl, auto_return: 'approved' } } }, { 'X-Idempotency-Key': id });
        if (!checkoutUrl(remote.checkout_url) || !/^ORD[A-Za-z0-9]{5,100}$/.test(remote.id || '') || remote.id.startsWith('ORDTST') !== (this.env.MP_MODE === 'test')) throw new PublicError('Mercado Pago no devolvió una orden válida.', 502);
        order = await this.db.change('mp_orders/' + id, current => current.remoteOrderId ? null : { api: 'orders', preferenceId: remote.id, remoteOrderId: remote.id, checkoutUrl: remote.checkout_url, expiresAt: new Date(Date.now() + 1800000), updatedAt: new Date() });
      }
      await this.db.change(path, current => current.orderId === id && current.status !== 'ready' ? { status: 'ready', message: 'Pedido preparado. Revisa el total y continúa en Mercado Pago.', updatedAt: new Date() } : null);
      return { ok: true, orderId: id, mode: order.mode };
    } catch (e) {
      if (e instanceof PublicError && e.status === 400) await this.db.change(path, current => current.orderId === id ? { status: 'error', message: e.message, updatedAt: new Date() } : null);
      throw e;
    }
  }
  async reconcile(id, { owner, force = false, remote } = {}) {
    const path = 'mp_orders/' + id;
    const order = await this.db.get(path);
    if (!order || (owner && order.ownerId !== owner)) throw new PublicError('Pedido no encontrado.', 404);
    if (order.mode !== this.env.MP_MODE || order.processor !== 'cloudflare') throw new PublicError('Pedido de otro entorno.', 409);
    if (!order.remoteOrderId) return order;
    if (!force && Date.now() - Date.parse(order.lastVerifiedAt || '1970-01-01') < 30000) return order;
    if (!force) {
      const lease = crypto.randomUUID();
      const claimed = await this.db.change(path, current => Date.parse(current.syncLeaseUntil || '1970-01-01') > Date.now() ? null : { syncLeaseToken: lease, syncLeaseUntil: new Date(Date.now() + 30000) });
      if (claimed.syncLeaseToken !== lease) return order;
    }
    const collector = await this.merchant();
    const resource = remote || await this.api('/v1/orders/' + order.remoteOrderId);
    const status = paymentStatus(order, resource, collector, this.env.MP_MODE);
    const updated = await this.db.change(path, current => {
      if (current.remoteOrderId !== resource.id) throw new PublicError('La orden cambió.', 409);
      return { ...(paymentChanges(current, status, new Date()) || {}), lastVerifiedAt: new Date() };
    });
    const terminal = ['refunded', 'charged_back', 'cancelled', 'rejected'].includes(updated.paymentStatus);
    const old = Date.now() - Date.parse(updated.createdAt) > 90 * 86400000;
    await this.db.set(this.jobsCollection + '/' + id, { orderId: id, ownerId: updated.ownerId, nextCheckAt: new Date(terminal || old ? '2100-01-01' : Date.now() + (updated.paymentStatus === 'approved' ? 21600000 : 900000)) });
    return updated;
  }
  async webhook(identifier) {
    const remote = await this.api('/v1/orders/' + identifier);
    if (!uuid(remote.external_reference)) return;
    const order = await this.db.get('mp_orders/' + remote.external_reference);
    if (!order || order.processor !== 'cloudflare') return;
    if (!order.remoteOrderId) throw new PublicError('El pedido todavía se está preparando.', 503);
    await this.reconcile(order.id, { force: true, remote });
  }
  async tick() {
    if (!this.env.FIREBASE_SERVICE_ACCOUNT || !this.env.MP_ACCESS_TOKEN) return;
    const jobs = await this.db.query(this.jobsCollection, { fieldFilter: { field: { fieldPath: 'nextCheckAt' }, op: 'LESS_THAN_OR_EQUAL', value: { timestampValue: new Date().toISOString() } } }, [{ field: { fieldPath: 'nextCheckAt' }, direction: 'ASCENDING' }], 20);
    for (const job of jobs) {
      try {
        const order = await this.db.get('mp_orders/' + job.id);
        if (order && !order.remoteOrderId) await this.prepare(job.ownerId, job.id);
        else await this.reconcile(job.id, { force: true });
      } catch { /* Durable job remains due; the next trigger retries without logging private data. */ }
    }
  }
  async fulfill(id, data) {
    if (!['preparing', 'shipped', 'delivered'].includes(data.status) || typeof (data.carrier ?? '') !== 'string' || typeof (data.tracking ?? '') !== 'string' || (data.carrier || '').length > 80 || (data.tracking || '').length > 120) throw new PublicError('Datos de envío inválidos.');
    // Every fulfillment transition rechecks the actual provider before recording it.
    await this.reconcile(id, { force: true });
    return this.db.change('mp_orders/' + id, current => {
      if (current.paymentStatus !== 'approved' || current.paymentReview) throw new PublicError('El pago requiere revisión antes de preparar el envío.', 409);
      if (!({ new: ['preparing'], preparing: ['shipped'], shipped: ['delivered'] })[current.fulfillmentStatus]?.includes(data.status)) throw new PublicError('Transición de envío no permitida.', 409);
      if (data.status === 'shipped' && (!data.carrier?.trim() || !data.tracking?.trim())) throw new PublicError('Indica paquetería y número de guía.');
      return { fulfillmentStatus: data.status, ...(data.status === 'shipped' ? { carrier: data.carrier.trim(), tracking: data.tracking.trim() } : {}), updatedAt: new Date() };
    });
  }
}
