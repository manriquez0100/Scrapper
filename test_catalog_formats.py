import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from catalog_formats import digital_reason, product_format, nonbook_reason, mercadolibre_book_evidence
from clean_digital_catalog import cleanup_plan, remove_local


class DigitalFormatTests(unittest.TestCase):
    def test_marketplace_rejects_tools_but_keeps_books_about_tools(self):
        tool='<nav class="ui-pdp-breadcrumb">Herramientas y construcción</nav><h1>Juego de herramientas</h1>'
        book='<nav class="ui-pdp-breadcrumb">Libros y revistas</nav><h1>Herramientas para aprender</h1>'
        self.assertFalse(mercadolibre_book_evidence(tool,{'title':'Juego de herramientas'}))
        self.assertTrue(mercadolibre_book_evidence(book,{'title':'Herramientas para aprender'}))
        self.assertTrue(mercadolibre_book_evidence('<table class="ui-pdp-specs"><tr><td>ISBN</td><td>9781234567890</td></tr></table>',{'title':'Herramientas para leer'}))
        self.assertTrue(nonbook_reason({'title':'Juego de herramientas','category':'Herramientas'}))
        self.assertFalse(nonbook_reason({'title':'Herramientas para aprender','category':'Libros'}))

    def test_writer_rejects_explicit_nonbook_category_without_firestore(self):
        from firestore_catalog import persist_catalog_books
        database=MagicMock()
        with patch('firestore_catalog.catalog_writer',SimpleNamespace(enabled=True,db=database)):
            self.assertEqual(persist_catalog_books([{'title':'Juego de herramientas','category':'Herramientas','price':499}], 'herramientas'),0)
        database.collection.assert_not_called()

    def test_digital_urls_formats_and_legacy_fields(self):
        samples = [
            {'url': 'https://www.amazon.com.mx/conde-negro-ebook/dp/B00NUDUPQS'},
            {'link': 'https://example.test/ebooks/123'},
            {'url_libro': 'https://amazon.com.mx/kindle-dbs/storefront'},
            {'format': 'Kindle Edition'}, {'formato': 'Libro electrónico'},
            {'bookFormat': 'https://schema.org/EBook'}, {'format': 'EPUB'},
            {'format': 'PDF'}, {'format': 'audiolibro'}, {'is_ebook': True},
            {'titulo': 'El conde negro (Edición Kindle)'},
            {'title': 'Historia - Formato PDF'}, {'category': 'Libros digitales'},
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(digital_reason(sample))

    def test_physical_books_and_context_are_preserved(self):
        for book in [
            {'title': 'La revolución digital', 'format': 'Tapa blanda'},
            {'title': 'Kindle Publishing Guide', 'format': 'Paperback'},
            {'title': 'Cómo crear ebooks', 'format': 'Tapa dura'},
            {'title': 'Historia', 'description': 'También existe como ebook y Kindle'},
            {'title': 'Historia', 'searchTerms': ['kindle ebook PDF']},
            {'title': 'A Kindle of Hope', 'url': 'https://amazon.com.mx/Kindle-Hope/dp/123'},
            {'title': 'English Edition', 'format': 'No disponible'},
        ]:
            with self.subTest(book=book):
                self.assertFalse(digital_reason(book))

    def test_selected_amazon_edition_does_not_use_other_formats(self):
        html = '''<div id="tmmSwatches"><div class="swatchElement">Kindle</div>
        <div class="swatchElement selected"><span class="a-button-text">Tapa blanda</span></div></div>
        <footer>Leer ebooks y Kindle</footer>'''
        physical = product_format(html, 'amazon')
        self.assertEqual(physical, 'Tapa blanda')
        self.assertFalse(digital_reason({'format': physical}))
        digital = product_format(html.replace('>Kindle</div>', ' class="selected">Kindle</div>')
                                 .replace('swatchElement selected', 'swatchElement'), 'amazon')
        self.assertTrue(digital_reason({'format': digital}))

    def test_product_facts_identify_digital_and_ignore_page_menus(self):
        html = '<nav>Kindle ebooks</nav><table><tr class="ui-pdp-specs__table__row"><th>Formato del libro</th><td>PDF</td></tr></table>'
        self.assertTrue(digital_reason({'format': product_format(html, 'mercadolibre')}))
        self.assertTrue(digital_reason({'format': product_format(html.replace('PDF', 'Digital'), 'mercadolibre')}))
        self.assertEqual(product_format('<nav>Kindle ebooks</nav>', 'mercadolibre'), '')
        self.assertEqual(product_format('<aside><a itemprop="bookFormat" href="https://schema.org/EBook">Kindle recomendado</a></aside>', 'amazon'), '')

    def test_amazon_rejects_digital_url_before_opening_browser(self):
        from scrappers import scrapperAmazon as amazon
        driver = MagicMock()
        with patch.object(amazon, 'skip_book_url') as skipped:
            self.assertIsNone(amazon._read_prime_book(driver, 'https://amazon.com.mx/title-ebook/dp/ABC', 200))
            driver.execute_script.assert_not_called()
            skipped.assert_called_once()

    def test_writer_rejects_digital_without_any_firestore_operation(self):
        from firestore_catalog import persist_catalog_books
        database = MagicMock()
        with patch('firestore_catalog.catalog_writer', SimpleNamespace(enabled=True, db=database)):
            self.assertEqual(persist_catalog_books([{'title': 'Digital', 'format': 'Kindle'}], 'consulta'), 0)
        database.collection.assert_not_called()
        database.transaction.assert_not_called()

    def test_amazon_price_cannot_come_from_another_edition(self):
        from scrappers import scrapperAmazon as amazon
        def find(by, selector):
            if selector == '.a-price .a-price-whole':
                return SimpleNamespace(text='99')  # A Kindle alternative elsewhere.
            if selector == '#buybox .a-price-whole':
                return SimpleNamespace(text='799')
            if selector == '#buybox .a-price-fraction':
                return SimpleNamespace(text='50')
            raise LookupError(selector)
        value, _ = amazon._price_from_page(SimpleNamespace(find_element=find))
        self.assertEqual(value, 799.5)

    def test_additional_stores_reject_explicit_digital_formats(self):
        import copy
        from test_new_catalog_scrapers import GANDHI, ANDANZAS, URL, html, gandhi, andanzas
        product = copy.deepcopy(GANDHI)
        product['items'][0]['Tipo'] = ['Kindle']
        self.assertIsNone(gandhi.parse_product(product))
        details = html() + '<div class="bibliography__row"><span>Formato</span><span>EPUB</span></div>'
        self.assertIsNone(andanzas.parse_product(ANDANZAS, details, URL))


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.digital = {'title': 'El conde negro', 'source': 'amazon', 'price': 499,
                        'url': 'https://amazon.com.mx/title-ebook/dp/ABC'}
        self.physical = {'source': 'buscalibre', 'price': 899, 'format': 'Tapa blanda',
                         'url': 'https://buscalibre.com.mx/libro-conde/123/p/456'}

    def test_delete_confirmed_digital_record(self):
        self.assertEqual(cleanup_plan(self.digital)[0], 'delete')

    def test_retain_physical_alternative_under_same_title(self):
        action, replacement, _ = cleanup_plan({**self.digital, 'priceHistory': [self.digital, self.physical]})
        self.assertEqual(action, 'replace')
        self.assertEqual(replacement['url'], self.physical['url'])
        self.assertEqual(replacement['price'], 899)
        self.assertEqual(replacement['priceHistory'], [self.physical])
        self.assertEqual(cleanup_plan(replacement)[0], '')

    def test_remove_digital_secondary_offer_without_deleting_printed_book(self):
        action, replacement, _ = cleanup_plan({**self.physical, 'title': 'El conde negro', 'priceHistory': [self.digital, self.physical]})
        self.assertEqual(action, 'prune')
        self.assertEqual(replacement['priceHistory'], [self.physical])

    def test_ambiguous_format_is_not_deleted(self):
        self.assertEqual(cleanup_plan({'title': 'Historia digital', 'format': 'No disponible'})[0], '')

    def test_deleted_book_also_leaves_local_catalog(self):
        from catalog_cache import CatalogCache
        with tempfile.TemporaryDirectory() as folder:
            cache = CatalogCache(Path(folder) / 'catalog.sqlite3')
            cache.record('digital', self.digital)
            cache.record('physical', self.physical)
            remove_local(cache, ['digital'])
            self.assertIsNone(cache.book('digital'))
            self.assertIsNotNone(cache.book('physical'))


if __name__ == '__main__':
    unittest.main()
