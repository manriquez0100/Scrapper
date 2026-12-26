import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, AsyncMock
from contextlib import redirect_stdout
import io
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from catalog_jobs import CatalogJobs
from scraper_checkpoint import ScanCheckpoint, progress_view, acquire_checkpoint_lock, pending_book_urls


class CheckpointTests(unittest.TestCase):
    def test_power_loss_checkpoint_keeps_books_and_original_result_order(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'checkpoint.json'
            with patch.dict('os.environ',{'SCRAPER_PROGRESS_FILE':str(path)}):
                first=ScanCheckpoint(['consulta']); iterator=first.pending();next(iterator)
                urls=['https://example.test/book1','https://example.test/book2']
                self.assertEqual(pending_book_urls(urls),urls)
                first.record_book(1,{'url':urls[0],'title':'Uno'})
                iterator.close()
                resumed=ScanCheckpoint(['otra consulta']);iterator=resumed.pending();next(iterator)
                self.assertEqual(pending_book_urls(['https://example.test/otro']),[urls[1]])
                resumed.record_book(1,{'url':urls[1],'title':'Dos'})
                resumed.finish(1,saved=1)
                self.assertEqual(resumed.state['saved'],2)
                iterator.close()

    def test_windows_server_uses_selector_loop(self):
        import asyncio
        from server_runtime import event_loop
        with patch('server_runtime.sys.platform', 'win32'):
            loop=event_loop()
            try: self.assertIsInstance(loop,asyncio.SelectorEventLoop)
            finally: loop.close()

    def test_each_cli_records_successful_empty_scan_without_using_a_browser(self):
        from scrappers import poblar, scrapperMercadoLibre, scrapperAmazon, scrapperAbeBooks, scrapperTobeiraDeOza, scrapperGandhi, scrapperLibreroEnAndanzas, scrapperValhalla
        cases = [(poblar,'search_buscalibre',['--dry-run']),
                 (scrapperMercadoLibre,'search_mercadolibre',[]),
                 (scrapperAmazon,'search_amazon',[]),
                 (scrapperAbeBooks,'search_abebooks',['--dry-run']),
                 (scrapperTobeiraDeOza,'search_tobeiradeoza',['--dry-run']),
                 (scrapperGandhi,'search_gandhi',['--dry-run']),
                 (scrapperLibreroEnAndanzas,'search_libreroenandanzas',['--dry-run']),
                 (scrapperValhalla,'search_valhalla',['--dry-run'])]
        for module, function, extra in cases:
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as directory:
                path=Path(directory)/'progress.json'
                checkpoint=ScanCheckpoint(['Consulta original'], path); checkpoint.write()
                search=AsyncMock(return_value={'results':[]})
                with patch.dict('os.environ', {'SCRAPER_PROGRESS_FILE':str(path)}), patch('sys.argv', ['scraper','Consulta distinta',*extra]), patch.object(module,function,search), redirect_stdout(io.StringIO()):
                    if module in (scrapperAbeBooks, scrapperTobeiraDeOza):
                        with patch.object(module,'exchange_rate',return_value={'rate':'20','date':'2026-11-27','source':'prueba'}):
                            with self.assertRaises(SystemExit): module.main()
                    elif module in (poblar, scrapperGandhi, scrapperLibreroEnAndanzas, scrapperValhalla):
                        module.main()
                    else:
                        with self.assertRaises(SystemExit): module.main()
                resumed=ScanCheckpoint([],path)
                self.assertEqual(resumed.state['queries'], ['Consulta original'])
                self.assertEqual(progress_view(resumed.state)['percent'],100)
                self.assertEqual(search.await_args.kwargs['max_results'],15)

    def test_resume_keeps_original_queries_and_retries_failed_and_interrupted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'scan.json'
            first = ScanCheckpoint(['uno','dos','tres'], path)
            items = first.pending()
            self.assertEqual(next(items), (1,'uno'))
            first.finish(1, saved=2)
            self.assertEqual(next(items), (2,'dos'))
            first.finish(2, error='No cargó')
            self.assertEqual(next(items), (3,'tres'))
            resumed = ScanCheckpoint(['otra lista'], path)
            self.assertEqual(list(resumed.pending()), [(2,'dos'),(3,'tres')])
            progress = progress_view(resumed.state)
            self.assertEqual(progress['percent'], 33.3)
            self.assertEqual(progress['pending'], 2)
            self.assertEqual(progress['failed'], 1)
            resumed.finish(2)
            resumed.finish(3)
            self.assertEqual(progress_view(resumed.state)['percent'], 100)


QUERY_SOURCES = {'buscalibre','mercadolibre','amazon','abebooks','tobeiradeoza','gandhi',
                 'libreroenandanzas','valhalla','patricksrarebooks','porrua','barnesandnoble'}

class JobTests(unittest.IsolatedAsyncioTestCase):
    def test_swagger_lists_individual_scrapers(self):
        app=FastAPI();app.include_router(self.manager.router())
        paths=app.openapi()['paths']
        for name in ('buscalibre','poblar','mercadolibre','amazon','abebooks','tobeiradeoza','gandhi','libreroenandanzas','valhalla','all'):
            self.assertIn('post',paths['/scrapers/'+name])
        self.assertNotIn('/scrapers/{kind}',paths)

    async def test_all_keeps_active_source_and_starts_other_sources(self):
        with patch('catalog_jobs.subprocess.Popen',self.worker([])):
            first=self.manager.start('buscalibre','prueba')
            response=self.manager.dispatch_all('prueba')
            self.assertEqual(len(response['jobs']),len(QUERY_SOURCES))
            self.assertEqual(response['errors'],[])
            self.assertEqual(response['jobs'][0]['id'],first['id'])
            await asyncio.gather(*list(self.manager.tasks.values()))

    async def test_all_isolates_source_errors_and_reports_query_conflicts(self):
        original=self.manager.start
        def start(kind,*args):
            if kind=='amazon':raise HTTPException(409,'Perfil en uso')
            return original(kind,*args)
        with patch('catalog_jobs.subprocess.Popen',self.worker([])),patch.object(self.manager,'start',side_effect=start):
            original('buscalibre','otra consulta')
            response=self.manager.dispatch_all('prueba')
            self.assertEqual(response['status'],'partial')
            self.assertEqual({e['kind'] for e in response['errors']},{'amazon','buscalibre'})
            self.assertEqual({j['kind'] for j in response['jobs']},QUERY_SOURCES-{'amazon'})
            await asyncio.gather(*list(self.manager.tasks.values()))

    async def test_failed_job_explains_firestore_quota(self):
        view=self.manager.start('abebooks');await self.manager.cancel(view['id'])
        job=self.manager.get(view['id']);job.update(status='failed',error='Quedan consultas pendientes')
        Path(job['log_file']).write_text('ResourceExhausted: 429 Quota exceeded.',encoding='utf-8')
        self.assertIn('429',self.manager.view(job)['error'])

    async def test_execute_preserves_count_until_explicit_restart(self):
        with patch('catalog_jobs.subprocess.Popen',self.worker([])):
            first=self.manager.start('buscalibre');await self.manager.tasks[first['id']]
            same=self.manager.start('buscalibre')
            self.assertEqual(first['id'],same['id'])
            self.assertEqual(same['progress']['percent'],100)
            fresh=self.manager.start('buscalibre',restart=True)
            self.assertNotEqual(fresh['id'],first['id'])
            await self.manager.cancel(fresh['id'])

    async def test_service_restart_recovers_interrupted_work_automatically(self):
        first=self.manager.start('abebooks');await self.manager.cancel(first['id'])
        self.manager.jobs[first['id']].update(status='interrupted',resume_on_start=True)
        self.manager.persist();self.manager=CatalogJobs(self.directory.name)
        with patch('catalog_jobs.subprocess.Popen',self.worker([])):
            self.manager.recover(auto_resume=True)
            await self.manager.tasks[first['id']]
        self.assertEqual(self.manager.get(first['id'])['status'],'completed')

    async def test_customer_job_waits_for_queue_to_check_cancellation_on_restart(self):
        first=self.manager.start('gandhi', 'Libro solicitado');await self.manager.cancel(first['id'])
        self.manager.jobs[first['id']].update(status='interrupted',resume_on_start=True,deep_request_id='request-fixture')
        self.manager.persist();self.manager=CatalogJobs(self.directory.name)
        with patch('catalog_jobs.subprocess.Popen') as launch:
            self.manager.recover(auto_resume=True)
            self.assertNotIn(first['id'],self.manager.tasks)
            launch.assert_not_called()
        self.assertEqual(self.manager.get(first['id'])['status'],'interrupted')

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.manager = CatalogJobs(self.directory.name)
        queries = patch('catalog_jobs.DEFAULT_QUERIES', ['uno','dos','tres'])
        queries.start(); self.addCleanup(queries.stop)

    async def asyncTearDown(self):
        await self.manager.shutdown()

    def worker(self, visited, fail=()):
        class Process:
            pid = 1234
            def __init__(self, command, *, env, **kwargs):
                self.checkpoint = ScanCheckpoint([], Path(env['SCRAPER_PROGRESS_FILE']))
            def wait(self, timeout=None):
                for index, query in self.checkpoint.pending():
                    visited.append(query)
                    self.checkpoint.finish(index, error='Fallo de prueba' if index in fail else None, saved=0 if index in fail else 1)
                return 0
            def poll(self): return 0
        return Process

    async def test_no_progress_timeout_stops_only_the_stuck_process_and_preserves_checkpoint(self):
        import subprocess
        import time
        target=Path(self.directory.name)/'stuck.progress.json'
        target.write_text('{"pending":true}',encoding='utf-8')
        class Stuck:
            stopped=False
            def wait(self,timeout=None):
                if self.stopped:return -9
                time.sleep(timeout)
                raise subprocess.TimeoutExpired('fixture',timeout)
        process=Stuck();self.manager.idle_timeout=.01
        with patch.object(self.manager,'terminate',side_effect=lambda p:setattr(p,'stopped',True)):
            with self.assertRaisesRegex(RuntimeError,'sin actualizar'):
                await self.manager.wait_process(process,{'progress_file':str(target)})
        self.assertTrue(process.stopped)
        self.assertEqual(target.read_text(encoding='utf-8'),'{"pending":true}')

    async def test_real_progress_and_resume_survive_new_manager(self):
        first_queries = []
        with patch('catalog_jobs.subprocess.Popen', self.worker(first_queries, fail=(2,))):
            view = self.manager.start('buscalibre')
            await self.manager.tasks[view['id']]
        job = self.manager.get(view['id'])
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(self.manager.view(job)['progress']['percent'], 66.7)
        self.manager = CatalogJobs(self.directory.name)
        resumed_queries = []
        with patch('catalog_jobs.subprocess.Popen', self.worker(resumed_queries)):
            self.manager.resume(view['id'])
            await self.manager.tasks[view['id']]
        self.assertEqual(resumed_queries, ['dos'])
        result = self.manager.view(self.manager.get(view['id']))
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['progress']['percent'], 100)
        self.assertEqual(result['progress']['saved'], 3)
        self.assertFalse(result['resumable'])

    async def test_pause_before_launch_does_not_invent_progress_and_is_resumable(self):
        view = self.manager.start('amazon', 'Una búsqueda')
        paused = await self.manager.cancel(view['id'])
        self.assertEqual(paused['status'], 'cancelled')
        self.assertEqual(paused['progress']['percent'], 0)
        self.assertTrue(paused['resumable'])
        with patch('catalog_jobs.subprocess.Popen', self.worker([])):
            self.manager.resume(view['id'])
            await self.manager.tasks[view['id']]
        self.assertEqual(self.manager.view(self.manager.get(view['id']))['progress']['total'], 1)

    async def test_duplicate_source_is_rejected(self):
        first = self.manager.start('mercadolibre')
        with self.assertRaises(HTTPException) as error:
            self.manager.start('mercadolibre')
        self.assertEqual(error.exception.status_code, 409)
        await self.manager.cancel(first['id'])

    async def test_recovery_marks_old_active_job_interrupted_without_restarting(self):
        view = self.manager.start('abebooks')
        await self.manager.cancel(view['id'])
        job = self.manager.get(view['id'])
        job['status'] = 'running'; self.manager.persist()
        self.manager = CatalogJobs(self.directory.name)
        self.manager.recover()
        recovered = self.manager.view(self.manager.get(view['id']))
        self.assertEqual(recovered['status'], 'interrupted')
        self.assertTrue(recovered['resumable'])
        self.assertEqual(self.manager.tasks, {})

    async def test_old_worker_lock_prevents_duplicate_resume(self):
        view = self.manager.start('amazon')
        await self.manager.cancel(view['id'])
        handle = acquire_checkpoint_lock(self.manager.get(view['id'])['progress_file'])
        try:
            with self.assertRaises(HTTPException) as error:
                self.manager.resume(view['id'])
            self.assertEqual(error.exception.status_code, 409)
        finally:
            handle.close()

    async def test_latest_poll_reads_only_current_checkpoints_and_active_jobs(self):
        app=FastAPI(); app.include_router(self.manager.router())
        for identifier,status in [('first','completed'),('active','running'),('last','completed')]:
            self.manager.jobs[identifier]={'id':identifier,'kind':'amazon','status':status}
        with patch.object(self.manager,'view',side_effect=lambda job:job) as view, TestClient(app) as client:
            jobs=client.get('/scrapers/jobs?latest=true').json()['jobs']
            self.assertEqual([j['id'] for j in jobs],['last','active'])
            self.assertEqual(view.call_count,2)
            self.assertEqual(len(client.get('/scrapers/jobs').json()['jobs']),3)
        self.manager.jobs.clear()

    async def test_api_lists_all_query_sources_with_progress(self):
        app=FastAPI(); app.include_router(self.manager.router())
        visited=[]
        with patch('catalog_jobs.subprocess.Popen', self.worker(visited)), TestClient(app) as client:
            response=client.post('/scrapers/all?query=Libro%20de%20prueba')
            self.assertEqual(response.status_code,202)
            self.assertEqual({j['kind'] for j in response.json()['jobs']}, QUERY_SOURCES)
            for _ in range(30):
                jobs=client.get('/scrapers/jobs').json()['jobs']
                if all(j['status']=='completed' for j in jobs): break
            self.assertTrue(all(j['progress']['percent']==100 for j in jobs))
            self.assertEqual(visited, ['Libro de prueba']*len(QUERY_SOURCES))
            detail=client.get('/scrapers/jobs/'+jobs[0]['id']).json()
            self.assertEqual(detail['progress']['completed'],1)


if __name__ == '__main__':
    unittest.main()
