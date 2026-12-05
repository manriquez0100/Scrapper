import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from scrappers import scrapperGandhi as gandhi
from scrappers import scrapperLibreroEnAndanzas as andanzas
from scraper_checkpoint import ScanCheckpoint, pending_book_urls, skip_book_url, progress_view
from firestore_catalog import prepare_catalog_book_document

GANDHI = {
    'productId': '1', 'link': 'https://www.gandhi.com.mx/libro-prueba/p',
    'productName': 'Título SEO', 'categories': ['/Libros/'], 'Autor': ['Autora'],
    'Editorial': ['Editorial'], 'Número de páginas': ['200'], 'description': '<p>Resumen.</p>',
    'items': [{'name': 'Libro impreso', 'ean': '9781234567890', 'PrefijoTipo': ['FI'], 'Tipo': ['Tapa blanda'],
               'images': [{'imageUrl': 'https://gandhi.vteximg.com.br/a.jpg'}, {'imageUrl': 'https://gandhi.vteximg.com.br/b.jpg'}],
               'sellers': [{'sellerId': '1', 'sellerName': 'Gandhi', 'commertialOffer': {'IsAvailable': True, 'AvailableQuantity': 99999, 'Price': 250.50}}]}],
}
URL = 'https://libreroenandanzas.com/products/libro'
ANDANZAS = {'title': 'Libro — Autora', 'url': '/products/libro', 'available': True,
             'description': '<p>Resumen real.</p>', 'images': ['//cdn.shopify.com/a.jpg', '//cdn.shopify.com/b.jpg'],
             'variants': [{'id': 123, 'available': True, 'requires_shipping': True, 'price': 25050}]}

def html(price='250.50', availability='InStock', currency='MXN'):
    return '<script type="application/ld+json">' + json.dumps({
        '@type': 'Product', 'url': URL, 'category': 'Libros impresos',
        'offers': {'availability': 'https://schema.org/' + availability, 'price': price,
                   'priceCurrency': currency, 'url': URL + '?variant=123'},
    }) + '</script><div class="bibliography__row"><span>Editorial</span><span>Editorial real</span></div>'


class NewCatalogTests(unittest.TestCase):
    def test_gandhi_physical_stock_price_and_images(self):
        result = gandhi.parse_product(GANDHI)
        self.assertEqual(result['title'], 'Libro impreso')
        self.assertEqual(result['price'], 450.50)
        self.assertEqual(result['source_price'], 250.50)
        self.assertEqual(result['stock'], 1)
        self.assertEqual(len(result['image_urls']), 2)

    def test_gandhi_rejects_digital_stationery_unknown_and_backorder(self):
        for kind, prefix in [('Ebook', 'DI'), ('Audiolibro', 'DI'), ('Agenda', 'AC'), ('Físico', 'PO_Fogra'), ('', '')]:
            product = copy.deepcopy(GANDHI)
            product['items'][0].update(Tipo=[kind], PrefijoTipo=[prefix])
            self.assertIsNone(gandhi.parse_product(product), (kind, prefix))
        for label in ['impresion_bajo_demanda', 'preventa', 'Digital']:
            product = copy.deepcopy(GANDHI); product['Etiqueta'] = [label]
            self.assertIsNone(gandhi.parse_product(product))
        product = copy.deepcopy(GANDHI); product['Fecha de publicación'] = ['2100-01-01']
        self.assertIsNone(gandhi.parse_product(product))

    def test_gandhi_rejects_unavailable_missing_stock_price_and_other_sellers(self):
        for key, value in [('IsAvailable', False), ('IsAvailable', 'true'), ('AvailableQuantity', 0), ('AvailableQuantity', None), ('Price', 0), ('Price', 'NaN')]:
            product = copy.deepcopy(GANDHI); product['items'][0]['sellers'][0]['commertialOffer'][key] = value
            self.assertIsNone(gandhi.parse_product(product), (key, value))
        product = copy.deepcopy(GANDHI); product['items'][0]['sellers'][0]['sellerId'] = 'other'
        self.assertIsNone(gandhi.parse_product(product))

    def test_gandhi_revalidates_detail_and_calls_writer_before_claiming_saved(self):
        with patch.object(gandhi, 'CatalogClient') as cls, patch.object(gandhi, 'acquire_checkpoint_lock', return_value=MagicMock()):
            cls.return_value.get.side_effect = [[GANDHI], [GANDHI]]
            callback = MagicMock(side_effect=RuntimeError('quota'))
            result = gandhi.search_gandhi_sync('libro', max_results=1, on_result=callback)
            self.assertEqual(result['results'], [])
            self.assertIn('quota', result['error'])
            self.assertEqual(cls.return_value.get.call_count, 2)

    def test_andanzas_shipping_precedes_margin_and_is_preserved_in_firebase_document(self):
        result = andanzas.parse_product(ANDANZAS, html(), URL, ganancia_envio=125)
        self.assertEqual(result['price'], 575.50)  # 250.50 + 200 shipping + 125 margin
        self.assertEqual(result['total_cost_mxn'], 450.50)
        self.assertEqual(result['markup_mxn'], 125)
        self.assertEqual(result['shipping_cost_mxn'], 200)
        self.assertTrue(result['price_includes_shipping'])
        self.assertEqual(result['title'], 'Libro')
        self.assertEqual(result['author'], 'Autora')
        self.assertEqual(len(result['image_urls']), 2)
        doc = prepare_catalog_book_document(result, 'libro')
        self.assertEqual(doc['shippingCostMXN'], 200)
        self.assertEqual(doc['totalCostMXN'], 450.50)

    def test_andanzas_rejects_unavailable_digital_wrong_currency_and_unverified_price(self):
        for key, value in [('available', False), ('requires_shipping', False), ('price', 0)]:
            product = copy.deepcopy(ANDANZAS); product['variants'][0][key] = value
            self.assertIsNone(andanzas.parse_product(product, html(), URL))
        self.assertIsNone(andanzas.parse_product(ANDANZAS, html(availability='OutOfStock'), URL))
        self.assertIsNone(andanzas.parse_product(ANDANZAS, html(currency='USD'), URL))
        self.assertIsNone(andanzas.parse_product(ANDANZAS, html(price='200.00'), URL))

    def test_andanzas_search_deduplicates_and_filters_external_links(self):
        listing = '<main><article class="product-card"><a href="/products/libro">Uno</a><a href="/products/libro?x=1">Dos</a><a href="https://evil.test/products/book">Otro</a></article></main>'
        self.assertEqual(andanzas.listing_urls(listing), [URL])
        self.assertEqual(andanzas.listing_urls('<main>0 resultados</main>'), [])
        self.assertEqual(andanzas.listing_urls('<main>No encontramos resultados para esta búsqueda</main>'), [])
        with self.assertRaises(ValueError): andanzas.listing_urls('<html>Verification required</html>')

    def test_checkpoint_records_skipped_unavailable_without_incrementing_saved(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict('os.environ', {'SCRAPER_PROGRESS_FILE': str(Path(folder) / 'scan.json')}):
            progress = ScanCheckpoint(['libro']); iterator = progress.pending(); index, _ = next(iterator)
            self.assertEqual(pending_book_urls([URL]), [URL])
            skip_book_url(URL, 'Agotado al revalidar')
            self.assertEqual(pending_book_urls([URL]), [])
            progress.finish(index)
            self.assertEqual(progress_view(progress.state)['percent'], 100)
            self.assertEqual(progress.state['saved'], 0)
            iterator.close()


if __name__ == '__main__': unittest.main()
