"""A temporary database and fake providers only. No inbox, network, or real notifications."""
import asyncio
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import arepo_flow
import arepo_leases as leases
import arepo_requests as jobs
import arepo_search_recovery as recovery
from sales_router import SalesRouter
from scrappers.meta_inbox import PAGE_ID


class SearchRecovery(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(jobs,'DB',Path(folder.name)/'local.sqlite'))
        self.enterContext(patch.object(jobs.stages,'transport',None))
        self.enterContext(patch.object(leases,'catalog',None))
        self.now = int(time.time())
        self.customer = 'Cuenta de prueba'
        self.title = 'El libro raro'
        self.profile = dict(meta=dict(page_id=PAGE_ID,thread_id='123',name=self.customer,
            imported_at=datetime.fromtimestamp(self.now,timezone.utc).isoformat(),
            messages=[dict(id='mid.original',role='user',content=self.title)]))
        self.profiles = dict(clients={f'meta:{PAGE_ID}:123':self.profile})

    def insert(self, state='partial', age=1100, comment=False):
        ref = 'fb-321' if comment else '123'
        mid = '321' if comment else 'mid.original'
        body = jobs.Intake(origin='messenger',event=f'{PAGE_ID}:{ref}:{mid}',conversation=ref,
                           title=self.title,customer=self.customer)
        with jobs.transaction() as db:
            row = jobs.register_one(db,body)
            key = row['id']
            stamp = self.now - age
            db.execute("UPDATE customer_requests SET state='searching',received=?,started=? WHERE id=?",
                       (stamp,stamp,key))
            db.execute("""INSERT INTO local_quotes(request,criteria,created,checked,state)
                        VALUES(?,?,?,?,?)""",(key,json.dumps(leases.criteria(row)),stamp,stamp,state))
            db.execute("INSERT INTO quote_notices VALUES(?,'sent',?,0)",(key,stamp))
            if comment:
                db.execute("INSERT INTO ad_comments VALUES('321','',?,?,0,?)",(self.customer,self.title,stamp))
        return key

    def cycle(self, now=None):
        now = self.now if now is None else now
        with jobs.transaction() as db:
            leases.sweep(db,now,self.profiles)
            return leases.reserve(db,'tester',now)

    def plan(self):
        with jobs.transaction(read=True) as db:
            return dict(db.execute("SELECT * FROM search_recovery").fetchone())

    def test_backfill_and_atomic_claim_after_restart(self):
        key = self.insert('no_match',60)
        with jobs.transaction() as db:
            db.execute('DROP TABLE search_recovery')
        self.assertIsNone(self.cycle())
        plan = self.plan()
        self.assertEqual(plan['action'],'retry')
        self.assertIsNone(self.cycle(plan['due']-1))
        with ThreadPoolExecutor(3) as pool:
            jobs_taken = [job for job in pool.map(self.cycle,[plan['due']]*3) if job]
        self.assertEqual([job['request'] for job in jobs_taken],[key])
        self.assertEqual(self.plan()['attempts'],1)
        with jobs.transaction() as db:
            db.execute('UPDATE quote_leases SET expires=0')
        job = self.cycle(plan['due']+1)
        self.assertEqual(job['request'],key)
        self.assertEqual(self.plan()['attempts'],1)
        with jobs.transaction() as db:
            self.assertFalse(leases.finish(db,jobs_taken[0],dict(books=[{}]),plan['due']+2))

    def test_only_failed_sources_retried_and_prior_results_preserved(self):
        key = self.insert()
        old = json.dumps([dict(title='Libro distinto',url='https://example.invalid/otra')])
        with jobs.transaction() as db:
            db.executemany("INSERT INTO source_progress VALUES(?,?,?,?,?,?)",[
                (key,'catalog','empty','[]','',self.now-1100),
                (key,'amazon','empty','[]','',self.now-1100),
                (key,'gandhi','technical_error','[]','timeout',self.now-1100),
                (key,'porrua','partial',old,'timeout',self.now-1100)])
        job = self.cycle()
        searchers = {name:AsyncMock(return_value={'results':[]})
                     for name in ('amazon','gandhi','porrua','mercadolibre')}
        catalog = Mock(return_value=[])
        router = SalesRouter(Mock(),searchers,Mock(),Mock(),AsyncMock(return_value={'ganancia_envio':200}),
                             str,fast_quotes=True,catalog_lookup=catalog,source_enabled=lambda p:p!='mercadolibre')
        with patch.object(jobs,'local_router',router):
            result = asyncio.run(leases.execute(job))
        catalog.assert_called_once()
        searchers['amazon'].assert_not_called()
        searchers['mercadolibre'].assert_not_called()
        searchers['porrua'].assert_awaited_once()
        searchers['gandhi'].assert_awaited_once()
        with jobs.transaction() as db:
            leases.finish(db,job,result,self.now+1)
            self.assertEqual(db.execute("SELECT books FROM search_evidence WHERE provider='porrua'").fetchone()[0],old)
        self.assertIsNone(self.cycle(self.now+200))

    def test_candidate_has_one_internal_reminder_and_no_scraper(self):
        self.insert('candidate',4000)
        self.assertIsNone(self.cycle())
        self.assertEqual(self.plan()['action'],'verify')
        with jobs.transaction() as db:
            db.execute('UPDATE quote_notices SET created=1')
        with patch('arepo_email_trigger.configured',return_value=True), patch(
                'arepo_email_trigger.send_trigger',return_value=True) as send:
            leases.notify()
            self.cycle()
            leases.notify()
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0]['quotes'][0]['status'],'candidate')
        self.assertIsNone(self.cycle(self.now+7*3600))
        self.assertEqual(self.plan()['action'],'review')

    def test_new_candidate_replaces_partial_notice_without_blind_retries(self):
        self.insert()
        job = self.cycle()
        with jobs.transaction() as db:
            self.assertTrue(leases.finish(db,job,dict(books=[dict(title=self.title)]),self.now+1))
            self.assertEqual(db.execute('SELECT state FROM quote_notices').fetchone()[0],'pending')
            db.execute("UPDATE quote_notices SET state='uncertain'")
        self.assertIsNone(self.cycle(self.now+4000))
        self.assertEqual(self.plan()['action'],'review')
        with jobs.transaction(read=True) as db:
            self.assertEqual(db.execute('SELECT state FROM quote_notices').fetchone()[0],'uncertain')

    def test_stage_and_recorded_sale_block_automatic_work(self):
        key = self.insert('technical_error')
        with jobs.transaction() as db:
            jobs.stages.set_stage(db,'quote',False)
        self.assertIsNone(self.cycle())
        self.assertEqual(self.plan()['attempts'],0)
        with jobs.transaction() as db:
            jobs.stages.set_stage(db,'quote',True)
            arepo_flow.setup(db)
            db.execute("INSERT INTO flow_outcome VALUES(?,?,'',?)",(key,'paid',self.now))
        self.assertIsNone(self.cycle())
        self.assertEqual(self.plan()['action'],'review')

    def test_changed_context_does_not_restart_search(self):
        self.insert()
        self.profile['meta']['messages'].append(dict(role='user',id='mid.2',content='Ya pagué'))
        self.assertIsNone(self.cycle())
        self.assertEqual(self.plan()['action'],'review')

    def test_waiting_retry_rechecks_after_restart_and_cannot_reopen_paid_conversation(self):
        self.insert()
        with jobs.transaction() as db:
            leases.sweep(db,self.now,self.profiles)
            self.assertEqual(db.execute('SELECT state FROM local_quotes').fetchone()[0],'queued')
        later = self.now + recovery.QUEUE_FRESHNESS + 1
        with jobs.transaction() as db:
            self.assertTrue(recovery.needs_profiles(db,later))
            self.assertIsNone(leases.reserve(db,'another worker',later))
        self.profile['meta']['status'] = 'paid'
        self.assertIsNone(self.cycle(later))
        self.assertEqual(self.plan()['action'],'review')

    def test_public_comment_validated_before_retry(self):
        self.insert(comment=True)
        with jobs.transaction() as db:
            db.execute("INSERT INTO ad_comments VALUES('555','321',?,'Ya no me interesa',0,?)",
                       (self.customer,self.now))
        self.assertIsNone(self.cycle())
        self.assertEqual(self.plan()['action'],'review')

    def test_valid_public_search_can_progress_without_private_conversation(self):
        key = self.insert(comment=True)
        self.assertEqual(self.cycle()['request'],key)

    def test_old_context_requires_review(self):
        self.insert(age=4*recovery.DAY)
        self.assertIsNone(self.cycle())
        self.assertEqual(self.plan()['action'],'review')

    def test_attempts_capped_and_no_match_does_not_loop(self):
        self.insert('no_match')
        now = self.now
        for n in range(len(recovery.RETRIES)):
            self.profile['meta']['imported_at'] = datetime.fromtimestamp(now,timezone.utc).isoformat()
            job = self.cycle(now)
            self.assertEqual(job['recovery_attempt'],n+1)
            with jobs.transaction() as db:
                leases.finish(db,job,dict(books=[],sources={'catalog':{'count':0}}),now+1)
            now = self.plan()['due'] or now+1
        self.assertEqual(self.plan()['action'],'review')
        self.assertIsNone(self.cycle(now+recovery.DAY))
