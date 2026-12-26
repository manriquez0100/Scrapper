import { PublicError } from './domain.js';
const encoder = new TextEncoder();
let oauthCache;
const b64url = bytes => btoa(String.fromCharCode(...bytes)).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '');
export const decodeField = f => f.nullValue !== undefined ? null : f.stringValue ?? f.booleanValue ?? f.timestampValue ?? (f.integerValue !== undefined ? Number(f.integerValue) : f.doubleValue !== undefined ? f.doubleValue : f.arrayValue ? (f.arrayValue.values || []).map(decodeField) : Object.fromEntries(Object.entries(f.mapValue?.fields || {}).map(([k, v]) => [k, decodeField(v)])));
export function encodeField(v) {
  if (v === null) return { nullValue: null };
  if (v instanceof Date) return { timestampValue: v.toISOString() };
  if (typeof v === 'string') return { stringValue: v };
  if (typeof v === 'boolean') return { booleanValue: v };
  if (typeof v === 'number') return Number.isSafeInteger(v) ? { integerValue: String(v) } : { doubleValue: v };
  if (Array.isArray(v)) return { arrayValue: { values: v.map(encodeField) } };
  return { mapValue: { fields: encodeFields(v) } };
}
export const encodeFields = obj => Object.fromEntries(Object.entries(obj).map(([k, v]) => [k, encodeField(v)]));
function document(doc) {
  return doc?.fields ? { ...Object.fromEntries(Object.entries(doc.fields).map(([k, v]) => [k, decodeField(v)])), _updateTime: doc.updateTime, _name: doc.name } : null;
}
export async function accessToken(env, http, scope='https://www.googleapis.com/auth/datastore') {
  const sa = JSON.parse(env.FIREBASE_SERVICE_ACCOUNT || '{}');
  if (sa.project_id !== env.FIREBASE_PROJECT_ID || !sa.client_email || !sa.private_key) throw new PublicError('Falta configurar el servicio de pagos.', 503);
  if (oauthCache?.email === sa.client_email && oauthCache.scope===scope && oauthCache.expires > Date.now()) return oauthCache.token;
  const t = Math.floor(Date.now() / 1000);
  const header = b64url(encoder.encode(JSON.stringify({ alg: 'RS256', typ: 'JWT' })));
  const payload = b64url(encoder.encode(JSON.stringify({ iss: sa.client_email, scope, aud: 'https://oauth2.googleapis.com/token', iat: t, exp: t + 3600 })));
  const key = await crypto.subtle.importKey('pkcs8', Uint8Array.from(atob(sa.private_key.replace(/-----[^-]+-----|\s/g, '')), c => c.charCodeAt(0)), { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['sign']);
  const assertion = `${header}.${payload}.${b64url(new Uint8Array(await crypto.subtle.sign('RSASSA-PKCS1-v1_5', key, encoder.encode(`${header}.${payload}`))))}`;
  const r = await http('https://oauth2.googleapis.com/token', { method: 'POST', body: new URLSearchParams({ grant_type: 'urn:ietf:params:oauth:grant-type:jwt-bearer', assertion }), signal: AbortSignal.timeout(15000) });
  if (!r.ok) throw new PublicError('No se pudo autenticar el almacenamiento de pagos.', 503);
  const data = await r.json();
  oauthCache = { email: sa.client_email, scope, token: data.access_token, expires: Date.now() + 3300000 };
  return data.access_token;
}
export class Firestore {
  constructor(env, http = (input, options) => fetch(input, options)) {
    this.env = env; this.http = http;
    this.root = `projects/${env.FIREBASE_PROJECT_ID}/databases/(default)/documents`;
    this.base = 'https://firestore.googleapis.com/v1/' + this.root;
  }
  async call(path, body, method = body ? 'POST' : 'GET') {
    const r = await this.http(this.base + path, { method, headers: { Authorization: 'Bearer ' + await accessToken(this.env, this.http), 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined, signal: AbortSignal.timeout(20000) });
    if (r.status === 404) return null;
    if ([409, 412].includes(r.status)) throw new PublicError('El pedido cambió. Reintenta.', 409);
    if (!r.ok) throw new PublicError('No se pudo sincronizar el pedido. Reintenta.', 503);
    return r.json();
  }
  async get(path) { return document(await this.call('/' + path)); }
  write(path, data, precondition, merge = false) {
    return { update: { name: this.root + '/' + path, fields: encodeFields(data) }, ...(merge ? { updateMask: { fieldPaths: Object.keys(data) } } : {}), ...(precondition ? { currentDocument: precondition } : {}) };
  }
  async createOrder(order, jobPath, job) {
    await this.call(':commit', { writes: [this.write('mp_orders/' + order.id, order, { exists: false }), this.write(jobPath, job)] });
  }
  async createAffiliate(owner, profile) {
    await this.call(':commit', { writes: [
      this.write('affiliates/' + owner, profile, { exists: false }),
      this.write('affiliate_codes/' + profile.code, { ownerId: owner }, { exists: false }),
    ] });
  }
  async set(path, values) { await this.call(':commit', { writes: [this.write(path, values, undefined, true)] }); }
  async change(path, update) {
    for (let i = 0; i < 4; i++) {
      const current = await this.get(path);
      if (!current) throw new PublicError('Pedido no encontrado.', 404);
      const values = update(current);
      if (!values) return current;
      try {
        await this.call(':commit', { writes: [this.write(path, values, { updateTime: current._updateTime }, true)] });
        return { ...current, ...values };
      } catch (e) { if (e.status !== 409 || i === 3) throw e; }
    }
  }
  async books(ids) {
    const data = await this.call(':batchGet', { documents: ids.map(id => this.root + '/books/' + id) });
    return new Map((data || []).filter(v => v.found).map(v => [v.found.name.split('/').at(-1), document(v.found)]));
  }
  async shippedBookUnits(collection) {
    const filter = { from: [{ collectionId: collection }], where: { fieldFilter: {
      field: { fieldPath: 'status' }, op: 'IN',
      value: { arrayValue: { values: ['en_envio', 'entregado'].map(stringValue => ({ stringValue })) } },
    } } };
    try {
      const result = await this.call(':runAggregationQuery', { structuredAggregationQuery: {
        structuredQuery: filter, aggregations: [{ alias: 'units', sum: { field: { fieldPath: 'quantity' } } }],
      } });
      const units = result?.find(row => row.result)?.result?.aggregateFields?.units?.integerValue;
      if (typeof units === 'string' && /^\d+$/.test(units) && Number.isSafeInteger(Number(units))) return Number(units);
    } catch { /* Legacy databases may not have the composite index. */ }
    // Only request quantities, never order documents with customer data.
    // Do not display a partial count if the safety cap is reached.
    const limit = 501;
    const result = await this.call(':runQuery', { structuredQuery: { ...filter, limit,
      select: { fields: [{ fieldPath: 'quantity' }] },
    } });
    const rows = (result || []).filter(row => row.document);
    if (rows.length === limit) return null;
    return rows.reduce((sum, row) => {
      const value = row.document.fields?.quantity?.integerValue;
      if (value === undefined) return row.document.fields?.quantity ? NaN : sum + 1;
      const quantity = Number(value);
      return Number.isSafeInteger(quantity) && quantity > 0 ? sum + quantity : NaN;
    },0);
  }
  async query(collection, filter, orderBy, limit = 20, startAt) {
    const data = await this.call(':runQuery', { structuredQuery: { from: [{ collectionId: collection }], ...(filter ? { where: filter } : {}), ...(orderBy ? { orderBy } : {}), ...(startAt ? { startAt } : {}), limit } });
    return (data || []).filter(v => v.document).map(v => ({ ...document(v.document), id: v.document.name.split('/').at(-1) }));
  }
}
