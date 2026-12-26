import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from catalog_cache import CatalogCache
from firestore_catalog import catalog_document_id, persist_catalog_books
from manual_catalog import manual_catalog_router
from test_firestore_catalog import FakeDatabase


class ManualTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDatabase()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = CatalogCache(Path(folder.name)/'catalog.sqlite3')
        self.cache.set_state('ready','1')
        self.enterContext(patch.dict(os.environ, {'FIREBASE_CATALOG_COLLECTION':'test_books'}))
        self.enterContext(patch('firestore_catalog.catalog_writer', SimpleNamespace(enabled=True, db=self.db)))
        self.enterContext(patch('firestore_catalog.get_catalog_cache',return_value=self.cache))
        self.enterContext(patch('firebase_admin.firestore.transactional',lambda f:f))
        self.index=self.enterContext(patch('public_catalog_index.publish_public_index'))
        app=FastAPI()
        app.include_router(manual_catalog_router(persist_catalog_books))
        self.client=self.enterContext(TestClient(app))
        self.data=dict(title='La isla del tesoro',author='Stevenson',format='Tapa dura',condition='Usado',
                       stock=3,cost=320.50,shipping=95,price=578,delivery_from=3,delivery_to=6,
                       delivery_unit='días hábiles',confirmed=True)

    def post(self,**changes):
        return self.client.post('/catalog/import/manual',json={**self.data,**changes})

    def test_legacy_backend_bridge_only_accepts_local_seller_panel(self):
        from manual_catalog_bridge import create_app
        app=create_app(persist_catalog_books)
        with TestClient(app,base_url='http://127.0.0.1:8017') as panel:
            path='/catalog/import/manual'
            for origin in ('https://example.org','http://localhost:5174'):
                self.assertEqual(panel.post(path,json=self.data,headers={'origin':origin}).status_code,403)
            self.assertFalse(self.db.collection('test_books').documents)
            for port in (5173,5175):
                headers={'origin':f'http://localhost:{port}'}
                response=panel.post(path,json=self.data,headers=headers)
                self.assertEqual(response.status_code,201,response.text)
                self.assertEqual(response.headers['access-control-allow-origin'],headers['origin'])
            self.assertEqual(len(self.db.collection('test_books').documents),1)
            doc=self.db.collection('test_books').document(response.json()['id'])
            self.assertEqual(len(doc.calls),1)
            self.assertEqual(doc.data['price'],578)

    def test_manual_book_without_url_is_searchable_at_exact_price(self):
        response=self.post()
        self.assertEqual(response.status_code,201,response.text)
        identifier=response.json()['id']
        doc=self.db.collection('test_books').document(identifier).data
        self.assertEqual((doc['price'],doc['totalCostMXN'],doc['markupMXN']),(578,415.50,162.50))
        self.assertEqual((doc['stock'],doc['delivery']),(3,'3 a 6 días hábiles'))
        self.assertEqual(doc['url'],response.json()['store_url'])
        self.assertEqual(doc['source'],'manual')
        self.assertTrue(doc['availability'] and doc['priceIncludesShipping'])
        self.assertNotIn('retailOfferExpiresAt',doc)
        self.assertNotEqual(identifier,catalog_document_id(dict(self.data,source='amazon')))
        self.assertEqual(self.cache.page(1,'isla tesoro')['books'][0]['id'],identifier)
        self.index.assert_called_once_with(self.db,force=True,wait_for_lock=False)

    def test_unique_edition_and_conflict(self):
        a=self.post(year='1970',edition='Primera').json()['id']
        b=self.post(year='1990',edition='Segunda').json()['id']
        self.assertNotEqual(a,b)
        self.assertEqual(self.post(year='1970',edition='Primera',price=999).status_code,409)
        self.assertEqual(self.db.collection('test_books').document(a).data['price'],578)

    def test_photo_isbn_and_retry_after_index_error(self):
        self.index.side_effect=[RuntimeError('offline'),None]
        links=['https://example.org/cover.jpg','https://example.org/back.jpg']
        self.data.update(image_urls=links,actual_photo=True,isbn='978-0123456789',seller_name='Mi librería',
                         url='https://example.org/book')
        first=self.post()
        self.assertEqual(first.status_code,201)
        self.assertTrue(first.json()['index_pending'])
        result=self.post()
        self.assertEqual(result.status_code,201,result.text)
        doc=self.db.collection('test_books').document(result.json()['id'])
        self.assertEqual(len(doc.calls),1)
        self.assertEqual(doc.data['actualPhotoUrl'],links[0])
        self.assertEqual(doc.data['imageUrls'],links)
        self.assertEqual(doc.data['sellerName'],'Mi librería')
        self.assertEqual(self.post(isbn='9780123456789',stock=5).status_code,409)

    def test_queued_manual_book_and_status_without_resubmission(self):
        app=FastAPI()
        app.include_router(manual_catalog_router(persist_catalog_books,queue_index=True))
        with TestClient(app) as client:
            result=client.post('/catalog/import/manual',json=self.data)
            self.assertEqual(result.status_code,201,result.text)
            saved=result.json()
            self.assertTrue(saved['index_pending'])
            self.index.assert_not_called()
            self.cache.set_state('public_index_completed',saved['index_version'])
            progress=client.get('/catalog/import/manual/publication').json()
            self.assertFalse(progress['pending'])
            self.assertEqual(progress['completed'],saved['index_version'])
            self.assertEqual(len(self.db.collection('test_books').document(saved['id']).calls),1)

    def test_quota_during_write_is_not_reported_as_saved(self):
        from google.api_core.exceptions import ResourceExhausted
        with patch('firestore_catalog.catalog_writer.db.transaction',side_effect=ResourceExhausted('quota')):
            result=self.post()
        self.assertEqual(result.status_code,429)
        self.assertFalse(self.cache.publication_status()['pending'])

    def test_invalid_input_never_written(self):
        for change in [dict(title='  '),dict(confirmed=False),dict(price=415),dict(shipping=-1),dict(stock=0),
                       dict(format='Kindle'),dict(url='https://example.org/ebooks/x'),dict(delivery_to=2),
                       dict(image_urls=['file:///secret']),dict(actual_photo=True)]:
            with self.subTest(change=change):
                self.assertEqual(self.post(**change).status_code,422)
        self.assertFalse(self.db.collection('test_books').documents)
        self.index.assert_not_called()
