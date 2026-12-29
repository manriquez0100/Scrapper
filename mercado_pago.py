"""Checkout Pro, durable orders, server-side payment reconciliation and fulfillment."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from promotions import promotional_price
from affiliates import affiliate_snapshot
from delivery import delivery_estimate, mexico_date
import hashlib
import hmac
import logging
import os
from pathlib import Path
import re
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException, Request
from firebase_admin import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)
def now(): return datetime.now(timezone.utc)

@dataclass
class Config:
    token: str = ''
    enabled: bool = False
    mode: str = 'test'
    store_url: str = ''
    webhook_url: str = ''
    webhook_secret: str = ''
    api: str = 'preferences'  # Compatibility for existing integrations/tests.

    @classmethod
    def load(cls):
        configured = Path(os.getenv('MP_ENV_FILE','mercadopago.env'))
        load_dotenv(configured if configured.is_absolute() else Path(__file__).parent / configured, override=False)
        return cls(os.getenv('MP_ACCESS_TOKEN', ''), os.getenv('MP_ENABLED','false').lower() == 'true', os.getenv('MP_MODE','test'), os.getenv('MP_STORE_URL','https://los-libros-de-la-buena-memoria-edks.onrender.com').rstrip('/'), os.getenv('MP_WEBHOOK_URL',''), os.getenv('MP_WEBHOOK_SECRET',''),os.getenv('MP_API','orders'))

def cents(value):
    try:
        d = Decimal(str(value))
        if not d.is_finite() or d <= 0: raise ValueError('Precio no confirmado.')
        return int((d * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError): raise ValueError('Precio no confirmado.')

def validate_customer(c):
    required = ('name','email','phone','street','number','neighborhood','city','state','postalCode')
    if not isinstance(c, dict) or any(not isinstance(c.get(k), str) or not c[k].strip() or len(c[k]) > 200 for k in required):
        raise ValueError('Completa tus datos de contacto y dirección.')
    if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', c['email']) or not re.fullmatch(r'\+?[0-9]{10,15}', c['phone']) or not re.fullmatch(r'[0-9]{5}', c['postalCode']):
        raise ValueError('Revisa el correo, teléfono y código postal de México.')
    if c.get('country') != 'MX' or c.get('consent') is not True: raise ValueError('Confirma la entrega en México y el uso de datos para tu pedido.')
    return {k: c[k].strip() for k in required} | {'country':'MX','consent':True,'interior':str(c.get('interior',''))[:80],'references':str(c.get('references',''))[:300]}

def quote_books(ids, documents, expected):
    if not isinstance(ids,list) or not 1 <= len(ids) <= 20: raise ValueError('Selecciona entre 1 y 20 ejemplares.')
    items = []
    base_date=mexico_date()
    quantities={}
    for identifier in ids: quantities[identifier]=quantities.get(identifier,0)+1
    for identifier, quantity in quantities.items():
        b = documents.get(identifier)
        if not b or b.get('availability') is False or int(b.get('stock',1)) <= 0:
            raise ValueError('Un libro ya no está disponible. Actualiza tu selección para continuar.')
        price = cents(promotional_price(b))
        items.append({'id':identifier,'title':str(b.get('title','Libro'))[:200],'unitCents':price,'quantity':quantity,'imageUrl':b.get('imageUrl',''),'delivery':delivery_estimate(b.get('delivery') or b.get('tiempo_entrega'),base_date),'deliveryBaseDate':base_date})
    total = sum(i['unitCents']*i['quantity'] for i in items)
    if isinstance(expected,bool) or total != expected: raise ValueError('El precio cambió. Actualiza el carrito y confirma el nuevo importe.')
    return items, total

def valid_signature(secret, signature, request_id, identifier, clock=None):
    parts = dict(part.split('=',1) for part in signature.split(',') if '=' in part)
    ts = parts.get('ts','')
    if not secret or not request_id or not ts.isdigit() or len(ts) not in (10,13) or not identifier: return False
    stamp = int(ts) / (1000 if len(ts) > 10 else 1)
    if abs((clock or time.time()) - stamp) > 900: return False
    manifest = f'id:{identifier.lower()};request-id:{request_id};ts:{ts};'
    digest = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest,parts.get('v1',''))

def verified_payment(order, payment, collector, mode):
    if str(payment.get('external_reference')) != order['id'] or str(payment.get('collector_id')) != str(collector) or payment.get('currency_id') != 'MXN' or payment.get('live_mode') is not (mode == 'live'):
        raise ValueError('La referencia, cuenta, moneda o entorno del pago no coincide.')
    if cents(payment.get('transaction_amount')) != order['totalCents']: raise ValueError('El importe del pago no coincide.')
    status = payment.get('status','pending')
    refunded = Decimal(str(payment.get('transaction_amount_refunded') or 0))
    if refunded > 0 and status == 'approved': status = 'refunded' if cents(refunded) == order['totalCents'] else 'partially_refunded'
    return status

class MercadoPago:
    def __init__(self, config, client=None):
        self.config = config
        self.http = client or httpx.AsyncClient(base_url='https://api.mercadopago.com', timeout=25)
        self.collector = None
        self.test_account = None

    async def call(self, method, path, **kwargs):
        r = await self.http.request(method,path,headers={'Authorization':'Bearer '+self.config.token,**kwargs.pop('headers',{})},**kwargs)
        if r.status_code >= 400: raise RuntimeError(f'Mercado Pago devolvió {r.status_code}. Revisa credenciales o reintenta.')
        return r.json()

    async def identify(self):
        if self.collector is None:
            me = await self.call('GET','/users/me')
            self.collector = str(me['id'])
            self.test_account = 'test_user' in me.get('tags',[])
        return self.collector

    async def preference(self, order):
        await self.identify()
        url = self.config.store_url + '/?pedido=' + order['id']
        if self.config.api == 'orders':
            if self.config.mode == 'test' and self.test_account is not True:
                raise ValueError('Las pruebas requieren credenciales de un vendedor de prueba.')
            if self.config.mode == 'live' and self.test_account is not False:
                raise ValueError('Producción requiere credenciales de una cuenta real, no de prueba.')
            payload = {'type':'online','processing_mode':'manual','total_amount':f"{order['totalCents']/100:.2f}",
                       'external_reference':order['id'],'expiration_time':'PT30M',
                       'payer':{'email':order['customer']['email']},
                       'items':[{'external_code':i['id'],'title':i['title'],'unit_price':f"{i['unitCents']/100:.2f}",'quantity':i['quantity']} for i in order['items']],
                       'config':{'online':{'success_url':url,'failure_url':url,'pending_url':url,'auto_return':'approved'}}}
            remote = await self.call('POST','/v1/orders',json=payload,headers={'X-Idempotency-Key':order['id']})
            return {'id':remote['id'],'init_point':remote.get('checkout_url'),'sandbox_init_point':remote.get('checkout_url'),'api':'orders'}
        payload = {'items':[{'id':i['id'],'title':i['title'],'quantity':i['quantity'],'currency_id':'MXN','unit_price':i['unitCents']/100} for i in order['items']],
                   'external_reference':order['id'], 'payer':{'name':order['customer']['name'],'email':order['customer']['email']},
                   'back_urls':{k:url for k in ('success','failure','pending')},'auto_return':'approved','binary_mode':True,
                   'expires':True,'expiration_date_from':now().isoformat(),'expiration_date_to':(now()+timedelta(minutes=30)).isoformat()}
        if self.config.webhook_url:
            if not self.config.webhook_secret or not self.config.webhook_url.startswith('https://'): raise ValueError('Configura una URL HTTPS y secreto para Webhooks.')
            payload['notification_url'] = self.config.webhook_url
        return await self.call('POST','/checkout/preferences', json=payload, headers={'X-Idempotency-Key':order['id']})

    async def payments(self, order):
        if order.get('api') == 'orders':
            remote = await self.call('GET','/v1/orders/'+order['remoteOrderId'])
            return [self.order_payment(order,remote)]
        data = await self.call('GET','/v1/payments/search',params={'external_reference':order['id'],'sort':'date_created','criteria':'desc','limit':50})
        return data.get('results',[])

    def order_payment(self, order, remote):
        if remote.get('id') != order.get('remoteOrderId'):
            raise ValueError('El identificador remoto no coincide.')
        sandbox = str(remote['id']).startswith('ORDTST')
        if sandbox != (self.config.mode == 'test') or self.test_account != sandbox:
            raise ValueError('El entorno de la orden no coincide con las credenciales.')
        status, detail = remote.get('status'), remote.get('status_detail')
        mapped = {'failed':'rejected','canceled':'cancelled','refunded':'refunded'}.get(status,'pending')
        transactions = remote.get('transactions') or {}
        if transactions.get('chargebacks'): mapped='charged_back'
        elif detail == 'partially_refunded': mapped='partially_refunded'
        elif status == 'processed' and detail == 'accredited':
            if cents(remote.get('total_paid_amount')) != order['totalCents']:
                raise ValueError('El importe acreditado no coincide.')
            mapped = 'approved'
        return {'id':remote['id'],'external_reference':remote.get('external_reference'),
                'collector_id':remote.get('user_id'),'currency_id':remote.get('currency'),
                'live_mode':not sandbox,'transaction_amount':remote.get('total_amount'),'status':mapped}

class Fulfillment(BaseModel):
    status: str
    carrier: str = Field('', max_length=80)
    tracking: str = Field('', max_length=120)

class PaymentsService:
    def __init__(self, db, config=None, mp=None):
        self.db, self.config = db, config or Config.load()
        cloud_file = Path(os.getenv('MP_CLOUD_ENV_FILE', 'mercadopago.cloud.env'))
        if config is None:
            load_dotenv(cloud_file if cloud_file.is_absolute() else Path(__file__).parent / cloud_file, override=False)
        self.cloud_url = os.getenv('MP_CLOUD_URL', '').rstrip('/') if config is None else ''
        self.cloud_token = os.getenv('MP_CLOUD_ADMIN_TOKEN', '') if config is None else ''
        if self.cloud_url:
            url = urlparse(self.cloud_url)
            if url.scheme != 'https' or not (url.hostname or '').endswith('.workers.dev') or url.username or url.query or url.path:
                raise ValueError('La dirección del servicio de pagos en Cloudflare no es válida.')
        self.mp = mp or MercadoPago(self.config)
        self.orders, self.requests, self.lock = {}, {}, threading.Lock()
        self.watches, self.task, self.last_check = [], None, {}
        self.error = ''

    def capture(self, target, docs, changes, read_time):
        with self.lock:
            target.clear()
            target.update({d.id:{**d.to_dict(),'id':d.id} for d in docs})

    async def start(self):
        self.task = asyncio.create_task(self.run())

    async def run(self):
        while True:
            try:
                if self.db is None: self.error='Firestore no está disponible.'; await asyncio.sleep(30); continue
                if not self.watches:
                    if not self.cloud_url:
                        self.watches.append(self.db.collection('mp_checkout_requests').where(filter=FieldFilter('status','in',['queued','processing'])).limit(50).on_snapshot(lambda d,c,t:self.capture(self.requests,d,c,t)))
                    self.watches.append(self.db.collection('mp_orders').order_by('createdAt',direction='DESCENDING').limit(200).on_snapshot(lambda d,c,t:self.capture(self.orders,d,c,t)))
                if self.cloud_url:
                    self.error = '' if self.cloud_token else 'Falta configurar el acceso privado al servicio de compras.'
                    await asyncio.sleep(10)
                    continue
                if self.config.enabled and self.config.token:
                    await self.mp.identify()
                    with self.lock: rows=list(self.requests.values()); orders=list(self.orders.values())
                    for row in rows: await self.prepare(row)
                    for order in orders:
                        if order.get('processor') == 'cloudflare': continue
                        if order.get('mode') != self.config.mode: continue
                        delay = 600 if order.get('paymentStatus') == 'approved' else 30
                        if order.get('paymentStatus') in ('refunded','charged_back') or (now()-order['createdAt']).days > 90: continue
                        if time.monotonic()-self.last_check.get(order['id'],0) < delay: continue
                        self.last_check[order['id']] = time.monotonic()
                        await self.reconcile(order)
                    for order in orders:
                        if order.get('mode') != self.config.mode: continue
                        if order.get('paymentStatus') == 'approved' and order.get('notificationPending') and os.getenv('MP_NOTIFY_EMAIL'): await self.notify_email(order)
                    self.error = ''
                else: self.error='Mercado Pago pendiente de activar: configura mercadopago.env.'
            except asyncio.CancelledError: break
            except Exception as error:
                self.error=str(error) if isinstance(error,(RuntimeError,ValueError)) else 'No se pudo sincronizar Mercado Pago; se reintentará.'
                log.warning('No se pudo sincronizar Mercado Pago (%s)',type(error).__name__)
            await asyncio.sleep(10)

    async def prepare(self, row):
        ref = self.db.collection('mp_checkout_requests').document(row['id'])
        order_ref = self.db.collection('mp_orders').document(row['orderId'])
        existing = await asyncio.to_thread(order_ref.get)
        order = existing.to_dict() if existing.exists else None
        try:
            if not order:
                if self.config.mode not in ('test','live') or not self.config.store_url.startswith('https://'):
                    raise ValueError('Configura el entorno test/live y una URL HTTPS para la tienda.')
                customer = validate_customer(row.get('customer'))
                ids = row.get('bookIds',[])
                if not isinstance(ids,list) or any(not isinstance(i,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',i) for i in ids): raise ValueError('Selección de libros inválida.')
                snapshots = await asyncio.to_thread(lambda:list(self.db.get_all([self.db.collection('books').document(i) for i in ids])))
                items,total = quote_books(ids,{s.id:s.to_dict() for s in snapshots if s.exists},row.get('expectedCents'))
                order = {'id':row['orderId'],'ownerId':row['ownerId'],'items':items,'totalCents':total,'currency':'MXN','customer':customer,'createdAt':now(),'paymentStatus':'pending','fulfillmentStatus':'new','mode':self.config.mode,'alertSeen':False}
                affiliate = await asyncio.to_thread(affiliate_snapshot, self.db, row.get('affiliateCode'), row['ownerId'], customer)
                if affiliate: order['affiliate'] = affiliate
                try: await asyncio.to_thread(order_ref.create,order)
                except Exception:
                    saved = await asyncio.to_thread(order_ref.get)
                    if not saved.exists: raise
                    order = saved.to_dict()
            if order['ownerId'] != row['ownerId']: raise ValueError('El pedido no pertenece a esta sesión.')
            if order.get('mode') != self.config.mode: raise ValueError('Este pedido pertenece a otro entorno de pago. Prepara un pedido nuevo.')
            if not order.get('preferenceId'):
                # Recover a preference created just before a crash, without issuing
                # another payable URL for the same external reference.
                if self.config.api == 'orders':
                    # Identical payload + durable UUID guarantees idempotent recovery.
                    pref = await self.mp.preference(order)
                else:
                    found = await self.mp.call('GET','/checkout/preferences/search',params={'external_reference':order['id']})
                    matches = found.get('elements',[])
                    pref = await self.mp.call('GET','/checkout/preferences/'+str(matches[0]['id'])) if matches else await self.mp.preference(order)
                checkout = pref.get('sandbox_init_point') if self.config.mode == 'test' else pref.get('init_point')
                if not safe_checkout_url(checkout): raise RuntimeError('Mercado Pago no devolvió una URL de pago válida.')
                fields={'preferenceId':str(pref['id']),'checkoutUrl':checkout,'expiresAt':now()+timedelta(minutes=30)}
                if pref.get('api') == 'orders': fields.update(api='orders',remoteOrderId=str(pref['id']))
                await asyncio.to_thread(order_ref.update,fields); order.update(fields)
            await asyncio.to_thread(ref.update,{'status':'ready','updatedAt':now(),'message':'Pedido preparado. Revisa el total y continúa en Mercado Pago.'})
        except ValueError as error:
            await asyncio.to_thread(ref.update,{'status':'error','message':str(error),'updatedAt':now()})

    async def reconcile(self, order, payment=None):
        collector = await self.mp.identify()
        payments = [payment] if payment else await self.mp.payments(order)
        if not payments: return
        valid=[]
        for p in payments:
            try: valid.append((p,verified_payment(order,p,collector,self.config.mode)))
            except ValueError: continue
        if not valid: return
        # A full approved attempt takes precedence over a later rejected attempt.
        paid=[entry for entry in valid if entry[1] in ('approved','refunded','partially_refunded','charged_back')]
        p,status=(paid or valid)[0]
        def apply():
            ref=self.db.collection('mp_orders').document(order['id'])
            @firestore.transactional
            def transaction(tx):
                current=ref.get(transaction=tx).to_dict()
                if current.get('paidAt') and status not in ('approved','refunded','partially_refunded','charged_back'):
                    return  # A rejected retry cannot undo a previously verified payment.
                if current.get('paymentId') == str(p['id']) and current.get('paymentStatus') in ('refunded','charged_back') and status == 'approved':
                    return  # Delayed search indexing must not resurrect a reversed payment.
                changes={'paymentStatus':status,'paymentId':str(p['id']),'updatedAt':now()}
                if len([x for x in paid if x[1]=='approved'])>1: changes.update(paymentReview=True,fulfillmentStatus='on_hold')
                if status in ('refunded','partially_refunded','charged_back'): changes.update(fulfillmentStatus='on_hold')
                if status=='approved' and not current.get('paidAt'):
                    changes.update(paidAt=now(),notificationPending=True,alertSeen=False)
                if current.get('paymentStatus')==status and current.get('paymentId')==str(p['id']) and not changes.get('paymentReview'): return
                tx.update(ref,changes)
            transaction(self.db.transaction())
        await asyncio.to_thread(apply)

    async def cloud_action(self, identifier, action, body=None):
        if not self.cloud_url or not self.cloud_token: raise HTTPException(503, 'Configura el acceso privado al servicio de pagos en Cloudflare.')
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(self.cloud_url + '/admin/orders/' + identifier + '/' + action, headers={'Authorization':'Bearer ' + self.cloud_token}, json=body or {})
        if not response.is_success:
            raise HTTPException(response.status_code, 'El servicio de pagos no permitió actualizar el pedido. Verifica el pago y los datos de envío.')
        return {'ok':True}

    async def notify_email(self, order):
        if time.monotonic()-self.last_check.get('email:'+order['id'],0)<300: return
        self.last_check['email:'+order['id']]=time.monotonic()
        def send():
            message=EmailMessage(); message['Subject']=f"{'[PRUEBA] ' if order['mode']=='test' else ''}Pago recibido · Pedido {order['id']}"
            message['From']=os.environ['MP_SMTP_USER']; message['To']=os.environ['MP_NOTIFY_EMAIL']
            message.set_content(f"Pago confirmado por ${order['totalCents']/100:.2f} MXN. Revisa el pedido en el panel vendedor antes de preparar el envío. No se ha enviado automáticamente.")
            with smtplib.SMTP(os.environ['MP_SMTP_HOST'],int(os.getenv('MP_SMTP_PORT','587')),timeout=20) as smtp:
                smtp.starttls(context=ssl.create_default_context()); smtp.login(os.environ['MP_SMTP_USER'],os.environ['MP_SMTP_PASSWORD']); smtp.send_message(message)
            self.db.collection('mp_orders').document(order['id']).update({'notificationPending':False})
        await asyncio.to_thread(send)

    async def stop(self):
        if self.task: self.task.cancel(); await asyncio.gather(self.task,return_exceptions=True)
        for watch in self.watches: await asyncio.to_thread(watch.unsubscribe)
        await self.mp.http.aclose()

    def router(self):
        router=APIRouter(prefix='/payments')
        @router.get('/arepo-followup')
        async def followup_drafts(request: Request):
            import arepo_requests as jobs
            jobs.local(request)
            with self.lock:
                orders = [dict(o) for o in self.orders.values()]
            if self.error:
                raise HTTPException(409,'Actualiza la evidencia de pago.')
            with jobs.transaction(read=True) as db:
                active = jobs.stages.settings(db)['paid']
                return [draft for order in orders if (draft:=jobs.stages.followup(order,active))]

        @router.get('/orders')
        async def orders():
            with self.lock: values=list(self.orders.values())
            return {'orders':sorted(values,key=lambda o:o['createdAt'],reverse=True),'error':self.error,'mode':os.getenv('MP_CLOUD_MODE',self.config.mode) if self.cloud_url else self.config.mode,'provider':'cloudflare' if self.cloud_url else 'local','configured':bool(self.cloud_token) if self.cloud_url else bool(self.config.enabled and self.config.token)}
        @router.post('/orders/{identifier}/seen')
        async def seen(identifier:str):
            await asyncio.to_thread(self.db.collection('mp_orders').document(identifier).update,{'alertSeen':True})
            return {'ok':True}
        @router.post('/orders/{identifier}/fulfillment')
        async def fulfill(identifier:str, body:Fulfillment):
            if not re.fullmatch(r'[a-f0-9-]{36}', identifier): raise HTTPException(400, 'Pedido inválido.')
            snapshot = await asyncio.to_thread(self.db.collection('mp_orders').document(identifier).get)
            if not snapshot.exists: raise HTTPException(404, 'Pedido no encontrado.')
            if snapshot.to_dict().get('processor') == 'cloudflare':
                return await self.cloud_action(identifier, 'fulfillment', body.model_dump())
            if body.status == 'shipped':
                snapshot = await asyncio.to_thread(self.db.collection('mp_orders').document(identifier).get)
                if not snapshot.exists: raise HTTPException(404, 'Pedido no encontrado.')
                # Confirm immediately before the operator records dispatch, including
                # refunds received since the last background reconciliation.
                await self.reconcile(snapshot.to_dict())
            def apply():
                ref=self.db.collection('mp_orders').document(identifier)
                @firestore.transactional
                def transaction(tx):
                    order=ref.get(transaction=tx).to_dict() or {}
                    if order.get('paymentStatus')!='approved' or order.get('paymentReview'): raise HTTPException(409,'El pago no está aprobado o requiere revisión.')
                    allowed={'new':{'preparing'},'preparing':{'shipped'},'shipped':{'delivered'}}
                    if body.status not in allowed.get(order.get('fulfillmentStatus'),set()): raise HTTPException(409,'Transición de envío no permitida.')
                    if body.status=='shipped' and (not body.carrier.strip() or not body.tracking.strip()): raise HTTPException(422,'Indica paquetería y número de guía.')
                    tx.update(ref,{'fulfillmentStatus':body.status,'carrier':body.carrier.strip(),'tracking':body.tracking.strip(),'updatedAt':now()})
                transaction(self.db.transaction())
            await asyncio.to_thread(apply);return {'ok':True}
        @router.post('/webhook')
        async def webhook(request:Request):
            identifier=request.query_params.get('data.id','')
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',identifier) or not valid_signature(self.config.webhook_secret,request.headers.get('x-signature',''),request.headers.get('x-request-id',''),identifier): raise HTTPException(401,'Firma inválida.')
            is_order=identifier.startswith('ORD')
            p=await self.mp.call('GET',('/v1/orders/' if is_order else '/v1/payments/')+identifier)
            external=str(p.get('external_reference',''))
            if not re.fullmatch(r'[a-f0-9-]{36}',external): return {'ok':True,'ignored':True}
            ref=self.db.collection('mp_orders').document(external)
            snap=await asyncio.to_thread(ref.get)
            if snap.exists:
                local = snap.to_dict()
                if is_order:
                    await self.mp.identify()
                    p = self.mp.order_payment(local,p)
                await self.reconcile(local,p)
            return {'ok':True}
        return router

def safe_checkout_url(value):
    if not isinstance(value,str): return False
    url=urlparse(value)
    return url.scheme=='https' and url.hostname in ('www.mercadopago.com.mx','sandbox.mercadopago.com.mx','www.mercadopago.com','sandbox.mercadopago.com') and not url.username

def install_payments(app, db):
    service=PaymentsService(db)
    app.include_router(service.router())
    from sales_ledger import sales_router
    app.include_router(sales_router(service))
    previous=app.router.lifespan_context
    @asynccontextmanager
    async def lifespan(application):
        async with previous(application):
            await service.start()
            try: yield
            finally: await service.stop()
    app.router.lifespan_context=lifespan
    app.state.payments=service
