import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from catalog_import import import_router, product_url, preview_product

URL='https://www.mercadolibre.com.mx/libro-ejemplo/p/MLM21115065'
HTML='''<h1>Libro físico</h1><script type="application/ld+json">{"@type":"Product","name":"Ejemplo",
  "image":"https://http2.mlstatic.com/cover.jpg","offers":{"price":"500.50","priceCurrency":"MXN"}}</script>'''


class ProductImportsTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        self.persist=Mock(return_value=1)
        self.reader=Mock()
        self.reader.read.side_effect=lambda url,margin,cancelled,progress:preview_product(HTML,url,margin)
        app=FastAPI();app.include_router(import_router(self.persist,Path(folder.name),lambda:150,reader=self.reader))
        self.client=self.enterContext(TestClient(app))

    def preview(self):
        result=self.client.post('/catalog/import/mercadolibre/preview',json={'url':URL}).json()
        identifier=result['preview_id']
        for _ in range(100):
            job=self.client.get('/catalog/import/mercadolibre/preview/'+identifier).json()
            if job['status']=='draft':return identifier
            time.sleep(.01)
        self.fail('No terminó la extracción automática')

    def body(self,identifier):
        return {'preview_id':identifier,'physical_confirmed':True,'availability_confirmed':True,
            'book':{'title':'Ejemplo físico','format':'Tapa blanda','cost':500.50,'shipping':50,'margin':150,
                    'price':699,'delivery_estimate':'10 a 15 días hábiles','image_url':'https://http2.mlstatic.com/cover.jpg'}}

    def test_preview_never_writes_and_save_is_explicit_idempotent(self):
        identifier=self.preview();self.persist.assert_not_called()
        body=self.body(identifier)
        first=self.client.post('/catalog/import/mercadolibre/confirm',json=body)
        self.assertEqual(first.status_code,200,first.text)
        self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=body).json(),first.json())
        self.persist.assert_called_once()
        saved=self.persist.call_args.args[0][0]
        self.assertEqual(saved['total_cost_mxn'],550.50)
        self.assertTrue(saved['price_includes_shipping'])
        self.assertEqual(saved['price_original'],'$ 500.50')
        self.assertEqual(saved['source'],'mercadolibre')
        self.assertTrue(saved['price_manually_set'])

    def test_old_draft_can_be_confirmed_without_another_extraction(self):
        def legacy(url,margin,*args):
            result=preview_product(HTML,url,margin)
            for field in ('actual_photo','year','edition','isbn'):
                result['book'].pop(field,None)
            return result
        self.reader.read.side_effect=legacy
        identifier=self.preview()
        draft=self.client.get('/catalog/import/mercadolibre/preview/'+identifier).json()
        self.assertIs(draft['book']['actual_photo'],False)
        body=self.body(identifier)
        body['book'].update(edition='Primera',actual_photo=True)
        self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=body).status_code,200)
        self.reader.read.assert_called_once()
        saved=self.persist.call_args.args[0][0]
        self.assertEqual(saved['edition'],'Primera')
        self.assertTrue(saved['actual_photo'])

    def test_reviewed_edition_and_photo_reach_catalog(self):
        from firestore_catalog import prepare_catalog_book_document
        body=self.body(self.preview())
        body['book'].update(edition='Segunda edición', year='1987', isbn='9781234567897', actual_photo=True)
        self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=body).status_code,200)
        payload=self.persist.call_args.args[0][0]
        doc=prepare_catalog_book_document(payload,'Ejemplo')
        self.assertEqual((doc['edition'],doc['publicationYear'],doc['isbn']),('Segunda edición','1987','9781234567897'))
        self.assertEqual(doc['actualPhotoUrl'],body['book']['image_url'])
        self.assertFalse(prepare_catalog_book_document(dict(payload,actual_photo=False),'Ejemplo')['actualPhotoUrl'])

    def test_requires_physical_stock_and_positive_profit(self):
        identifier=self.preview()
        for field in ['physical_confirmed','availability_confirmed']:
            body=self.body(identifier);body[field]=False
            self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=body).status_code,422)
        body=self.body(identifier);body['book']['price']=550.50
        self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=body).status_code,422)
        body=self.body(identifier);body['book']['format']='Kindle'
        self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=body).status_code,422)
        self.persist.assert_not_called()

    def test_url_boundary_and_safe_image_scheme(self):
        for url in ['http://localhost/MLM123456','https://www.mercadolibre.com.mx.evil.test/MLM123456','https://user@www.mercadolibre.com.mx/MLM123456','https://www.mercadolibre.com.mx/']:
            with self.assertRaises(ValueError):product_url(url)
        body=self.body(self.preview());body['book']['image_url']='javascript:alert(1)'
        self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=body).status_code,422)

    def test_rendered_html_populates_book_without_manual_capture(self):
        result=preview_product(HTML+'<table><tr><th>Tapa del libro</th><td>Blanda</td></tr></table>',URL,150)
        self.assertEqual(result['mode'],'automatic')
        self.assertEqual(result['book']['cost'],500.50)
        self.assertEqual(result['book']['shipping'],100)
        self.assertEqual(result['book']['price'],749)
        self.assertEqual(result['book']['format'],'Blanda')
        self.assertIsNone(preview_product('<h1>Cargando</h1>',URL,150))

    def test_free_shipping_on_this_product_keeps_the_original_price(self):
        html=HTML+'<div class="ui-pdp-shipping__container">Envío gratis. Llega mañana.</div>'
        result=preview_product(html,URL,150)
        self.assertEqual(result['book']['shipping'],0)
        self.assertEqual(result['book']['price'],649)

    def test_waiting_verification_is_pending_and_can_be_cancelled(self):
        def wait(url,margin,cancelled,progress):
            progress('waiting_verification','Completa la verificación en Chrome')
            cancelled.wait(2)
        self.reader.read.side_effect=wait
        result=self.client.post('/catalog/import/mercadolibre/preview',json={'url':URL}).json()
        identifier=result['preview_id']
        for _ in range(100):
            current=self.client.get('/catalog/import/mercadolibre/preview/'+identifier).json()
            if current['status']=='waiting_verification':break
            time.sleep(.01)
        self.assertEqual(current['status'],'waiting_verification')
        self.assertIsNone(current['book'])
        self.assertNotEqual(current['mode'],'manual_required')
        self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=self.body(identifier)).status_code,409)
        cancelled=self.client.post('/catalog/import/mercadolibre/preview/'+identifier+'/cancel').json()
        self.assertEqual(cancelled['status'],'cancelled')
        self.persist.assert_not_called()

    def test_missing_preview_and_failed_publication_can_retry(self):
        self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=self.body('0'*32)).status_code,404)
        body=self.body(self.preview());self.persist.side_effect=[RuntimeError('index not ready'),1]
        self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=body).status_code,503)
        self.assertEqual(self.client.post('/catalog/import/mercadolibre/confirm',json=body).status_code,200)

    def test_previous_preview_with_twenty_six_gallery_urls_can_be_saved(self):
        identifier=self.preview()
        body=self.body(identifier)
        photos=[f'https://http2.mlstatic.com/D_NQ_NP_2X_{927070+i}-MLM113946965374_072026-F-antologia.webp' for i in range(7)]
        thumbs=[p.replace('D_NQ_NP_2X','D_Q_NP_2X').replace('-F-antologia','-R-antologia') for p in photos]
        logos=[f'https://http2.mlstatic.com/storage/logos-api-admin/{i}.svg' for i in range(11)]
        body['book']['image_url']=photos[0]
        body['book']['image_urls']=[*photos,*thumbs,*logos,photos[0].replace('-F-antologia','-O')]
        self.assertEqual(len(body['book']['image_urls']),26)
        result=self.client.post('/catalog/import/mercadolibre/confirm',json=body)
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(self.persist.call_args.args[0][0]['image_urls'],photos)


if __name__=='__main__':unittest.main()
