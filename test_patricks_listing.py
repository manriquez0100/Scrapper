import unittest
from scrappers.patricks_listing import available_products


class PatricksListingTests(unittest.TestCase):
    def test_follows_next_even_when_previous_comes_first(self):
        from bs4 import BeautifulSoup
        from scrappers.scrapperPatricks import HOME, next_catalog_page
        def links(*numbers):
            return BeautifulSoup(''.join(
                f'<a data-hook="product-list-pagination-link-seo-link" href="?page={n}"></a>'
                for n in numbers), 'html.parser')
        self.assertEqual(next_catalog_page(links(2, 4), 3), HOME + '/books?page=4')
        self.assertIsNone(next_catalog_page(links(3), 4))

    def test_excludes_sold_and_pending(self):
        html = '''<div data-hook="product-item-root"><a data-hook="product-item-container" href="https://www.patricksrarebooks.com/product-page/a"></a>Available $50</div>
        <div data-hook="product-item-root"><a data-hook="product-item-container" href="https://www.patricksrarebooks.com/product-page/b"></a><span data-hook="product-item-out-of-stock">Sold</span></div>
        <div data-hook="product-item-root"><a data-hook="product-item-container" href="https://www.patricksrarebooks.com/product-page/c"></a>Sale Pending</div>'''
        self.assertEqual(available_products(html), ['https://www.patricksrarebooks.com/product-page/a'])
