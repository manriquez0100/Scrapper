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
from unittest.mock import AsyncMock, Mock, patch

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
        self.clock=int(time.time())
        self.thread=validate_url(DEFAULT_URL)
        self.anchor='mid.customer'
        self.message=dict(role='user',id=self.anchor,content='Busco El libro raro')
        self.profile=dict(name='Persona de prueba',meta=dict(page_id=PAGE_ID,
            thread_id=self.thread,url=DEFAULT_URL,name='Persona de prueba',messages=[self.message],
            last_customer_message_id=self.anchor,fingerprint='f1',latest_message=self.message['content'],
            auto_send_eligible=True,needs_reply=True,status='queued',
            last_customer_observed_at=datetime.fromtimestamp(self.clock-3700,timezone.utc).isoformat()))
        body=jobs.Intake(origin='messenger',event=f'{PAGE_ID}:{self.thread}:{self.anchor}',
            conversation=self.thread,customer=self.profile['name'],title='El libro raro')
        with jobs.transaction() as db:
            row=jobs.register_one(db,body)
            self.request=row['id']
            db.execute("UPDATE customer_requests SET state='searching',received=?,started=? WHERE id=?",
                (self.clock-3700,self.clock-3500,self.request))
            db.execute("INSERT INTO local_quotes(request,criteria,created,state) VALUES(?,?,?,?)",
                (self.request,'{}',self.clock-3700,'partial'))
            followups.setup(db)
            db.execute("INSERT INTO search_recovery(request,action,due) VALUES(?, 'retry', ?)",
                       (self.request,self.clock+300))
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

    def incremental(self):
        import meta_incremental as queue
        import arepo_dispatch
        self.reader.incremental=True
        self.reader.excluded_ids=set()
        self.reader.profiles.side_effect=lambda:deepcopy(self.data)
        self.enterContext(patch.object(jobs.stages,'transport',lambda:self.flags))
        with jobs.transaction() as db:
            queue.setup(db)
            arepo_dispatch.setup(db)
            self.reader.owner=queue.acquire(db,time.time())
            db.execute('UPDATE meta_reader SET dispatch=1')

    async def test_incremental_disabled_does_not_load_profiles_or_issue_commands(self):
        self.incremental()
        self.worker.load=AsyncMock()
        with patch('arepo_transport.send_text') as send:
            for blocked in ('stopped','restricted','paused','lease','owner','dispatch','auto','disabled'):
                with self.subTest(blocked):
                    self.flags.update(enabled=blocked!='disabled',auto_send_enabled=blocked!='auto')
                    self.reader.stop_event.is_set.return_value=blocked=='stopped'
                    with jobs.transaction() as db:
                        db.execute("""UPDATE meta_reader SET status=?,restriction_active=?,dispatch=?,owner=?,lease=?""",
                            ('paused' if blocked=='paused' else 'waiting',int(blocked=='restricted'),
                             int(blocked!='dispatch'),'another' if blocked=='owner' else self.reader.owner,
                             0 if blocked=='lease' else time.time()+180))
                        self.assertIsNone(followups.next_followup(db,self.reader,time.time()))
                        self.assertFalse(followups.can_visit(db,self.reader,self.thread))
                    await self.worker.run_once()
                    self.assertFalse(followups.on_chat(self.reader,None,self.profile['meta'],Mock()))
            send.assert_not_called()
        self.worker.load.assert_not_awaited()
        self.reader.profiles.assert_not_called()
        self.reader.enqueue_send.assert_not_called()
        self.assertEqual(self.count_fences(),0)

    async def test_incremental_only_one_status_in_shared_turn(self):
        import meta_incremental as queue
        self.incremental()
        self.profile['meta'].update(auto_send_eligible=False,followup_anchor=self.anchor)
        await self.worker.run_once()
        self.assertEqual(self.saved()[0]['state'],'draft')
        self.reader.enqueue_send.assert_not_called()
        with jobs.transaction() as db:
            self.assertEqual(followups.next_followup(db,self.reader,time.time()),self.thread)
            self.assertFalse(followups.can_visit(db,self.reader,self.thread))
            token=queue.begin(db,self.reader.owner,'followup',time.time())
            self.assertTrue(followups.can_visit(db,self.reader,self.thread))
            self.assertIsNone(followups.next_followup(db,self.reader,time.time()))
        def fake_send(driver,reader,snap,text,permit):
            self.assertTrue(permit())
            self.assertFalse(permit())
            return dict(snap,messages=snap['messages']+[dict(role='assistant',content=text,id='mid.status')])
        callback=Mock()
        with patch('arepo_transport.send_text',side_effect=fake_send) as send:
            self.assertTrue(followups.on_chat(self.reader,None,self.profile['meta'],callback))
            self.assertFalse(followups.on_chat(self.reader,None,self.profile['meta'],callback))
            send.assert_called_once()
            callback.assert_called_once()
        self.assertEqual(self.saved()[0]['state'],'sent')
        self.reader.enqueue_send.assert_not_called()
        self.reader.read_conversation.assert_not_called()
        with jobs.transaction() as db:
            state=queue.state(db)
            self.assertEqual(state['turn'],token)
            self.assertEqual(state['batch_count'],1)
            queue.finish(db,self.reader.owner,token,time.time())
            self.assertIsNone(followups.next_followup(db,self.reader,time.time()+1))

    async def test_incremental_ready_quote_displaces_followup(self):
        import meta_incremental as queue
        self.incremental()
        await self.worker.run_once()
        with jobs.transaction() as db:
            self.assertEqual(followups.next_followup(db,self.reader,time.time()),self.thread)
            db.execute("""INSERT INTO customer_requests(id,conversation,origin,state,public_url,published)
                          VALUES('q','321','messenger','notified','https://example.com/libro/42/',?)""",(time.time(),))
            self.assertIsNone(followups.next_followup(db,self.reader,time.time()))
            queue.begin(db,self.reader.owner,'chat',time.time())
        with patch('arepo_transport.send_text') as send:
            self.assertFalse(followups.on_chat(self.reader,None,self.profile['meta'],Mock()))
            send.assert_not_called()
        self.assertEqual(self.count_fences(),0)
        self.reader.profiles.assert_not_called()

    async def test_pre_submit_failure_with_changed_context_retires_only_after_observation(self):
        self.incremental()
        plan=self.plan()
        with jobs.transaction() as db:
            token=followups.claim(db,plan,self.clock-900)
            followups.failure(db,plan['id'],token,False,self.clock-899)
        # An incomplete archive must not invalidate a pending retry.
        self.data['clients'].clear()
        await self.worker.run_once()
        self.assertEqual(self.saved()[0]['state'],'failed')
        self.data['clients'][self.key]=self.profile
        self.profile['meta'].update(status='paid')
        await self.worker.run_once()
        self.assertEqual(self.saved()[0]['state'],'obsolete')
        self.assertEqual(self.saved()[0]['attempts'],1)
        with jobs.transaction(read=True) as db:
            self.assertIsNone(followups.next_followup(db,self.reader,time.time()))
        self.reader.enqueue_send.assert_not_called()

    async def test_expired_reservation_failing_live_check_yields_turn_without_losing_evidence(self):
        import meta_incremental as queue
        self.incremental()
        plan=self.plan()
        with jobs.transaction() as db:
            token=followups.claim(db,plan,self.clock-900)
            self.assertIsNotNone(token)
            db.execute("""INSERT INTO customer_requests(id,conversation,origin,state,received)
                VALUES('second','123','messenger','searching',?)""",(self.clock-3700,))
            db.execute("""INSERT INTO search_followups(id,conversation,anchor,request,text,created)
                VALUES('other','123','mid.next','second',?,?)""",(followups.STATUS_TEXT,self.clock-60))
            self.assertEqual(followups.next_followup(db,self.reader,time.time()),self.thread)
            queue.begin(db,self.reader.owner,'followup',time.time())
        snap=deepcopy(self.profile['meta'])
        snap['messages'].append(dict(role='user',id='mid.paid',content='Ya pagué'))
        with patch('arepo_transport.send_text') as send:
            self.assertFalse(followups.on_chat(self.reader,None,snap,Mock()))
            send.assert_not_called()
        with jobs.transaction(read=True) as db:
            row=db.execute("SELECT * FROM search_followups WHERE id=?",(plan['id'],)).fetchone()
            self.assertEqual((row['state'],row['token'],row['attempts']),('reserved',token,1))
            self.assertGreater(row['retry'],self.clock)
            self.assertEqual(followups._due(db,self.reader,time.time()),'123')
            self.assertEqual(followups._due(db,self.reader,row['retry']+1),'123')
        self.assertEqual(self.count_fences(),1)

    async def test_started_followup_survives_stale_context_and_preserves_fence(self):
        import meta_incremental as queue
        self.incremental()
        plan=self.plan()
        with jobs.transaction() as db:
            token=followups.claim(db,plan,self.clock-900)
            self.assertTrue(followups.start(db,plan,token,self.clock-899))
            queue.begin(db,self.reader.owner,'followup',time.time())
        before=self.saved()
        self.profile['meta'].update(status='closed')
        await self.worker.run_once()
        with patch('arepo_transport.send_text') as send:
            self.assertFalse(followups.on_chat(self.reader,None,self.profile['meta'],Mock()))
            send.assert_not_called()
        self.assertEqual(self.saved(),before)
        self.assertEqual(self.count_fences(),1)

    async def test_existing_receipt_prevents_retry_even_with_stale_failed_flag(self):
        self.incremental()
        plan=self.plan()
        with jobs.transaction() as db:
            followups.put_draft(db,plan,self.clock)
            db.execute("UPDATE search_followups SET state='failed',message='mid.proof',attempts=1")
            self.assertIsNone(followups.next_followup(db,self.reader,time.time()))
            self.assertIsNone(followups.claim(db,plan,time.time()))
        before=self.saved()
        self.profile['meta']['status']='closed'
        await self.worker.run_once()
        self.assertEqual(self.saved(),before)
        self.assertEqual(self.count_fences(),0)

    async def test_incremental_turn_must_survive_until_permit(self):
        import meta_incremental as queue
        self.incremental()
        with jobs.transaction() as db:
            queue.begin(db,self.reader.owner,'chat',time.time())
        def change_turn(driver,reader,snap,text,permit):
            with jobs.transaction() as db:
                db.execute("UPDATE meta_reader SET turn='another'")
            self.assertFalse(permit())
            raise ValueError('se cambió el turno')
        with patch('arepo_transport.send_text',side_effect=change_turn):
            with self.assertRaises(ValueError):
                followups.on_chat(self.reader,None,self.profile['meta'],Mock())
        self.assertEqual(self.saved()[0]['state'],'failed')
        self.assertEqual(self.count_fences(),0)
        self.reader.enqueue_send.assert_not_called()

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

    def test_hour_threshold_and_no_followup_without_work(self):
        with jobs.transaction() as db:
            self.assertIsNone(followups.candidate(db,self.profile,self.clock-101))
            self.assertIsNotNone(followups.candidate(db,self.profile,self.clock-100))
            self.assertIsNone(followups.candidate(db,self.profile,self.clock+12*3600))
            for state in ('no_match','technical_error','partial'):
                db.execute('UPDATE local_quotes SET state=?',(state,))
                self.assertIsNotNone(followups.candidate(db,self.profile,self.clock))
                db.execute("UPDATE search_recovery SET action='review'")
                self.assertIsNone(followups.candidate(db,self.profile,self.clock))
                db.execute("UPDATE search_recovery SET action='retry'")
            db.execute('DELETE FROM search_recovery')
            self.assertIsNone(followups.candidate(db,self.profile,self.clock))
            db.execute("UPDATE local_quotes SET state='running'")
            self.assertIsNone(followups.candidate(db,self.profile,self.clock))
            db.execute("INSERT INTO quote_leases VALUES(?, 'worker','token',?,?)",
                       (self.request,self.clock,self.clock+120))
            self.assertIsNotNone(followups.candidate(db,self.profile,self.clock))

    def test_manual_sale_or_prior_notice_stops_automatic_status(self):
        import arepo_flow
        with jobs.transaction() as db:
            arepo_flow.setup(db)
            db.execute("INSERT INTO flow_outcome VALUES(?, 'sale', '', ?)",(self.request,self.clock))
            self.assertIsNone(followups.candidate(db,self.profile,self.clock))
            db.execute('DELETE FROM flow_outcome')
            db.execute("INSERT INTO flow_notice VALUES(?, ?, 'uncertain')",
                       (f'{PAGE_ID}:{self.thread}:{self.anchor}',self.clock))
            self.assertIsNone(followups.candidate(db,self.profile,self.clock))

    async def test_many_books_grouped_one_draft_and_real_quote_takes_priority(self):
        body=jobs.Intake(origin='messenger',event=f'{PAGE_ID}:{self.thread}:{self.anchor}',
                         conversation=self.thread,customer=self.profile['name'],title='Segundo libro')
        with jobs.transaction() as db:
            second=jobs.register_one(db,body)['id']
            db.execute("UPDATE customer_requests SET state='searching',received=?,started=? WHERE id=?",
                       (self.clock-3700,self.clock-3400,second))
            db.execute("INSERT INTO local_quotes(request,criteria,created,state) VALUES(?,?,?,?)",
                       (second,'{}',self.clock-3500,'queued'))
        self.flags['enabled']=False
        await self.worker.run_once()
        self.assertEqual(len(self.saved()),1)
        self.assertEqual(self.saved()[0]['text'],followups.STATUS_TEXT_MULTIPLE)
        with jobs.transaction() as db:
            db.execute("UPDATE customer_requests SET state='published' WHERE id=?",(second,))
        self.flags['enabled']=True
        await self.worker.run_once()
        self.reader.enqueue_send.assert_not_called()
        self.assertEqual(self.saved()[0]['state'],'obsolete')

    async def test_context_rechecked_before_enter(self):
        def enqueue(url,text,anchor,name,permit,guard):
            future=Future()
            def run():
                try:
                    with jobs.transaction() as db:
                        db.execute("UPDATE search_recovery SET action='review',due=NULL")
                    if permit():
                        future.set_result(dict(status='sent',message_id='mid.wrong'))
                    else:
                        future.set_exception(SendFailure('No se envió',uncertain=False))
                except Exception as exc:
                    future.set_exception(exc)
            threading.Thread(target=run,daemon=True).start()
            return future
        self.reader.enqueue_send.side_effect=enqueue
        await self.worker.run_once()
        self.assertEqual(self.saved()[0]['state'],'failed')
        self.assertEqual(self.count_fences(),0)
        self.assertIsNone(self.saved()[0]['message'])

    def prepare_public(self):
        self.data['clients'].clear()
        cid='987654'
        body=jobs.Intake(origin='messenger',event=f'{PAGE_ID}:fb-{cid}:{cid}',
                         conversation='fb-'+cid,customer='Persona pública',title='El libro raro')
        with jobs.transaction() as db:
            key=jobs.register_one(db,body)['id']
            db.execute("UPDATE customer_requests SET state='searching',received=?,started=? WHERE id=?",
                       (self.clock-3700,self.clock-3400,key))
            db.execute("INSERT INTO local_quotes(request,criteria,created,state) VALUES(?,?,?,?)",
                       (key,'{}',self.clock-3500,'queued'))
            db.execute("INSERT INTO ad_comments VALUES(?,?,?,?,?,?)",
                       (cid,'',body.customer,'Busco El libro raro',0,self.clock-3700))
        return cid

    async def public_turn(self):
        import meta_incremental as queue
        self.incremental()
        cid=self.prepare_public()
        await self.worker.run_once()
        with jobs.transaction() as db:
            self.assertIsNone(followups.next_followup(db,self.reader,time.time()))
            db.execute('INSERT INTO comment_routes VALUES(?,?,0)',(cid,
                'https://www.facebook.com/permalink.php?story_fbid=112&id=100064161546206&comment_id='+cid))
            self.assertEqual(followups.next_followup(db,self.reader,time.time()),'fb-'+cid)
            queue.begin(db,self.reader.owner,'followup',time.time())
        return cid

    async def test_public_incremental_verified_text_once(self):
        cid=await self.public_turn()
        def reply(driver,reader,parent,name,text,permit):
            self.assertEqual((parent,name),(cid,'Persona pública'))
            self.assertTrue(permit())
            self.assertFalse(permit())
            return [('1234567',cid,'Los libros de la buena memoria',text,1)]
        with patch('arepo_evidence.read_direct'),patch('arepo_transport.send_public',side_effect=reply) as send:
            self.assertTrue(followups.on_comment(self.reader,None,'fb-'+cid))
            self.assertFalse(followups.on_comment(self.reader,None,'fb-'+cid))
            send.assert_called_once()
        self.assertEqual(self.saved()[0]['message'],'1234567')
        self.assertEqual(self.count_fences(),0)
        self.reader.enqueue_send.assert_not_called()

    async def test_public_payment_during_read_vetoes_status(self):
        cid=await self.public_turn()
        def read(*_):
            with jobs.transaction() as db:
                db.execute("INSERT INTO ad_comments VALUES(?,?,?,?,?,?)",
                           ('987655',cid,'Persona pública','Ya lo compré',0,self.clock))
        with patch('arepo_evidence.read_direct',side_effect=read),patch('arepo_transport.send_public') as send:
            self.assertFalse(followups.on_comment(self.reader,None,'fb-'+cid))
            send.assert_not_called()

    async def test_public_uncertain_status_stays_reserved_until_exact_proof(self):
        cid=await self.public_turn()
        def lost(driver,reader,parent,name,text,permit):
            self.assertTrue(permit())
            raise TimeoutError()
        with patch('arepo_evidence.read_direct'),patch('arepo_transport.send_public',side_effect=lost) as send:
            with self.assertRaises(TimeoutError):
                followups.on_comment(self.reader,None,'fb-'+cid)
            self.assertFalse(followups.on_comment(self.reader,None,'fb-'+cid))
            send.assert_called_once()
        self.assertEqual(self.saved()[0]['state'],'unknown')
        self.assertEqual(self.count_fences(),1)
        with jobs.transaction() as db:
            db.execute("INSERT INTO ad_comments VALUES(?,?,?,?,?,?)",
                       ('987655',cid,'Los libros de la buena memoria','Hola',1,self.clock))
            self.assertFalse(followups.reconcile_public_status(db,cid))
            db.execute("INSERT INTO ad_comments VALUES(?,?,?,?,?,?)",
                       ('987656',cid,'Los libros de la buena memoria',followups.STATUS_TEXT,1,self.clock))
            self.assertTrue(followups.reconcile_public_status(db,cid))
        self.assertEqual(self.count_fences(),0)
        self.assertEqual(self.saved()[0]['message'],'987656')

    async def test_public_comment_is_a_single_manual_draft_until_context_changes(self):
        cid=self.prepare_public()
        await self.worker.run_once()
        await self.worker.run_once()
        self.reader.enqueue_send.assert_not_called()
        self.assertEqual(len(self.saved()),1)
        draft=self.saved()[0]
        self.assertEqual(draft['state'],'draft')
        self.assertEqual(draft['anchor'],cid)
        self.assertEqual(draft['conversation'],'fb-'+cid)
        self.assertIn('Facebook',draft['error'])
        with jobs.transaction() as db:
            self.assertIsNone(followups.claim(db,draft,self.clock))
            db.execute("INSERT INTO ad_comments VALUES(?,?,?,?,?,?)",
                       ('987655',cid,'Persona pública','Ya lo compré',0,self.clock))
        await self.worker.run_once()
        self.assertEqual(self.saved()[0]['state'],'obsolete')

    def test_welcome_must_be_real_and_current(self):
        chat=self.profile['meta']
        chat['needs_reply']=False
        ack=dict(role='assistant', id='mid.welcome',content='¡Hola! Comenzaremos a buscar su libro.')
        chat['messages'].append(ack)
        plan=self.plan()
        self.assertIsNotNone(plan)
        self.assertTrue(followups.live_guard(plan,chat))
        for text in ['Comenzaremos a buscar su libro, precio $500', 'Ya no buscaremos su libro',
                     'Gracias por su pago', 'Le conseguí este ejemplar', followups.STATUS_TEXT]:
            ack['content']=text
            self.assertFalse(followups.live_guard(plan,chat))
            self.assertIsNone(self.plan(),text)

    async def test_confirmed_welcome_then_one_status_then_quote(self):
        chat=self.profile['meta']
        chat['messages'].append(dict(role='assistant', id='mid.welcome',content='Comenzaremos a buscar su libro.'))
        chat['needs_reply']=False
        self.profile['outbound']={'w':dict(kind='welcome',status='sent',customer_message_id=self.anchor,
                                         message_id='mid.welcome')}
        await self.send_and_continue()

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
        await self.send_and_continue()

    async def send_and_continue(self):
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
            self.assertTrue(followups.confirm(db,row['id'],row['message']))
            self.assertFalse(followups.confirm(db,row['id'],'mid.unrelated'))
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
        later=deepcopy(self.profile)
        later['meta']['messages'].extend([
            dict(id='mid.new',role='user',content='Busco otro libro'),
            dict(id='mid.unrelated',role='assistant',content=followups.STATUS_TEXT)])
        with jobs.transaction() as db:
            followups.reconcile(db,later)
        self.assertEqual(self.saved()[0]['state'],'unknown')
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
