import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from catalog_cache import CatalogCache, catalog_router


class FakeQuery:
    def __init__(self, source, limit=20, cursor='', cursor_time=None, orders=(), since=None):
        self.source, self.size, self.cursor = source, limit, cursor
        self.cursor_time, self.orders, self.since = cursor_time, orders, since

    def copy(self, **changes):
        args = dict(source=self.source, limit=self.size, cursor=self.cursor,
                    cursor_time=self.cursor_time, orders=self.orders, since=self.since)
        args.update(changes)
        return FakeQuery(**args)

    def order_by(self, field):
        return self.copy(orders=(*self.orders, field))

    def where(self, filter):
        return self.copy(since=filter.value)

    def limit(self, size):
        assert size == 20
        return self.copy(limit=size)

    def start_after(self, cursor):
        return self.copy(cursor=cursor['__name__'], cursor_time=cursor.get('updatedAt'))

    def stream(self, **kwargs):
        self.source.calls.append((self.size, self.cursor))
        if self.source.fail_after == len(self.source.calls):
            raise RuntimeError('Quota exceeded')
        documents = list(self.source.documents.items())
        if self.since:
            documents = [(i, d) for i, d in documents if d.get('updatedAt') and d['updatedAt'] >= self.since]
            documents.sort(key=lambda row: (row[1]['updatedAt'], row[0]))
            if self.cursor_time:
                documents = [(i, d) for i, d in documents if (d['updatedAt'], i) > (self.cursor_time, self.cursor)]
        else:
            documents = [(i, d) for i, d in sorted(documents) if i > self.cursor]
        return [SimpleNamespace(id=i, to_dict=lambda d=d: d) for i, d in documents[:self.size]]


class FakeSource(FakeQuery):
    def __init__(self, count):
        self.documents = {f'{index:024x}': {'title': f'Libro {index}', 'author': 'Autora', 'category': 'Literatura'}
                          for index in range(count)}
        self.calls, self.fail_after = [], None
        super().__init__(self)

    def document(self, identifier):
        return identifier


class CatalogCacheTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'catalog.sqlite3'
        self.cache = CatalogCache(self.path)
        self.source = FakeSource(45)
        self.client = SimpleNamespace(project='test', collection=lambda name: self.source)

    def test_pages_read_twenty_local_records_and_never_overlap(self):
        self.cache.bootstrap(self.client)
        self.assertEqual(len(self.source.calls), 3)
        first, second, third = [self.cache.page(page) for page in (1, 2, 3)]
        self.assertEqual([len(p['books']) for p in (first, second, third)], [20, 20, 5])
        self.assertEqual(len({b['id'] for p in (first, second, third) for b in p['books']}), 45)
        self.assertEqual(second['books'][0]['title'], 'Libro 20')
        self.assertEqual(first['catalogTotal'], 45)
        # Browsing, counting, deep links and process restarts add zero Firebase reads.
        self.cache.book(second['books'][0]['id'])
        restarted = CatalogCache(self.path)
        restarted.bootstrap(self.client)
        restarted.page(2)
        self.assertEqual(len(self.source.calls), 3)

    def test_import_resumes_after_quota_failure_without_rereading_committed_batch(self):
        self.source.fail_after = 2
        with self.assertRaisesRegex(RuntimeError, 'Quota'):
            self.cache.bootstrap(self.client)
        self.assertEqual(self.cache.state('cursor'), f'{19:024x}')
        self.source.fail_after = None
        restarted = CatalogCache(self.path)
        restarted.bootstrap(self.client)
        self.assertEqual(self.source.calls[2], (20, f'{19:024x}'))
        self.assertEqual(restarted.page()['total'], 45)

    def test_promotion_search_prioritizes_exact_title_and_store_before_page_limit(self):
        self.cache.bootstrap(self.client)
        for index in range(30):
            self.cache.record(f'noise{index}', {'title': f'Otro libro {index}',
                'searchTerms': ['El héroe de las mil caras'], 'source': 'buscalibre'})
        self.cache.record('a-abebooks', {'title':'EL HÉROE DE LAS MIL CARAS','source':'abebooks','price':2399})
        self.cache.record('z-buscalibre', {'title':'El Héroe de las mil Caras','source':'buscalibre','price':1149})
        self.cache.record('b-amazon', {'title':'El héroe de las mil caras','source':'amazon','price':3959})
        page=self.cache.page(1,'el heroe de las mil caras',rank_titles=True)
        self.assertEqual([b['id'] for b in page['books'][:3]],['z-buscalibre','b-amazon','a-abebooks'])
        self.assertEqual(len(page['books']),20)
        self.assertEqual(len(self.source.calls),3)  # Ranking adds no Firestore reads.

    def test_search_works_across_whole_catalog_and_scraper_updates_count(self):
        self.cache.bootstrap(self.client)
        self.cache.record('nuevo', {'title': 'Historia de la Educación Pública en México', 'author': 'Fili',
                                    'searchTerms': ['Educación nacional'], 'category': 'Historia'})
        page = self.cache.page(1, 'educacion mexico')
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['catalogTotal'], 46)
        self.assertEqual(page['books'][0]['id'], 'nuevo')
        self.assertEqual(self.cache.page(1, 'nacional')['total'], 1)
        self.assertEqual(len(self.source.calls), 3)

    def test_full_refresh_finds_console_inserts_without_timestamp_and_deletes(self):
        self.cache.bootstrap(self.client)
        self.source.documents['manual'] = {'title': 'Agregado desde la consola'}
        del self.source.documents[f'{0:024x}']
        self.cache.bootstrap(self.client, refresh=True)
        self.assertEqual(self.cache.page(1, 'consola')['total'], 1)
        self.assertIsNone(self.cache.book(f'{0:024x}'))
        self.assertEqual(self.cache.page()['catalogTotal'], 45)

    def test_failed_refresh_keeps_previous_catalog_available(self):
        self.cache.bootstrap(self.client)
        self.source.fail_after = len(self.source.calls) + 2
        with self.assertRaisesRegex(RuntimeError, 'Quota'):
            self.cache.bootstrap(self.client, refresh=True)
        self.assertEqual(self.cache.page()['total'], 45)
        self.source.fail_after = None
        self.cache.bootstrap(self.client, refresh=True)
        self.assertEqual(self.cache.state('generation'), '')

    def test_incremental_sync_finds_console_books_with_timestamp(self):
        self.cache.bootstrap(self.client)
        timestamp = datetime.now(timezone.utc) + timedelta(seconds=1)
        for index in range(25):
            self.source.documents[f'external{index:02d}'] = {'title': f'Inserción externa {index}', 'updatedAt': timestamp}
        self.cache.sync_changes(self.client)
        self.assertEqual(self.cache.page(1, 'externa')['total'], 25)
        self.assertEqual(len(self.source.calls), 5)  # initial 3 batches + 2 incremental batches
        self.assertEqual(self.cache.state('delta_cursor_id'), '')

    def test_quota_cooldown_serves_existing_copy_without_initializing_firestore(self):
        import time
        self.cache.set_state('retry_after', time.time() + 3600)
        self.cache.set_state('error', 'Cuota agotada')
        app = FastAPI()
        app.include_router(catalog_router())
        with patch('catalog_cache.get_catalog_cache', return_value=self.cache), TestClient(app) as api:
            self.assertEqual(api.get('/catalog/books').status_code, 503)
            self.cache.set_state('ready', '1')
            self.assertEqual(api.get('/catalog/books').status_code, 200)
        self.assertEqual(self.source.calls, [])

    def test_public_route_returns_one_page_and_deep_link_without_firestore(self):
        self.cache.bootstrap(self.client)
        app = FastAPI()
        app.include_router(catalog_router())
        with patch('catalog_cache.get_catalog_cache', return_value=self.cache), TestClient(app) as api:
            response = api.get('/catalog/books?page=2')
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(len(payload['books']), 20)
            self.assertEqual(payload['page'], 2)
            self.assertEqual(api.get('/catalog/books/' + payload['books'][0]['id']).status_code, 200)
            self.assertEqual(api.get('/catalog/books/missing').status_code, 404)
            self.assertEqual(api.get('/catalog/books?page=0').status_code, 422)
        self.assertEqual(len(self.source.calls), 3)


if __name__ == '__main__':
    unittest.main()
