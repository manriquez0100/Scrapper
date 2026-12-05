import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from card_exports import card_exports_router, save_card, MAX_BYTES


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


if __name__ == '__main__':
    unittest.main()
