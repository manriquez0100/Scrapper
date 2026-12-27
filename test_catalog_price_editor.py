import unittest
from datetime import datetime, timezone

from catalog_price_editor import price_patch
from catalog_campaigns import retail_price
from promotions import promotional_price, END

NOW=datetime(2026,12,16,tzinfo=timezone.utc)

class PriceEditorTests(unittest.TestCase):
    def test_active_retail_offer_keeps_discount_and_expiration(self):
        book={'price':499,'retailOfferPrice':499,'retailRegularPrice':899,
              'retailOfferStartedAt':'2026-12-15T00:00:00+00:00','retailOfferExpiresAt':'2026-12-20T00:00:00+00:00'}
        patch=price_patch(book,599,NOW)
        self.assertEqual(patch['retailOfferPrice'],599)
        self.assertGreater(patch['retailRegularPrice'],599)
        self.assertAlmostEqual(599/patch['retailRegularPrice'],499/899,places=4)
        self.assertEqual(retail_price({**book,**patch},NOW),599)
        self.assertNotIn('retailOfferExpiresAt',patch)

    def test_seasonal_offer_remains_chargeable(self):
        book={'price':699,'promotionId':'christmas-2026','promotionPrice':499,
              'promotionRegularPrice':699,'promotionExpiresAt':END}
        patch=price_patch(book,599,NOW)
        self.assertEqual(patch['promotionPrice'],599)
        self.assertGreater(patch['promotionRegularPrice'],599)
        self.assertEqual(float(promotional_price({**book,**patch},NOW)),599)
        with self.assertRaisesRegex(ValueError,'terminado en 99'):
            price_patch(book,600,NOW)

    def test_plain_price_updates_without_creating_discount(self):
        self.assertEqual(price_patch({'price':499},549,NOW)['price'],549)

class LocalEditorTests(unittest.TestCase):
    def test_search_locally_then_reject_stale_price(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        from pathlib import Path
        from catalog_cache import CatalogCache
        from catalog_price_editor import price_editor_router
        db=Mock()
        app=FastAPI()
        app.include_router(price_editor_router(db))
        url='/catalog/price-editor'
        with TemporaryDirectory() as tmp, TestClient(app) as client:
            cache=CatalogCache(Path(tmp)/'catalog.db')
            cache.set_state('ready','1')
            for i in range(20):
                cache.record(str(i),dict(id=str(i),title=f'Libro ejemplo {i}',price=499,url=f'https://example.test/{i}'))
            with patch('catalog_cache.get_catalog_cache',return_value=cache):
                for query,n in [('Libro',20),('https://store.test/libro/1/',1),('https://example.test/1',1)]:
                    self.assertEqual(len(client.get(url,params={'query':query}).json()['books']),n)
                db.collection.assert_not_called()
                ref=db.collection.return_value.document.return_value
                ref.get.return_value.to_dict.return_value={**cache.book('1'),'price':599}
                response=client.put(url+'/1',json={'price':699,'expectedPrice':499})
                self.assertEqual(response.status_code,409)
                ref.update.assert_not_called()
                self.assertEqual(cache.book('1')['price'],599)
                self.assertEqual(client.put(url+'/1',json={'price':699,'expectedPrice':599}).status_code,200)
                ref.update.assert_called_once()

if __name__=='__main__':unittest.main()
