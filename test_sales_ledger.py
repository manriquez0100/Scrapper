import unittest
from types import SimpleNamespace
from unittest.mock import patch
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sales_ledger import sales_router


class SalesBridgeTests(unittest.TestCase):
    def test_private_bridge_routes_and_authentication(self):
        calls = []
        def handler(request):
            calls.append(request)
            self.assertEqual(request.headers['authorization'], 'Bearer private-fixture')
            self.assertEqual(request.url.host, 'fixture.workers.dev')
            if request.method == 'PUT':
                import json
                self.assertEqual(json.loads(request.content)['imageUrl'], 'https://images.example.test/catalog.jpg')
            return httpx.Response(200, json={'ok': True, 'sales': [], 'summary': {'profitCents': 0}})
        original = httpx.AsyncClient
        def client(**kwargs):
            return original(**kwargs, transport=httpx.MockTransport(handler))
        app = FastAPI()
        app.include_router(sales_router(SimpleNamespace(cloud_url='https://fixture.workers.dev', cloud_token='private-fixture')))
        with patch('sales_ledger.httpx.AsyncClient', client), patch('sales_ledger.catalog_cover', return_value='https://images.example.test/catalog.jpg'), TestClient(app) as browser:
            self.assertEqual(browser.get('/sales').status_code, 200)
            self.assertEqual(browser.put('/sales/11111111-1111-4111-8111-111111111111', json={'status': 'preparando'}).status_code, 200)
            self.assertEqual(browser.put('/sales/invalid', json={}).status_code, 400)
        self.assertEqual([r.url.path for r in calls], ['/admin/sales', '/admin/sales/11111111-1111-4111-8111-111111111111'])

    def test_missing_cloud_settings(self):
        app = FastAPI()
        app.include_router(sales_router(SimpleNamespace(cloud_url='', cloud_token='')))
        with TestClient(app) as client:
            self.assertEqual(client.get('/sales').status_code, 503)


if __name__ == '__main__':
    unittest.main()
