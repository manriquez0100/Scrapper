import asyncio
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scrappers import scrapperTobeiraDeOza as source

FX = {'rate': Decimal('22'), 'date': '2026-12-02', 'source': 'test'}
DETAIL = '''<html><head>
<meta property="product:price:amount" content="9.00"><meta property="product:price:currency" content="EUR">
<meta property="product:availability" content="in stock">
<meta property="og:image" content="/uploads/libros/1/front.jpg">
<meta property="og:image" content="/uploads/libros/1/back.jpg"></head><body>
<h1 class="product-detail-title">Libro de prueba</h1><h3 class="product-detail-autor">Autora de prueba</h3>
<table class="product-detail-info-table"><tr><td>ISBN:</td><td>9780000000000</td></tr>
<tr><td>Editorial:</td><td>Editorial de prueba</td></tr><tr><td>Páginas:</td><td>232</td></tr></table></body></html>'''
URL = source.HOME + '/es/libro/libro-de-prueba-1'
LISTING = f'''<h1>2 Resultados</h1><div class="column-product-box">
<a class="product-image-link" href="{URL}">Imagen</a>
<a class="product-list-title" href="{URL}">Libro</a></div>
<a class="product-list-title" href="https://other.test/es/libro/book-2">External</a>
<a class="product-list-title" href="{URL.replace('-1', '-2')}">Otro</a>'''


class TobeiraTests(unittest.TestCase):
    def test_listing_deduplicates_bounds_results_and_ignores_external_hosts(self):
        self.assertEqual(source.listing_urls(LISTING, 1), [URL])
        self.assertEqual(len(source.listing_urls(LISTING)), 2)

    def test_detail_converts_euros_and_keeps_shipping_unquoted(self):
        book = source.parse_book(DETAIL, URL, FX)
        self.assertEqual(book['price'], 398)
        self.assertEqual(book['source_price'], 9)
        self.assertEqual(book['currency'], 'MXN')
        self.assertEqual(book['source_currency'], 'EUR')
        self.assertFalse(book['price_includes_shipping'])
        self.assertEqual(book['pages'], '232')
        self.assertEqual(len(book['image_urls']), 2)
        self.assertEqual(book['origin_country'], 'España')
        self.assertIsNone(book['seller_rating'])

    def test_unavailable_book_is_not_offered(self):
        self.assertIsNone(source.parse_book(DETAIL.replace('in stock', 'out of stock'), URL, FX))

    def test_wrong_currency_and_invalid_exchange_rate_are_rejected(self):
        with self.assertRaises(ValueError):
            source.parse_book(DETAIL.replace('content="EUR"', 'content="USD"'), URL, FX)
        for value in ('0', '-1', 'NaN'):
            with self.assertRaises(ValueError):
                source.exchange_rate(value)

    def test_search_reads_details_and_notifies_persistence_callback(self):
        client = SimpleNamespace(get=lambda url, **kwargs: LISTING if url.endswith('/libreria') else DETAIL,
                                 close=lambda: None)
        received = []
        with patch.object(source, 'CatalogClient', return_value=client), \
             patch.object(source, 'acquire_checkpoint_lock', return_value=SimpleNamespace(close=lambda: None)), \
             patch.object(source, 'pending_book_urls', side_effect=lambda urls: urls[1:]):
            result = asyncio.run(source.search_tobeiradeoza('Libro', max_results=15, fx=FX, on_result=received.append))
        self.assertNotIn('error', result)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]['url'], URL.replace('-1', '-2'))

    def test_callback_failure_keeps_query_pending_and_is_not_reported_as_saved(self):
        client = SimpleNamespace(get=lambda url, **kwargs: LISTING if url.endswith('/libreria') else DETAIL,
                                 close=lambda: None)
        with patch.object(source, 'CatalogClient', return_value=client), \
             patch.object(source, 'acquire_checkpoint_lock', return_value=SimpleNamespace(close=lambda: None)), \
             patch.object(source, 'pending_book_urls', side_effect=lambda urls: urls):
            def fail(book):
                raise RuntimeError('Quota exceeded')
            result = source.search_tobeiradeoza_sync('Libro', max_results=1, fx=FX, on_result=fail)
        self.assertIn('Quota', result['error'])
        self.assertEqual(result['results'], [])


if __name__ == '__main__':
    unittest.main()
