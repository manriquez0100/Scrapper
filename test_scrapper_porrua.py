import json
import unittest

from scrappers.scrapperPorrua import listing_urls, parse_product, query_document


def product_html(price=130, availability='InStock', category='Libros'):
    offer = {'@type': 'Offer', 'price': price, 'priceCurrency': 'MXN',
             'availability': f'https://schema.org/{availability}',
             'url': 'https://porrua.mx/don-quijote-de-la-mancha-9789700766126.html'}
    data = {'@type': 'Product', 'category': category, 'name': 'Don Quijote de la Mancha...',
            'url': offer['url'], 'offers': offer, 'sku': '9789700766126',
            'image': 'https://porrua.mx/media/catalog/product/cover.jpg'}
    return '<script type="application/ld+json">' + json.dumps(data) + '</script><div class="stock available">En existencias</div>'


class PorruaTests(unittest.TestCase):
    def test_price_includes_100_shipping_and_preserves_full_title(self):
        url = 'https://porrua.mx/don-quijote-de-la-mancha-9789700766126.html'
        book = parse_product(product_html(), url, 200, 'Miguel de Cervantes', 'Don Quijote de la Mancha')
        self.assertEqual(book['title'], 'Don Quijote de la Mancha')
        self.assertEqual(book['author'], 'Miguel de Cervantes')
        self.assertEqual(book['source_price'], 130)
        self.assertEqual(book['shipping_cost_mxn'], 100)
        self.assertEqual(book['total_cost_mxn'], 230)
        self.assertEqual(book['price'], 430)
        self.assertTrue(book['price_includes_shipping'])


    def test_rejects_out_of_stock_and_nonbooks(self):
        url = 'https://porrua.mx/don-quijote-de-la-mancha-9789700766126.html'
        self.assertIsNone(parse_product(product_html(availability='OutOfStock'), url))
        self.assertIsNone(parse_product(product_html(category='Papelería'), url))


    def test_listing_uses_only_available_simple_products(self):
        url = 'https://porrua.mx/libro-123.html'
        data = {'data': {'categoryProducts': {'items': [
            {'type': 'simple', 'isInStock': 'true', 'name': 'Libro', 'url': url},
            {'type': 'simple', 'isInStock': 'false', 'name': 'Agotado', 'url': 'https://porrua.mx/agotado.html'},
            {'type': 'simple', 'isInStock': 'true', 'name': 'Libro digital', 'url': 'https://porrua.mx/ebooks/123.html'},
        ]}}}
        self.assertEqual(listing_urls(data), [url])
        self.assertIn('search_term:' + json.dumps('" libro'), query_document('" libro', 15))


if __name__ == '__main__':
    unittest.main()
