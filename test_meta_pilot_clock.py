from unittest import TestCase
from unittest.mock import patch
from pathlib import Path
import tempfile
import sqlite3
from contextlib import closing
import time
from datetime import datetime
from fastapi.testclient import TestClient
import meta_incremental as queue
import meta_pilot_panel as panel
import meta_pilot_ten as pilot
import arepo_requests as jobs


class TestPilotClock(TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db_path=Path(folder.name)/'schedule.sqlite3'
        self.enterContext(patch.object(jobs,'DB',db_path))
        with closing(sqlite3.connect(db_path)) as db:
            db.execute('pragma user_version=12')
        panel.prepare()
        self.client=self.enterContext(TestClient(panel.app))

    def test_settings_seconds_and_old_minutes(self):
        cfg={'min_seconds':193,'max_seconds':267,'rest_minutes':5}
        self.assertEqual(self.client.get(panel.path).json()['min_seconds'],180)
        self.assertEqual(self.client.get(panel.path).json()['max_seconds'],300)
        for update in ({'min_seconds':179},{'min_seconds':True},{'max_seconds':86401},{'max_seconds':190},
                       {'min_seconds':185.2},{'min_minutes':3}):
            self.assertEqual(self.client.post(panel.path+'/settings',json=cfg|update).status_code,422)
        self.assertEqual(self.client.post(panel.path+'/settings',json=cfg,headers={'origin':'https://example.com'}).status_code,403)
        self.assertEqual(self.client.post(panel.path+'/settings',json=cfg,headers={'origin':'http://127.0.0.1:5175'}).status_code,200)
        panel.prepare()
        self.assertEqual(self.client.get(panel.path).json()['min_seconds'],193)
        now=time.time()
        with jobs.transaction() as db:
            owner=queue.acquire(db,now,pilot_until=now+600)
            with patch.object(queue.random,'randint',return_value=201) as choose:
                token=queue.begin(db,owner,'pilot',now)
                choose.assert_called_once_with(193,267)
            queue.finish(db,owner,token,now+22)
            self.assertEqual(queue.state(db)['next_allowed_read_at'],now+22+201)
            queue.save_schedule(db,queue.Schedule(min_minutes=4,max_minutes=6,rest_minutes=5))
            self.assertEqual(queue.state(db)['max_seconds'],360)
            self.assertEqual(queue.state(db)['next_allowed_read_at'],now+22+201)
        self.assertEqual(self.client.post(panel.path+'/stop',json={}).json()['status'],'stopped')
        self.assertEqual(self.client.post(panel.path+'/start',json={}).status_code,404)

    def test_hard_stop_before_lease_expires(self):
        now=time.time()
        with jobs.transaction() as db:
            owner=queue.acquire(db,now,pilot_until=now+90)
            self.assertTrue(queue.active(db,owner,now+89))
            self.assertFalse(queue.active(db,owner,now+90))
            self.assertIsNone(queue.begin(db,owner,'pilot',now+90))
            queue.halt(db,'stopped',owner=owner)
            self.assertIsNone(queue.state(db)['pilot_until'])
        with self.assertRaises(ValueError):
            pilot.deadline_local('2000-01-01T21:00')

    def test_ten_never_overflows_and_timed_batches_can_continue(self):
        rows=[dict(name=str(i),surface='slot',id='',url='') for i in range(25)]
        self.assertEqual(len(pilot.freeze(rows)),10)
        self.assertEqual(len(pilot.freeze(rows,17)),17)
        rows[7]['name']=rows[4]['name']
        self.assertTrue(pilot.freeze(rows)[7]['invalid'])
        current=pilot.Pilot(Path('.'),time.time()+3600,timed=True)
        self.assertGreater(current.capacity,10)
        self.assertLessEqual(current.capacity,20)

    def test_reconcile_only_never_replies(self):
        url=pilot.INBOX_URL+'&selected_item_id=123&thread_type=FB_MESSAGE'
        inbound=dict(role='user',id='mid.aa',content='Precio')
        proof=dict(role='assistant',id='mid.bb',content='El libro cuesta $499.')
        item=dict(thread='123',name='Cliente',state='unconfirmed',anchor='mid.aa',
                  text=proof['content'],messages=[inbound],url=url)
        snap=dict(page_id=pilot.PAGE_ID,thread_id='123',name='Cliente',url=url,
                  messages=[inbound,proof,dict(inbound,id='mid.cc',content='Gracias')])
        with patch('arepo_transport.send_text') as send:
            result=pilot.reconcile_only(item,snap)
            self.assertEqual((result['state'],result['receipt']),('sent','mid.bb'))
            self.assertEqual(pilot.reconcile_only(result,snap),result)
            for mismatch in (dict(name='Otro'),dict(thread_id='456'),dict(messages=[inbound]),
                             dict(messages=[inbound,dict(proof,id='temp')]),
                             dict(messages=[inbound,dict(proof,content='El libro cuesta $599.')]),
                             dict(messages=[inbound,proof,dict(proof,id='mid.dd')])):
                self.assertEqual(pilot.reconcile_only(item,snap | mismatch),item)
            send.assert_not_called()

    def test_shift_resumes_only_unresolved_real_threads(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            p=pilot.Pilot(root/'next',time.time()+3600,timed=True,resume=root)
            pilot.write(root/'closed.json',dict(status='stopped',running=False))
            rows=[]
            def save(cid,state,mid,**extra):
                rows.append(dict(name='Persona',surface='row',id='',url=''))
                i=len(rows)
                url=pilot.INBOX_URL+'&selected_item_id='+cid+'&thread_type=FB_MESSAGE'
                pilot.write(root/f'{i:02}.json',dict(step=i,thread=cid,name='Persona',
                    state=state,anchor=mid,url=url,**extra))
            save('123','unconfirmed','mid.a',text='Hola',messages=[])
            save('456','sent','mid.b',receipt='mid.1')
            save('789','deferred','mid.c')
            save('123','kept','mid.2',messages=[dict(id='mid.a',role='user'),
                dict(id='mid.2',role='assistant',content='Hola')])
            save('789','deferred','mid.d')
            save('234','unconfirmed','mid.e',text='Otro',messages=[])
            pilot.write(root/'targets.json',rows)
            with patch('arepo_transport.send_text') as send:
                tasks=p.pending_turns()
                self.assertEqual([(t['id'],r['anchor']) for t,r in tasks],[('789','mid.d'),('234','mid.e')])
                self.assertEqual(p.uncertain_threads,{'234'})
                self.assertIn(('456','mid.b'),p.seen_messages)
                self.assertTrue(all(t['fixed_id'] for t,r in tasks))
                send.assert_not_called()
            pilot.write(root/'closed.json',dict(status='stopped',running=True))
            with self.assertRaises(ValueError):
                p.pending_turns()

    def test_scan_only_never_reads_an_approval_or_sends(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            read=pilot.Pilot(root,time.time()+3600,timed=True,scan_only=True)
            snap=dict(thread_id='123',name='Prueba',url=pilot.INBOX_URL,
                      messages=[dict(id='mid.1',role='user',content='Busco un libro')])
            pilot.write(root/'review-01.json',dict(thread='123',anchor='mid.1',step=1,text='No enviar'))
            with patch.object(pilot,'context',return_value=({'status':'Revisar título','reason':'Prueba'},[])), \
                    patch.object(pilot,'load',side_effect=AssertionError('No leer decisiones')), \
                    patch('arepo_transport.send_text') as send:
                read.handle(None,None,1,snap,None)
                send.assert_not_called()
            self.assertEqual(pilot.load(root/'01.json')['state'],'deferred')
            self.assertTrue(pilot.load(root/'01.json')['scan_only'])
            with self.assertRaises(ValueError):
                pilot.Pilot(root,time.time()+3600,previous=root,timed=True,scan_only=True)

    def test_uncertainty_requires_manual_absence_and_an_identical_new_read(self):
        inbound=dict(role='user',id='mid.in',content='La misma edición')
        item=dict(step=4,thread='123',name='Prueba',time=1,state='unconfirmed',
                  anchor='mid.in',text='Gracias',messages=[inbound])
        snap=dict(page_id=pilot.PAGE_ID,thread_id='123',name='Prueba',messages=[inbound],
                  url=pilot.INBOX_URL+'&selected_item_id=123&thread_type=FB_MESSAGE')
        verified=dict(item,checked=902,observed_absent=True)
        self.assertTrue(pilot.verified_absence(item,snap,verified,1000))
        for proof in (None,{},dict(verified,observed_absent=False),dict(verified,anchor='other'),
                      dict(verified,text='otro'),dict(verified,checked=2)):
            self.assertFalse(pilot.verified_absence(item,snap,proof,1000))
        self.assertFalse(pilot.verified_absence(item,snap,verified,1900))
        for change in (dict(previous_attempt=1),dict(receipt='mid.done'),dict(state='sent')):
            self.assertFalse(pilot.verified_absence(item|change,snap,verified,1000))
        for new in (dict(role='assistant',content='Gracias',id='mid.done'),dict(inbound,id='mid.new')):
            self.assertFalse(pilot.verified_absence(item,dict(snap,messages=[inbound,new]),verified,1000))
