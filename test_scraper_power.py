import asyncio
import tempfile
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI, HTTPException
from catalog_jobs import CatalogJobs, SOURCES, SELLER_ONLY


class ScraperPower(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.jobs = CatalogJobs(temp.name)
        app = FastAPI()
        app.include_router(self.jobs.router())
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://localhost/scrapers/')
        self.addAsyncCleanup(self.client.aclose)
        self.addAsyncCleanup(self.jobs.shutdown)
        # Real scrapers are never launched. Keep jobs waiting until cancelled.
        self.jobs.slots = asyncio.Semaphore(0)

    async def test_power_is_persistent_and_does_not_start_work(self):
        before = (await self.client.get('jobs?latest=true')).json()
        self.assertEqual(set(before['enabled']),set(SOURCES)|set(SELLER_ONLY))
        self.assertEqual((await self.client.post('sources/bogus/power?enabled=false')).status_code,404)
        await self.client.post('sources/amazon/power?enabled=false')
        self.assertEqual((await self.client.post('amazon?query=solaris')).status_code,409)
        self.assertFalse(CatalogJobs(self.jobs.folder).enabled('amazon'))
        self.assertTrue(self.jobs.enabled('buscalibre'))
        await self.client.post('sources/amazon/power?enabled=true')
        self.assertTrue(CatalogJobs(self.jobs.folder).enabled('amazon'))
        self.assertFalse(self.jobs.tasks)

    async def test_disable_only_selected_jobs_and_keep_progress(self):
        first=self.jobs.start('amazon','uno')
        second=self.jobs.start('gandhi','dos')
        await asyncio.sleep(0)
        response=await self.client.post('sources/amazon/power?enabled=false')
        self.assertEqual(response.status_code,200)
        self.assertEqual(self.jobs.get(first['id'])['status'],'cancelled')
        self.assertEqual(self.jobs.get(second['id'])['status'],'queued')
        self.assertEqual((await self.client.post('jobs/'+first['id']+'/resume')).status_code,409)
        self.assertEqual((await self.client.post('resume-all')).json()['jobs'],[])
        await self.jobs.set_enabled('amazon',True)
        self.assertEqual(self.jobs.resume(first['id'])['id'],first['id'])

    async def test_bulk_and_recovery_skip_disabled_sources(self):
        job=self.jobs.start('buscalibre','uno')
        await self.jobs.set_enabled('buscalibre',False)
        self.jobs.get(job['id']).update(status='interrupted',resume_on_start=True)
        self.jobs.persist()
        with patch.object(self.jobs,'resume') as resume:
            self.jobs.recover(auto_resume=True)
            resume.assert_not_called()
        with patch.object(self.jobs,'start',return_value={}) as start:
            result=self.jobs.dispatch_all('dos')
            self.assertNotIn('buscalibre',result['requested_sources'])
            self.assertEqual(start.call_count,len(SOURCES)+len(SELLER_ONLY)-1)
        for kind in SOURCES:
            await self.jobs.set_enabled(kind,False)
        with self.assertRaises(HTTPException):
            self.jobs.dispatch_all()
