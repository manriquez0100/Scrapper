"""Synthetic purchase fixtures only. Never contacts a store, Firebase or a payment API."""
import tempfile
import threading
import unittest
import httpx
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from shipment_readers import get_reader
from shipment_readers.base import Shipment, StructureChanged
from shipment_readers.mercadolibre import MercadoLibreShipments, arrival_dates
from shipment_tracking import CloudSales, ShipmentMonitor, ShipmentRepository, sale_update, shipment_router

URL = 'https://myaccount.mercadolibre.com.mx/post-purchase/my-purchases/111/status?packId=222&orderId=333'
SALE_ID = '11111111-1111-4111-8111-111111111111'
SALE = dict(id=SALE_ID, customerName='Cliente de prueba', bookTitle='Libro de prueba', costCents=70025,
    saleCents=114900, expensesCents=5015, soldOn='2026-12-04', estimatedArrival='2026-12-15',
    status='preparando', version='revision-fixture', store='mercadolibre', imageUrl='https://images.example.test/cover.jpg')


def html(step='En preparación', headline='El vendedor está preparando tu compra', arrival='Llega entre el 14 y 17 de diciembre'):
    return f'''<main><div><p>{arrival}</p><h1 id="typography-fixture">{headline}</h1></div>
      <a id="thumbnail-overlay_fixture"><img alt="Libro de prueba" src="https://images.example.test/cover.jpg"></a>
      <div id="tracking-steps-fixture" role="list">
        <div role="listitem">Compra confirmada</div><div role="listitem" aria-current="step">{step}</div>
        <div role="listitem">En camino</div><div role="listitem">Entregado</div></div>
      <div id="product-item"><a>Libro de prueba</a></div>
      <div id="address-item-detail-info-item--0"><p>DOMICILIO PRIVADO DE PRUEBA</p><p>INSTRUCCIÓN PRIVADA</p></div>
      <aside id="ticket-operation">Total pagado $ 700.25 Visa **** 0000</aside></main>'''


class MemoryLedger:
    def __init__(self):
        self.sale = dict(SALE)
        self.writes = []

    def find(self, ids):
        return {SALE_ID: self.sale} if SALE_ID in ids else {}

    def save(self, identifier, body):
        self.writes.append((identifier, body))
        self.sale.update(status=body['status'], estimatedArrival=body['estimatedArrival'])
        return {'ok': True}


class ShipmentTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.repo = ShipmentRepository(Path(self.folder.name) / 'shipments.sqlite3')
        self.reader = MercadoLibreShipments()
        self.ledger = MemoryLedger()
        self.monitor = ShipmentMonitor(self.repo, self.ledger)
        self.monitor.fresh = set()

    def snapshot(self, **kwargs):
        value = self.reader.parse(html(**kwargs), URL, today=date(2026, 12, 4))
        return self.repo.record(value)

    def test_parser_uses_current_step_never_future_delivered_label_or_payment_data(self):
        row = self.snapshot()
        self.assertEqual(row['status'], 'preparing')
        self.assertEqual(row['bookTitle'], SALE['bookTitle'])
        self.assertEqual((row['arrivalFrom'], row['arrivalTo']), ('2026-12-14', '2026-12-17'))
        self.assertIn('DOMICILIO PRIVADO', row['shippingAddress'])
        import json
        value = json.dumps(row)
        for private_payment in ('700.25', 'Visa', 'costCents', 'saleCents', 'Total pagado'):
            self.assertNotIn(private_payment, value)
        self.assertEqual(self.reader.parse(html('En camino'), URL).status, 'in_transit')
        self.assertEqual(self.reader.parse(html('Entregado', 'Entregamos tu compra'), URL).status, 'delivered')
        for text in ('Compra cancelada', 'Compra reembolsada', 'Hay una demora en tu entrega', 'No pudimos entregar tu compra'):
            self.assertEqual(self.reader.parse(html('Entregado', text), URL).status, 'review')
        with self.assertRaises(StructureChanged):
            self.reader.parse(html().replace('aria-current="step"', ''), URL)

    def test_url_allowlist_and_discovery_only_upcoming(self):
        for url in ('http://myaccount.mercadolibre.com.mx/test', 'https://example.test/' + URL,
                    'https://myaccount.mercadolibre.com.mx.evil.test/post-purchase/my-purchases/111/status',
                    'https://user:pass@myaccount.mercadolibre.com.mx/post-purchase/my-purchases/111/status',
                    'https://myaccount.mercadolibre.com.mx/post-purchase/my-purchases/111/cancel'):
            with self.assertRaises(ValueError): self.reader.validate_url(url)
        self.assertEqual(self.reader.validate_url(URL+'#anything'), self.reader.validate_url(URL))
        self.assertEqual(self.reader.discover(f'<ul id="in-preparation-list"><li><a href="{URL}">Ver detalle</a><a href="{URL}">Preparando</a></li></ul><ul id="past-list"><a href="{URL.replace("111", "999")}">Otro</a></ul>'), [self.reader.validate_url(URL)])
        with self.assertRaises(ValueError): get_reader('amazon')

    def test_spanish_arrival_dates_year_rollover_and_invalid_dates(self):
        self.assertEqual(arrival_dates('Llega entre el 30 de diciembre y el 4 de enero', date(2026,12,4)), ('2026-12-30','2027-01-04'))
        self.assertEqual(arrival_dates('Llega el 8 de enero', date(2026,12,4)), ('2027-01-08','2027-01-08'))
        self.assertEqual(arrival_dates('Llega mañana', date(2026,12,31)), ('2027-01-01','2027-01-01'))
        self.assertEqual(arrival_dates('Llega hoy', date(2026,12,4)), ('2026-12-04','2026-12-04'))
        self.assertEqual(arrival_dates('31 de febrero'), ('',''))
        self.assertEqual(arrival_dates('Llega pronto'), ('',''))

    def test_only_explicit_links_and_fresh_changes_write_no_financial_changes(self):
        row = self.snapshot(step='En camino')
        self.monitor.fresh.add(row['key'])
        self.monitor.sync('mercadolibre')
        self.assertEqual(self.ledger.writes, [])
        self.repo.link(row['key'], SALE_ID, SALE)
        self.monitor.fresh.clear()
        self.monitor.sync('mercadolibre')
        self.assertEqual(self.ledger.writes, [])
        self.monitor.fresh.add(row['key'])
        self.monitor.sync('mercadolibre')
        self.assertEqual(len(self.ledger.writes), 1)
        identifier, body = self.ledger.writes[0]
        self.assertEqual(identifier, SALE_ID)
        self.assertEqual(body['status'], 'en_envio')
        self.assertEqual(body['estimatedArrival'], '2026-12-17')
        self.assertEqual((body['cost'], body['salePrice'], body['expenses']), ('700.25','1149.00','50.15'))
        self.assertEqual(body['version'], 'revision-fixture')
        self.assertNotIn('shippingAddress', body)
        self.monitor.sync('mercadolibre')
        self.assertEqual(len(self.ledger.writes), 1, 'unchanged scans must not write again')

    def test_five_copies_retain_unit_amounts_on_shipping(self):
        sale = dict(SALE, quantity=5, costCents=350125, saleCents=574500, expensesCents=25075)
        body, _ = sale_update(sale, self.snapshot(step='En camino'))
        self.assertEqual((body['quantity'], body['cost'], body['salePrice'], body['expenses']),
                         (5, '700.25', '1149.00', '50.15'))

    def test_regressions_refunds_and_delivery_without_an_eta_are_safe(self):
        row = self.snapshot()
        advanced = {**SALE, 'status':'en_envio', 'estimatedArrival':'2026-12-17'}
        self.assertIsNone(sale_update(advanced,row)[0])
        self.assertIsNone(sale_update({**SALE,'status':'entregado'},row)[0])
        self.assertIsNone(sale_update(SALE,{**row,'status':'review'})[0])
        self.assertIsNone(sale_update({**SALE,'estimatedArrival':''},{**row,'status':'in_transit','arrivalTo':''})[0])

    def test_persistent_links_deduplication_and_unique_sale(self):
        row = self.snapshot(); self.repo.link(row['key'], SALE_ID, SALE); self.snapshot(step='En camino')
        reopened = ShipmentRepository(self.repo.path)
        self.assertEqual(len(reopened.rows()), 1)
        self.assertEqual(reopened.rows()[0]['saleId'], SALE_ID)
        self.assertEqual(reopened.rows()[0]['status'], 'in_transit')
        other = self.reader.parse(html(), URL.replace('111/status', '999/status'))
        row2 = self.repo.record(other)
        with self.assertRaises(ValueError): self.repo.link(row2['key'], SALE_ID)
        self.repo.link(row['key'], '')
        self.repo.link(row2['key'], SALE_ID, SALE)

    def test_changed_customer_or_book_requires_relink_and_conflicts_do_not_overwrite(self):
        row = self.snapshot(step='En camino'); self.repo.link(row['key'], SALE_ID, SALE)
        self.monitor.fresh.add(row['key'])
        self.ledger.sale['customerName'] = 'Otro cliente'
        self.monitor.sync('mercadolibre')
        self.assertEqual(self.ledger.writes, [])
        self.assertIn('vuelve a vincular', self.repo.row(row['key'])['syncMessage'])
        self.ledger.sale = dict(SALE)
        with patch.object(self.ledger, 'save', side_effect=ValueError('La venta cambió')):
            self.monitor.sync('mercadolibre')
        self.assertEqual(self.ledger.writes, [])
        self.assertEqual(self.repo.row(row['key'])['syncMessage'], 'La venta cambió')

    def test_cloud_bridge_uses_only_private_sales_api_with_legacy_compatibility(self):
        calls = []
        def handler(request):
            self.assertEqual(request.url.host, 'fixture.workers.dev')
            self.assertEqual(request.headers['Authorization'], 'Bearer fixture-secret')
            self.assertTrue(request.url.path.startswith('/admin/sales'))
            calls.append((request.method, request.url.path))
            if request.url.path.endswith(SALE_ID) and request.method == 'GET':
                return httpx.Response(404, json={'detail':'Ruta no encontrada'})
            if request.method == 'GET':
                return httpx.Response(200, json={'sales':[SALE],'nextCursor':''})
            return httpx.Response(200, json={'ok':True})
        original = httpx.Client
        def client(**kwargs): return original(**kwargs, transport=httpx.MockTransport(handler))
        cloud = CloudSales(SimpleNamespace(cloud_url='https://fixture.workers.dev',cloud_token='fixture-secret'))
        with patch('shipment_tracking.httpx.Client', client):
            found = cloud.find({SALE_ID})
            body, _ = sale_update(found[SALE_ID], self.snapshot(step='En camino'))
            cloud.save(SALE_ID, body)
        self.assertEqual(calls,[('GET','/admin/sales/'+SALE_ID),('GET','/admin/sales'),('PUT','/admin/sales/'+SALE_ID)])

    def test_changed_supplier_address_is_held_for_manual_review(self):
        row = self.snapshot(step='En camino'); self.repo.link(row['key'], SALE_ID, SALE)
        changed = self.reader.parse(html('En camino').replace('DOMICILIO PRIVADO DE PRUEBA','OTRO DOMICILIO'), URL)
        self.repo.record(changed); self.monitor.fresh.add(row['key'])
        self.monitor.sync('mercadolibre')
        self.assertEqual(self.ledger.writes, [])
        self.assertIn('domicilio', self.repo.row(row['key'])['syncMessage'])

    def test_http_private_routes_and_link_confirmation_no_payment_calls(self):
        row = self.snapshot()
        app = FastAPI()
        app.include_router(shipment_router(SimpleNamespace(), self.repo, self.monitor), prefix='/sales')
        with patch('shipment_tracking.CloudSales.find', side_effect=self.ledger.find), TestClient(app) as client:
            state = client.get('/sales/shipments').json()
            self.assertEqual(len(state['shipments']), 1)
            self.assertEqual(client.get('/sales/shipments', headers={'Origin':'https://evil.test'}).status_code, 403)
            linked = client.put('/sales/shipments/link', json={'key':row['key'],'saleId':SALE_ID})
            self.assertEqual(linked.status_code, 200)
            self.assertEqual(self.ledger.writes, [], 'linking a cached snapshot must not publish it')
            self.assertEqual(client.post('/sales/shipments/start', json={'store':'amazon'}).status_code, 409)
            self.assertEqual(client.post('/sales/shipments/start', content='invalid').status_code, 400)
            self.assertNotIn('DOMICILIO', str(self.monitor.status()))

    def test_scan_checkpoints_resume_and_refresh_linked_completed_purchases(self):
        class Driver:
            current_url = ''
            closed = False
            def get(self, url): self.current_url = url
            @property
            def page_source(self):
                if '/my_purchases/list' in self.current_url:
                    return f'<ul id="in-preparation-list"><a href="{URL}">Ver detalle</a></ul>'
                return html('En camino')
            def set_page_load_timeout(self, _): pass
            def quit(self): self.closed = True
        driver = Driver()
        self.monitor.driver_factory = lambda store: driver
        # No real delays, network requests, browser process or Firebase.
        with patch.object(self.monitor.stop_event, 'wait', return_value=False):
            self.monitor._run('mercadolibre', False, False)
        checkpoint = self.repo.setting('checkpoint')
        self.assertEqual((checkpoint['index'],checkpoint['total']), (1,1))
        self.assertEqual(self.monitor.status()['status'], 'completed')
        self.assertTrue(driver.closed)
        self.assertEqual(self.ledger.writes, [])
        row = self.repo.rows()[0]; self.repo.link(row['key'], SALE_ID, SALE)
        self.repo.set_setting('checkpoint', {**checkpoint,'index':0})
        with patch.object(self.monitor.stop_event, 'wait', return_value=False):
            self.monitor._run('mercadolibre', True, False)
        self.assertEqual(len(self.ledger.writes),1)
        self.assertEqual(self.ledger.sale['status'],'en_envio')


if __name__ == '__main__': unittest.main()
