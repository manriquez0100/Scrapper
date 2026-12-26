import { PublicError, uuid } from './domain.js';

export const SALE_STATES = ['preparando', 'en_envio', 'entregado'];
export const SALE_STORES = ['buscalibre', 'amazon', 'mercadolibre', 'abebooks', 'gandhi', 'tobeiradeoza', 'libreroenandanzas', 'valhalla', 'patricksrarebooks'];
const encoder = new TextEncoder();
const normalize = value => String(value || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
const hash = async value => [...new Uint8Array(await crypto.subtle.digest('SHA-256', encoder.encode(value)))].map(n => n.toString(16).padStart(2, '0')).join('');
const coverCache = new Map();
function coverUrl(value, strict = false) {
  if (!value) return '';
  try {
    if (typeof value !== 'string' || value.length > 2048) throw new Error();
    const url = new URL(value.trim());
    if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) throw new Error();
    return url.href;
  } catch { if (strict) throw new PublicError('La portada debe ser una URL de imagen http o https válida.'); return ''; }
}
function text(value, label, max = 200) {
  if (typeof value !== 'string' || !value.trim() || value.trim().length > max) throw new PublicError(`Revisa ${label}.`);
  return value.trim();
}
function money(value, positive = false) {
  if (!['number', 'string'].includes(typeof value) || !/^\d+(?:\.\d{1,2})?$/.test(String(value))) throw new PublicError('Los importes deben tener hasta dos decimales.');
  const cents = Math.round(Number(value) * 100);
  if (!Number.isSafeInteger(cents) || cents < (positive ? 1 : 0) || cents > 100000000) throw new PublicError('Importe fuera de rango.');
  return cents;
}
function quantity(value) {
  const n = Number(value ?? 1);
  if (!Number.isInteger(n) || n < 1 || n > 100 || !['number', 'string', 'undefined'].includes(typeof value)) throw new PublicError('Indica entre 1 y 100 ejemplares.');
  return n;
}
function date(value, required = false) {
  if (!value && !required) return '';
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value) || !Number.isFinite(Date.parse(value)) || new Date(value).toISOString().slice(0, 10) !== value) throw new PublicError('Indica una fecha válida.');
  return value;
}
export function validateSale(body) {
  if (!body || !SALE_STATES.includes(body.status)) throw new PublicError('Selecciona preparando, en envío o entregado.');
  if (body.store !== undefined && !SALE_STORES.includes(body.store)) throw new PublicError('Selecciona una tienda de compra válida.');
  const units = quantity(body.quantity), unitCostCents = money(body.cost), unitSaleCents = money(body.salePrice, true), unitExpensesCents = money(body.expenses ?? 0);
  const costCents = unitCostCents * units, saleCents = unitSaleCents * units, expensesCents = unitExpensesCents * units;
  return { customerName: text(body.customerName, 'el nombre del cliente'), bookTitle: text(body.bookTitle, 'el título', 300), imageUrl: coverUrl(body.imageUrl, true), store: body.store || '',
    quantity: units, unitCostCents, unitSaleCents, unitExpensesCents, costCents, saleCents, expensesCents, profitCents: saleCents - costCents - expensesCents,
    soldOn: date(body.soldOn, true), estimatedArrival: date(body.estimatedArrival, body.status === 'en_envio'), status: body.status };
}
async function keysFor(sale) {
  const title = normalize(sale.bookTitle), words = title.split(' '), values = new Set([normalize(sale.customerName), title, normalize(sale.folio)]);
  for (let i = 0; i < words.length && values.size < 40; i++) for (let n = 1; n <= 4 && i + n <= words.length && values.size < 40; n++) {
    const phrase = words.slice(i, i + n).join(' '); if (phrase.length >= 3) values.add(phrase);
  }
  return Promise.all([...values].filter(v => v.length >= 3).map(hash));
}
export function publicSale(sale) {
  const parts = sale.customerName.trim().split(/\s+/);
  const customerLabel = parts.map(p => p[0].toLocaleUpperCase('es-MX') + '.').join(' ');
  return { folio: sale.folio, bookTitle: sale.bookTitle, imageUrl: coverUrl(sale.imageUrl), customerName: sale.customerName.trim(), customerLabel, status: sale.status,
    quantity: sale.quantity || 1, estimatedArrival: sale.estimatedArrival, soldOn: sale.soldOn, deliveredAt: sale.deliveredAt || null, updatedAt: sale.updatedAt };
}
function summaryDelta(stats, old, sale) {
  const result = { count: Number(stats?.count || 0) + (old ? 0 : 1), units: Number(stats?.units ?? stats?.count ?? 0) - (old ? Number(old.quantity || 1) : 0) + sale.quantity };
  for (const field of ['costCents', 'saleCents', 'expensesCents', 'profitCents']) result[field] = Number(stats?.[field] || 0) - Number(old?.[field] || 0) + sale[field];
  return { ...result, updatedAt: sale.updatedAt };
}
export class Sales {
  constructor(db, mode = 'live') { this.db = db; this.privateCollection = mode === 'test' ? 'test_sales_ledger' : 'sales_ledger'; this.publicCollection = mode === 'test' ? 'test_sales_public' : 'sales_public'; this.statsPath = this.privateCollection + '_stats/all'; }
  async catalogCover(title, bookId) {
    const key = (this.db.env?.FIREBASE_PROJECT_ID || '') + ':' + (bookId || title);
    const cached = coverCache.get(key);
    if (cached && cached.until > Date.now()) return cached.url;
    try {
      // Catalog IDs are SHA-256(title)[:24]. Read one book, never scan the catalog.
      const id = bookId && /^[A-Za-z0-9_-]{1,100}$/.test(bookId) ? bookId : (await hash(title.trim().replace(/\s+/g, ' '))).slice(0, 24);
      const book = await this.db.get('books/' + id);
      const url = coverUrl(book?.imageUrl || book?.image_url || book?.portada || book?.imageUrls?.[0]);
      if (url) {
        if (coverCache.size >= 200) coverCache.clear();
        coverCache.set(key, { url, until: Date.now() + 300000 });
      }
      return url;
    } catch { return ''; } // Missing cover must not prevent recording or tracking a sale.
  }
  async save(id, body) {
    if (!uuid(id)) throw new PublicError('Registro de venta inválido.');
    const input = validateSale(body), path = this.privateCollection + '/' + id;
    // A payment import uses a deterministic item ID, avoiding duplicate income.
    let paymentOrderId = '', paymentItemId = '';
    if (body.paymentOrderId) {
      if (!uuid(body.paymentOrderId) || typeof body.paymentItemId !== 'string') throw new PublicError('Referencia de compra inválida.');
      const order = await this.db.get('mp_orders/' + body.paymentOrderId);
      const item = order?.items?.find(i => i.id === body.paymentItemId);
      if (!order || order.mode !== 'live' || order.paymentStatus !== 'approved' || order.paymentReview || !item) throw new PublicError('La compra debe tener un pago real aprobado.', 409);
      const digest = await hash(body.paymentOrderId + ':' + body.paymentItemId);
      const expected = `${digest.slice(0, 8)}-${digest.slice(8, 12)}-${digest.slice(12, 16)}-${digest.slice(16, 20)}-${digest.slice(20, 32)}`;
      if (expected !== id) throw new PublicError('La referencia del registro no coincide.', 409);
      input.quantity = quantity(item.quantity); input.unitSaleCents = item.unitCents; input.saleCents = item.unitCents * input.quantity;
      input.costCents = input.unitCostCents * input.quantity; input.expensesCents = input.unitExpensesCents * input.quantity;
      input.bookTitle = item.title; input.customerName = order.customer.name;
      input.imageUrl = input.imageUrl || coverUrl(item.imageUrl) || await this.catalogCover(item.title, item.id);
      input.profitCents = input.saleCents - input.costCents - input.expensesCents;
      paymentOrderId = body.paymentOrderId; paymentItemId = body.paymentItemId;
    }
    for (let attempt = 0; attempt < 4; attempt++) {
      const [old, stats] = await Promise.all([this.db.get(path), this.db.get(this.statsPath)]);
      if (old && body.version !== old._updateTime) throw new PublicError('Esta venta ya está registrada o cambió. Actualiza la lista antes de editarla.', 409);
      if (!old && body.version) throw new PublicError('La venta ya no existe. Actualiza la lista.', 409);
      if (old?.paymentOrderId && (old.paymentOrderId !== paymentOrderId || old.paymentItemId !== paymentItemId)) throw new PublicError('Conserva la referencia de la compra original.', 409);
      const imageUrl = input.imageUrl || (old?.bookTitle === input.bookTitle ? coverUrl(old.imageUrl) : '') || await this.catalogCover(input.bookTitle);
      const timestamp = new Date();
      const sale = { id, folio: old?.folio || 'LBM-' + id.replaceAll('-', '').slice(0, 10).toUpperCase(), ...input, imageUrl,
        store: body.store === undefined ? old?.store || '' : input.store,
        paymentOrderId, paymentItemId, createdAt: old?.createdAt || timestamp, updatedAt: timestamp,
        deliveredAt: input.status === 'entregado' ? old?.deliveredAt || timestamp : null };
      const projection = { ...publicSale(sale), searchKeys: await keysFor(sale) };
      const summary = summaryDelta(stats, old, sale);
      try {
        await this.db.call(':commit', { writes: [
          this.db.write(path, sale, old ? { updateTime: old._updateTime } : { exists: false }),
          this.db.write(this.statsPath, summary, stats ? { updateTime: stats._updateTime } : { exists: false }),
          this.db.write(this.publicCollection + '/' + id, projection),
        ] });
        return { ok: true, id, folio: sale.folio };
      } catch (e) { if (e.status !== 409 || attempt === 3) throw e; }
    }
  }
  async list(after) {
    const orderBy = [{ field: { fieldPath: 'createdAt' }, direction: 'DESCENDING' }, { field: { fieldPath: '__name__' }, direction: 'DESCENDING' }];
    let cursor;
    if (after) {
      if (!uuid(after)) throw new PublicError('Página inválida.');
      const previous = await this.db.get(this.privateCollection + '/' + after);
      if (!previous) throw new PublicError('Página no encontrada.', 404);
      cursor = { values: [{ timestampValue: new Date(previous.createdAt).toISOString() }, { referenceValue: previous._name }], before: false };
    }
    const [rows, summary] = await Promise.all([this.db.query(this.privateCollection, null, orderBy, 51, cursor), this.db.get(this.statsPath)]);
    return { sales: rows.slice(0, 50).map(({ _name, _updateTime, ...row }) => ({ ...row, version: _updateTime })),
      nextCursor: rows.length > 50 ? rows[49].id : '', summary: summary ? (({ _name, _updateTime, ...s }) => s)(summary) : { count: 0, units: 0, costCents: 0, saleCents: 0, expensesCents: 0, profitCents: 0 } };
  }
  async get(id) {
    if (!uuid(id)) throw new PublicError('Registro de venta inválido.');
    const row = await this.db.get(this.privateCollection + '/' + id);
    if (!row) throw new PublicError('Venta no encontrada.', 404);
    const { _name, _updateTime, ...sale } = row;
    return { ...sale, id, version: _updateTime };
  }
  async search(query) {
    const normalized = normalize(text(query, 'el nombre, título o folio', 300));
    if (normalized.length < 3) throw new PublicError('Escribe al menos 3 caracteres.');
    const rows = await this.db.query(this.publicCollection, { fieldFilter: { field: { fieldPath: 'searchKeys' }, op: 'ARRAY_CONTAINS', value: { stringValue: await hash(normalized) } } }, null, 11);
    // Only the customer name is added; contact details and financial fields stay private.
    return { orders: await Promise.all(rows.slice(0, 10).map(async row => {
      // Older projections stored initials only. Resolve the recorded name without
      // changing the sale, profit totals or existing search keys.
      const legacy = row.customerName ? null : await this.db.get(this.privateCollection + '/' + row.id);
      return { folio: row.folio, bookTitle: row.bookTitle,
        imageUrl: coverUrl(row.imageUrl) || await this.catalogCover(row.bookTitle),
        customerName: String(row.customerName || legacy?.customerName || ''), customerLabel: row.customerLabel, quantity: row.quantity || legacy?.quantity || 1,
        status: row.status, estimatedArrival: row.estimatedArrival, soldOn: row.soldOn, deliveredAt: row.deliveredAt || null, updatedAt: row.updatedAt };
    })), more: rows.length > 10 };
  }
}
