"""Unit tests for the Firestore catalog normalization and upsert behavior."""

import unittest
import logging
import tempfile
from pathlib import Path
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

from firestore_catalog import catalog_document_id, prepare_catalog_book_document, persist_catalog_books
from catalog_cache import CatalogCache


class FakeDocument:
    def __init__(self):
        self.calls = []
        self.data = {}

    def create(self, document, **kwargs):
        from google.api_core.exceptions import AlreadyExists
        if self.data:
            raise AlreadyExists('existing')
        self.set(document)

    def set(self, document, merge=False):
        self.calls.append((document, merge))
        self.data.update(deepcopy(document))

    def get(self, transaction=None):
        return SimpleNamespace(exists=bool(self.data), to_dict=lambda:deepcopy(self.data))


class FakeTransaction:
    def set(self, reference, document, merge=False):
        reference.set(document, merge)


class FakeCollection:
    def __init__(self):
        self.documents = {}

    def document(self, identifier):
        return self.documents.setdefault(identifier, FakeDocument())


class FakeDatabase:
    def __init__(self):
        self.collections = {}

    def collection(self, name):
        return self.collections.setdefault(name, FakeCollection())

    def transaction(self):
        return FakeTransaction()


class FirestoreCatalogTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cache = CatalogCache(Path(folder.name) / 'catalog.sqlite3')
        patcher = patch('firestore_catalog.get_catalog_cache', return_value=cache)
        patcher.start()
        self.addCleanup(patcher.stop)
        public_index = patch('public_catalog_index.publish_public_index', return_value=0)
        public_index.start()
        self.addCleanup(public_index.stop)
        self.cache = cache
        self.book = {
            "title": "Segunda Fundación", "author": "Isaac Asimov", "price": "$ 289",
            "price_original": "$ 89", "url": "https://example.test/segunda-fundacion",
            "image_url": "https://example.test/cover.jpg", "pages": "304 páginas",
            "availability": True, "delivery_estimate": "Envío rápido", "source": "buscalibre",
        }

    def expire_receipts(self):
        with self.cache.connect() as conn:
            conn.execute('UPDATE scraper_receipts SET confirmed_at=0')
            conn.commit()

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def test_arepo_revalidation_is_conditional(self):
        from arepo_publisher import publish
        from manual_catalog import ManualBook
        from firestore_catalog import ManualBookConflict
        database=FakeDatabase()
        book=ManualBook(title='Grandeza',author='Autor',condition='Nuevo',format='Tapa dura',
                        stock=2,cost=100,price=350,delivery_from=1,delivery_to=3,
                        delivery_unit='días naturales',confirmed=True)
        old=book.catalog_payload()
        bid=catalog_document_id(dict(old,seller_name='Los libros de la buena memoria'))
        new=book.model_copy(update=dict(price=425,delivery_from=7,delivery_to=9)).catalog_payload()
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database,enabled=True)), patch('firebase_admin.firestore.transactional',lambda fn:fn):
            publish(old,bid)
            for _ in range(2):
                publish(dict(new,_previous=old),bid)
            docs=database.collection('books').documents
            self.assertEqual(list(docs),[bid])
            self.assertEqual(len(docs[bid].calls),2)
            self.assertEqual(docs[bid].data['price'],425)
            self.assertEqual(docs[bid].data['delivery'],'7 a 9 días naturales')
            docs[bid].data['stock']=0
            with self.assertRaises(ManualBookConflict):
                publish(dict(old,_previous=new),bid)
            self.assertEqual(docs[bid].data['stock'],0)

    def test_new_books_and_repeat_after_restart(self):
        database = FakeDatabase()
        database.project = 'test'
        self.cache.set_state('ready','1')
        books = [dict(self.book, title=f'Libro de aventuras {i}', url=f'https://example.test/book/{i}') for i in range(20)]
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database,enabled=True)), patch.object(FakeDocument,'get',side_effect=AssertionError('unexpected read')):
            self.assertEqual(persist_catalog_books(books,'aventuras',queue_index=True),20)
            with patch('firestore_catalog.get_catalog_cache',return_value=CatalogCache(self.cache.path)):
                self.assertEqual(persist_catalog_books(books,'aventuras',queue_index=True),20)
        self.assertEqual(sum(len(d.calls) for d in database.collection('books').documents.values()),20)
        self.assertEqual(self.cache.publication_status()['requested'],20)

    def test_missing_local_book_preserves_remote_override(self):
        database = FakeDatabase()
        self.cache.set_state('ready','1')
        doc=database.collection('books').document(catalog_document_id(self.book))
        doc.data={**prepare_catalog_book_document(self.book,'test'),'manualPriceOverride':True,'price':799}
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database,enabled=True)), patch('firebase_admin.firestore.transactional',lambda fn:fn):
            persist_catalog_books([self.book],'new',queue_index=True)
        self.assertEqual(self.cache.book(catalog_document_id(self.book))['price'],799)

    def test_normalizes_scraper_data_for_the_web_catalog(self):
        document = prepare_catalog_book_document(self.book, "Segunda Fundación Asimov")
        self.assertEqual(document["title"], "Segunda Fundación")
        self.assertEqual(document["price"], 289.0)
        self.assertEqual(document["pages"], 304)
        self.assertEqual(document["searchTerms"], ["Segunda Fundación Asimov"])
        self.assertTrue(document["imageUrl"].startswith("https://"))

    def test_has_a_stable_id_for_upserts(self):
        self.assertEqual(catalog_document_id(self.book), catalog_document_id(dict(self.book)))

    def test_buscalibre_editions_have_distinct_ids(self):
        first = dict(self.book, source='buscalibre',
                     url='https://www.buscalibre.com.mx/libro-la-cenicienta-rebelde/9789564033198/p/62620008')
        second = dict(first, url='https://www.buscalibre.com.mx/libro-la-cenicienta-rebelde/9788491825289/p/51513386')
        self.assertNotEqual(catalog_document_id(first), catalog_document_id(second))
        self.assertEqual(catalog_document_id(first), catalog_document_id(dict(first, title='Otro título')))

    def test_saves_each_result_with_merge(self):
        database = FakeDatabase()
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database,enabled=True)), patch('firebase_admin.firestore.transactional',lambda fn:fn):
            self.assertEqual(persist_catalog_books([self.book], "fundación"), 1)
        document = next(iter(database.collection("books").documents.values()))
        self.assertEqual(len(document.calls), 1)
        self.assertTrue(document.calls[0][1])

    def test_retry_updates_same_offer_and_preserves_previous_search_terms(self):
        database = FakeDatabase()
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database,enabled=True)), patch('firebase_admin.firestore.transactional',lambda fn:fn):
            persist_catalog_books([self.book], 'primera consulta')
            persist_catalog_books([{**self.book,'price':'$ 299'}], 'consulta reanudada')
        documents=database.collection('books').documents
        self.assertEqual(len(documents),1)
        document=next(iter(documents.values())).data
        self.assertEqual(document['searchTerms'], ['primera consulta','consulta reanudada'])
        self.assertEqual(len(document['priceHistory']),1)
        self.assertEqual(document['priceHistory'][0]['price'],299)

    def test_failed_persistence_raises_so_query_stays_pending(self):
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(enabled=False,db=None)):
            with self.assertRaisesRegex(RuntimeError,'Firestore'):
                persist_catalog_books([self.book], 'fundación')

    def test_publication_is_immediate_and_failed_publication_can_retry_without_rewriting_book(self):
        database = FakeDatabase()
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database, enabled=True)), \
             patch('firebase_admin.firestore.transactional', lambda fn: fn), \
             patch('public_catalog_index.publish_public_index', side_effect=[RuntimeError('quota'), 0]) as publish:
            self.assertEqual(persist_catalog_books([self.book], 'fundación'), 1)
            self.assertEqual(persist_catalog_books([self.book], 'fundación'), 1)
        document = next(iter(database.collection('books').documents.values()))
        self.assertEqual(len(document.calls), 1)
        self.assertEqual(publish.call_count, 2)
        self.assertTrue(all(call.kwargs['force'] for call in publish.call_args_list))

    def test_identical_retry_is_confirmed_without_a_second_write_or_read(self):
        database = FakeDatabase()
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database, enabled=True)), patch('firebase_admin.firestore.transactional', lambda fn: fn):
            self.assertEqual(persist_catalog_books([self.book, self.book], 'fundación'), 1)
            document = next(iter(database.collection('books').documents.values()))
            timestamp = document.data['updatedAt']
            with patch.object(document, 'get', side_effect=AssertionError('unexpected duplicate read')):
                self.assertEqual(persist_catalog_books([self.book], 'fundación'), 1)
            self.assertEqual(len(document.calls), 1)
            self.assertEqual(document.data['updatedAt'], timestamp)

    def test_unchanged_after_memory_cache_expires_does_not_write(self):
        database = FakeDatabase()
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database, enabled=True)), patch('firebase_admin.firestore.transactional', lambda fn: fn):
            persist_catalog_books([self.book], 'fundación')
            self.expire_receipts()
            persist_catalog_books([self.book], 'fundación')
        document = next(iter(database.collection('books').documents.values()))
        self.assertEqual(len(document.calls), 1)

    def test_changed_price_and_return_to_previous_price_are_both_saved(self):
        database = FakeDatabase()
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database, enabled=True)), patch('firebase_admin.firestore.transactional', lambda fn: fn):
            for price in ('$ 289', '$ 299', '$ 289'):
                persist_catalog_books([{**self.book, 'price': price}], 'fundación')
        document = next(iter(database.collection('books').documents.values()))
        self.assertEqual(len(document.calls), 3)
        self.assertEqual(document.data['price'], 289)

    def test_manual_price_survives_supplier_rescan(self):
        database = FakeDatabase()
        book = {**self.book, 'source':'abebooks', 'price':'$ 649',
                'total_cost_mxn':457.92, 'source_price':11}
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database, enabled=True)), patch('firebase_admin.firestore.transactional', lambda fn: fn):
            persist_catalog_books([book], 'fundación')
            document = next(iter(database.collection('books').documents.values()))
            document.data.update(price=399, priceText='$ 399', priceManuallySet=True)
            document.data['priceHistory'][0].update(price=399, priceText='$ 399', priceManuallySet=True)
            persist_catalog_books([{**book, 'price':'$ 699'}], 'fundación')
        self.assertEqual(document.data['price'], 399)
        self.assertEqual(document.data['priceHistory'][0]['price'], 399)
        self.assertTrue(document.data['priceHistory'][0]['priceManuallySet'])
        self.assertAlmostEqual(document.data['markupMXN'], -58.92)

    def test_unchanged_secondary_supplier_does_not_flip_card_or_write(self):
        database = FakeDatabase()
        other = {**self.book, 'source': 'mercadolibre', 'url': 'https://other.test/book'}
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database, enabled=True)), patch('firebase_admin.firestore.transactional', lambda fn: fn):
            persist_catalog_books([self.book], 'fundación')
            persist_catalog_books([other], 'fundación')
            self.expire_receipts()
            persist_catalog_books([self.book], 'fundación')
        document = next(iter(database.collection('books').documents.values()))
        self.assertEqual(len(document.calls), 2)
        self.assertEqual(document.data['source'], 'mercadolibre')

    def test_gandhi_and_abebooks_preserve_distinct_payment_links_in_either_order(self):
        gandhi = dict(self.book, title='LA DIVINA COMEDIA', source='gandhi', price=289,
                      isbn='9786078538348', url='https://www.gandhi.com.mx/la-divina-comedia-9786078538348/p')
        abe = dict(gandhi, source='abebooks', price=589, isbn='9788497945882',
                   url='https://www.abebooks.com/DIVINA-COMEDIA/32222815321/bd')
        for first, second in ((gandhi, abe), (abe, gandhi)):
            db = FakeDatabase()
            ids = []
            with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=db, enabled=True)), patch('firebase_admin.firestore.transactional',lambda fn:fn):
                for item in [first,second,second,dict(second,price=699)]:
                    persist_catalog_books([item], 'divina comedia', saved_ids=ids)
            docs=db.collection('books').documents
            self.assertEqual(len(docs),2)
            self.assertEqual(ids[0],'cc830529730d303a73148626')
            self.assertNotEqual(ids[0],ids[1])
            self.assertEqual(ids[1:],[ids[1]]*3)
            self.assertEqual(docs[ids[0]].data['source'],first['source'])
            self.assertEqual(docs[ids[0]].data['price'],first['price'])
            self.assertEqual(docs[ids[1]].data['price'],699)
            self.assertEqual(docs[ids[1]].data['source'],second['source'])

    def test_galleries_stay_with_their_offer_and_survive_partial_updates(self):
        database=FakeDatabase()
        first={**self.book,'image_urls':['https://example.test/cover.jpg','https://example.test/back.jpg']}
        second={**self.book,'source':'mercadolibre','url':'https://example.test/otra-oferta','image_url':'https://example.test/otra-portada.jpg'}
        with patch('firestore_catalog.catalog_writer',SimpleNamespace(db=database,enabled=True)),patch('firebase_admin.firestore.transactional',lambda fn:fn):
            persist_catalog_books([first],'primera')
            persist_catalog_books([self.book],'actualización sin galería')
            saved=next(iter(database.collection('books').documents.values())).data
            self.assertEqual(saved['imageUrls'],first['image_urls'])
            persist_catalog_books([second],'otra oferta')
        saved=next(iter(database.collection('books').documents.values())).data
        self.assertEqual(saved['imageUrls'],[second['image_url']])
        original=next(p for p in saved['priceHistory'] if p['url']==first['url'])
        self.assertEqual(original['imageUrls'],first['image_urls'])

    def test_supplier_offer_deadline_is_persisted_once_and_cleared_without_offer(self):
        database = FakeDatabase()
        offer = {**self.book, 'source_price': 89, 'supplier_list_price': 500}
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(db=database, enabled=True)), patch('firebase_admin.firestore.transactional', lambda fn:fn):
            persist_catalog_books([offer], 'fundación')
            document = next(iter(database.collection('books').documents.values()))
            deadline = document.data['supplierOfferExpiresAt']
            self.assertTrue(deadline)
            self.expire_receipts()
            persist_catalog_books([offer], 'fundación')
            self.assertEqual(document.data['supplierOfferExpiresAt'], deadline)
            self.assertEqual(len(document.calls), 1)
            persist_catalog_books([{**offer, 'supplier_list_price': 0}], 'fundación')
        self.assertEqual(document.data['supplierListPrice'], 0)
        self.assertEqual(document.data['supplierOfferExpiresAt'], '')
        self.assertEqual(document.data['priceHistory'][0]['supplierOfferExpiresAt'], '')


if __name__ == "__main__":
    unittest.main()
