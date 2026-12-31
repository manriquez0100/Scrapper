"""Exercise the production Meta router in process, with an isolated archive and no browser."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import arepo_requests as jobs
import meta_incremental as queue
import meta_turns
import meta_workflow as workflow
from scrappers.meta_inbox import MetaInboxReader, PAGE_ID, INBOX_URL


API = '/facebook/meta'
READER = API + '/incremental'
CONSENT = dict(authorized=True, access_allowed=True)
THREAD = '12345678901'
URL = INBOX_URL + '&selected_item_id=' + THREAD + '&thread_type=FB_MESSAGE'


class MetaReaderIntegration(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(workflow, '__file__', str(root / 'meta_workflow.py')))
        self.enterContext(patch.object(jobs, 'DB', root / 'requests.sqlite3'))
        self.enterContext(patch.object(jobs.stages, 'transport', None))
        self.enterContext(patch.dict('os.environ', {'AREPO_PILOT': '0'}))
        self.monitor = root / 'meta_monitor.json'
        self.monitor.write_text(json.dumps(dict(
            enabled=True, assistant_enabled=True, auto_send_enabled=False,
            auto_discover=True, urls=[URL], history_loaded=[THREAD],
        )), encoding='utf-8')
        self.archive = dict(clients={}, conversations=[])
        self.generate = AsyncMock()
        self.start = self.enterContext(patch.object(MetaInboxReader, 'start'))
        self.enterContext(patch.object(workflow.ArepoOutbox, 'run', new_callable=AsyncMock))
        self.enterContext(patch('arepo_followups.PendingFollowups.run_once', new_callable=AsyncMock))
        self.enterContext(patch.object(workflow, 'write_report'))
        for target in ('socket.create_connection', 'httpx.HTTPTransport.handle_request',
                       'httpx.AsyncHTTPTransport.handle_async_request',
                       'scrappers.meta_inbox.webdriver.Edge', 'meta_intake.deliver',
                       'scrappers.meta_inbox.MetaInboxReader.send_approved_text'):
            blocked = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(blocked.assert_not_called)

    def app(self):
        import arepo_service
        async def load():
            return deepcopy(self.archive)

        async def save(data):
            self.archive = deepcopy(data)

        router, self.reader, _ = workflow.create_meta_workflow(
            load, save, self.generate, monitor_path=None)
        app = FastAPI()
        app.include_router(router)
        app.include_router(arepo_service.router)
        return TestClient(app)

    def settings(self):
        return json.loads(self.monitor.read_text(encoding='utf-8'))

    def check_driver(self):
        driver=Mock(current_url=URL)
        driver.execute_script.return_value=''
        driver.get_log.return_value=[]
        driver.find_elements.return_value=[object()]
        driver.page_source="""<div><h3>Contacto privado</h3><a>Ver perfil</a></div>
            <section role="region" aria-label="Message list">
            <div data-message-id="mid.real"><span dir="auto" class="xogfrqt">Texto reservado</span></div>
            <div data-message-id="mid.answer"><span dir="auto" class="xg32yw2">Gracias</span></div></section>"""
        return driver

    def test_single_check_isolated_and_budgeted(self):
        body=dict(CONSENT,url=URL+'&next=https://example.invalid/')
        with self.app() as client:
            with jobs.transaction() as db:
                queue.discover(db,[dict(id=THREAD,name='Lector')],time.time())
                db.execute("UPDATE meta_reader SET conversation_cursor='other',batch_count=9,cycle_count=19")
            before=self.settings()
            result=client.post(READER+'/check',json=body)
            self.assertEqual(result.status_code,200,result.text)
            self.start.assert_called_once_with([],None)
            self.assertEqual(client.post(READER+'/start',json=CONSENT).status_code,409)
            self.assertEqual(client.post(READER+'/check',json=body).status_code,409)
            self.assertEqual(client.post('/arepo/pilot/dispatch',json={'enabled':True}).status_code,409)
            driver=self.check_driver()
            callback=Mock()
            meta_turns.session(self.reader,driver,callback)
            callback.assert_not_called()
            driver.get.assert_called_once_with(meta_turns.DEFAULT_URL.replace('100017556138096',THREAD))
            state=client.get(READER).json()
            self.assertEqual(state['status'],'stopped')
            self.assertIn('Mensajes visibles 2 · Entrantes 1',state['pause_reason'])
            self.assertFalse(state['dispatch'])
            self.assertEqual(state['batch_count'],10)
            self.assertEqual(state['cycle_count'],20)
            self.assertEqual(state['conversation_cursor'],'other')
            self.assertEqual(state['normal'],1)
            self.assertGreater(state['next_allowed_read_at'],time.time()+295)
            self.assertIsNone(self.reader.check_once)
            self.assertEqual(client.post(READER+'/check',json=body).status_code,409)
            for sensitive in ('Texto reservado','Contacto privado','mid.real',THREAD):
                self.assertNotIn(sensitive,json.dumps(state))
            self.assertEqual(self.settings(),before)
            self.assertEqual(self.archive,dict(clients={},conversations=[]))
            with jobs.transaction(read=True) as db:
                for table in ('customer_requests','meta_processed','delivery_tasks','meta_attempts'):
                    self.assertEqual(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0],0)

    def test_check_rejects_other_pages_ambiguous_urls_and_missing_consent(self):
        with self.app() as client:
            for key in CONSENT:
                self.assertEqual(client.post(READER+'/check',json={**CONSENT,key:False,'url':URL}).status_code,409)
            for url in (URL.replace(PAGE_ID,'123'), URL.replace('FB_MESSAGE','IG_MESSAGE'),
                        URL+'&selected_item_id=123', URL+'&asset_id='+PAGE_ID, URL+'&mailbox_id=456',
                        URL.replace(THREAD,'fb-123'), URL.replace('.com/','.com.evil.invalid/'),
                        URL.replace('/messenger/','/facebook/'), URL.replace('https://','http://')):
                self.assertEqual(client.post(READER+'/check',json=dict(CONSENT,url=url)).status_code,422)
            self.reader.excluded_ids.add(THREAD)
            self.assertEqual(client.post(READER+'/check',json=dict(CONSENT,url=URL)).status_code,409)
            self.start.assert_not_called()
            self.assertEqual(client.get(READER).json()['cycle_count'],0)

    def test_check_restriction_remains_stopped_without_restart(self):
        with self.app() as client:
            body=dict(CONSENT,url=URL)
            self.assertEqual(client.post(READER+'/check',json=body).status_code,200)
            driver=self.check_driver()
            driver.execute_script.return_value='HTTP 429'
            with self.assertRaises(meta_turns.Restricted) as context:
                meta_turns.session(self.reader,driver,None)
            meta_turns.failed(self.reader,context.exception)
            driver.get.assert_called_once()
            self.assertEqual(client.get(READER).json()['status'],'restricted')
            self.assertEqual(client.post(READER+'/check',json=body).status_code,409)
            self.assertFalse(self.settings()['enabled'])

    def test_check_redirect_or_timeout_never_falls_back_to_the_inbox(self):
        from selenium.common.exceptions import TimeoutException
        with self.app() as client:
            for failure in ('redirect','timeout','invalid_mid'):
                with self.subTest(failure=failure):
                    with jobs.transaction() as db:
                        queue.halt(db,'stopped')
                        db.execute('UPDATE meta_reader SET next_allowed_read_at=0')
                    self.assertEqual(client.post(READER+'/check',json=dict(CONSENT,url=URL)).status_code,200)
                    driver=self.check_driver()
                    if failure=='redirect':
                        driver.current_url=URL.replace(THREAD,'999')
                    elif failure=='timeout':
                        driver.get.side_effect=TimeoutException()
                    else:
                        driver.page_source=driver.page_source.replace('mid.real','artificial')
                    with self.assertRaises((ValueError,TimeoutException)) as error:
                        meta_turns.session(self.reader,driver,None)
                    meta_turns.failed(self.reader,error.exception)
                    driver.get.assert_called_once()
                    state=client.get(READER).json()
                    self.assertEqual(state['status'],'error')
                    self.assertIsNone(state['last_success_at'])
                    self.assertFalse(state['dispatch'])
                    self.assertFalse(self.settings()['enabled'])

    def test_stop_before_driver_ready_cancels_check(self):
        with self.app() as client:
            self.assertEqual(client.post(READER+'/check',json=dict(CONSENT,url=URL)).status_code,200)
            self.assertEqual(client.post(READER+'/stop').status_code,200)
            driver=self.check_driver()
            meta_turns.session(self.reader,driver,None)
            driver.get.assert_not_called()
            self.assertIsNone(self.reader.check_once)
            self.assertEqual(client.get(READER).json()['status'],'stopped')

    def test_restart_migrates_previous_requests_once_without_opening_meta(self):
        with jobs.transaction() as db:
            pending, sent = [jobs.register_one(db, jobs.Intake(
                origin='messenger', conversation=THREAD, event=f'{PAGE_ID}:{THREAD}:mid.{i}',
                customer='Lector', title=title))['id']
                for i, title in enumerate(('Rayuela', 'El túnel'))]
            db.execute("""UPDATE customer_requests SET state='notified', book_id='test',
                public_url='https://example.invalid/libro/test/', published=? WHERE id=?""",
                       (time.time(), pending))
            db.execute("UPDATE customer_requests SET state='sent',proof='mid.sent' WHERE id=?", (sent,))
            db.execute('INSERT INTO photo_receipts VALUES(?,0,?,?,?)',
                       (pending, THREAD, 'mid.photo', time.time()))

        for _ in range(2):
            with self.app() as client:
                self.assertTrue(self.reader.incremental)
                state = client.get(READER).json()
                self.assertEqual(state['status'], 'stopped')
                self.assertFalse(state['dispatch'])
                self.assertFalse(self.settings()['enabled'])
                self.assertEqual(self.settings()['history_loaded'], [THREAD])
                self.assertEqual(self.settings()['urls'], [URL])
                self.start.assert_not_called()
                with jobs.transaction(read=True) as db:
                    self.assertEqual([tuple(r) for r in db.execute(
                        'SELECT request,state FROM delivery_tasks')], [(pending, 'queued')])
                    self.assertEqual(jobs.get(db, sent)['proof'], 'mid.sent')
                    self.assertEqual(db.execute('SELECT message FROM photo_receipts').fetchone()[0], 'mid.photo')
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM meta_reader').fetchone()[0], 1)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM meta_attempts').fetchone()[0], 0)

    def test_routes_require_explicit_local_consent_and_validate_schedule(self):
        with self.app() as client:
            for suffix, body in (('/start', {}), ('/scan-all', {}), ('/resume', {}),
                                 ('/targets', dict(urls=[URL])), ('/sync', {})):
                with self.subTest(suffix=suffix):
                    result = client.post(API + suffix, json=body)
                    self.assertEqual(result.status_code, 409, result.text)
            self.assertEqual(client.post(READER + '/start', json=CONSENT,
                headers={'Origin': 'https://example.invalid'}).status_code, 403)
            for key in CONSENT:
                result = client.post(READER + '/start', json={**CONSENT, key: False})
                self.assertEqual(result.status_code, 409, result.text)
            schedule = dict(min_minutes=4, max_minutes=7, rest_minutes=15)
            for value in (2, 8):
                result = client.post(READER + '/settings', json={**schedule, 'min_minutes': value})
                self.assertEqual(result.status_code, 422, result.text)
            self.assertEqual(client.post(READER + '/settings', json=schedule).status_code, 200)
        with self.app() as client:
            state = client.get(READER).json()
            self.assertEqual({k: state[k] for k in schedule}, schedule)
            self.assertFalse(self.settings()['enabled'])
            self.start.assert_not_called()

    def test_dashboard_and_dispatch_need_a_live_lease_and_separate_consent(self):
        operations='/arepo/pilot/operations'
        toggle='/arepo/pilot/dispatch'
        with self.app() as client:
            def switches():
                return client.get(operations).json()['dispatch']
            self.assertEqual(switches(),dict(active=False,enabled=False))
            self.assertEqual(client.post(toggle,json={'enabled':True}).status_code,409)
            self.assertEqual(client.post(READER+'/start',json=CONSENT).status_code,200)
            self.assertFalse(switches()['enabled'])
            self.assertEqual(client.post(toggle,json={'enabled':True}).json(),dict(active=False,enabled=True))
            self.assertEqual(client.post(READER+'/pause').status_code,200)
            self.assertEqual(switches(),dict(active=False,enabled=False))
            self.assertEqual(client.post(READER+'/start',json=CONSENT).status_code,200)
            self.assertEqual(switches(),dict(active=False,enabled=False))

    def test_read_callback_deduplicates_without_authorizing_delivery(self):
        with self.app() as client:
            started = client.post(READER + '/start', json=CONSENT)
            self.assertEqual(started.status_code, 200, started.text)
            self.assertEqual(client.post(READER + '/start', json=CONSENT).status_code, 409)
            self.start.assert_called_once()
            callback = self.start.call_args.args[1]
            snapshot = dict(page_id=PAGE_ID, thread_id=THREAD, name='Lector',
                profile_url='', url=URL, recent_inbox=True, incremental=True,
                messages=[dict(role='user', id='mid.one', content='Busco Pedro Páramo')])
            with jobs.transaction() as db:
                queue.discover(db, [dict(id=THREAD, name='Lector')], time.time())
            callback(snapshot)
            callback(snapshot)
            state = client.get(READER).json()
            self.assertFalse(state['dispatch'])
            self.assertFalse(self.settings()['auto_send_enabled'])
            self.assertEqual(state['processed'], 1)
            self.assertEqual(state['duplicates'], 1)
            profile = self.archive['clients'][f'meta:{PAGE_ID}:{THREAD}']
            self.assertFalse(profile['meta']['auto_send_eligible'])
            self.assertEqual(profile['meta']['followup_anchor'],'mid.one')
            self.assertEqual(len(self.archive['conversations']), 1)
            self.generate.assert_not_called()
            self.assertTrue(self.reader.commands.empty())
            with jobs.transaction(read=True) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM customer_requests').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM delivery_tasks').fetchone()[0], 0)
            result = client.post(READER + '/pause')
            self.assertEqual(result.json()['status'], 'paused')
            self.assertFalse(self.settings()['enabled'])
            self.assertEqual(client.post(READER + '/stop').json()['status'], 'stopped')

    def test_manual_capture_is_idempotent_and_waits_for_review(self):
        form = dict(customer='Lector', title='El Aleph', preferences='En español')
        with self.app() as client:
            first = client.post(READER + '/manual', json=form)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()['state'], 'review')
            key = first.json()['id']
        with self.app() as client:
            again = client.post(READER + '/manual', json=form)
            self.assertEqual(again.json()['id'], key)
            other = client.post(READER + '/manual', json={**form, 'preferences': 'En francés'})
            self.assertNotEqual(other.json()['id'], key)
            with jobs.transaction(read=True) as db:
                rows = db.execute('SELECT state,conversation FROM customer_requests').fetchall()
                self.assertEqual(len(rows), 2)
                self.assertTrue(all(s == 'review' and c.startswith('manual-') for s, c in rows))
                self.assertEqual(db.execute('SELECT COUNT(*) FROM delivery_tasks').fetchone()[0], 0)
            self.start.assert_not_called()
            self.generate.assert_not_called()
