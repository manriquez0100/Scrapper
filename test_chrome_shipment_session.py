import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from chrome_shipment_session import ChromeShipmentSession, ChromeSessionDriver
from shipment_tracking import ShipmentMonitor, ShipmentRepository, shipment_router

URL='https://myaccount.mercadolibre.com.mx/post-purchase/my-purchases/111/status'


class ChromeSessionTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory();self.addCleanup(self.folder.cleanup)
        self.repo=ShipmentRepository(Path(self.folder.name)/'reader.sqlite3')
        self.session=ChromeShipmentSession(self.repo)

    def test_token_is_local_persistent_and_never_in_status(self):
        token=self.session.token()
        self.assertTrue(self.session.authorized(token))
        self.assertFalse(self.session.authorized('invalid'))
        self.assertEqual(ChromeShipmentSession(self.repo).token(),token)
        self.assertNotIn(token,str(self.session.status()))

    def test_existing_chrome_session_driver_roundtrip_and_owned_tab_cleanup(self):
        stop=threading.Event();driver=ChromeSessionDriver(self.session,stop)
        failures=[]
        def get():
            try: driver.get(URL)
            except Exception as error: failures.append(error)
        worker=threading.Thread(target=get);worker.start()
        task=self.session.next_task(wait=1)
        self.assertEqual((task['action'],task['url']),('navigate',URL))
        self.assertTrue(self.session.complete(task['id'],{'url':URL,'html':'<main>Shipment fields</main>'}))
        worker.join(2);self.assertFalse(worker.is_alive());self.assertEqual(failures,[])
        self.assertEqual(driver.current_url,URL);self.assertIn('Shipment fields',driver.page_source)
        driver.quit()
        self.assertEqual(self.session.next_task(wait=0)['action'],'release')
        self.assertIsNone(self.session.next_task(wait=0))
        self.assertFalse(self.session.complete(task['id'],{'url':URL,'html':'stale'}))

    def test_unknown_fields_external_urls_and_oversized_results_are_rejected(self):
        for result in ({'url':URL,'html':'','cookies':[]},{'url':'https://evil.test','html':''},{'url':URL,'html':'x'*120001}):
            with self.assertRaises(ValueError):self.session.complete('missing',result)

    def test_extension_requires_local_pairing_and_cannot_read_seller_or_pairing_key(self):
        monitor=ShipmentMonitor(self.repo,SimpleNamespace())
        app=FastAPI();app.include_router(shipment_router(SimpleNamespace(),self.repo,monitor),prefix='/sales')
        origin={'Origin':'chrome-extension://'+'a'*32}
        with TestClient(app) as client:
            token=client.get('/sales/shipments/chrome/pairing').json()['token']
            headers={**origin,'Authorization':'Bearer '+token}
            self.assertEqual(client.get('/sales/shipments/chrome/next',headers=origin).status_code,403)
            self.assertEqual(client.get('/sales/shipments/chrome/next').status_code,401)
            self.assertEqual(client.get('/sales/shipments/chrome/pairing',headers=headers).status_code,403)
            self.assertEqual(client.get('/sales/shipments',headers=headers).status_code,403)
            with patch.object(monitor.chrome,'next_task',return_value=None):
                self.assertEqual(client.get('/sales/shipments/chrome/next',headers=headers).json(),{'task':None})
            self.assertEqual(client.post('/sales/shipments/chrome/result/missing',headers=headers,json={'url':URL,'html':'x'}).json(),{'accepted':False})

    def test_stop_interrupts_wait_without_closing_user_browser(self):
        stop=threading.Event();stop.set()
        with self.assertRaises(ValueError):self.session.exchange('navigate',URL,stop)
        self.assertEqual(self.session.tasks,{})


if __name__=='__main__':unittest.main()
