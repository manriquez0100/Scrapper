"""Search-status outbox regression coverage: no real browser or customer."""
import asyncio
from concurrent.futures import Future
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import arepo_requests as jobs
import arepo_followups as followups
from scrappers.meta_inbox import PAGE_ID, DEFAULT_URL, validate_url, SendFailure


class PendingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mock=patch.object(jobs,'DB',Path(self.tmp.name)/'requests.sqlite')
        self.mock.start()
        self.addCleanup(self.mock.stop)
        self.pilot=patch.dict('os.environ',{'AREPO_PILOT':'1'})
        self.pilot.start()
        self.addCleanup(self.pilot.stop)
        self.clock=time.time()
        self.thread=validate_url(DEFAULT_URL)
        self.anchor='mid.customer'
        self.message=dict(role='user',id=self.anchor,content='Busco El libro raro')
        self.profile=dict(name='Persona de prueba',meta=dict(page_id=PAGE_ID,
            thread_id=self.thread,url=DEFAULT_URL,name='Persona de prueba',messages=[self.message],
            last_customer_message_id=self.anchor,fingerprint='f1',latest_message=self.message['content'],
            auto_send_eligible=True,needs_reply=True,status='queued',
            last_customer_observed_at=datetime.fromtimestamp(self.clock-1800,timezone.utc).isoformat()))
        body=jobs.Intake(origin='messenger',event=f'{PAGE_ID}:{self.thread}:{self.anchor}',
            conversation=self.thread,customer=self.profile['name'],title='El libro raro')
        with jobs.transaction() as db:
            row=jobs.register_one(db,body)
            self.request=row['id']
            db.execute("UPDATE customer_requests SET state='searching',received=?,started=? WHERE id=?",
                (self.clock-1800,self.clock-1500,self.request))
            db.execute("INSERT INTO local_quotes(request,criteria,created,state) VALUES(?,?,?,?)",
                (self.request,'{}',self.clock-1800,'partial'))
            followups.setup(db)
        self.key=f'meta:{PAGE_ID}:{self.thread}'
        self.data=dict(clients={self.key:self.profile})
        self.flags=dict(enabled=True,auto_send_enabled=True)
        self.reader=Mock()
        self.reader.thread.is_alive.return_value=True
        self.reader.stop_event.is_set.return_value=False
        async def load():
            return deepcopy(self.data)
        async def save(data):
            self.data=deepcopy(data)
        self.worker=followups.PendingFollowups(self.reader,load,save,asyncio.Lock(),lambda:self.flags)

    def plan(self):
        with jobs.transaction() as db:
            return followups.candidate(db,self.profile,self.clock)

    def saved(self):
        with jobs.transaction(read=True) as db:
            return [dict(r) for r in db.execute('SELECT * FROM search_followups')]

    def count_fences(self):
        with jobs.transaction(read=True) as db:
            return db.execute('SELECT count(*) FROM delivery_fence').fetchone()[0]

    def test_status_requires_exact_current_pending_book(self):
        self.assertEqual(self.plan()['text'],followups.STATUS_TEXT)
        self.assertTrue(followups.live_guard(self.plan(),self.profile['meta']))
        for message in ('Ya pague', 'No gracias', 'Demasiado caro', 'Busco otro libro',
                        'Quiero comprar', 'Es sobre mi pedido'):
            old=self.message['content']
            self.message['content']=message
            self.assertIsNone(self.plan(),message)
            self.message['content']=old
        self.profile['meta']['messages'].append(dict(role='assistant',id='mid.quote',content='Ya le cotizamos'))
        self.assertIsNone(self.plan())
        self.profile['meta']['messages'].pop()
        with jobs.transaction() as db:
            db.execute("UPDATE local_quotes SET state='candidate' WHERE request=?",(self.request,))
        self.assertIsNone(self.plan())

    async def test_disabled_flags_leave_draft_only(self):
        self.flags['auto_send_enabled']=False
        await self.worker.run_once()
        self.assertEqual(self.saved()[0]['state'],'draft')
        self.reader.enqueue_send.assert_not_called()
        self.flags['auto_send_enabled']=True
        with jobs.transaction() as db:
            jobs.stages.set_stage(db,'quote',False)
        await self.worker.run_once()
        self.assertEqual(self.saved()[0]['state'],'draft')
        self.reader.enqueue_send.assert_not_called()

    async def test_public_or_individual_restriction_blocks(self):
        self.flags['excluded_thread_ids']=[self.thread]
        await self.worker.run_once()
        self.reader.enqueue_send.assert_not_called()
        with jobs.transaction() as db:
            db.execute("INSERT INTO ad_comments VALUES(?,?,?,?,?,?)",
                ('123','',self.profile['name'],'Busco El libro raro',0,self.clock))
        self.assertIsNone(self.plan())

    async def test_shared_fence_prevents_delivery(self):
        with jobs.transaction() as db:
            db.execute("INSERT INTO delivery_fence VALUES(?,?,?,?,?,?,NULL)",
                (self.thread,'other','token','quote',0,self.clock+180))
        await self.worker.run_once()
        self.reader.enqueue_send.assert_not_called()
        self.assertEqual(self.saved()[0]['state'],'draft')

    async def test_send_once_with_real_mid_then_quote_can_continue(self):
        def enqueue(url,text,anchor,name,permit,guard):
            future=Future()
            def run():
                try:
                    if not guard(self.profile['meta']) or not permit():
                        raise Exception('verification failed')
                    future.set_result(dict(status='sent',message_id='mid.status'))
                except Exception as exc:
                    future.set_exception(exc)
            threading.Thread(target=run,daemon=True).start()
            return future
        self.reader.enqueue_send.side_effect=enqueue
        await self.worker.run_once()
        row=self.saved()[0]
        self.assertEqual(row['state'],'sent')
        self.assertEqual(row['message'],'mid.status')
        self.assertEqual(self.count_fences(),0)
        self.reader.enqueue_send.assert_called_once()
        await self.worker.run_once()
        self.reader.enqueue_send.assert_called_once()
        updated=self.data['clients'][self.key]
        self.assertEqual(updated['meta']['messages'][-1]['id'],'mid.status')
        with jobs.transaction() as db:
            db.execute("UPDATE customer_requests SET state='published' WHERE id=?",(self.request,))
            self.assertTrue(followups.status_continuation(db,updated))
            route=jobs.stages.route(db,updated)
            self.assertEqual(route['stage'],'quote')
            self.assertFalse(route['manual'])
            self.assertTrue(route['continuation'])

    async def test_unknown_does_not_retry_and_reconciles_exact_history(self):
        def enqueue(url,text,anchor,name,permit,guard):
            future=Future()
            def run():
                try:
                    if not permit(): raise Exception('permission failed')
                    future.set_exception(SendFailure('Indeterminado',uncertain=True))
                except Exception as exc:
                    future.set_exception(exc)
            threading.Thread(target=run,daemon=True).start()
            return future
        self.reader.enqueue_send.side_effect=enqueue
        await self.worker.run_once()
        self.assertEqual(self.saved()[0]['state'],'unknown')
        self.assertEqual(self.count_fences(),1)
        await self.worker.run_once()
        self.reader.enqueue_send.assert_called_once()
        self.profile['meta']['messages'].append(dict(id='mid.status',role='assistant',content=followups.STATUS_TEXT))
        await self.worker.run_once()
        self.assertEqual(self.saved()[0]['state'],'sent')
        self.assertEqual(self.count_fences(),0)

    async def test_live_guard_rejects_changed_conversation(self):
        snapshot=deepcopy(self.profile['meta'])
        snapshot['messages'].append(dict(id='mid.late',role='assistant',content='Su cotización es $400'))
        self.assertFalse(followups.live_guard(self.plan(),snapshot))
        snapshot=deepcopy(self.profile['meta'])
        snapshot['name']='Otra persona'
        self.assertFalse(followups.live_guard(self.plan(),snapshot))

    def test_no_send_after_pending_quote_published(self):
        with jobs.transaction() as db:
            plan=followups.candidate(db,self.profile,self.clock)
            self.assertIsNotNone(followups.claim(db,plan,self.clock))
            db.execute("UPDATE customer_requests SET state='published' WHERE id=?",(self.request,))
            self.assertIsNone(followups.candidate(db,self.profile,self.clock))


if __name__=='__main__':
    unittest.main()
