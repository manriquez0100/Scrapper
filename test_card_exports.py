import io
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from card_exports import card_exports_router, save_card, export_recent_cards, recent_queries, run_daily_export, MAX_BYTES


class CardExportTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.target = Path(self.folder.name) / 'store' / 'tarjetas'
        patcher = patch('card_exports.card_directory', return_value=self.target)
        patcher.start(); self.addCleanup(patcher.stop)
        data = io.BytesIO()
        Image.new('RGB', (20, 20), 'green').save(data, format='PNG')
        self.png = data.getvalue()
        app = FastAPI(); app.include_router(card_exports_router())
        self.client = TestClient(app, client=('127.0.0.1', 50000))

    def test_save_creates_directory_and_never_overwrites(self):
        results = [save_card(self.png, '../../Cálígula: un libro?') for _ in range(2)]
        self.assertNotEqual(results[0]['filename'], results[1]['filename'])
        for result in results:
            path = Path(result['path'])
            self.assertEqual(path.parent, self.target)
            self.assertTrue(path.name.startswith('tarjeta-caligula-un-libro-'))
            self.assertEqual(path.read_bytes(), self.png)

    def test_api_saves_local_png(self):
        response = self.client.post('/catalog/cards?title=Libro', content=self.png,
            headers={'content-type': 'image/png', 'origin': 'http://localhost:5174'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Path(response.json()['path']).is_file())

    def test_invalid_data_does_not_create_files(self):
        for content, media, status in [(b'not an image', 'image/png', 400),
                                      (self.png, 'text/plain', 415),
                                      (b'x' * (MAX_BYTES + 1), 'image/png', 413)]:
            response = self.client.post('/catalog/cards', content=content, headers={'content-type': media})
            self.assertEqual(response.status_code, status)
        self.assertFalse(self.target.exists())

    def test_untrusted_origin_cannot_write_files(self):
        response = self.client.post('/catalog/cards', content=self.png,
            headers={'content-type': 'image/png', 'origin': 'https://untrusted.test'})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.target.exists())

    def test_nonlocal_client_cannot_write_files(self):
        self.client = TestClient(self.client.app, client=('192.0.2.1', 50000))
        response = self.client.post('/catalog/cards', content=self.png, headers={'content-type': 'image/png'})
        self.assertEqual(response.status_code, 403)

    def test_recent_cards_use_catalog_and_do_not_duplicate_files(self):
        class Cache:
            def page(self, *, query, rank_titles):
                self_query = query.lower()
                return {'books': [] if self_query == 'sin libro' else [{
                    'id': 'book-1', 'title': 'El libro encontrado', 'author': 'Autora',
                    'price': 499, 'imageUrl': 'https://http2.mlstatic.com/cover.jpg',
                }]}

        def cover(_url):
            return Image.new('RGB', (600, 900), 'green')

        first = export_recent_cards(['El libro', 'sin libro'], Cache(), cover)
        second = export_recent_cards(['El libro'], Cache(), cover)
        self.assertEqual(len(first['saved']), 1)
        self.assertEqual(first['skipped'], ['sin libro'])
        self.assertEqual(len(second['existing']), 1)
        with Image.open(self.target / first['saved'][0]) as card:
            self.assertEqual(card.size, (1080, 1500))

    def test_recent_cards_reject_untrusted_origin(self):
        response = self.client.post('/catalog/cards/recent', json={'queries': ['libro']},
                                    headers={'origin': 'https://untrusted.test'})
        self.assertEqual(response.status_code, 403)

    def test_daily_export_prefers_recent_events_and_runs_once_per_day(self):
        report = {'activity': {'events': [
            {'action': 'catalog_search', 'query': 'Libro reciente', 'at': '2026-12-18T12:00:00Z'},
            {'action': 'catalog_search', 'query': 'Libro previo', 'at': '2026-12-17T12:00:00Z'},
        ]}, 'searches': [
            {'query': 'Libro frecuente', 'lastSearchedAt': '2026-12-16T12:00:00Z'},
            {'query': 'LIBRO RECIENTE', 'lastSearchedAt': '2026-12-18T12:00:00Z'},
        ]}
        self.assertEqual(recent_queries(report), ['Libro reciente', 'Libro previo', 'Libro frecuente'])

        async def fetcher():
            return report

        calls = []
        def exporter(queries):
            calls.append(queries)
            return {'saved': ['card.png'], 'existing': [], 'skipped': [], 'directory': str(self.target)}

        payment = SimpleNamespace(cloud_url='https://example.test', cloud_token='private')
        first = asyncio.run(run_daily_export(payment, today='2026-12-18', fetcher=fetcher, exporter=exporter))
        again = asyncio.run(run_daily_export(payment, today='2026-12-18', fetcher=fetcher, exporter=exporter))
        self.assertEqual(first['saved'], 1)
        self.assertIsNone(again)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.client.get('/catalog/cards/recent/status').json()['date'], '2026-12-18')


if __name__ == '__main__':
    unittest.main()
