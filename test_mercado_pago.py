"""Integration: Firestore repository + Mercado Pago HTTP contract + FastAPI.
No real accounts, charges, email or customer data are used.
"""
import copy
from datetime import timedelta
import hashlib
import hmac
import json
import time
import unittest
from unittest.mock import patch
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mercado_pago import Config, MercadoPago, PaymentsService, cents, now, quote_books, valid_signature, verified_payment

ID='11111111-1111-4111-8111-111111111111'
CUSTOMER={'name':'Comprador de prueba','email':'comprador@example.test','phone':'+12025550100','street':'Calle de prueba','number':'1','interior':'','neighborhood':'Colonia','city':'Ciudad','state':'Estado','postalCode':'12345','references':'','country':'MX','consent':True}

class Snap:
    def __init__(self,ref):self.reference=ref;self.id=ref.id;self.exists=ref.key in ref.db.data
    def to_dict(self):return copy.deepcopy(self.reference.db.data.get(self.reference.key))
class Ref:
    def __init__(self,db,key):self.db=db;self.key=key;self.id=key.rsplit('/',1)[-1]
    def get(self,**kw):return Snap(self)
    def create(self,value):
        if self.key in self.db.data:raise RuntimeError('already exists')
        self.db.data[self.key]=copy.deepcopy(value)
    def update(self,value):self.db.data[self.key].update(copy.deepcopy(value))
class Collection:
    def __init__(self,db,name):self.db=db;self.name=name
    def document(self,id):return Ref(self.db,self.name+'/'+id)
class DB:
    def __init__(self):self.data={}
    def collection(self,name):return Collection(self,name)
    def get_all(self,refs):return [r.get() for r in refs]
    def transaction(self):return self
    def update(self,ref,value):ref.update(value)

class Integration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db=DB();self.calls=[];self.remote_status='approved'
        self.config=Config('TEST-secret',True,'test','https://shop.example.test','','secret')
        async def transport(req):
            self.calls.append(req)
            self.assertEqual(req.headers['Authorization'],'Bearer TEST-secret')
            if req.url.path=='/users/me':return httpx.Response(200,json={'id':99})
            if req.url.path=='/checkout/preferences/search':return httpx.Response(200,json={'elements':[]})
            if req.url.path=='/checkout/preferences':
                data=json.loads(req.content);self.assertEqual(data['external_reference'],ID);self.assertEqual(data['items'][0]['unit_price'],123.45);self.assertEqual(data['payer']['email'],CUSTOMER['email']);self.assertTrue(data['expires'])
                return httpx.Response(201,json={'id':'pref1','sandbox_init_point':'https://sandbox.mercadopago.com.mx/checkout/v1/redirect?pref_id=pref1'})
            if req.url.path=='/v1/payments/search':return httpx.Response(200,json={'results':[self.payment()]})
            if req.url.path=='/v1/payments/123':return httpx.Response(200,json=self.payment())
            raise AssertionError(str(req.url))
        self.client=httpx.AsyncClient(base_url='https://api.mercadopago.com',transport=httpx.MockTransport(transport))
        self.service=PaymentsService(self.db,self.config,MercadoPago(self.config,self.client))
        self.db.data['books/book1']={'title':'Libro de prueba','price':123.45,'stock':1,'priceIncludesShipping':True,'delivery':'10 días'}
        self.row={'id':'owner','ownerId':'owner','orderId':ID,'customer':CUSTOMER,'bookIds':['book1'],'expectedCents':12345,'status':'queued'}
        self.db.data['mp_checkout_requests/owner']=dict(self.row)
        self.patch=patch('mercado_pago.firestore.transactional',lambda fn:fn);self.patch.start();self.addCleanup(self.patch.stop)

    async def asyncTearDown(self):await self.client.aclose()
    def payment(self):return {'id':123,'external_reference':ID,'collector_id':99,'currency_id':'MXN','live_mode':False,'transaction_amount':123.45,'status':self.remote_status}

    async def test_end_to_end_checkout_confirmation_and_repeated_payment(self):
        await self.service.prepare(self.row)
        order=self.db.data['mp_orders/'+ID]
        self.assertEqual(order['totalCents'],12345);self.assertEqual(self.db.data['mp_checkout_requests/owner']['status'],'ready')
        self.assertNotIn('TEST-secret',json.dumps(order,default=str))
        await self.service.prepare(self.row)
        self.assertEqual(sum(c.method=='POST' and c.url.path=='/checkout/preferences' for c in self.calls),1)
        await self.service.reconcile(order)
        paid_at=self.db.data['mp_orders/'+ID]['paidAt']
        self.assertEqual(order['fulfillmentStatus'],'new');self.assertTrue(order['notificationPending'])
        order['notificationPending']=False
        await self.service.reconcile(order)
        self.assertEqual(order['paidAt'],paid_at);self.assertFalse(order['notificationPending'])

    async def test_price_change_stock_and_shipping_block_checkout(self):
        for change in ({'price':150},{'stock':0},{'priceIncludesShipping':False},{'priceIncludesShipping':None}):
            original=dict(self.db.data['books/book1']);self.db.data['books/book1'].update(change)
            await self.service.prepare(self.row)
            self.assertEqual(self.db.data['mp_checkout_requests/owner']['status'],'error');self.assertNotIn('mp_orders/'+ID,self.db.data)
            self.db.data['books/book1']=original
        self.assertFalse(any(c.method=='POST' for c in self.calls))

    async def test_rejected_payment_is_never_paid_and_refund_holds_fulfillment(self):
        await self.service.prepare(self.row);order=self.db.data['mp_orders/'+ID]
        self.remote_status='rejected';await self.service.reconcile(order)
        self.assertNotIn('paidAt',order)
        self.remote_status='approved';await self.service.reconcile(order)
        self.remote_status='refunded';await self.service.reconcile(order)
        self.assertEqual(order['fulfillmentStatus'],'on_hold')

    async def test_wrong_reference_amount_collector_currency_and_environment_rejected(self):
        await self.service.prepare(self.row);order=self.db.data['mp_orders/'+ID]
        for change in ({'collector_id':100},{'transaction_amount':1},{'currency_id':'USD'},{'live_mode':True},{'external_reference':'other'}):
            with self.assertRaises(ValueError):verified_payment(order,self.payment()|change,99,'test')
        self.assertNotIn('paidAt',order)

    async def test_late_rejected_attempt_or_stale_approval_never_reverses_verified_status(self):
        await self.service.prepare(self.row);order=self.db.data['mp_orders/'+ID]
        await self.service.reconcile(order)
        self.remote_status='rejected';await self.service.reconcile(order)
        self.assertEqual(order['paymentStatus'],'approved')
        self.remote_status='refunded';await self.service.reconcile(order)
        self.remote_status='approved';await self.service.reconcile(order)
        self.assertEqual(order['paymentStatus'],'refunded')

    async def test_http_webhook_signature_and_fulfillment_guards(self):
        await self.service.prepare(self.row)
        app=FastAPI();app.include_router(self.service.router())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://localhost') as c:
            r=await c.post('/payments/webhook?data.id=123',json={'status':'approved'})
            self.assertEqual(r.status_code,401)
            r=await c.post('/payments/orders/'+ID+'/fulfillment',json={'status':'shipped','carrier':'TEST','tracking':'TEST'})
            self.assertEqual(r.status_code,409)
            ts=str(int(time.time()));digest=hmac.new(b'secret',f'id:123;request-id:req1;ts:{ts};'.encode(),hashlib.sha256).hexdigest()
            r=await c.post('/payments/webhook?data.id=123',headers={'x-request-id':'req1','x-signature':f'ts={ts},v1={digest}'})
            self.assertEqual(r.status_code,200)
            for status,expected in [('preparing',200),('shipped',422)]:
                r=await c.post('/payments/orders/'+ID+'/fulfillment',json={'status':status});self.assertEqual(r.status_code,expected)
            r=await c.post('/payments/orders/'+ID+'/fulfillment',json={'status':'shipped','carrier':'Paquetería de prueba','tracking':'SOLO-TEST'});self.assertEqual(r.status_code,200)
            r=await c.post('/payments/orders/'+ID+'/fulfillment',json={'status':'delivered'});self.assertEqual(r.status_code,200)

    def test_cents_and_signature_tampering(self):
        self.assertEqual(cents('123.455'),12346)
        for amount in (0,-1,'nan','inf'):
            with self.assertRaises(ValueError):cents(amount)
        self.assertFalse(valid_signature('secret','ts=1,v1=bad','req','123'))
        self.assertFalse(valid_signature('','ts=1,v1=bad','req','123'))

if __name__=='__main__':unittest.main()
