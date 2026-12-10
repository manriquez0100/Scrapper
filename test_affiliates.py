import unittest
from types import SimpleNamespace
from affiliates import affiliate_snapshot, commission_eligible
from affiliates import affiliates_router

class AffiliateTests(unittest.TestCase):
    def setUp(self):
        self.data={('affiliate_codes','LEER5'):{'ownerId':'creator'},('affiliates','creator'):{'ownerId':'creator','code':'LEER5','name':'Creadora','email':'creator@example.test','phone':'+524771234567','active':True}}
        self.db=SimpleNamespace(collection=lambda name:SimpleNamespace(document=lambda code:SimpleNamespace(get=lambda:SimpleNamespace(to_dict=lambda:self.data.get((name,code))))))
    def test_local_checkout_uses_private_registry_and_returns_no_contact_information(self):
        self.assertEqual(affiliate_snapshot(self.db,'LEER5','buyer',{'email':'buyer@example.test'}),{'code':'LEER5','name':'Creadora','commissionCents':2000,'termsVersion':'referrals-v2'})
        self.assertIsNone(affiliate_snapshot(self.db,None,'buyer',{}))
        for code in ['bad!', 'LONGER', 'abc', 'NONE']:
            with self.assertRaises(ValueError):affiliate_snapshot(self.db,code,'buyer',{})
        for owner,customer in [('creator',{}),('other',{'email':'CREATOR@example.test'}),('other',{'phone':'+524771234567'})]:
            with self.assertRaises(ValueError):affiliate_snapshot(self.db,'LEER5',owner,customer)
    def test_only_verified_live_payments_are_eligible(self):
        valid={'mode':'live','paymentStatus':'approved','paidAt':'verified','fulfillmentStatus':'delivered','affiliate':{'code':'LEER5','commissionCents':2000,'termsVersion':'referrals-v2'}}
        self.assertTrue(commission_eligible(valid))
        for patch in [{'mode':'test'},{'paidAt':None},{'paymentReview':True},{'affiliate':None}]+[{'fulfillmentStatus':s} for s in ('new','preparing','shipped')]+[{'paymentStatus':s} for s in ('pending','cancelled','rejected','refunded','partially_refunded','charged_back')]:
            self.assertFalse(commission_eligible({**valid,**patch}))

    def test_admin_history_pages_profiles_and_counts_only_delivered_verified_sales(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        profiles={f'creator{i:02}':{'name':f'Creador {i}','code':f'A{i}','email':'private@example.test','phone':'+524771234567','active':True} for i in range(22)}
        orders={f'{i:08x}-0000-4000-8000-000000000000':{'items':[{'title':'Libro'}], 'totalCents':89900,'customer':{'email':'buyer-private@example.test'},'affiliate':{'code':'LEER5','name':'Creadora','commissionCents':2000,'termsVersion':'referrals-v2'},'mode':'live','paymentStatus':'approved','paidAt':'verified','fulfillmentStatus':'delivered' if i==0 else 'shipped'} for i in range(52)}
        class Query:
            def __init__(self,data,after='',code=None,size=20):self.data,self.after,self.code,self.size=data,after,code,size
            def document(self,id):return SimpleNamespace(id=id)
            def order_by(self,*args):return self
            def where(self,filter):return Query(self.data,self.after,filter.value,self.size)
            def start_after(self,values):return Query(self.data,values['__name__'].id,self.code,self.size)
            def limit(self,size):return Query(self.data,self.after,self.code,size)
            def stream(self,**kwargs):return [SimpleNamespace(id=id,to_dict=lambda d=d:d) for id,d in sorted(self.data.items()) if id>self.after and (not self.code or d['affiliate']['code']==self.code)][:self.size]
        db=SimpleNamespace(collection=lambda name:Query(profiles if name=='affiliates' else orders))
        app=FastAPI();app.include_router(affiliates_router(db));client=TestClient(app)
        first=client.get('/payments/affiliates').json()
        self.assertEqual(len(first['affiliates']),20)
        second=client.get('/payments/affiliates',params={'after':first['nextCursor']}).json()
        self.assertEqual(len(second['affiliates']),2)
        history=client.get('/payments/affiliates/LEER5/orders').json()
        self.assertEqual(len(history['orders']),50)
        self.assertEqual(sum(o['commissionCents'] for o in history['orders']),2000)
        self.assertNotIn('customer',history['orders'][0])
        self.assertEqual(len(client.get('/payments/affiliates/LEER5/orders',params={'after':history['nextCursor']}).json()['orders']),2)
        self.assertEqual(client.get('/payments/affiliates/too_long/orders').status_code,422)

if __name__=='__main__':unittest.main()
