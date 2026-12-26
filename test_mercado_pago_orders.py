import unittest
import httpx
from mercado_pago import Config,MercadoPago,cents

class OrdersTests(unittest.IsolatedAsyncioTestCase):
    async def test_idempotent_manual_order_contract_and_verified_accreditation(self):
        bodies=[]
        async def handler(request):
            import json
            if request.url.path=='/users/me':return httpx.Response(200,json={'id':99,'tags':['test_user']})
            self.assertEqual(request.url.path,'/v1/orders');bodies.append(json.loads(request.content))
            self.assertEqual(request.headers['x-idempotency-key'],'local-order')
            return httpx.Response(201,json={'id':'ORDTST123','checkout_url':'https://www.mercadopago.com.mx/checkout/v1/redirect?order_id=ORDTST123'})
        client=httpx.AsyncClient(base_url='https://api.mercadopago.com',transport=httpx.MockTransport(handler))
        mp=MercadoPago(Config('fake',True,'test','https://shop.example.test',api='orders'),client)
        local={'id':'local-order','remoteOrderId':'ORDTST123','totalCents':12345,'customer':{'email':'qa@example.test'},'items':[{'id':'book','title':'Libro','unitCents':12345}]}
        try:
            a=await mp.preference(local);b=await mp.preference(local)
            self.assertEqual(a,b);self.assertEqual(bodies[0],bodies[1])
            self.assertEqual(bodies[0]['processing_mode'],'manual');self.assertEqual(bodies[0]['total_amount'],'123.45')
            remote={'id':'ORDTST123','external_reference':'local-order','user_id':'99','currency':'MXN','total_amount':'123.45','total_paid_amount':'123.45','status':'processed','status_detail':'accredited'}
            payment=mp.order_payment(local,remote)
            from mercado_pago import verified_payment
            self.assertEqual(verified_payment(local,payment,99,'test'),'approved')
            for change in ({'total_paid_amount':'1.00'},{'id':'ORDLIVE123'}):
                with self.assertRaises(ValueError):mp.order_payment(local,remote|change)
            self.assertEqual(mp.order_payment(local,remote|{'status':'action_required','status_detail':'waiting_capture'})['status'],'pending')
            self.assertEqual(mp.order_payment(local,remote|{'status_detail':'partially_refunded'})['status'],'partially_refunded')
            self.assertEqual(mp.order_payment(local,remote|{'transactions':{'chargebacks':[{'id':'cb'}]}})['status'],'charged_back')
        finally:await client.aclose()

    async def test_production_account_cannot_create_test_orders(self):
        async def handler(request):return httpx.Response(200,json={'id':99,'tags':[]})
        client=httpx.AsyncClient(base_url='https://api.mercadopago.com',transport=httpx.MockTransport(handler))
        mp=MercadoPago(Config('fake',True,'test','https://shop.example.test',api='orders'),client)
        try:
            with self.assertRaises(ValueError):await mp.preference({'id':'a'})
        finally:await client.aclose()

    async def test_test_account_cannot_create_live_orders(self):
        async def handler(request):return httpx.Response(200,json={'id':99,'tags':['test_user']})
        client=httpx.AsyncClient(base_url='https://api.mercadopago.com',transport=httpx.MockTransport(handler))
        mp=MercadoPago(Config('fake',True,'live','https://shop.example.test',api='orders'),client)
        try:
            with self.assertRaises(ValueError):await mp.preference({'id':'a'})
        finally:await client.aclose()

if __name__=='__main__':unittest.main()
