import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

from buscalibre_quotes import rank_cards, parse_detail, Excluded, search_quote
from buscalibre_tool import search_buscalibre_sync
from catalog_cache import CatalogCache
from firestore_catalog import prepare_catalog_book_document
from scraper_checkpoint import read_checkpoint
from quote_validation import recent_quote
from scrappers import poblar


URL = 'https://www.buscalibre.com.mx/libro-rayuela/9789564033198/p/1234'
HTML = """
<h1 class="tituloProducto">Rayuela</h1>
<meta property="og:image" content="https://example.test/cover.jpg">
<div id="detallePrecio"><div class="opcionPrecio selected">
    <span class="diferenciador">Libro Nuevo</span>
    <link itemprop="availability" href="https://schema.org/InStock">
    <del>$800</del><strong class="ped">$500</strong>
</div></div>
<div class="ficha">
    <div class="row"><div>Autor</div><div>Julio Cortázar</div></div>
    <div class="row"><div>Idioma</div><div>Español</div></div>
    <div class="row"><div>Formato</div><div>Libro Físico</div></div>
    <div class="row"><div>Editorial</div><div>Alfaguara</div></div>
</div>
<div class="tiempoEnvio">Envío en 10 a 14 días hábiles</div>
"""


class BuscaLibreQuoteTests(unittest.TestCase):
    def test_rank_before_limit_and_reject_foreign_links(self):
        cards = [dict(url=URL+str(i),title='Rayuela y otros relatos') for i in range(20)]
        cards.extend([dict(url=URL,title='Rayuela',author='Julio Cortázar'),
                      dict(url=URL+'?ref=2',title='Rayuela'),
                      dict(url=URL.replace('.com.mx','.com.mx.example'),title='Rayuela')])
        self.assertEqual(rank_cards('Rayuela Cortazar',cards,1),[URL])
        self.assertEqual(rank_cards('978-9564033198',cards[-3:],3),[URL])
        self.assertEqual(rank_cards('978-9564033199',cards,1),[])

    def test_validate_edition_and_skip_sold_or_digital(self):
        detail = parse_detail(HTML,URL,200)
        self.assertEqual(detail['condition'],'Nuevo')
        self.assertEqual(detail['autor'],'Julio Cortázar')
        self.assertEqual(detail['isbn'],'9789564033198')
        self.assertTrue(detail['confirmed_mx_delivery'])
        self.assertEqual(detail['source_price'],500)
        self.assertEqual(detail['supplier_list_price'],800)
        self.assertFalse(parse_detail(HTML.replace('InStock','Unknown'),URL,200)['supplier_availability'])
        self.assertFalse(parse_detail(HTML.replace('10 a 14 días','fecha por confirmar'),URL,200)['confirmed_mx_delivery'])
        for bad in [HTML.replace('InStock','OutOfStock'),HTML.replace('Libro Nuevo','eBook')]:
            with self.assertRaises(Excluded):
                parse_detail(bad,URL,200)

    def test_http_only_does_not_create_a_browser_even_on_error(self):
        with patch.dict(os.environ,{'SCRAPER_HTTP_ONLY':'1'}),patch('buscalibre_tool.setup_chrome_driver') as chrome, \
             patch('scraper_checkpoint.saved_plan',return_value=[URL,URL+'2']), \
             patch('buscalibre_quotes.requests.Session.get') as get:
            for status,text in [(403,''),(429,''),(200,'<title>captcha</title>')]:
                get.reset_mock()
                get.return_value=SimpleNamespace(url=URL,status_code=status,text=text,raise_for_status=lambda:None)
                result=search_buscalibre_sync('Rayuela')
                self.assertTrue(result['stop_batch'])
                self.assertEqual(get.call_count,1)
            get.return_value=SimpleNamespace(url=URL,status_code=200,text='<h1>Sin entrega</h1>',raise_for_status=lambda:None)
            self.assertIn('error',search_buscalibre_sync('Rayuela'))
            chrome.assert_not_called()

    def test_other_editions_and_wishlist_do_not_confirm_stock_or_delivery(self):
        html = HTML.replace('<link itemprop="availability" href="https://schema.org/InStock">',
                            '<button>Agregar a favoritos</button><button disabled>Comprar</button>')
        html = html.replace('<div class="tiempoEnvio">',
                            '<div class="opcionPrecio"><button>Agregar al carro</button><div class="tiempoEnvio">') + '</div>'
        detail = parse_detail(html, URL, 200)
        self.assertFalse(detail['supplier_availability'])
        self.assertFalse(detail['confirmed_mx_delivery'])
        current = parse_detail(html.replace('disabled', ''), URL, 200)
        self.assertTrue(current['supplier_availability'])
        self.assertFalse(current['confirmed_mx_delivery'])

    def test_stop_only_after_confirmed_callback_and_release_browser(self):
        driver = Mock()
        on_result = Mock(side_effect=[False,True])
        with patch('scraper_session.acquire',return_value=driver),patch('scraper_session.release') as release, \
             patch('buscalibre_quotes._browser_cards',return_value=[dict(url=URL+str(i),title='Rayuela') for i in range(15)]), \
             patch('buscalibre_quotes._browser_detail',return_value=parse_detail(HTML,URL,200)) as read:
            result=search_quote('Rayuela',15,200,on_result,Mock())
            self.assertTrue(result['verified_quote'])
            self.assertEqual(read.call_count,2)
            release.assert_called_once_with(driver)

    def test_cli_revalidation_writes_one_receipt_and_completes_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache=CatalogCache(Path(tmp)/'catalog.db')
            path=Path(tmp)/'progress.json'
            import json
            path.write_text(json.dumps({'queries':['Rayuela'],'book_plans':{'1':[URL,URL+'2',URL+'3']}}))
            def save(books,query,saved_ids):
                doc=prepare_catalog_book_document(books[0],query)
                cache.record(doc['id'],doc)
                saved_ids.append(doc['id'])
                return 1
            with patch.dict(os.environ,{'SCRAPER_HTTP_ONLY':'1','SCRAPER_QUOTE_MODE':'1','SCRAPER_PROGRESS_FILE':str(path)}), \
                 patch.object(sys,'argv',['poblar.py','Rayuela']),patch('firestore_catalog.catalog_writer',enabled=True), \
                 patch.object(poblar,'persist_catalog_books',side_effect=save), \
                 patch('quote_validation.get_catalog_cache',return_value=cache), \
                 patch('buscalibre_quotes.requests.Session.get',return_value=SimpleNamespace(
                    url=URL,status_code=200,text=HTML,raise_for_status=lambda:None)) as get:
                poblar.main()
                get.assert_called_once()
                state=read_checkpoint(path)
                self.assertEqual(state['completed'],[1])
                self.assertTrue(state['verified_quote'])
                self.assertEqual(recent_quote(cache,'Rayuela')['url'],URL)
