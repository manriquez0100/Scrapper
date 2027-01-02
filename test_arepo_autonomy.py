"""Offline session, Dotmail and queue tests. No profiles or live transports."""
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import arepo_autonomy as autonomy
import arepo_dot_queue as dot
import arepo_leases as leases
import arepo_requests as jobs
import arepo_safety as safety
import meta_incremental as queue
import meta_turns


class DotSession(unittest.TestCase):
    consent=dict(authorized=True,access_allowed=True,send_verified=True)

    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(jobs,'DB',root/'logs'/'db.sqlite3'))
        self.enterContext(patch.dict(os.environ,AREPO_PILOT='0',AREPO_LOCAL_SEARCH='0',AREPO_PUBLICATION='1',
            AREPO_EMAIL_FROM='operator@example.org',AREPO_EMAIL_TO='fake@dotmail.com'))
        self.enterContext(patch.object(dot.mail,'configured',return_value=True))
        self.send=self.enterContext(patch.object(dot.mail,'submit',return_value=True))
        self.enterContext(patch.object(dot,'owner',None))
        self.enterContext(patch.object(autonomy.service,'running',True))
        self.reader=SimpleNamespace(thread=None,stop_event=Event(),wake_event=Event(),excluded_ids=set(),state={})
        meta_turns.initialize(self.reader)
        self.flags=dict(enabled=False,auto_send_enabled=False,assistant_enabled=False)
        self.enterContext(patch.object(jobs.stages,'transport',lambda:autonomy.transport(self.reader,self.settings)))
        app=FastAPI()
        app.include_router(dot.router)
        app.include_router(jobs.router)
        start=meta_turns.install(app,self.reader,self.activate,self.stop)
        autonomy.install(app,self.reader,start,self.stop,self.settings)
        self.client=self.enterContext(TestClient(app))

    def settings(self):
        return self.flags.copy()

    async def activate(self,urls,authorized):
        self.assertTrue(authorized)
        self.flags['enabled']=True
        self.reader.stop_event.clear()

    async def stop(self):
        self.flags['enabled']=False
        self.reader.stop_event.set()
        meta_turns.stop_reader(self.reader)

    def start(self):
        response=self.client.post('/autonomy/start',json=self.consent)
        self.assertEqual(response.status_code,200,response.text)
        self.assertTrue(self.client.get('/autonomy').json()['active'])

    def add(self,cid='42',title='El mar',event='mid.in'):
        return jobs.register(jobs.Intake(origin='messenger',event=f'{queue.PAGE_ID}:{cid}:{event}',
            conversation=cid,title=title,customer='Prueba',preferences='Busco El mar. mi correo a@example.org'))['id']

    def test_explicit_consent_and_session_only(self):
        self.add()
        self.assertTrue(self.client.get('/autonomy').json()['ready'])
        for key in self.consent:
            self.assertEqual(self.client.post('/autonomy/start',json={**self.consent,key:False}).status_code,409)
        dot.tick()
        self.send.assert_not_called()
        self.assertEqual(self.client.post('/arepo/dot/claim').status_code,409)
        self.start()
        self.assertEqual(self.client.post('/autonomy/start',json=self.consent).status_code,409)
        self.assertEqual(os.environ['AREPO_PILOT'],'0')
        self.assertFalse(self.flags['auto_send_enabled'])
        self.assertFalse(jobs.stages.local_search_enabled())
        self.assertTrue(autonomy.service.publication_enabled())
        self.assertEqual(self.client.post('/autonomy/stop').status_code,200)
        self.assertFalse(self.client.get('/autonomy').json()['active'])
        self.assertFalse(self.flags['enabled'])
        dot.tick()
        self.send.assert_not_called()

    def test_url_priority_is_a_single_read_and_does_not_grant_delivery(self):
        url=dot.DEFAULT_URL.replace('100017556138096','42')
        def post(value):
            return self.client.post('/autonomy/priority',json={'url':value}).status_code
        self.assertEqual(post(url),409)
        self.start()
        self.assertEqual(post(url.replace('business.facebook.com','example.org')),422)
        self.assertEqual(post(url+'&selected_item_id=1'),422)
        self.assertEqual([post(url),post(url)],[200,200])
        self.reader.excluded_ids.add('42')
        self.assertEqual(post(url),409)
        with jobs.transaction(read=True) as db:
            self.assertEqual(queue.view(db)['priority'],1)
            self.assertEqual(db.execute('SELECT count(*) FROM customer_requests').fetchone()[0],0)
        self.send.assert_not_called()

    def test_mail_is_optional_and_deadline_survives_start(self):
        self.add()
        deadline=int(time.time())+300
        with patch.object(dot,'configured',return_value=False):
            self.assertEqual(self.client.post('/autonomy/start',json={
                **self.consent,'stop_at':int(time.time())-1}).status_code,409)
            res=self.client.post('/autonomy/start',json={**self.consent,'stop_at':deadline})
            self.assertEqual(res.status_code,200,res.text)
            dot.tick()
            self.send.assert_not_called()
            self.assertTrue(self.client.get('/autonomy').json()['active'])
            with jobs.transaction(read=True) as db:
                self.assertEqual(queue.state(db)['pilot_until'],deadline)
                self.assertFalse(queue.active(db,self.reader.owner,deadline))
            self.client.post('/autonomy/stop')

    def test_mail_is_only_a_batched_wake_and_not_a_claim(self):
        self.add()
        self.add('43')
        self.start()
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _:dot.tick(),range(2)))
        self.send.assert_called_once()
        text=self.send.call_args.args[0].get_content()
        self.assertNotIn('El mar',text)
        self.assertNotIn('selected_item_id',text)
        self.assertNotIn('example.org',text)
        state=dot.status()
        self.assertIsNone(state['last_activity'])
        self.assertTrue(state['last_mail'])
        self.assertEqual(state['pending'],2)
        with jobs.transaction() as db:
            db.execute('UPDATE meta_reader SET lease=?',(time.time()+3600,))
        with patch.object(dot.time,'time',return_value=time.time()+1250):
            self.assertTrue(dot.status()['alert'])
            dot.tick()
            dot.tick()
            self.assertEqual(self.send.call_count,2)

    def test_lost_ack_is_not_retried_on_every_tick(self):
        self.add()
        self.start()
        self.send.side_effect=dot.mail.DeliveryUncertain
        dot.tick()
        dot.tick()
        self.send.assert_called_once()
        self.assertEqual(dot.status()['last_error'],'DeliveryUncertain')
        self.assertIsNone(dot.status()['last_mail'])

    def test_identify_search_heartbeat_review_and_holds(self):
        key=self.add(title='')
        other=self.add('43')
        with jobs.transaction() as db:
            safety.import_holds(db,[('request',other,'manual')])
        self.start()
        item=dot.claim()
        self.assertEqual(item['kind'],'identify')
        self.assertNotIn('example.org',item['context'])
        self.assertEqual(meta_turns.check_target(item['chat_url']),'42')
        jobs.split_books(key,[jobs.BookIntent(title='El mar')])
        with self.assertRaises(HTTPException):
            dot.heartbeat(dot.Receipt(token=item['token']))
        search=dot.claim()
        self.assertEqual((search['request'],search['kind']),(key,'search'))
        self.assertTrue(dot.heartbeat(dot.Receipt(token=search['token']))['ok'])
        dot.review(dot.Review(token=search['token'],reason='variant'))
        self.assertIsNone(dot.claim()['task'])
        self.assertEqual(dot.status()['review'],1)
        with jobs.transaction() as db:
            leases.sweep(db,time.time()+3600)
            self.assertIsNone(leases.reserve(db,'other',time.time()+3600))

    def test_claim_lane_exclusion_expiry_and_retirement(self):
        self.add()
        self.add(title='Otro',event='mid.next')
        self.start()
        with ThreadPoolExecutor(2) as pool:
            items=list(pool.map(lambda _:dot.claim(),range(2)))
        self.assertEqual(sum(bool(t['task']) for t in items),1)
        first=next(t for t in items if t['task'])
        with jobs.transaction() as db:
            db.execute("UPDATE dot_work SET expires=1 WHERE state='claimed'")
        second=dot.claim()
        self.assertNotEqual(first['token'],second['token'])
        with self.assertRaises(HTTPException):
            dot.heartbeat(dot.Receipt(token=first['token']))
        with jobs.transaction() as db:
            db.execute("UPDATE customer_requests SET state='pending_publication' WHERE id=?",(second['request'],))
        self.assertNotEqual(dot.claim()['request'],second['request'])
        with self.assertRaises(HTTPException):
            dot.heartbeat(dot.Receipt(token=second['token']))

    def test_identify_publish_and_handoff_once(self):
        import arepo_publisher
        key=self.add(title='')
        self.start()
        identify=self.client.post('/arepo/dot/claim').json()
        url='/arepo/requests/'+key
        headers={'X-Dot-Token':identify['token']}
        books=[dict(title='El mar',author='Autor')]
        self.assertEqual(self.client.post(url+'/books',json=books,headers=headers).status_code,200)
        self.assertEqual(self.client.post(url+'/books',json=books,headers=headers).status_code,409)
        work=dot.claim()
        book=dict(title='El mar',author='Autor',seller_name='Librería',cost=200,shipping=50,price=449,
            url='https://example.org/book',image_urls=['https://example.org/cover.jpg'],
            verified_photo_urls=[],edition='Segunda edición',condition='Nuevo',format='Tapa dura',
            delivery_unit='semanas',delivery_from=1,delivery_to=2,confirmed=True,stock=1,isbn='')
        evidence={k:book[k] for k in jobs.offers.Observation.model_fields if k not in ('variant','checked')}
        book['observation']=dict(evidence,variant='verified',checked=time.time())
        self.assertEqual(self.client.post(url+'/results',json=book,headers=headers).status_code,409)
        headers={'X-Dot-Token':work['token']}
        response=self.client.post(url+'/results',json=book,headers=headers)
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['state'],'pending_publication')
        self.assertIsNone(dot.claim()['task'])
        with patch.object(arepo_publisher,'publish') as publish,patch.object(arepo_publisher,'verify',return_value=True):
            arepo_publisher.tick('publication')
            arepo_publisher.tick('publication')
            publish.assert_called_once()
        self.assertEqual(jobs.detail(key)['state'],'published')
        self.assertEqual(self.client.get('/autonomy').json()['delivery']['eligible'],1)
        self.assertEqual(self.client.post(url+'/results',json=book,headers=headers).status_code,409)
        with jobs.transaction(read=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_tasks").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM publication_events").fetchone()[0],1)
        self.send.assert_not_called()

    def test_optional_handoff_to_scrapers_preserves_exclusion(self):
        key=self.add()
        self.start()
        with patch.dict(os.environ,AREPO_LOCAL_SEARCH='1'),patch.object(jobs,'local_router'),patch.object(
                jobs,'plan',return_value=dict(ready=True,local=['buscalibre'],hybrid=True,direct={})):
            item=dot.claim()
            with jobs.transaction() as db:
                leases.sweep(db,time.time()+180)
                self.assertIsNone(leases.reserve(db,'worker',time.time()+180))
            self.assertEqual(dot.delegate(dot.Receipt(token=item['token']))['state'],'queued')
            self.assertIsNone(dot.claim()['task'])
            with self.assertRaises(HTTPException):
                dot.delegate(dot.Receipt(token=item['token']))
            with jobs.transaction() as db:
                self.assertEqual(leases.reserve(db,'first',time.time()+1)['request'],key)
                self.assertIsNone(leases.reserve(db,'second',time.time()+1))
            self.assertIsNone(dot.claim()['task'])

    def test_restriction_and_legacy_stop_disarm_session(self):
        self.add()
        self.start()
        first=dot.claim()
        meta_turns.failed(self.reader,meta_turns.Restricted('429'))
        state=self.client.get('/autonomy').json()
        self.assertFalse(state['active'])
        self.assertTrue(state['restriction'])
        dot.tick()
        self.send.assert_not_called()
        self.start()
        with self.assertRaises(HTTPException):
            dot.heartbeat(dot.Receipt(token=first['token']))
        self.assertEqual(dot.claim()['request'],first['request'])
        self.client.post('/incremental/stop')
        self.assertFalse(dot.enabled())
        self.assertFalse(self.flags['enabled'])
