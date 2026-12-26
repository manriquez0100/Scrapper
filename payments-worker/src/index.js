import { PublicError, uuid, verifySignature } from './domain.js';
import { Payments } from './service.js';
import { Sales } from './sales.js';
import { publicAffiliate, registerAffiliate, resolveAffiliate, recoverAffiliate, updateAffiliatePhoto } from './affiliates.js';
import { coverResponse } from './cover_proxy.js';
import { storefrontStats } from './storefront_stats.js';
import { catalogPage } from './catalog_page.js';
import { analyticsLimit,recordCatalogEvent,catalogAnalytics } from './catalog_analytics.js';
import {recordStoreActivity,storeActivityReport} from './store_activity.js';
import {testimonialLikes,likeTestimonial} from './testimonial_likes.js';
import {enqueueSearch,searchStatus,searchContact,searchBooks,searchPush} from './search_queue.js';
import {deliverSearchPush} from './search_push.js';
import {receiveMetaWebhook,verifyMetaSubscription} from './meta_webhook.js';
import {deliverMetaSlack} from './meta_slack.js';
const identities = new Map();
const recoveryAttempts = new Map();
async function verifyDeveloperSession(token,secret){
  const match=typeof token==='string'&&token.match(/^(\d{10})\.([a-f0-9]{64})$/);
  if(!match||Number(match[1])*1000<Date.now()||Number(match[1])*1000>Date.now()+12*3600000+60000||!secret)throw new PublicError('Sesión de vendedor inválida o vencida.',401);
  const key=await crypto.subtle.importKey('raw',new TextEncoder().encode(secret),{name:'HMAC',hash:'SHA-256'},false,['verify']);
  const signature=Uint8Array.from(match[2].match(/../g),byte=>parseInt(byte,16));
  if(!await crypto.subtle.verify('HMAC',key,signature,new TextEncoder().encode('developer:'+match[1])))throw new PublicError('Sesión de vendedor inválida o vencida.',401);
}
function limitRecovery(owner) {
  const clock = Date.now(), old = recoveryAttempts.get(owner);
  const next = old && clock - old.start < 600000 ? { start: old.start, count: old.count + 1 } : { start: clock, count: 1 };
  if (next.count > 10) throw new PublicError('Hiciste varias consultas seguidas. Espera diez minutos antes de volver a consultar tu código.', 429);
  if (recoveryAttempts.size >= 512 && !recoveryAttempts.has(owner)) recoveryAttempts.delete(recoveryAttempts.keys().next().value);
  recoveryAttempts.set(owner, next);
}
const json = (value, status = 200, headers = {}) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', ...headers } });
async function body(request, maxBytes = 8192) {
  if (!request.headers.get('content-type')?.startsWith('application/json')) throw new PublicError('Se requiere JSON.', 415);
  if (Number(request.headers.get('content-length') || 0) > maxBytes) throw new PublicError('Solicitud demasiado grande.', 413);
  const reader = request.body?.getReader(); let bytes = 0, text = ''; const decoder = new TextDecoder();
  if (!reader) throw new PublicError('Faltan los datos.');
  while (true) { const chunk = await reader.read(); if (chunk.done) break; bytes += chunk.value.length; if (bytes > maxBytes) { await reader.cancel(); throw new PublicError('Solicitud demasiado grande.', 413); } text += decoder.decode(chunk.value, { stream: true }); }
  try { return JSON.parse(text + decoder.decode()); } catch { throw new PublicError('JSON inválido.'); }
}
async function customer(request, env, http) {
  const token = request.headers.get('Authorization')?.match(/^Bearer ([A-Za-z0-9._-]{20,8192})$/)?.[1];
  if (!token) throw new PublicError('Inicia tu sesión de compra desde la tienda.', 401);
  const cacheKey = env.FIREBASE_PROJECT_ID + ':' + token;
  const saved = identities.get(cacheKey);
  if (saved && saved.expires > Date.now()) return saved.uid;
  const r = await http('https://identitytoolkit.googleapis.com/v1/accounts:lookup?key=' + encodeURIComponent(env.FIREBASE_API_KEY), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ idToken: token }), signal: AbortSignal.timeout(15000) });
  const uid = r.ok ? (await r.json()).users?.[0]?.localId : null;
  if (!uid || !/^[A-Za-z0-9_-]{1,128}$/.test(uid)) throw new PublicError('La sesión no es válida para esta tienda.', 401);
  if (identities.size >= 256) identities.clear();
  identities.set(cacheKey, { uid, expires: Date.now() + 60000 }); return uid;
}
async function admin(request, env) {
  const token = request.headers.get('Authorization')?.replace(/^Bearer /, '');
  if (!env.ADMIN_TOKEN || env.ADMIN_TOKEN.length < 40 || !token) throw new PublicError('Acceso no autorizado.', 401);
  const bytes = new TextEncoder();
  const key = await crypto.subtle.importKey('raw', bytes.encode(env.ADMIN_TOKEN), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign', 'verify']);
  const suppliedKey = await crypto.subtle.importKey('raw', bytes.encode(token), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  const supplied = await crypto.subtle.sign('HMAC', suppliedKey, bytes.encode('admin'));
  if (!await crypto.subtle.verify('HMAC', key, supplied, bytes.encode('admin'))) throw new PublicError('Acceso no autorizado.', 401);
}
export function makeWorker({ serviceFactory = env => new Payments(env), http = (input, options) => fetch(input, options) } = {}) {
  return {
    async fetch(request, env, ctx) {
      const origin = request.headers.get('Origin');
      const allowed = (env.ALLOWED_ORIGINS || '').split(',').map(s => s.trim());
      const cors = origin && allowed.includes(origin) ? { 'Access-Control-Allow-Origin': origin, Vary: 'Origin', 'Access-Control-Allow-Headers': 'Authorization, Content-Type', 'Access-Control-Allow-Methods': 'GET, POST, OPTIONS', 'Access-Control-Max-Age': '600' } : {};
      try {
        if (origin && !allowed.includes(origin)) throw new PublicError('Origen no permitido.', 403);
        if (request.method === 'OPTIONS') return new Response(null, { status: 204, headers: cors });
        const url = new URL(request.url), path = url.pathname;
        if(path==='/facebook/webhook'&&request.method==='GET')return verifyMetaSubscription(url,env);
        if(path==='/facebook/webhook'&&request.method==='POST'){
          const service=serviceFactory(env);
          const result=await receiveMetaWebhook(request,env,service.db);
          if(result.created&&env.SLACK_META_WEBHOOK_URL&&ctx?.waitUntil)
            ctx.waitUntil(deliverMetaSlack(env,service.db,http));
          return json(result,200,cors);
        }
        if(request.method==='GET'&&path==='/catalog/cover'){
          const result=await coverResponse(url.searchParams.get('url'),http);
          const headers=new Headers(result.headers);for(const [key,value] of Object.entries(cors))headers.set(key,value);
          return new Response(result.body,{status:result.status,headers});
        }
        if (request.method === 'GET' && path === '/health') return json({ ok: true, service: 'buena-memoria-pagos', mode: env.MP_MODE, enabled: env.MP_ENABLED === 'true' }, 200, cors);
        const service = serviceFactory(env);
        if(request.method==='POST'&&path==='/storefront/catalog'){
          return json(await catalogPage(service.db,env.FIREBASE_PROJECT_ID,await body(request,8192)),200,cors);
        }
        if(path==='/testimonials/likes'&&request.method==='GET')
          return json({counts:await testimonialLikes(service.db,env.MP_MODE)},200,cors);
        if(path.startsWith('/testimonials/likes/')&&request.method==='POST'){
          const owner=await customer(request,env,http);
          analyticsLimit(owner);
          return json(await likeTestimonial(service.db,owner,path.slice('/testimonials/likes/'.length),env.MP_MODE),200,cors);
        }
        if(request.method==='POST'&&path.startsWith('/search/')){
          const data=await body(request,2048);
          if(path==='/search/requests'){const owner=await customer(request,env,http);analyticsLimit(owner);return json(await enqueueSearch(service.db,owner,data,env),200,cors);}
          analyticsLimit('search-'+data?.requestId);
          if(path==='/search/status')return json(await searchStatus(service.db,data,env.MP_MODE),200,cors);
          if(path==='/search/contact')return json(await searchContact(service.db,data,env.MP_MODE),200,cors);
          if(path==='/search/push')return json(await searchPush(service.db,data,env.MP_MODE),200,cors);
          if(path==='/search/results')return json(await searchBooks(service.db,data,env.MP_MODE),200,cors);
          throw new PublicError('Ruta no encontrada.',404);
        }
        if(request.method==='POST'&&path==='/catalog/events'){
          const owner=await customer(request,env,http);
          analyticsLimit(owner);
          const data=await body(request,2048);
          if(data?.scope==='developer')await verifyDeveloperSession(data.developerSession,env.ADMIN_TOKEN);
          const mode=env.MP_MODE==='live'&&data?.scope==='developer'?'developer':env.MP_MODE;
          return json(await recordCatalogEvent(service.db,owner,data,new Date(),mode),200,cors);
        }
        if(request.method==='POST'&&path==='/catalog/activity'){
          const owner=await customer(request,env,http);analyticsLimit(owner);
          const data=await body(request,16384);
          if(data?.scope==='developer')await verifyDeveloperSession(data.developerSession,env.ADMIN_TOKEN);
          const mode=env.MP_MODE==='live'&&data?.scope==='developer'?'developer':env.MP_MODE;
          return json(await recordStoreActivity(service.db,owner,data,new Date(),mode),200,cors);
        }
        if (request.method === 'GET' && path === '/storefront/stats') return json(await storefrontStats(service.db, env.MP_MODE, env.FIREBASE_PROJECT_ID), 200, cors);
        if (request.method === 'POST' && path.startsWith('/affiliates/')) {
          const owner = await customer(request, env, http);
          const data = await body(request, ['/affiliates/register','/affiliates/photo'].includes(path) ? 65536 : 8192);
          if (path === '/affiliates/recover') {
            limitRecovery(owner);
            return json(await recoverAffiliate(service.db, data), 200, cors);
          }
          if (path === '/affiliates/register') return json(await registerAffiliate(service.db, owner, data), 200, cors);
          if (path === '/affiliates/photo') return json(await updateAffiliatePhoto(service.db, owner, data), 200, cors);
          if (path === '/affiliates/me') {
            const own = await service.db.get('affiliates/' + owner);
            return json({ affiliate: own ? publicAffiliate(own, true) : null }, 200, cors);
          }
          if (path === '/affiliates/lookup') {
            const affiliate = await resolveAffiliate(service.db, data.code, owner);
            if (!affiliate) throw new PublicError('Escribe el código que quieres validar.');
            return json(affiliate, 200, cors);
          }
          throw new PublicError('Ruta no encontrada.', 404);
        }
        if (request.method === 'POST' && path === '/tracking/search') {
          const data = await body(request);
          return json(await new Sales(service.db, env.MP_MODE).search(data.query), 200, cors);
        }
        if (request.method === 'POST' && path === '/payments/webhook') {
          const id = url.searchParams.get('data.id');
          if (!await verifySignature(env.MP_WEBHOOK_SECRET, request.headers.get('x-signature'), request.headers.get('x-request-id'), id)) throw new PublicError('Firma inválida.', 401);
          await service.webhook(id);
          return json({ ok: true }, 200, cors);
        }
        if (path.startsWith('/admin/')) {
          await admin(request, env);
          if(path==='/admin/catalog/analytics'&&request.method==='GET'){
            const mode=url.searchParams.get('scope')==='developer'&&env.MP_MODE==='live'?'developer':env.MP_MODE;
            const [catalog,activity]=await Promise.all([catalogAnalytics(service.db,mode),storeActivityReport(service.db,mode)]);
            return json({...catalog,activity},200,cors);
          }
          if(path==='/admin/catalog/activity'&&request.method==='GET')return json(await storeActivityReport(service.db,env.MP_MODE),200,cors);
          if (path === '/admin/sales' && request.method === 'GET') return json(await new Sales(service.db, env.MP_MODE).list(url.searchParams.get('after')), 200, cors);
          const saleMatch = path.match(/^\/admin\/sales\/([a-f0-9-]{36})$/);
          if (saleMatch && request.method === 'GET') return json(await new Sales(service.db, env.MP_MODE).get(saleMatch[1]), 200, cors);
          if (saleMatch && request.method === 'PUT') return json(await new Sales(service.db, env.MP_MODE).save(saleMatch[1], await body(request)), 200, cors);
          if (path === '/admin/ready' && request.method === 'GET') {
            await service.merchant(); await service.db.get('mp_service_state/health');
            return json({ ok: true, mode: env.MP_MODE, configured: true, webhookConfigured: Boolean(env.MP_WEBHOOK_SECRET) }, 200, cors);
          }
          if (path === '/admin/orders' && request.method === 'GET') {
            const orders = await service.db.query('mp_orders', null, [{ field: { fieldPath: 'createdAt' }, direction: 'DESCENDING' }], 200);
            return json({ orders: orders.map(({ _name, _updateTime, ...o }) => o), mode: env.MP_MODE, configured: true, error: '' }, 200, cors);
          }
          const match = path.match(/^\/admin\/orders\/([a-f0-9-]{36})\/(seen|fulfillment|sync)$/);
          if (match && uuid(match[1]) && request.method === 'POST') {
            if (match[2] === 'seen') await service.db.change('mp_orders/' + match[1], () => ({ alertSeen: true }));
            if (match[2] === 'sync') await service.reconcile(match[1], { force: true });
            if (match[2] === 'fulfillment') await service.fulfill(match[1], await body(request));
            return json({ ok: true }, 200, cors);
          }
          throw new PublicError('Ruta no encontrada.', 404);
        }
        if (request.method === 'POST' && path === '/payments/prepare') {
          const owner = await customer(request, env, http), data = await body(request);
          return json(await service.prepare(owner, data.orderId), 200, cors);
        }
        const match = path.match(/^\/payments\/orders\/([a-f0-9-]{36})\/sync$/);
        if (request.method === 'POST' && match && uuid(match[1])) {
          const owner = await customer(request, env, http);
          await service.reconcile(match[1], { owner }); return json({ ok: true }, 200, cors);
        }
        throw new PublicError('Ruta no encontrada.', 404);
      } catch (e) {
        return json({ detail: e instanceof PublicError ? e.message : 'No se pudo completar la operación. Reintenta.', retryable: !(e instanceof PublicError) || e.status >= 500 }, e instanceof PublicError ? e.status : 503, cors);
      }
    },
    async scheduled(event, env, ctx) {
      if(event.cron==='*/5 * * * *'){
        ctx.waitUntil(deliverSearchPush(env));
        if(env.SLACK_META_WEBHOOK_URL)ctx.waitUntil(deliverMetaSlack(env));
      }else ctx.waitUntil(serviceFactory(env).tick());
    },
  };
}
export default makeWorker();
