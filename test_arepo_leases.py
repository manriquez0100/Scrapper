import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch,Mock,AsyncMock
import arepo_requests as r
import arepo_leases as queue
from sales_router import SalesRouter


class Recovery(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db=patch.object(r,'DB',Path(folder.name)/'jobs.sqlite')
        db.start()
        self.addCleanup(db.stop)
        self.key=self.create('one')

    def create(self,event,title='Libro nuevo'):
        key=r.register(r.Intake(origin='messenger',conversation=event,event=event,title=title))['id']
        with r.transaction() as db:
            db.execute('UPDATE customer_requests SET received=1 WHERE id=?',(key,))
        return key

    def take(self):
        with r.transaction() as db:
            queue.sweep(db,time.time())
            return queue.reserve(db,'worker',time.time())

    def test_expiry_and_fencing(self):
        token=r.claim(self.key)['lease_token']
        self.assertIsNone(self.take())
        r.heartbeat(self.key,{'lease_token':token})
        with r.transaction() as db:
            db.execute('UPDATE quote_leases SET expires=0')
        first=self.take()
        self.assertIsNone(self.take())
        with r.transaction() as db:
            db.execute('UPDATE quote_leases SET expires=0')
        second=self.take()
        with r.transaction() as db:
            self.assertFalse(queue.finish(db,first,dict(books=[{}]),time.time()))
            self.assertTrue(queue.finish(db,second,dict(books=[],sources={'a':{'count':0}}),time.time()))
            self.assertEqual(db.execute('select state from local_quotes').fetchone()[0],'no_match')
        self.assertIsNone(self.take())

    def test_simultaneous_claims(self):
        from concurrent.futures import ThreadPoolExecutor
        self.create('two')
        with ThreadPoolExecutor(4) as pool:
            wins=list(filter(None,pool.map(lambda _:self.take(),range(4))))
        self.assertEqual(len(wins),1)
        with r.transaction() as db:
            queue.finish(db,wins[0],dict(books=[],sources={'amazon':{'error':'timeout'}}),time.time())
            self.assertEqual(db.execute("select count(*) from local_quotes where state='technical_error'").fetchone()[0],2)

    def test_restart_skips_finished_sources(self):
        job=self.take()
        progress=queue.Progress(job)
        progress.save('catalog','empty',[])
        progress.save('amazon','empty',[])
        progress.save('gandhi','running',[])
        with r.transaction() as db:
            db.execute("UPDATE quote_leases SET expires=1")
        job=self.take()
        catalog=Mock(return_value=[])
        amazon=AsyncMock()
        gandhi=AsyncMock(return_value={'results':[]})
        router=SalesRouter(Mock(),{'amazon':amazon,'gandhi':gandhi},Mock(),Mock(),
            AsyncMock(return_value={'ganancia_envio':200}),str,fast_quotes=True,catalog_lookup=catalog)
        with patch.object(r,'local_router',router):
            asyncio.run(queue.execute(job))
        catalog.assert_not_called()
        amazon.assert_not_awaited()
        gandhi.assert_awaited_once()
        with self.assertRaises(queue.LostLease):
            progress.save('gandhi','empty',[])

    def test_active_job_does_not_reissue_same_provider(self):
        job=self.take()
        store=Mock(jobs={'id':dict(kind='amazon',status='running')})
        with patch.object(queue,'catalog',store):
            progress=queue.Progress(job)
        self.assertIn('amazon',progress.busy)
        with r.transaction() as db:
            queue.finish(db,job,dict(books=[],sources={},busy=True),time.time())
            self.assertEqual(db.execute('select state from local_quotes').fetchone()[0],'queued')
        self.assertIsNone(self.take())

    def test_failed_job_saved_checkpoint(self):
        job=self.take()
        store=Mock(jobs={'id':dict(kind='amazon',status='failed',id='id',query='Libro nuevo',
                   finished_at='2026-12-28T06:43:16+00:00',progress_file='test')})
        with patch.object(queue,'catalog',store),patch('scraper_checkpoint.read_checkpoint',return_value=dict(saved=2)):
            progress=queue.Progress(job)
        self.assertEqual(progress.previous['amazon']['state'],'partial')
        with r.transaction(read=True) as db:
            self.assertEqual(db.execute('select state from source_progress').fetchone()[0],'partial')

    def test_partial_and_published(self):
        job=self.take()
        with r.transaction() as db:
            queue.finish(db,job,dict(books=[],sources={'a':dict(count=1,error='timeout')}),time.time())
            self.assertEqual(db.execute('select state from local_quotes').fetchone()[0],'partial')
        other=self.create('other','Otra obra')
        job=self.take()
        with r.transaction() as db:
            db.execute("UPDATE customer_requests SET state='sent',proof='mid.1' WHERE id=?",(other,))
            self.assertFalse(queue.finish(db,job,dict(books=[]),time.time()))
        self.assertIsNone(self.take())
        with r.transaction() as db:
            db.execute('UPDATE quote_notices SET created=1')
        with patch('arepo_email_trigger.configured',return_value=True),patch('arepo_email_trigger.send_trigger',return_value=True) as send:
            queue.notify()
            queue.notify()
            send.assert_called_once()
