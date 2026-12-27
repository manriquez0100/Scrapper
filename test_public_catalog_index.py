import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from catalog_cache import CatalogCache, sync_lock
from public_catalog_index import publish_pending, publish_public_index


class PublicIndexTests(unittest.TestCase):
    def test_ready_catalog_does_not_repeat_a_daily_scan(self):
        from unittest.mock import patch
        import os
        from catalog_cache import full_import_due
        self.cache.set_state('generation','interrupted-refresh')
        self.cache.set_state('full_sync_at',0)
        with patch.dict(os.environ,{'CATALOG_FULL_SYNC_SECONDS':'0'}):
            self.assertFalse(full_import_due(self.cache))
        with patch.dict(os.environ,{'CATALOG_FULL_SYNC_SECONDS':'86400'}):
            self.assertTrue(full_import_due(self.cache))

    def test_scraper_batch_and_priority_manual(self):
        publish_pending(self.client,self.cache)
        initial=self.calls
        for i in range(40):
            self.cache.record(str(i),{'source':'buscalibre','title':'Actualizado '+str(i)})
            publish_pending(self.client,self.cache)
        self.assertEqual(self.calls,initial)
        self.assertTrue(self.cache.publication_status()['pending'])
        self.cache.record('manual',{'source':'manual','title':'Ficha urgente'})
        publish_pending(self.client,self.cache)
        self.assertEqual(self.writes['manifest']['total'],46)
        self.assertFalse(self.cache.publication_status()['pending'])
        self.assertLessEqual(self.calls-initial,17)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = CatalogCache(Path(folder.name) / 'catalog.sqlite3')
        self.cache.set_state('ready', '1')
        self.writes = {}
        self.calls = 0

        def document(identifier):
            def save(value, **kwargs):
                self.writes[identifier] = value
                self.calls += 1
            return SimpleNamespace(set=save, delete=lambda **kwargs: self.writes.pop(identifier, None))
        self.client = SimpleNamespace(collection=lambda name: SimpleNamespace(document=document))
        for index in range(45):
            self.cache.record(str(index), {'title': f'Libro {index}', 'author': 'Autora', 'price': 200,
                                          'markupMXN': 100, 'category': 'Literatura'})

    def test_cleanup_small_batches_resume_and_keep_active_buckets(self):
        from unittest.mock import Mock
        import json
        publish_public_index(self.client, self.cache, force=True)
        active = self.writes['manifest']['buckets'][0]
        expired = [{'id':str(i),'after':0} for i in range(25)]
        self.cache.set_state('public_index_gc',json.dumps(expired+[{'id':active,'after':0}]))
        batch = Mock()
        self.client.batch = Mock(return_value=batch)
        batch.commit.side_effect = [None, RuntimeError('quota')]
        with self.assertLogs('public_catalog_index',level='ERROR'):
            publish_public_index(self.client, self.cache, force=True)
        self.assertEqual(batch.delete.call_count,8)
        self.assertEqual(json.loads(self.cache.state('public_index_gc')),expired[4:])
        self.cache.set_state('public_index_at',0)
        publish_public_index(self.client,self.cache)
        self.assertEqual(batch.commit.call_count,2)
        self.cache.set_state('index_gc_at',0)
        batch.commit.side_effect=None
        publish_public_index(self.client,self.cache,force=True)
        self.assertEqual(json.loads(self.cache.state('public_index_gc')),expired[24:])
        self.assertIn(active,self.writes)

    def test_unchanged_publication_has_zero_extra_writes(self):
        initial = publish_public_index(self.client, self.cache, force=True)
        self.assertGreater(initial, 1)
        self.assertEqual(publish_public_index(self.client, self.cache, force=True), 0)
        self.assertEqual(self.calls, initial)
        self.assertEqual(self.writes['manifest']['total'], 45)
        self.assertEqual(self.writes['manifest']['sellerCount'], 0)

    def test_busy_publisher_retries_after_restart_despite_import_cooldown(self):
        with sync_lock(str(self.cache.path)+'.public-index'):
            self.cache.record('manual', {'title':'Método de guitarra', 'source':'manual'})
            self.cache.record('bl', {'title':'Método de guitarra', 'source':'buscalibre'})
            publish_pending(self.client, self.cache)
            self.assertEqual(self.calls,0)
        restarted=CatalogCache(self.cache.path)
        restarted.set_state('retry_after', 9999999999)
        self.assertTrue(restarted.publication_status()['pending'])
        publish_pending(self.client,restarted)
        self.assertFalse(restarted.publication_status()['pending'])
        self.assertEqual(self.writes['manifest']['total'],47)
        published=self.calls
        publish_pending(self.client,restarted)
        self.assertEqual(self.calls,published)

    def test_concurrent_insert_is_not_acknowledged_by_an_older_publication(self):
        original=self.client.collection
        def document(identifier):
            doc=original('index').document(identifier)
            if identifier=='manifest':
                write=doc.set
                def save(value,**kwargs):
                    self.cache.record('late',{'title':'Después de la primera lectura'})
                    write(value,**kwargs)
                doc.set=save
            return doc
        racing=SimpleNamespace(collection=lambda name: SimpleNamespace(document=document))
        publish_pending(racing,self.cache)
        self.assertEqual(self.writes['manifest']['total'],45)
        self.assertTrue(self.cache.publication_status()['pending'])
        self.cache.set_state('public_index_at','0')
        publish_pending(self.client,self.cache)
        self.assertEqual(self.writes['manifest']['total'],46)
        self.assertFalse(self.cache.publication_status()['pending'])

    def test_failed_manifest_is_retried_without_reinserting_books(self):
        from unittest.mock import Mock
        broken=Mock()
        broken.collection.return_value.document.return_value.set.side_effect=RuntimeError('quota')
        with self.assertRaisesRegex(RuntimeError,'quota'):
            publish_pending(broken,self.cache)
        self.assertTrue(self.cache.publication_status()['pending'])
        publish_pending(self.client,self.cache)
        self.assertEqual(self.calls,0)
        self.cache.set_state('index_retry_at',0)
        publish_pending(self.client,self.cache)
        self.assertFalse(self.cache.publication_status()['pending'])

    def test_unique_named_sellers_update_only_manifest(self):
        publish_public_index(self.client, self.cache, force=True)
        for identifier, seller in [('1', 'Librería Uno'), ('2', 'LIBRERIA UNO'),
                                   ('3', 'No disponible'), ('4', 'Vendedor Dos')]:
            self.cache.record(identifier, {'title': f'Libro {identifier}', 'author': 'Autora',
                                           'price': 200, 'category': 'Literatura', 'sellerName': seller})
        self.assertEqual(publish_public_index(self.client, self.cache, force=True), 1)
        self.assertEqual(self.writes['manifest']['sellerCount'], 2)

    def test_available_titles_dedupe_while_excluding_unconfirmed_stock(self):
        for key, title, extra in [
            ('a', 'La memoria', {'stock': 3}),
            ('b', 'LA MEMORIA!', {'stock': '1'}),
            ('c', 'Sin stock', {'stock': 0}),
            ('d', 'Sin dato', {}),
            ('e', 'No comprable', {'stock': 5, 'availability': False}),
            ('f', 'Solo cotizar', {'stock': 5, 'quoteOnly': True}),
            ('g', 'Otro libro', {'stock': 1}),
        ]:
            self.cache.record(key, {'title': title, 'price': 200, **extra})
        publish_public_index(self.client, self.cache, force=True)
        self.assertEqual(self.writes['manifest']['availableTitleCount'], 2)
        self.assertEqual(self.writes['manifest']['total'], 52)
    def test_price_update_changes_one_sort_bucket_and_manifest(self):
        publish_public_index(self.client, self.cache, force=True)
        self.cache.record('1', {'title': 'Libro 1', 'author': 'Autora', 'price': 350, 'category': 'Literatura'})
        self.assertEqual(publish_public_index(self.client, self.cache, force=True), 2)
        entry = next(self.writes[bucket]['entries']['1'] for bucket in self.writes['manifest']['buckets']
                     if '1' in self.writes[bucket]['entries'])
        self.assertEqual(entry['price'], 350)

    def test_photo_update_needs_no_public_index_write(self):
        publish_public_index(self.client, self.cache, force=True)
        self.cache.record('1', {'title': 'Libro 1', 'author': 'Autora', 'price': 200,
                                'category': 'Literatura', 'imageUrl': 'https://example.test/cover.jpg'})
        self.assertEqual(publish_public_index(self.client, self.cache, force=True), 0)

    def test_prices_support_legacy_values_and_missing_quotes(self):
        from public_catalog_index import public_price
        self.assertEqual(public_price({'price': '$ 1,299.90'}), 1299.9)
        self.assertEqual(public_price({'price': '', 'precio': '350.50'}), 350.5)
        for value in (None, '', 'Consultar', 0, float('inf'), float('nan')):
            self.assertEqual(public_price({'price': value}), 0)

    def test_new_book_updates_one_bucket_and_manifest_without_private_fields(self):
        publish_public_index(self.client, self.cache, force=True)
        old_buckets = self.writes['manifest']['buckets'][:]
        self.cache.record('new', {'title': 'Educación en México', 'author': 'Autora',
                                   'category': 'Literatura', 'price': 350, 'markupMXN': 100})
        self.assertEqual(publish_public_index(self.client, self.cache, force=True), 2)
        manifest = self.writes['manifest']
        self.assertEqual(manifest['total'], 46)
        self.assertTrue(all(bucket in self.writes for bucket in old_buckets))
        entry = next(self.writes[bucket]['entries']['new'] for bucket in manifest['buckets']
                     if 'new' in self.writes[bucket]['entries'])
        self.assertEqual(set(entry), {'title', 'text', 'category', 'price', 'source', 'firstEdition', 'author'})
        self.assertEqual(entry['price'], 350)
        self.assertIn('educacion en mexico', entry['text'])

    def test_bibliography_exposes_only_explicit_fields(self):
        from public_catalog_index import public_bibliography
        self.assertEqual(public_bibliography({'author':'Autora','editorial':'Casa',
                         'edition':'Primera edición','condition':'Usado','idioma':'Español',
                         'isbn':'9781234567890','totalCostMXN':50}),
                         {'author':'Autora','publisher':'Casa','edition':'Primera edición',
                          'condition':'Usado','language':'Español','isbn':'9781234567890'})
        self.assertEqual(public_bibliography({'condition':'No disponible','format':'En español'}), {'language':'Español'})

    def test_first_editions_require_explicit_bibliographic_evidence(self):
        from public_catalog_index import collection_metadata
        for title in ('Kafka en la orilla (1ª edición)', 'Earthlings (First Edition)',
                      'Primera edición en español', 'Libro, 1. edición'):
            self.assertTrue(collection_metadata({'title': title})['firstEdition'], title)
        for title in ('Novela', 'Primera edición, facsímil', 'First Edition Library reprint',
                      'Not a first edition', 'No es una primera edición', 'Primera edición, reimpresión'):
            self.assertFalse(collection_metadata({'title': title, 'source': 'abebooks'})['firstEdition'], title)
        self.assertFalse(collection_metadata({'source': 'tobeiradeoza'})['firstEdition'])
        self.assertEqual(collection_metadata({'url': 'https://www.abebooks.com/amazonas'})['source'], 'abebooks')

    def test_source_changes_update_shelf_membership_without_exposing_other_fields(self):
        publish_public_index(self.client, self.cache, force=True)
        self.cache.record('1', {'title': 'Libro 1', 'author': 'Autora', 'price': 200,
                                'category': 'Literatura', 'source': 'tobeiradeoza'})
        self.assertEqual(publish_public_index(self.client, self.cache, force=True), 2)
        entry = next(self.writes[bucket]['entries']['1'] for bucket in self.writes['manifest']['buckets']
                     if '1' in self.writes[bucket]['entries'])
        self.assertEqual(entry['source'], 'tobeiradeoza')
        self.assertFalse(entry['firstEdition'])


if __name__ == '__main__':
    unittest.main()
