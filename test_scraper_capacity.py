import asyncio
import os
from pathlib import Path
from datetime import datetime, timezone, timedelta
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, MagicMock

from scraper_checkpoint import ScanCheckpoint, defer_public_index
from scraper_session import SessionPool
from scraper_capacity import preferred
from catalog_jobs import CatalogJobs, SOURCES


class CapacityTests(unittest.IsolatedAsyncioTestCase):
    def test_url_hints_never_roll_forward_or_cross_environments(self):
        with TemporaryDirectory() as tmp:
            manager = CatalogJobs(tmp)
            path = Path(tmp)/'a.json'
            scan = ScanCheckpoint(['Libro'],path)
            urls = ['https://www.buscalibre.com.mx/libro-ejemplo/123/p/456']
            scan.state.update(saved=1,book_plans={'1':urls})
            scan.write()
            now = datetime.now(timezone.utc)
            job = dict(kind='buscalibre',status='completed',query='Libro',progress_file=str(path),started_at=now.isoformat())
            manager.jobs['a'] = job
            self.assertEqual(manager.recent_listing('buscalibre','libro',None),urls)
            self.assertIsNone(manager.recent_listing('buscalibre','Libro',{'FIREBASE_CATALOG_COLLECTION':'test_books'}))
            job['listing_reused'] = True
            self.assertIsNone(manager.recent_listing('buscalibre','Libro',None))
            job.update(listing_reused=False,started_at=(now-timedelta(hours=7)).isoformat())
            self.assertIsNone(manager.recent_listing('buscalibre','Libro',None))

    def test_rare_and_regular(self):
        self.assertEqual(preferred('primera edicion',SOURCES)[0], 'abebooks')
        self.assertEqual(preferred('novela',SOURCES)[0], 'buscalibre')

    async def test_worker_reuses_session_and_separates_logs_and_progress(self):
        with TemporaryDirectory() as tmp:
            script = Path(tmp) / 'fake.py'
            script.write_text("""
from scraper_session import acquire, release
import sys, os
from pathlib import Path
class Browser:
    window_handles = ['tab']
    def __init__(self):
        print('startup')
    def quit(self):
        pass
driver = acquire(Browser)
print(sys.argv[-1])
Path(os.environ['SCRAPER_PROGRESS_FILE']).write_text(sys.argv[-1])
release(driver)
""", encoding='utf-8')
            pool = SessionPool()
            proc = None
            try:
                for value in ('first', 'second'):
                    path = Path(tmp)/value
                    path.touch()
                    log = path.with_suffix('.log')
                    env = {**os.environ,'PYTHONIOENCODING':'utf-8'}
                    proc = pool.take([sys.executable,'-u',str(script)],env,tmp,1)
                    status = await pool.execute(proc,[value],dict(progress_file=str(path),log_file=str(log)),10)
                    self.assertEqual(status,0)
                    self.assertEqual(path.read_text(),value)
                    self.assertEqual(log.read_text().splitlines(),['startup','first'] if value=='first' else ['second'])
                    pool.put(proc,str(script),True)
            finally:
                pool.close()
                if proc:
                    await asyncio.to_thread(proc.wait, timeout=5)

    def test_batch_flush_once_per_title(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{'SCRAPER_PROGRESS_FILE':str(Path(tmp)/'progress.json')}), patch('firestore_catalog.flush_public_index') as flush:
            scan = ScanCheckpoint(['a','b'])
            for i, _ in scan.pending():
                for _ in range(15):
                    self.assertTrue(defer_public_index())
                self.assertEqual(flush.call_count,i-1)
                scan.finish(i)
            self.assertEqual(flush.call_count,2)
            self.assertFalse(defer_public_index())

    async def test_parallel_buscalibre_does_not_allow_a_duplicate_or_third_job(self):
        from fastapi import HTTPException
        with TemporaryDirectory() as tmp, patch.dict(os.environ,{'SCRAPER_BUSCALIBRE_LIMIT':'2'}):
            jobs = CatalogJobs(tmp)
            jobs.start('buscalibre','A',True,request_id='a')
            with self.assertRaises(HTTPException):
                jobs.start('buscalibre','A',True,request_id='a')
            jobs.start('buscalibre','B',True,request_id='b')
            with self.assertRaises(HTTPException):
                jobs.start('buscalibre','C',True,request_id='c')
            for task in jobs.tasks.values():
                task.cancel()
            await asyncio.gather(*jobs.tasks.values(),return_exceptions=True)

    def test_multiple_complete_gandhi_skus_use_single_http_request(self):
        from test_new_catalog_scrapers import GANDHI, gandhi
        other = dict(GANDHI, productId='2',link='https://www.gandhi.com.mx/libro-dos/p')
        with patch.object(gandhi, 'CatalogClient') as cls, patch.object(gandhi, 'acquire_checkpoint_lock',return_value=MagicMock()):
            cls.return_value.get.return_value = [GANDHI,other]
            result = gandhi.search_gandhi_sync('libro')
            self.assertEqual(len(result['results']),2)
            cls.return_value.get.assert_called_once()
