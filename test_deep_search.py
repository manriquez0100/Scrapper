import asyncio
from datetime import timedelta
import unittest
from unittest.mock import AsyncMock, patch

from deep_search import DeepSearchWorker, RequestCancelled, RequestStore, query_key, utcnow
from catalog_jobs import SOURCES


class FakeStore:
    def __init__(self, cached=None):
        self.cache = cached
        self.writes = []
    def cached(self, query): return self.cache
    def update(self, identifier, request_id, worker, fields):
        self.writes.append(fields)
        return True
    def save_cache(self, query, value): self.cache = value


class FakeJobs:
    def __init__(self): self.jobs = {}; self.started = []; self.resumed = []; self.cancelled = []
    def start(self, kind, query, restart=False):
        self.started.append(kind)
        row = {'id': kind, 'kind': kind, 'query': query, 'status': 'completed'}
        self.jobs[kind] = row
        return row
    def get(self, identifier): return self.jobs[identifier]
    def persist(self): pass
    def resume(self, identifier): self.resumed.append(identifier); return self.get(identifier)
    async def cancel(self, identifier): self.cancelled.append(identifier); self.jobs[identifier]['status'] = 'cancelled'


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.jobs = FakeJobs()
        self.worker = DeepSearchWorker(None, self.jobs)
        self.worker.loop = asyncio.get_event_loop()
        self.worker.store = FakeStore()
        self.row = {'requestId': 'r1', 'query': 'El principito', 'status': 'iniciando', 'whatsappConsent': False}
        self.worker.rows['user'] = dict(self.row)

    def test_normalization_deduplicates_accents_and_spacing(self):
        self.assertEqual(query_key(' PÁJARO  espino '), query_key('pajaro espino'))
        self.assertNotEqual(query_key('libro uno'), query_key('libro dos'))

    async def test_reuses_recent_result_without_scrapers(self):
        self.worker.store.cache = {'resultIds': ['book1'], 'sources': ['gandhi'], 'failures': {}}
        await self.worker.process('user', self.row)
        self.assertEqual(self.jobs.started, [])
        final = self.worker.store.writes[-1]
        self.assertEqual(final['status'], 'terminado')
        self.assertEqual(final['resultIds'], ['book1'])
        self.assertEqual(final['notificationStatus'], 'no_solicitado')

    async def test_start_notice_created_once_and_preserved_after_resume(self):
        self.row.update(whatsappConsent=True, whatsapp='+525555555555')
        self.worker.rows['user'].update(self.row)
        self.worker.store.cache = {'resultIds': [], 'sources': [], 'failures': {}}
        await self.worker.process('user', self.row)
        notices = [w for w in self.worker.store.writes if 'startNotificationStatus' in w]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['startNotificationStatus'], 'pendiente')
        self.row['startNotificationStatus'] = 'avisado'
        self.worker.rows['user'].update(self.row)
        await self.worker.process('user', self.row)
        self.assertEqual(len([w for w in self.worker.store.writes if 'startNotificationStatus' in w]), 1)
        self.assertEqual(self.worker.rows['user']['startNotificationStatus'], 'avisado')

    async def test_no_start_notice_without_authorized_phone(self):
        self.worker.store.cache = {'resultIds': [], 'sources': [], 'failures': {}}
        self.row.update(whatsappConsent=False, whatsapp='+525555555555')
        await self.worker.process('user', self.row)
        self.assertFalse(any('startNotificationStatus' in w for w in self.worker.store.writes))

    async def test_pending_cancellation_never_starts_browser(self):
        self.worker.rows['user']['cancelRequested'] = True
        await self.worker.process('user', self.row)
        self.assertEqual(self.jobs.started, [])
        self.assertEqual(self.worker.store.writes[-1]['status'], 'cancelado')

    async def test_all_sources_and_manual_notification(self):
        self.row['whatsappConsent'] = True
        cache = type('Cache', (), {'page': lambda *args: {'books': [{'id': 'b1'}]}})()
        with patch('catalog_cache.get_catalog_cache', return_value=cache), patch('public_catalog_index.publish_public_index'):
            await self.worker.process('user', self.row)
        self.assertEqual(len(self.jobs.started), len(SOURCES))
        self.assertEqual(self.worker.store.writes[-1]['status'], 'terminado')
        self.assertEqual(self.worker.store.writes[-1]['notificationStatus'], 'pendiente')

    async def test_resume_skips_completed_sources_and_resumes_saved_job(self):
        self.row.update(sources=[kind for kind in SOURCES if kind!='libreroenandanzas'], jobs={'libreroenandanzas': 'saved'})
        self.jobs.jobs['saved'] = {'id': 'saved', 'kind': 'libreroenandanzas', 'status': 'completed'}
        cache = type('Cache', (), {'page': lambda *args: {'books': []}})()
        with patch('catalog_cache.get_catalog_cache', return_value=cache), patch('public_catalog_index.publish_public_index'):
            await self.worker.process('user', self.row)
        self.assertEqual(self.jobs.started, [])
        self.assertEqual(self.jobs.resumed, ['saved'])
        self.assertEqual(self.worker.store.writes[-1]['resultIds'], [])

    async def test_one_failed_source_does_not_stop_other_sources(self):
        start = self.jobs.start
        def fail_one(kind, *args, **kwargs):
            if kind == 'amazon': raise RuntimeError('fixture failure')
            return start(kind, *args, **kwargs)
        self.jobs.start = fail_one
        cache = type('Cache', (), {'page': lambda *args: {'books': []}})()
        with patch('catalog_cache.get_catalog_cache', return_value=cache), patch('public_catalog_index.publish_public_index'):
            await self.worker.process('user', self.row)
        final = self.worker.store.writes[-1]
        self.assertEqual(len(self.jobs.started), len(SOURCES)-1)
        self.assertEqual(final['status'], 'terminado')
        self.assertIn('amazon', final['failures'])
        self.assertIsNone(self.worker.store.cache)

    async def test_busy_manual_store_does_not_block_other_stores_or_get_cancelled(self):
        self.jobs.jobs['manual']={'id':'manual','kind':'amazon','status':'running'}
        self.worker.busy_timeout=0
        cache=type('Cache',(),{'page':lambda *args:{'books':[{'id':'found'}]}})()
        with patch('catalog_cache.get_catalog_cache',return_value=cache),patch('public_catalog_index.publish_public_index'):
            await self.worker.process('user',self.row)
        self.assertEqual(len(self.jobs.started),len(SOURCES)-1)
        self.assertNotIn('amazon',self.jobs.started)
        self.assertEqual(self.jobs.jobs['manual']['status'],'running')
        self.assertEqual(self.jobs.cancelled,[])
        final=self.worker.store.writes[-1]
        self.assertEqual(final['status'],'terminado')
        self.assertIn('amazon',final['failures'])
        self.assertEqual(final['resultIds'],['found'])

    async def test_cancel_all_job_cancels_request(self):
        async def cancel_job(identifier, row, job_id): self.jobs.jobs[job_id]['status'] = 'cancelled'
        self.worker.wait_job = cancel_job
        await self.worker.process('user', self.row)
        self.assertEqual(self.worker.store.writes[-1]['status'], 'cancelado')
        self.assertEqual(len(self.jobs.started), 1)

    async def test_new_request_cannot_receive_old_results(self):
        self.worker.rows['user']['requestId'] = 'new-request'
        self.assertRaises(RequestCancelled, self.worker.check, 'user', 'r1')

    async def test_live_results_publish_only_changed_committed_ids(self):
        current=[{'id':'one'}]
        cache=type('Cache',(),{'page':lambda *args:{'books':list(current)}})()
        with patch('catalog_cache.get_catalog_cache',return_value=cache):
            await self.worker.publish_live_results('user',self.row)
            self.assertEqual(self.worker.store.writes[-1]['resultIds'],['one'])
            count=len(self.worker.store.writes)
            await self.worker.publish_live_results('user',self.row)
            self.assertEqual(len(self.worker.store.writes),count,'no heartbeat writes for unchanged results')
            current.append({'id':'two'})
            await self.worker.publish_live_results('user',self.row)
            self.assertEqual(self.worker.store.writes[-1]['resultIds'],['one','two'])

class NoticePersistenceTests(unittest.TestCase):
    def test_acknowledgement_does_not_modify_a_newer_request(self):
        data = {
            ('solicitudes_historial', 'old'): {'requestId':'old', 'ownerId':'owner', 'whatsappConsent':True, 'whatsapp':'+525555555555', 'startNotificationStatus':'pendiente'},
            ('solicitudes_busqueda', 'owner'): {'requestId':'new', 'startNotificationStatus':'pendiente'},
        }
        class Ref:
            def __init__(self,key): self.key=key
            def get(self,**kwargs): return type('Snapshot',(),{'to_dict':lambda _:dict(data[self.key])})()
        class Collection:
            def __init__(self,name):self.name=name
            def document(self,name):return Ref((self.name,name))
        class Tx:
            def update(self,ref,fields):data[ref.key].update(fields)
        class DB:
            def collection(self,name):return Collection(name)
            def transaction(self):return Tx()
        with patch('deep_search.firestore.transactional', side_effect=lambda fn:fn):
            RequestStore(DB()).notified('old','started')
        self.assertEqual(data[('solicitudes_historial','old')]['startNotificationStatus'],'avisado')
        self.assertEqual(data[('solicitudes_busqueda','owner')]['startNotificationStatus'],'pendiente')

if __name__ == '__main__': unittest.main()
