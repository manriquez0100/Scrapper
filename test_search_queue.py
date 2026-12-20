import asyncio
import copy
from datetime import timedelta
import unittest
from unittest.mock import patch, AsyncMock
from search_queue import SearchQueueWorker, QueueStore, verified, utcnow
from catalog_jobs import SOURCES

class Ref:
    def __init__(self, db, path): self.db, self.path = db, path
    def get(self, **_):
        data = copy.deepcopy(self.db.rows.get(self.path))
        return type('Snap', (), {'to_dict':lambda _:data})()
    def update(self, fields): self.db.rows[self.path].update(fields)
class Collection:
    def __init__(self, db, path): self.db, self.path = db, path
    def document(self, id): return Ref(self.db, self.path + '/' + id)
class Tx:
    def __init__(self, db): self.db = db
    def update(self, ref, fields): self.db.rows[ref.path].update(fields)
    def create(self, ref, fields):
        assert ref.path not in self.db.rows, 'Notice must be create-only'
        self.db.rows[ref.path] = fields.copy()
class DB:
    def __init__(self): self.rows = {}
    def collection(self, name): return Collection(self, name)
    def transaction(self): return Tx(self)
class Jobs:
    def __init__(self): self.jobs = {}; self.started = []; self.resumed = []
    def get(self, id): return self.jobs[id]
    def persist(self): pass
    def start(self, kind, query, restart=False, environment=None):
        self.started.append((kind, query, environment))
        id = kind + str(len(self.started)); row = {'id':id, 'kind':kind, 'status':'completed'}
        self.jobs[id] = row; return row
    def resume(self, id): self.resumed.append(id); self.jobs[id]['status'] = 'completed'; return self.jobs[id]
    async def cancel(self, id): self.jobs[id]['status'] = 'cancelled'

class QueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.patch = patch('search_queue.firestore.transactional', side_effect=lambda fn:fn)
        self.patch.start(); self.addCleanup(self.patch.stop)
        self.db, self.jobs = DB(), Jobs()
        self.worker = self.make_worker()
        self.created = utcnow() - timedelta(minutes=2)
        self.row = {'id':'r1', 'requestId':'r1', 'ownerId':'owner','query':'Libro raro','status':'pendiente','createdAt':self.created,'whatsappConsent':True,'whatsapp':'+525555555555','trackingUrl':'https://example.test/mi-busqueda/#private','notificationStatus':'no_solicitado'}
        self.db.rows['test_search_queue/r1'] = self.row.copy(); self.worker.rows['r1'] = self.row.copy()
    def make_worker(self):
        with patch.dict('os.environ', {'SEARCH_QUEUE_MODE':'test'}): worker = SearchQueueWorker(self.db, self.jobs)
        worker.loop = asyncio.get_event_loop(); worker.event = asyncio.Event()
        worker.candidate_books = AsyncMock(return_value=[])
        return worker

    async def test_all_sources_busy_survive_restart_and_finish_with_one_notice(self):
        for kind in SOURCES: self.jobs.jobs['manual-'+kind]={'id':'manual-'+kind,'kind':kind,'status':'running'}
        self.assertFalse(await self.worker.run_once())
        self.assertEqual(self.db.rows['test_search_queue/r1']['status'],'pendiente')
        self.assertFalse(any('notices' in path for path in self.db.rows))
        first=next(iter(SOURCES));self.jobs.jobs['manual-'+first]['status']='completed'
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(len(self.jobs.started),1)
        self.assertEqual(self.db.rows['test_search_queue/r1']['status'],'en_proceso')
        # Restart with the durable request and source jobs, without repeating the first source.
        restarted=self.make_worker();restarted.rows['r1']=copy.deepcopy(self.db.rows['test_search_queue/r1'])
        for kind in SOURCES:self.jobs.jobs['manual-'+kind]['status']='completed'
        for _ in SOURCES: await restarted.run_once()
        final=self.db.rows['test_search_queue/r1']
        self.assertEqual(final['status'],'terminado');self.assertEqual(final['outcome'],'not_found')
        self.assertEqual(len(self.jobs.started),len(SOURCES));self.assertEqual(self.jobs.resumed,[])
        notices=[path for path in self.db.rows if path.startswith('test_search_queue_notices/')]
        self.assertEqual(notices,['test_search_queue_notices/r1_results'])
        restarted.store.update('r1','r1',restarted.worker_id,{'status':'terminado'})
        restarted.store.acknowledge('r1');restarted.store.acknowledge('r1')
        self.assertEqual(len([p for p in self.db.rows if 'notices/' in p]),1)
        self.assertEqual(self.db.rows[notices[0]]['status'],'avisado')
        self.assertTrue(all(env['FIREBASE_CATALOG_COLLECTION']=='test_books' for _,_,env in self.jobs.started))

    async def test_fifo_starts_the_oldest_runnable_request(self):
        row={**self.row,'id':'r2','requestId':'r2','query':'Otro libro','createdAt':utcnow()}
        self.worker.rows['r2']=row;self.db.rows['test_search_queue/r2']=row.copy()
        await self.worker.run_once()
        self.assertEqual(self.jobs.started[0][1],'Libro raro')

    async def test_fifo_skips_oldest_request_when_its_remaining_source_is_busy(self):
        self.worker.rows['r1']['sources']=[kind for kind in SOURCES if kind!='buscalibre']
        self.db.rows['test_search_queue/r1']['sources']=self.worker.rows['r1']['sources']
        self.jobs.jobs['manual']={'id':'manual','kind':'buscalibre','status':'running'}
        row={**self.row,'id':'r2','requestId':'r2','query':'Otro libro','createdAt':utcnow(),
             'sources':[kind for kind in SOURCES if kind!='amazon']}
        self.worker.rows['r2']=row;self.db.rows['test_search_queue/r2']=row.copy()
        await self.worker.run_once()
        self.assertEqual(self.jobs.started[0][1],'Otro libro')
        self.assertEqual(self.jobs.jobs['manual']['status'],'running')

    async def test_fifo_order_survives_worker_restart(self):
        row={**self.row,'id':'r2','requestId':'r2','query':'Otro libro','createdAt':utcnow()}
        self.db.rows['test_search_queue/r2']=row.copy()
        restarted=self.make_worker()
        restarted.rows={'r2':row.copy(),'r1':self.row.copy()}
        await restarted.run_once()
        self.assertEqual(self.jobs.started[0][1],'Libro raro')

    async def test_identical_request_reuses_completed_result_without_new_scraper(self):
        donor={**self.row,'id':'older','requestId':'older','ownerId':'other-owner',
               'createdAt':self.created-timedelta(minutes=1),'status':'terminado',
               'progress':100,'sources':list(SOURCES),'resultIds':['book1'],
               'candidateIds':['book1'],'outcome':'found','message':'Encontramos el libro.'}
        self.worker.history['older']=donor
        newer={**self.row,'id':'newer','requestId':'newer','query':'Otro título','createdAt':utcnow()}
        self.worker.rows['newer']=newer;self.db.rows['test_search_queue/newer']=newer.copy()
        self.assertTrue(await self.worker.run_once())
        saved=self.db.rows['test_search_queue/r1']
        self.assertEqual((saved['status'],saved['progress'],saved['resultIds']),('terminado',100,['book1']))
        self.assertEqual(self.jobs.started,[])
        self.assertIn('test_search_queue_notices/r1_results',self.db.rows)

    async def test_identical_request_shows_running_progress_and_only_one_scrapes(self):
        donor={**self.row,'id':'older','requestId':'older','ownerId':'other-owner',
               'createdAt':self.created-timedelta(minutes=1),'status':'en_proceso',
               'progress':20,'sources':list(SOURCES)[:2],'resultIds':['book1']}
        self.worker.rows['older']=donor;self.db.rows['test_search_queue/older']=donor.copy()
        self.assertTrue(await self.worker.run_once())
        saved=self.db.rows['test_search_queue/r1']
        self.assertEqual((saved['status'],saved['progress'],saved['resultIds']),('en_proceso',20,['book1']))
        self.assertEqual(self.jobs.started,[])
        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self.jobs.started[0][1],'Libro raro')

    async def test_failures_and_uncertain_books_require_review_and_do_not_notify_as_not_found(self):
        first=next(iter(SOURCES));self.worker.rows['r1']['sources']=[kind for kind in SOURCES if kind!=first]
        self.db.rows['test_search_queue/r1'].update(sources=self.worker.rows['r1']['sources'],failures={'amazon':'unavailable'})
        self.worker.rows['r1']['failures']={'amazon':'unavailable'}
        await self.worker.run_once();row=self.db.rows['test_search_queue/r1']
        self.assertEqual(row['status'],'revision');self.assertEqual(row['outcome'],'review')
        self.assertFalse(any('notices/' in path for path in self.db.rows))

    def test_confirmation_requires_current_physical_stock_and_explicit_mexico_shipping(self):
        book={'price':499,'stock':1,'format':'Tapa blanda','condition':'Nuevo','priceIncludesShipping':True,'shipsToMexico':True,'updatedAt':utcnow()}
        self.assertTrue(verified(book,self.row))
        for change in ({'format':'Kindle'},{'stock':0},{'shipsToMexico':False},{'updatedAt':self.created-timedelta(days=1)},{'condition':'No disponible'}):self.assertFalse(verified({**book,**change},self.row))

    async def test_catalog_lookup_failure_is_review_not_a_negative_result(self):
        first=next(iter(SOURCES));sources=[kind for kind in SOURCES if kind!=first]
        self.db.rows['test_search_queue/r1']['sources']=sources;self.worker.rows['r1']['sources']=sources
        self.worker.candidate_books.side_effect=RuntimeError('catalog unavailable')
        await self.worker.run_once()
        self.assertEqual(self.db.rows['test_search_queue/r1']['status'],'revision')
        self.assertFalse(any('notices/' in path for path in self.db.rows))

    async def test_verified_result_is_published_with_one_final_notice(self):
        first=next(iter(SOURCES));sources=[kind for kind in SOURCES if kind!=first]
        self.db.rows['test_search_queue/r1']['sources']=sources;self.worker.rows['r1']['sources']=sources
        self.worker.candidate_books.return_value=[{'id':'book1','price':499,'stock':1,'format':'Tapa blanda','condition':'Nuevo','priceIncludesShipping':True,'shippingDestination':'MX','updatedAt':utcnow()}]
        await self.worker.run_once();row=self.db.rows['test_search_queue/r1']
        self.assertEqual(row['status'],'terminado');self.assertEqual(row['outcome'],'found');self.assertEqual(row['resultIds'],['book1'])
        self.assertTrue('test_search_queue_notices/r1_results' in self.db.rows)

    async def test_confirmed_books_finish_even_when_another_source_failed(self):
        first=next(iter(SOURCES));sources=[kind for kind in SOURCES if kind!=first]
        self.db.rows['test_search_queue/r1'].update(sources=sources,failures={'mercadolibre':'unavailable'})
        self.worker.rows['r1'].update(sources=sources,failures={'mercadolibre':'unavailable'})
        book={'id':'abe1','source':'abebooks','url':'https://www.abebooks.com/example/bd',
              'price':899,'stock':1,'format':'Paperback','condition':'New',
              'priceIncludesShipping':True,'shippingPriceUSD':12,
              'shippingNotes':'Ships from Spain to Mexico | US$ 12 shipping',
              'updatedAt':utcnow()}
        failed={**book,'id':'meli1','source':'mercadolibre','shippingDestination':'MX'}
        self.worker.candidate_books.return_value=[book,failed]
        await self.worker.run_once()
        row=self.db.rows['test_search_queue/r1']
        self.assertEqual(row['status'],'terminado')
        self.assertEqual(row['outcome'],'found')
        self.assertTrue(row['reviewRequired'])
        self.assertEqual(row['resultIds'],['abe1'])
        self.assertNotIn('fuentes pendientes',row['message'])

    def test_late_phone_registration_appears_in_the_seller_reminders(self):
        self.worker.rows.clear()
        notice={'requestId':'r1','whatsapp':'+525555555555','status':'pendiente'}
        doc=type('Notice',(),{'to_dict':lambda _:notice})()
        self.worker.notice_snapshot([doc],[],None)
        self.assertEqual(self.worker.history['r1']['notificationStatus'],'pendiente')
        self.worker.notice_snapshot([],[],None)
        self.assertEqual(self.worker.history['r1']['notificationStatus'],'avisado')

if __name__=='__main__':unittest.main()
