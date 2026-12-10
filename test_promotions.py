import unittest
from datetime import datetime
from promotions import discount_price,promotional_price,END
class PromotionsTests(unittest.TestCase):
 def test_rounding_and_invalid_prices(self):
  self.assertEqual(discount_price(899,10),799)
  self.assertEqual(discount_price(1499,20),1199)
  self.assertEqual(discount_price(899,10,750),699)
  with self.assertRaises(ValueError):discount_price(99,10)
 def test_local_checkout_uses_server_promotion(self):
  from unittest.mock import patch
  from mercado_pago import quote_books
  b={'title':'Libro','price':899,'promotionId':'christmas-2026','promotionPrice':799,'promotionRegularPrice':899,'promotionExpiresAt':END}
  clock=datetime.fromisoformat('2026-12-20T23:59:59-06:00')
  with patch('mercado_pago.promotional_price',side_effect=lambda book:promotional_price(book,clock)):
   self.assertEqual(quote_books(['book'],{'book':b},79900)[1],79900)
   with self.assertRaises(ValueError):quote_books(['book'],{'book':b},69900)
 def test_expiry_and_regular_price_changes(self):
  b={'price':899,'promotionId':'christmas-2026','promotionPrice':799,'promotionRegularPrice':899,'promotionExpiresAt':END}
  self.assertEqual(promotional_price(b,datetime.fromisoformat('2026-12-20T23:59:59-06:00')),799)
  self.assertEqual(promotional_price(b,datetime.fromisoformat(END)),899)
  self.assertEqual(promotional_price({**b,'price':999},datetime.fromisoformat('2026-12-10T00:00:00-06:00')),999)
  self.assertEqual(promotional_price({**b,'promotionPrice':800},datetime.fromisoformat('2026-12-10T00:00:00-06:00')),899)
class AdminIntegrationTests(unittest.TestCase):
 def test_add_search_limits_and_remove_keep_regular_price(self):
  from unittest.mock import patch
  from fastapi import FastAPI
  from fastapi.testclient import TestClient
  from promotions import promotion_router
  from firebase_admin import firestore
  data={('books','book'):{'title':'Principito','price':899,'totalCostMXN':641,'stock':1},
        ('books','hero'):{'title':'El Héroe de las mil Caras','source':'buscalibre','price':1149,'priceOriginalValue':849.25,'stock':1},
        ('books','other'):{'title':'EL HÉROE DE LAS MIL CARAS','source':'abebooks','price':2399,'totalCostMXN':2217.71,'stock':1},
        ('promotion_costs','hero'):{'costMXN':870}}
  class Snap:
   def __init__(self,key):self.id=key[1];self.key=key;self.exists=key in data
   def to_dict(self):return dict(data.get(self.key,{}))
  class Ref:
   def __init__(self,key):self.key=key
   def get(self,**kwargs):return Snap(self.key)
   def update(self,values):
    for k,v in values.items():
     if v is firestore.DELETE_FIELD:data[self.key].pop(k,None)
     else:data[self.key][k]=v
  class Collection:
   def __init__(self,name):self.name=name
   def document(self,id):return Ref((self.name,id))
   def where(self,**kwargs):return self
   def limit(self,n):return self
   def stream(self,**kwargs):return [Snap(k) for k,v in data.items() if k[0]==self.name and v.get('promotionId')]
  class Tx:
   def update(self,ref,values):ref.update(values)
   def set(self,ref,values,**kwargs):data[ref.key]=values
  class DB:
   def collection(self,name):return Collection(name)
   def transaction(self):return Tx()
   def get_all(self,refs):return [Snap(r.key) for r in reversed(refs)]
  app=FastAPI();app.include_router(promotion_router(DB()));client=TestClient(app)
  cache=type('Cache',(),{'page':lambda self,page,query,**kwargs:{'books':[{'id':id} for id in (['book'] if query=='principito' else ['hero','other'])]}})()
  with patch('catalog_cache.get_catalog_cache',return_value=cache):
   results=client.get('/promotions/christmas?query=principito').json()['books']
  self.assertEqual(len(results),1)
  self.assertEqual(results[0]['minimumPrice'],699)
  self.assertEqual(results[0]['maxDiscountPercent'],22.24)
  with patch('catalog_cache.get_catalog_cache',return_value=cache):
   editions=client.get('/promotions/christmas?query=el heroe de las mil caras').json()['books']
  self.assertEqual([b['id'] for b in editions],['hero','other'])
  self.assertEqual(editions[0]['source'],'buscalibre')
  self.assertEqual(editions[0]['price'],1149)
  self.assertEqual(editions[0]['costMXN'],870)
  self.assertEqual(editions[0]['minimumPrice'],899)
  self.assertEqual(editions[0]['maxDiscountPercent'],21.75)
  with patch('firebase_admin.firestore.transactional',side_effect=lambda fn:fn):
   response=client.put('/promotions/christmas/book',json={'discountPercent':10})
   denied=client.put('/promotions/christmas/book',json={'discountPercent':30})
  self.assertEqual(response.status_code,200,response.text)
  self.assertEqual(response.json()['price'],799)
  self.assertEqual(denied.status_code,422)
  self.assertEqual(data[('books','book')]['price'],899)
  self.assertEqual(len(client.get('/promotions/christmas').json()['books']),1)
  self.assertEqual(client.delete('/promotions/christmas/book').status_code,200)
  self.assertEqual(client.get('/promotions/christmas').json()['books'],[])
  self.assertEqual(data[('books','book')]['price'],899)
  with patch('firebase_admin.firestore.transactional',side_effect=lambda fn:fn):
   approved=client.put('/promotions/christmas/hero',json={'discountPercent':21.75})
   below_cost=client.put('/promotions/christmas/hero',json={'discountPercent':30,'costMXN':849.25})
  self.assertEqual(approved.status_code,200,approved.text)
  self.assertEqual(approved.json()['price'],899)
  self.assertEqual(approved.json()['regularPrice'],1149)
  self.assertEqual(below_cost.status_code,422)
  self.assertEqual(data[('books','other')]['price'],2399)
  self.assertNotIn('promotionPrice',data[('books','other')])
 def test_unknown_cost_blocks_until_confirmed(self):
  from promotions import price_limits,catalog_cost,discount_price
  self.assertIsNone(catalog_cost({'source':'abebooks','priceOriginalValue':30,'currency':'MXN'}))
  self.assertEqual(price_limits(899,None)['maxDiscountPercent'],0)
  with self.assertRaises(ValueError):discount_price(899,30,cost=641)
  self.assertEqual(discount_price(899,22.24,cost=641),699)
if __name__=='__main__':unittest.main()
