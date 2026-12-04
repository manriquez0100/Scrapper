"""Opt-in integration: real Firestore/Auth + simulated Mercado Pago; cleans only QA docs."""
import asyncio
import json
from pathlib import Path
from uuid import uuid4
import httpx
import requests
from firebase_admin import auth
from firebase_uploader import FirebaseUploader
from google.cloud.firestore_v1.base_query import FieldFilter
from mercado_pago import Config, MercadoPago, PaymentsService
from test_mercado_pago import CUSTOMER

def fields(value):
    if isinstance(value,bool):return {'booleanValue':value}
    if isinstance(value,int):return {'integerValue':str(value)}
    if isinstance(value,str):return {'stringValue':value}
    if isinstance(value,list):return {'arrayValue':{'values':[fields(v) for v in value]}}
    return {'mapValue':{'fields':{k:fields(v) for k,v in value.items()}}}

async def run():
    writer=FirebaseUploader();db=writer.db
    config=json.loads((Path(__file__).resolve().parent.parent/'store'/'public'/'firebase-config.json').read_text())
    users=[];order_id=str(uuid4());owner=None
    try:
        for _ in range(2):
            r=requests.post('https://identitytoolkit.googleapis.com/v1/accounts:signUp',params={'key':config['apiKey']},json={'returnSecureToken':True},timeout=20);r.raise_for_status();users.append(r.json())
        owner=users[0]['localId'];token={'Authorization':'Bearer '+users[0]['idToken']}
        candidates=list(db.collection('books').where(filter=FieldFilter('priceIncludesShipping','==',True)).limit(10).stream())
        book=next(((d.id,json.dumps(d.to_dict(),default=str)) for d in candidates if float(d.to_dict().get('price',0))>0 and int(d.to_dict().get('stock',1))>0),None)
        if not book: raise RuntimeError('No hay una ficha con envío cotizado para esta prueba. No se modifica el catálogo.')
        document=json.loads(book[1]);amount=round(float(document['price'])*100)
        base=f'https://firestore.googleapis.com/v1/projects/{db.project}/databases/(default)/documents'
        row={'ownerId':owner,'orderId':order_id,'customer':CUSTOMER,'bookIds':[book[0]],'expectedCents':amount,'status':'queued','requestCount':1}
        name=f'projects/{db.project}/databases/(default)/documents/mp_checkout_requests/{owner}'
        r=requests.post(base+':commit',headers=token,json={'writes':[{'update':{'name':name,'fields':fields(row)['mapValue']['fields']},'currentDocument':{'exists':False},'updateTransforms':[{'fieldPath':k,'setToServerValue':'REQUEST_TIME'} for k in ('createdAt','updatedAt','quotaAt')]}]},timeout=20)
        assert r.status_code==200,(r.status_code,r.text[:300])
        async def transport(request):
            if request.url.path=='/users/me':return httpx.Response(200,json={'id':99})
            if request.url.path=='/checkout/preferences/search':return httpx.Response(200,json={'elements':[]})
            if request.url.path=='/checkout/preferences':return httpx.Response(201,json={'id':'QA-NOT-A-REAL-PREFERENCE','sandbox_init_point':'https://sandbox.mercadopago.com.mx/checkout/v1/redirect?pref_id=QA-NOT-REAL'})
            if request.url.path=='/v1/payments/search':return httpx.Response(200,json={'results':[{'id':'QA-NOT-A-PAYMENT','external_reference':order_id,'transaction_amount':amount/100,'collector_id':99,'currency_id':'MXN','live_mode':False,'status':'approved'}]})
            raise AssertionError('Unexpected endpoint')
        async with httpx.AsyncClient(base_url='https://api.mercadopago.com',transport=httpx.MockTransport(transport)) as client:
            cfg=Config('QA-not-a-token',True,'test','https://shop.example.test')
            service=PaymentsService(db,cfg,MercadoPago(cfg,client))
            await service.prepare({**row,'id':owner})
            order=db.collection('mp_orders').document(order_id).get().to_dict()
            assert order['totalCents']==amount
            await service.reconcile(order)
            paid=db.collection('mp_orders').document(order_id).get().to_dict()
            assert paid['paymentStatus']=='approved' and paid['fulfillmentStatus']=='new' and paid['notificationPending']
            await service.reconcile(paid)
            assert db.collection('mp_orders').document(order_id).get().to_dict()['paidAt']==paid['paidAt']
        for label,headers,expected in [('owner',token,200),('other',{'Authorization':'Bearer '+users[1]['idToken']},403),('public',{},403)]:
            response=requests.get(base+'/mp_orders/'+order_id,headers=headers,timeout=20);assert response.status_code==expected,(label,response.status_code)
        spoof=requests.patch(base+'/mp_orders/'+order_id+'?updateMask.fieldPaths=paymentStatus',headers=token,json={'fields':{'paymentStatus':{'stringValue':'approved'}}},timeout=20)
        assert spoof.status_code==403
        print('PASS: real Firestore checkout request, private reads, server cents, durable paid event, duplicate notification guard. Mercado Pago HTTP simulated: no real payment or email.')
    finally:
        db.collection('mp_orders').document(order_id).delete()
        if owner:db.collection('mp_checkout_requests').document(owner).delete()
        for user in users:auth.delete_user(user['localId'])

if __name__=='__main__':asyncio.run(run())
