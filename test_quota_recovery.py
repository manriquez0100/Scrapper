import asyncio
import os
import tempfile
import unittest
from unittest.mock import Mock, patch, AsyncMock

from google.api_core.exceptions import ResourceExhausted
from quota_recovery import Recovery, exhausted
from scraper_checkpoint import ScanCheckpoint, mark_firestore_pause
from search_queue import SearchQueueWorker
from test_search_queue import DB, Jobs


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.jobs = Jobs()
        self.jobs.folder = tmp.name
        self.db = DB()
        self.row = dict(id='r1',requestId='r1',query='Libro raro',status='pendiente',
                        whatsapp='private',trackingUrl='secret')
        self.worker = self.new_worker()

    def new_worker(self):
        with patch.dict(os.environ, {'SEARCH_QUEUE_MODE':'test'}):
            w = SearchQueueWorker(self.db, self.jobs)
        w.rows['r1'] = dict(self.row)
        w.event = asyncio.Event()
        w.synced.set()
        w.watch = Mock(is_active=True)
        return w

    def test_legacy_import_and_queue_order(self):
        import json
        path=self.worker.recovery.path
        legacy=path.with_name('old_quote_recovery.json')
        legacy.write_text(json.dumps({'requests':[{'requestId':'old'}],'delay':300}))
        old=Recovery(self.jobs.folder,'old_')
        self.assertEqual(old.state['requests'][0]['requestId'],'old')
        old.checkpoint([dict(self.row,requestId='b'),self.row])
        self.assertEqual([r['requestId'] for r in Recovery(self.jobs.folder,'old_').state['requests']],['b','r1'])
        old.checkpoint([])
        self.assertEqual(Recovery(self.jobs.folder,'old_').state,{'requests':[],'delay':300})

    def test_review_local_and_misses(self):
        from catalog_cache import CatalogCache
        from pathlib import Path
        w=self.worker
        w.test_cache=Path(self.jobs.folder)/'test.db'
        cache=CatalogCache(w.test_cache)
        w.db.project='demo'
        cache.set_state('scope','demo/test_books')
        ids=[str(i) for i in range(20)]
        for key in ids:
            cache.record(key,dict(title='Libro '+key,price=499))
        with patch.object(w.db,'collection',wraps=w.db.collection) as lookup:
            self.assertEqual([r['id'] for r in w.review_books(ids)],ids)
            lookup.assert_not_called()
            w.db.rows['test_books/new']={'title':'Nuevo'}
            self.assertEqual(w.review_books(['new','1'])[0]['title'],'Nuevo')
            lookup.assert_called_once_with('test_books')

    async def test_quota_saved_restart_backoff_then_fresh_snapshot(self):
        w = self.worker
        w.claim_current = AsyncMock(side_effect=ResourceExhausted('quota'))
        await w.cycle()
        self.assertGreater(w.recovery.remaining(),290)
        snapshot = str(w.recovery.path.read_bytes())
        self.assertNotIn('secret', snapshot)
        self.assertNotIn('private', snapshot)
        w = self.new_worker()
        self.assertEqual(w.recovery.state['requests'][0]['query'],'Libro raro')
        w.claim_current = AsyncMock()
        await w.cycle()
        w.claim_current.assert_not_awaited()
        w.recovery.state['retryAt'] = 1
        w.db = Mock()
        ref = w.db.collection.return_value.document.return_value
        ref.set.side_effect = ResourceExhausted('write quota')
        await w.cycle()
        self.assertGreater(w.recovery.remaining(),590)
        self.assertFalse(self.jobs.started)
        w.recovery.state['retryAt'] = 1
        ref.set.side_effect = None
        async def reconnect():
            w.watch = Mock(is_active=True)
            w.synced.set()  # Server cancelled this request during downtime.
        w.connect = reconnect
        await w.cycle()
        self.assertFalse(self.jobs.started)
        self.assertFalse(w.recovery.remaining())
        self.assertFalse(w.recovery.state['requests'])

    async def test_paused_source_resumes_same_job(self):
        w = self.worker
        self.jobs.jobs['old'] = dict(id='old', kind='buscalibre',status='interrupted',
                                    firebase_pause=True,deep_request_id='r1')
        w.claim_current = AsyncMock(return_value=self.row)
        w.write = AsyncMock()
        w.candidate_books = AsyncMock(return_value=[])
        await w.cycle()
        self.assertTrue(w.recovery.remaining())
        self.assertFalse(self.jobs.started)
        w.db = Mock()
        w.recovery.state['retryAt']=1
        async def reconnect():
            w.watch = Mock(is_active=True)
            w.rows['r1']=self.row
            w.synced.set()
        w.connect = reconnect
        await w.cycle()
        self.assertEqual(self.jobs.resumed,['old'])
        self.assertFalse(self.jobs.started)

    def test_checkpoint_stays_pending_even_when_scraper_swallows_error(self):
        path = self.jobs.folder + '/progress.json'
        with patch.dict(os.environ, {'SCRAPER_PROGRESS_FILE':path}):
            scan=ScanCheckpoint(['Uno','Dos'])
            seen=[]
            for index,query in scan.pending():
                seen.append(query)
                mark_firestore_pause()
                scan.finish(index)
            self.assertEqual(seen,['Uno'])
            resumed=ScanCheckpoint(['Uno','Dos'])
            self.assertEqual([q for _,q in resumed.pending()],['Uno','Dos'])
        self.assertFalse(exhausted('HTTP 429 from vendor'))
