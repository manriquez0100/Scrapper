"""Offline acceptance tests for the Meta queue. No main, browser, SMTP or real inbox."""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import arepo_leases
import arepo_requests as jobs
import meta_incremental as queue
import meta_intake
import meta_turns as turns
from scrappers.meta_inbox import DEFAULT_URL, PAGE_ID, MetaInboxReader


def metadata(cid, **changes):
    row = dict(id=str(cid), name=f'Lector {cid}', activity='10:00', unread=False,
               mid=f'mid.{cid}', preview='Vista previa de prueba')
    row.update(changes)
    return row


def entry(mid='mid.1', role='user', content='Busco El libro raro'):
    return dict(id=mid, role=role, content=content)


def snapshot(cid, *messages):
    return dict(page_id=PAGE_ID, thread_id=str(cid), name=f'Lector {cid}',
                url=DEFAULT_URL.replace('100017556138096',str(cid)),
                messages=list(messages) or [entry(f'mid.{cid}')])


class Incremental(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(jobs, 'DB', Path(folder.name)/'simulated.sqlite3'))
        self.enterContext(patch.object(meta_intake, 'send_trigger', side_effect=AssertionError('Unexpected email')))
        self.now = 1_800_000_000
        with jobs.transaction() as db:
            queue.setup(db)
            meta_intake.setup(db)

    def start(self, count=1):
        with jobs.transaction() as db:
            queue.discover(db, [metadata(i) for i in range(1,count+1)], self.now)
            self.owner = queue.acquire(db, self.now)

    def monitor(self):
        with jobs.transaction(read=True) as db:
            return queue.view(db)

    def turn(self, expected, message=None, interrupt=None):
        # Simulate the background lease heartbeat right before each allowed turn.
        # A fresh connection per turn also exercises persistence of the cursor.
        with jobs.transaction() as db:
            db.execute("UPDATE meta_reader SET lease=? WHERE owner=?", (self.now+180,self.owner))
            chat = queue.next_chat(db,self.now)
            self.assertEqual(chat['conversation_id'],str(expected))
            token = queue.begin(db,self.owner,'chat',self.now)
            self.assertTrue(token)
            self.assertIsNone(queue.begin(db,self.owner,'chat',self.now))
            if interrupt:
                queue.discover(db,[interrupt],self.now+1)
            if message:
                queue.record(db,message,self.now+2)
            queue.finish(db,self.owner,token,self.now+3,chat)
            allowed = queue.state(db)['next_allowed_read_at']
            self.assertGreaterEqual(allowed-self.now,180)
            self.assertIsNone(queue.begin(db,self.owner,'chat',self.now+5))
            self.now = allowed

    def test_priority_interrupts_15_then_returns_to_16(self):
        self.start(18)
        for i in range(1,16):
            changed = metadata(3,mid='mid.3b',unread=True) if i==15 else None
            self.turn(i,snapshot(i),interrupt=changed)
        s = self.monitor()
        self.assertEqual((s['normal'],s['priority'],s['conversation_cursor']),(3,1,'15'))
        snap = snapshot(3,entry('mid.3'),entry('mid.3b',content='Busco otro libro, Rayuela'))
        self.turn(3,snap)
        self.assertEqual(self.monitor()['conversation_cursor'],'15')
        self.turn(16,snapshot(16))
        with jobs.transaction() as db:
            self.assertIsNone(queue.record(db,snap,self.now))
            self.assertEqual(db.execute("SELECT count(*) FROM customer_requests").fetchone()[0],17)
            self.assertEqual(db.execute("SELECT count(*) FROM meta_processed").fetchone()[0],17)
            self.assertEqual(db.execute("SELECT context FROM meta_intake WHERE event LIKE '%:mid.3b'").fetchone()[0],
                             'Busco otro libro, Rayuela')
        self.assertEqual(self.monitor()['cycle_count'],17)
        self.assertEqual(self.monitor()['duplicates'],1)

    def test_reordered_inbox_after_batch_preserves_ids_and_does_not_capture_previews(self):
        self.start(12)
        with jobs.transaction() as db:
            db.execute("UPDATE meta_reader SET scan_due=?,rest_minutes=8",(self.now+9000,))
        for i in range(1,11):
            previous = self.now
            self.turn(i)
        # The simulated conversation took three seconds. Rest starts after it finished.
        self.assertGreaterEqual(self.now-previous,8*60+3)
        s = self.monitor()
        self.assertEqual((s['batch_count'],s['cycle_count'],s['scan_due']),(10,10,0))
        with jobs.transaction() as db:
            rows = [metadata(i) for i in range(12,0,-1)]
            queue.discover(db,rows,self.now)
            self.assertEqual(queue.view(db)['normal'],2)
            queue.discover(db,[metadata(6,activity='11:00',preview='Contenido privado de prueba')],self.now)
            queue.discover(db,[metadata(6,activity='11:00',preview='Contenido privado de prueba')],self.now)
            self.assertEqual(queue.view(db)['priority'],1)
            self.assertEqual(db.execute("SELECT count(*) FROM customer_requests").fetchone()[0],0)
            self.assertNotIn('Contenido privado de prueba',str([dict(x) for x in db.execute('SELECT * FROM meta_conversations')]))
        self.turn(6)
        self.turn(11)
        self.turn(12)
        with jobs.transaction() as db:
            self.assertIsNone(queue.next_chat(db,self.now))

    def test_existing_inbox_migrates_without_requeueing_checked_messages(self):
        self.start(2)
        self.turn(1,snapshot(1))
        with jobs.transaction() as db:
            db.execute('ALTER TABLE meta_conversations DROP COLUMN read_signature')
            for _ in range(2):
                queue.setup(db)
                queue.discover(db,[metadata(2),metadata(1)],self.now)
                self.assertEqual(queue.next_chat(db,self.now)['conversation_id'],'2')
                self.assertEqual(queue.view(db)['processed'],1)
                self.assertEqual(queue.view(db)['priority'],0)
                self.assertEqual(queue.view(db)['normal'],1)
                self.assertEqual(queue.view(db)['conversation_cursor'],'1')

    def test_read_badge_clears_for_ten_threads_without_ten_reopens(self):
        with jobs.transaction() as db:
            queue.discover(db,[metadata(i,unread='2') for i in range(1,11)],self.now)
            self.owner=queue.acquire(db,self.now)
        for i in range(1,11):
            self.turn(i,snapshot(i))
        with jobs.transaction() as db:
            queue.setup(db)
            queue.discover(db,[metadata(i,unread='0') for i in range(10,0,-1)],self.now)
            self.assertIsNone(queue.next_chat(db,self.now))
            self.assertEqual(queue.view(db)['cycle_count'],10)
            queue.discover(db,[metadata(4,unread=True),metadata(7,mid='mid.additional')],self.now)
            self.assertEqual(queue.view(db)['priority'],2)
            self.assertEqual(db.execute("SELECT count(*) FROM customer_requests").fetchone()[0],10)

    def test_badge_suppression_needs_an_exact_mid_and_unchanged_metadata(self):
        with jobs.transaction() as db:
            queue.discover(db,[metadata(1,unread=True),metadata(2,unread=True,mid=None),
                               metadata(3,unread=True),metadata(4,unread=True)],self.now)
            self.owner=queue.acquire(db,self.now)
        self.turn(1,snapshot(1))
        self.turn(2,snapshot(2))
        self.turn(3)
        self.turn(4,snapshot(4))
        with jobs.transaction() as db:
            queue.discover(db,[metadata(1,preview='Texto editado'),metadata(2,mid=None),
                               metadata(3),metadata(4,force=True)],self.now)
            self.assertEqual(queue.view(db)['priority'],4)

    def test_outgoing_message_seen_in_delivery_is_not_a_new_request(self):
        self.start()
        self.turn(1,snapshot(1))
        with jobs.transaction() as db:
            queue.record(db,snapshot(1,entry(),entry('mid.sent','assistant','Respuesta verificada')),self.now)
            queue.discover(db,[metadata(1,mid='mid.sent',preview='Respuesta verificada')],self.now)
            self.assertIsNone(queue.next_chat(db,self.now))
            queue.discover(db,[metadata(1,mid='mid.next',preview='Respuesta verificada')],self.now)
            self.assertEqual(queue.next_chat(db,self.now)['conversation_id'],'1')

    def test_cycle_includes_priority_and_waits_after_100(self):
        self.start(100)
        with jobs.transaction() as db:
            db.execute("UPDATE meta_reader SET rest_minutes=7")
        for i in range(1,100):
            self.turn(i,interrupt=metadata(1,mid='mid.new') if i==99 else None)
        before = self.now
        self.turn(1)
        self.assertGreaterEqual(self.now-before,420)
        s = self.monitor()
        self.assertEqual((s['cycle_count'],s['batch_count'],s['normal']),(100,10,1))
        self.turn(100)
        next_cycle = self.monitor()
        self.assertEqual(next_cycle['cycle_id'],s['cycle_id']+1)
        self.assertEqual((next_cycle['cycle_count'],next_cycle['batch_count']),(1,1))

    def test_bounded_priority_and_metadata_change_during_read(self):
        self.start(2)
        self.turn(1,interrupt=metadata(1,mid='mid.new'))
        self.assertEqual(self.monitor()['priority'],1)
        with jobs.transaction() as db:
            queue.discover(db,[metadata(i,unread=True) for i in range(3,10)],self.now)
        self.turn(1)
        self.turn(3)
        self.turn(2)
        self.assertEqual(self.monitor()['conversation_cursor'],'2')

    def test_two_readers_only_one_acquires(self):
        def get_owner(_):
            try:
                with jobs.transaction() as db:
                    return queue.acquire(db,self.now)
            except HTTPException as exc:
                self.assertEqual(exc.status_code,409)
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(bool(x) for x in pool.map(get_owner,range(2))),1)
        self.assertFalse({'owner','turn','lease'} & set(self.monitor()))

    def test_restart_after_commit_before_finish_does_not_repeat_request(self):
        self.start(3)
        self.turn(1,snapshot(1))
        with jobs.transaction() as db:
            db.execute("UPDATE meta_reader SET lease=? WHERE owner=?",(self.now+180,self.owner))
            chat = queue.next_chat(db,self.now)
            token = queue.begin(db,self.owner,'chat',self.now)
            self.assertTrue(queue.record(db,snapshot(2),self.now))
        before = self.monitor()
        previous = self.owner
        self.now += 1000
        with jobs.transaction() as db:
            queue.setup(db)
            self.owner = queue.acquire(db,self.now)
            queue.finish(db,previous,token,self.now,chat)
            for field in ('cycle_count','conversation_cursor','normal','next_allowed_read_at'):
                self.assertEqual(queue.view(db)[field],before[field])
        self.turn(2,snapshot(2))
        with jobs.transaction(read=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM customer_requests").fetchone()[0],2)
            self.assertEqual(queue.next_chat(db,self.now)['conversation_id'],'3')

    def test_failed_chat_is_deferred_without_blocking_other_requests(self):
        self.start(2)
        with jobs.transaction() as db:
            chat = queue.next_chat(db,self.now)
            token = queue.begin(db,self.owner,'chat',self.now)
            queue.finish(db,self.owner,token,self.now+1,chat,ok=False)
            self.assertEqual(queue.next_chat(db,self.now+2)['conversation_id'],'2')
            self.assertIsNone(queue.state(db)['last_success_at'])
            self.assertEqual(queue.view(db)['normal'],2)

    def test_rollback_after_intake_and_before_receipt_is_recoverable(self):
        self.start()
        original = meta_intake.capture
        def fail_after_registration(*args):
            original(*args)
            raise RuntimeError('Simulated interruption')
        with patch.object(meta_intake,'capture',side_effect=fail_after_registration):
            with self.assertRaises(RuntimeError), jobs.transaction() as db:
                queue.record(db,snapshot(1),self.now)
        with jobs.transaction() as db:
            for table in ('meta_processed','meta_intake','events','customer_requests'):
                self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0],0)
            key = queue.record(db,snapshot(1),self.now)
            self.assertTrue(key)
            self.assertEqual(db.execute('SELECT request_id FROM meta_processed').fetchone()[0],key)

    def test_existing_arepo_request_same_mid_uses_original_receipt(self):
        self.start(2)
        with jobs.transaction() as db:
            old = jobs.register_one(db,jobs.Intake(origin='messenger',conversation='1',
                event=f'{PAGE_ID}:1:mid.same',customer='Lector 1',title='El libro raro'))
            self.assertEqual(queue.record(db,snapshot(1,entry('mid.same')),self.now),old['id'])
            key = queue.record(db,snapshot(2,entry('mid.same')),self.now)
            self.assertNotEqual(key,old['id'])
            self.assertEqual(db.execute("SELECT count(*) FROM customer_requests").fetchone()[0],2)

    def test_missing_identity_invalid_mid_and_conflicting_ids_are_rejected(self):
        with jobs.transaction() as db:
            for bad in (dict(snapshot(1),name=''), dict(snapshot(1),page_id='other'),
                        snapshot('fb-1'), snapshot(1,entry('no-mid')), snapshot(1,entry(),entry())):
                with self.assertRaises(ValueError):
                    queue.record(db,bad,self.now)
            self.assertEqual(db.execute('SELECT count(*) FROM meta_processed').fetchone()[0],0)

    def test_no_active_search_or_send_for_context_payment_closure_and_outgoing(self):
        self.start(8)
        with jobs.transaction() as db:
            for cid, text in enumerate(('Muchas gracias','Ya pagué','Cancelar','¿Cuánto tarda en llegar?',
                                        'No me interesa','Busco otro título'),1):
                queue.record(db,snapshot(cid,entry(f'mid.{cid}',content=text)),self.now,closed=cid==6)
            queue.record(db,snapshot(7,entry('mid.7'),entry('mid.7o','assistant')),self.now)
            queue.record(db,snapshot(8,entry('mid.8','attachment')),self.now)
            self.assertFalse(db.execute("SELECT 1 FROM customer_requests WHERE state!='review'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM meta_intake WHERE status='pending'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM local_quotes").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM delivery_links").fetchone())

    def test_reader_off_does_not_stop_an_existing_quote(self):
        with jobs.transaction() as db:
            self.assertEqual(queue.view(db)['status'],'stopped')
            old = jobs.register_one(db,jobs.Intake(origin='messenger',event='existing',
                         conversation='2',customer='Lector 2',title='El libro raro'))
            db.execute("UPDATE customer_requests SET received=? WHERE id=?",(self.now-200,old['id']))
            arepo_leases.sweep(db,self.now)
            job = arepo_leases.reserve(db,'local',self.now)
            self.assertEqual(job['request'],old['id'])
            self.assertTrue(arepo_leases.finish(db,job,dict(books=[dict(title='El libro raro')]),self.now+2))
            self.assertEqual(queue.view(db)['status'],'stopped')
            self.assertEqual(db.execute('SELECT state FROM local_quotes').fetchone()[0],'candidate')

    def test_expired_lease_cannot_mark_an_unread_chat_as_checked(self):
        self.start()
        with jobs.transaction() as db:
            chat = queue.next_chat(db,self.now)
            token = queue.begin(db,self.owner,'chat',self.now)
            queue.finish(db,self.owner,token,queue.state(db)['lease'] + 1,chat)
            self.assertEqual(queue.view(db)['normal'],1)
            self.assertIsNone(queue.view(db)['last_success_at'])

    def test_metadata_rejects_wrong_url_and_does_not_prioritize_string_zero(self):
        driver = Mock()
        driver.execute_script.return_value = [
            metadata(1,url=snapshot(9)['url']), metadata(2,url='https://example.invalid/'),
            metadata(3,url=snapshot(3)['url'],unread='0'), metadata(4,unread='2')]
        with jobs.transaction() as db:
            queue.discover(db,turns.metadata(driver),self.now)
            self.assertEqual(queue.view(db)['normal'],1)
            self.assertEqual(queue.view(db)['priority'],1)
            self.assertEqual(queue.next_chat(db,self.now)['conversation_id'],'4')

    def test_wrong_thread_or_wrong_name_never_reaches_ingestion(self):
        self.start()
        with jobs.transaction(read=True) as db:
            chat = queue.next_chat(db,self.now)
        reader = MetaInboxReader()
        callback = Mock()
        driver = Mock(current_url=DEFAULT_URL)
        driver.execute_script.return_value = ''
        driver.get_log.return_value = []
        for bad in (dict(snapshot(1),name='Otra persona'),dict(snapshot(9),name='Lector 1')):
            with patch('scrappers.meta_inbox.wait_for_conversation',return_value=bad):
                with self.assertRaises(ValueError):
                    turns.visit(reader,driver,callback,'chat',chat)
        callback.assert_not_called()

    def test_network_restriction_and_visible_warning_stop_processing(self):
        driver = Mock(current_url=DEFAULT_URL)
        driver.get_log.return_value = []
        for text in ('CAPTCHA', 'Uso indebido', 'Bloqueado temporalmente', 'HTTP 429', 'Acceso denegado'):
            driver.execute_script.return_value = text
            with self.assertRaises(turns.Restricted):
                turns.guard(driver)
        driver.execute_script.return_value = ''
        for status in (403,429):
            response = dict(url=DEFAULT_URL,status=status)
            message = dict(method='Network.responseReceived',params=dict(response=response))
            driver.get_log.return_value = [dict(message=json.dumps(dict(message=message)))]
            with self.assertRaises(turns.Restricted):
                turns.guard(driver)

    def api(self):
        reader = MetaInboxReader()
        turns.initialize(reader)
        activate = AsyncMock()
        async def stop():
            turns.stop_reader(reader)
        app = FastAPI()
        turns.install(app,reader,activate,stop)
        return self.enterContext(TestClient(app)),reader,activate

    def test_restriction_survives_stop_restart_and_requires_fresh_consent(self):
        client,reader,activate = self.api()
        auth = dict(authorized=True,access_allowed=True)
        self.assertEqual(client.post('/incremental/start',json=auth).status_code,200)
        with jobs.transaction() as db:
            queue.discover(db,[metadata(1),metadata(2)],self.now)
        turns.failed(reader,turns.Restricted('Private raw session info'))
        client.post('/incremental/stop')
        turns.initialize(reader)
        for body in ({},dict(authorized=False,access_allowed=True),dict(authorized=True,access_allowed=False),
                     dict(authorized='true',access_allowed=True)):
            self.assertIn(client.post('/incremental/start',json=body).status_code,(409,422))
        s = client.get('/incremental').json()
        self.assertTrue(s['restriction_active'])
        self.assertNotIn('Private raw session info',s['pause_reason'])
        self.assertEqual((s['status'],s['normal']),('restricted',2))
        self.assertEqual(activate.await_count,1)
        self.assertEqual(client.post('/incremental/start',json=auth).status_code,200)
        self.assertFalse(self.monitor()['restriction_active'])
        self.assertEqual(activate.await_count,2)
        self.assertEqual(self.monitor()['normal'],2)

    def test_configuration_pause_stop_and_manual_capture_stay_local(self):
        client,reader,activate = self.api()
        auth = dict(authorized=True,access_allowed=True)
        start = '/incremental/start'
        self.assertEqual(client.post(start,json=auth,headers={'Origin':'https://example.invalid'}).status_code,403)
        for low,high in [(2,5),(5,4)]:
            response = client.post('/incremental/settings',json=dict(min_minutes=low,max_minutes=high,rest_minutes=6))
            self.assertEqual(response.status_code,422)
        response = client.post('/incremental/settings',json=dict(min_minutes=6,max_minutes=7,rest_minutes=9))
        self.assertEqual(response.status_code,200)
        result = client.post('/incremental/manual',json=dict(customer='Cliente de prueba',title='Rayuela'))
        self.assertEqual(result.status_code,200)
        activate.assert_not_awaited()
        with jobs.transaction(read=True) as db:
            self.assertEqual(jobs.get(db,result.json()['id'])['state'],'review')
        self.assertEqual(client.post(start,json=auth).status_code,200)
        with jobs.transaction() as db:
            s = queue.state(db)
            now = s['lease']-1
            self.assertTrue(queue.begin(db,reader.owner,'chat',now))
            delay = queue.state(db)['next_allowed_read_at']-now
            self.assertTrue(360 <= delay <= 420)
        self.assertEqual(client.post('/incremental/pause').json()['status'],'paused')
        self.assertEqual(client.post(start,json=auth).status_code,200)
        with jobs.transaction() as db:
            self.assertIsNone(queue.begin(db,reader.owner,'chat',now+1))
        self.assertEqual(client.post('/incremental/stop').json()['status'],'stopped')
        self.assertEqual(self.monitor()['dispatch'],0)

    def test_discovery_is_read_only_and_exits_early_if_no_pending(self):
        reader = MetaInboxReader()
        turns.initialize(reader)
        with jobs.transaction() as db, patch('arepo_dispatch.next_delivery') as send:
            queue.discover(db,[metadata(1)],self.now)
            key = queue.record(db,snapshot(1),self.now)
            self.assertIsNotNone(key)
            self.assertEqual(turns.task(db,queue.state(db),reader,self.now)[0],'chat')
            db.execute("UPDATE meta_conversations SET status='checked'")
            self.assertEqual(turns.task(db,queue.state(db),reader,self.now),(None,None))
            send.assert_not_called()

    def session_fixture(self):
        # Only the scheduler uses the fake clock. Timeouts of the test runner still work.
        clock = Mock()
        clock.time.side_effect = lambda: self.now
        for module in (queue,turns):
            self.enterContext(patch.object(module,'time',clock))
        reader = MetaInboxReader()
        turns.initialize(reader)
        self.start(2)
        reader.owner = self.owner
        reader.wake_event = Mock()
        def advance(seconds):
            if reader.wake_event.wait.call_count > 100:
                reader.stop_event.set()
                raise AssertionError('The simulated session did not finish')
            self.now += seconds
        reader.wake_event.wait.side_effect = advance
        driver = Mock(current_url=DEFAULT_URL)
        driver.get_log.return_value = []
        driver.execute_script.return_value = ''
        driver.find_elements.return_value = [object()]
        return reader,driver

    def test_restart_waits_before_loading_the_inbox(self):
        reader,driver=self.session_fixture()
        with jobs.transaction() as db:
            db.execute('UPDATE meta_reader SET next_allowed_read_at=?',(self.now+300,))
        reader.wake_event.wait.side_effect=lambda seconds: reader.stop_event.set()
        turns.session(reader,driver,Mock())
        reader.wake_event.wait.assert_called_once()
        driver.get.assert_not_called()

    def test_only_owner_can_read_and_all_visits_share_the_same_interval(self):
        reader,driver = self.session_fixture()
        other = MetaInboxReader()
        other.owner = 'not-the-owner'
        turns.session(other,driver,Mock())
        driver.get.assert_not_called()
        with jobs.transaction() as db:
            db.execute('UPDATE meta_reader SET dispatch=1,min_minutes=3,max_minutes=3')
        visits = []
        def discover(_, __, full):
            if full:
                self.now += 7
        def delivery(*_):
            visits.append(('delivery',self.now))
        def read(_,url):
            visits.append(('chat',self.now))
            if len(visits)==4:
                reader.stop_event.set()
            return snapshot(turns.validate_url(url))
        def capture(snap):
            with jobs.transaction() as db:
                queue.record(db,snap,self.now)
        with patch.object(turns,'discover',side_effect=discover), patch.object(
                reader,'read_conversation',side_effect=read), patch(
                'arepo_dispatch.next_delivery',return_value='test'), patch(
                'arepo_dispatch.execute',side_effect=delivery):
            turns.session(reader,driver,capture)
        self.assertEqual([kind for kind,_ in visits],['delivery','chat','delivery','chat'])
        for previous,current in zip(visits,visits[1:]):
            self.assertGreaterEqual(current[1]-previous[1],180)
        state = self.monitor()
        self.assertEqual((state['cycle_count'],state['batch_count'],state['normal']),(4,4,0))
        driver.get.assert_called_once()

    def test_429_in_session_persists_queue_and_rejects_automatic_restart(self):
        reader,driver = self.session_fixture()
        callback = Mock()
        def read(*_):
            response = dict(url=DEFAULT_URL,status=429)
            incoming = dict(method='Network.responseReceived',params=dict(response=response))
            driver.get_log.return_value = [dict(message=json.dumps(dict(message=incoming)))]
            return snapshot(1)
        # Test the actual failure and reconnection path using an in-memory driver.
        with patch.dict('os.environ',{'META_BROWSER_PROFILE_DIR':str(jobs.DB.parent/'fake-profile')}), \
                patch('scrappers.meta_edge_service.MetaEdgeService'), \
                patch('scrappers.meta_inbox.webdriver.Edge',return_value=driver) as edge, \
                patch.object(turns,'discover'), patch.object(reader,'read_conversation',side_effect=read) as read_chat:
            reader.run(callback)
            edge.assert_called_once()
            read_chat.assert_called_once()
        callback.assert_not_called()
        driver.quit.assert_called_once()
        self.assertEqual(self.monitor()['status'],'restricted')
        self.assertEqual(self.monitor()['normal'],2)
        self.assertFalse(reader.state['session_lost'])
        self.now += 3600
        restarted = MetaInboxReader()
        turns.initialize(restarted)
        untouched = Mock()
        turns.session(restarted,untouched,callback)
        untouched.get.assert_not_called()
        with jobs.transaction() as db:
            self.assertIsNone(queue.begin(db,self.owner,'chat',self.now))
            self.assertTrue(queue.view(db)['restriction_active'])
            self.assertEqual(queue.view(db)['normal'],2)
