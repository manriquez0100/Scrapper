import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from contextlib import ExitStack
from catalog_cache import CatalogCache
from meli_quotes import ranked, evidence, matches, confirm, recent_candidate, TTL
from scraper_capacity import Capacity
from search_queue import verified, utcnow
from scrappers import scrapperMercadoLibre as ml
from scraper_checkpoint import ScanCheckpoint

URL='https://www.mercadolibre.com.mx/rayuela/p/MLM12345'
BOOK=dict(title='Rayuela',author='Julio Cortázar',format='Tapa blanda',condition='Nuevo',
          stock=1,availability=True,price=499,currency='MXN',url=URL,source='mercadolibre',
          priceIncludesShipping=True,shippingDestination='MX',supplierAvailability=True,
          delivery='2 días',updatedAt=utcnow().isoformat())


class QuoteTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache=CatalogCache(Path(tmp.name)/'catalog.db')
        self.cache.record('a',BOOK)

    def test_rank(self):
        cards=[dict(title=t,url=URL+str(i)) for i,t in enumerate([
            'Rayuela Kindle','Martillo','Rayuela','Rayuela Cortázar','Rayuela Cortázar tomo 2'])]
        self.assertEqual(ranked('Rayuela Cortazar tomo 2',cards,15),[URL+'4',URL+'3',URL+'2'])
        self.assertFalse(matches('Rayuela tomo 2',dict(BOOK,title='Rayuela tomo 1 edición 2')))
        self.assertTrue(matches('Rayuela Julio Cortazar',BOOK))
        self.assertFalse(matches('ISBN 978-9564033198',BOOK))
        self.assertTrue(matches('ISBN 978-9564033198',dict(BOOK,isbn='9789564033198')))

    def test_evidence(self):
        html='<div class="ui-pdp-shipping">Llega mañana</div><div class="ui-pdp-stock-information">Stock disponible</div>'
        self.assertEqual(evidence(html)[1:],(False,True,True))
        self.assertEqual(evidence(html.replace('Stock disponible','Agotado'))[1:],(True,False,True))
        self.assertEqual(evidence('<div>$499</div>')[1:],(False,False,False))

    def test_confirm_and_expire(self):
        row=dict(query='Rayuela',createdAt=utcnow())
        raw=dict(url=URL,price=499,supplier_availability=True,confirmed_mx_delivery=True)
        self.assertTrue(confirm(self.cache,'Rayuela',raw,'a'))
        self.assertTrue(verified(recent_candidate(self.cache,'Rayuela'),row))
        for k,v in [('supplierAvailability',False),('condition','No disponible'),('price',0),('stock',0),('delivery','Por confirmar'),('shippingDestination','US')]:
            self.assertFalse(verified(dict(BOOK,**{k:v}),dict(row,createdAt=BOOK['updatedAt'])))
        with patch('meli_quotes.time.time',return_value=utcnow().timestamp()+TTL+1):
            self.assertIsNone(recent_candidate(self.cache,'Rayuela'))

    def test_hourly_rest_does_not_claim_a_browser(self):
        import json
        from mercadolibre_pacing import next_search_delay
        path=self.cache.path.with_suffix('.json')
        path.write_text(json.dumps(dict(hour_window_start=5000,pages_this_hour=45,last_page=5500)))
        with patch.dict('os.environ',MELI_PACING_FILE=str(path),MELI_MAX_PAGES_PER_HOUR='45'):
            self.assertEqual(next_search_delay(6000),2600)
            self.assertEqual(next_search_delay(9000),0)

    def test_cache_rechecks_page_before_accepting(self):
        from meli_quotes import hint
        import time
        hint(self.cache,'Rayuela',(URL,'a',time.time()))
        self.assertEqual(self.run_search(1,cached=True),1)

    def test_slots(self):
        cap=Capacity(Mock(jobs={}),set(),[])
        heads=[(0,0,0,'amazon'),(0,1,0,'mercadolibre')]
        cap.browser_limit=2
        cap.busy['buscalibre']=1
        self.assertEqual(cap.choose(heads),'mercadolibre')
        cap.busy.clear()
        cap.browser_limit=1
        cap.samples['mercadolibre']=[(1,)]
        self.assertEqual(cap.choose(heads),'amazon')
        cap.samples['amazon']=[(2,)]
        self.assertEqual(cap.choose(heads),'mercadolibre')

    def run_search(self, valid_at, blocked=False, cached=False):
        driver=Mock(title='Mercado Libre')
        driver.execute_script.return_value=[dict(url=URL+str(i),title='Rayuela') for i in range(15)]
        pace=Mock()
        with ExitStack() as stack:
            for name,value in [('get_catalog_cache',self.cache),('_blocked',blocked),('_pause',None),
                               ('_enter_search_query',None),('_find_search_box',Mock()),('WebDriverWait',Mock())]:
                stack.enter_context(patch.object(ml,name,return_value=value))
            stack.enter_context(patch('scraper_session.acquire',return_value=driver))
            stack.enter_context(patch('scraper_session.release'))
            read=stack.enter_context(patch.object(ml,'_read_product_page',side_effect=lambda d,u,m:dict(BOOK,url=u)))
            def save(book):
                progress.record_book(1,book,1)
                return read.call_count == valid_at
            stack.enter_context(patch.dict('os.environ',SCRAPER_PROGRESS_FILE=str(self.cache.path)+'.json'))
            progress=ScanCheckpoint(['Rayuela'])
            stack.callback(progress.close)
            next(progress.pending())
            result=ml._search_with_pacing('Rayuela',15,200,save,None,None,'Default',False,'edge',pace,True)
            if blocked:
                self.assertTrue(result['stop_batch'])
                pace.block.assert_called_once()
            else:
                self.assertNotIn('error',result)
                progress.finish(1,saved=read.call_count)
                self.assertEqual(progress.state['completed'],[1])
                self.assertEqual(pace.wait.call_count,read.call_count+(1 if cached else 2))
            return read.call_count

    def test_first_valid(self):
        self.assertEqual(self.run_search(1),1)

    def test_expand_if_needed(self):
        self.assertEqual(self.run_search(4),4)

    def test_block_stops(self):
        self.assertEqual(self.run_search(1,True),0)
