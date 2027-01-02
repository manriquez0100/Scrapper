"""Integration tests with an offline SQLite catalog, fake thread and fake transport."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from threading import Event
from fastapi import HTTPException
import arepo_requests as jobs
import arepo_dispatch as runner
import arepo_evidence as evidence
import arepo_transport as transport
import meta_incremental as queue
import meta_turns
from scrappers.meta_inbox import PAGE_ID


class Delivery(unittest.TestCase):
    def setUp(self):
        root=self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(jobs,'DB',Path(root)/'db.sqlite3'))
        self.enterContext(patch.dict(os.environ,AREPO_PILOT='1'))
        self.flags={'enabled':True,'auto_send_enabled':True}
        self.enterContext(patch.object(jobs.stages,'transport',lambda:self.flags))
        self.enterContext(patch.object(meta_turns,'guard'))
        self.catalog=self.enterContext(patch.object(runner.flow,'refresh_catalog'))
        self.snap=dict(page_id=PAGE_ID,thread_id='42',name='Test',messages=[
            dict(role='user',id='mid.in',content='Busco El bosque y El mar')])
        self.reader=SimpleNamespace(excluded_ids=set(),stop_event=Event(),
            read_conversation=lambda *_:self.snap,
            profiles=lambda:{'clients':{'meta:'+PAGE_ID+':42':{'meta':self.snap}}})
        meta_turns.initialize(self.reader)
        with jobs.transaction() as db:
            self.reader.owner=queue.acquire(db,time.time())
            db.execute('UPDATE meta_reader SET dispatch=1')
        self.log=[]
        self.enterContext(patch.object(transport,'send_photo',self.photo))
        self.enterContext(patch.object(transport,'send_text',self.text))
        self.enterContext(patch.object(transport,'send_public',self.public))

    def add(self,title='El bosque',photos=0,price=400,public=False,chat='42'):
        if public:
            chat='fb-123'
        event=f'{PAGE_ID}:{chat}:'+('123' if public else 'mid.in')
        body=jobs.Intake(origin='messenger',event=event,conversation=chat,customer='Test',
            title=title,preferences='comment_id 123' if public else '')
        book=jobs.QuoteBook(title=title,author='Autor',seller_name='Librería',cost=200,price=price,
            url='https://example.org/book',image_urls=[f'https://example.org/{i}.jpg' for i in range(photos)],
            edition='Primera edición',condition='Nuevo',format='Tapa dura',delivery_unit='semanas',
            delivery_from=1,delivery_to=2,confirmed=True,stock=1)
        with jobs.transaction() as db:
            key=jobs.register_one(db,body)['id']
            payload=book.catalog_payload()
            db.execute("INSERT INTO publication_outbox(book_id,payload,state) VALUES(?,?,'verified')",
                       (key,json.dumps(payload)))
            db.execute("""UPDATE customer_requests SET state='published',public_url=?,result=?,
                found=?,published=?,book_id=? WHERE id=?""",(evidence.STORE+key+'/',book.model_dump_json(),
                time.time(),time.time(),key,key))
            if public:
                db.execute("INSERT OR IGNORE INTO ad_comments VALUES('123','','Test','Test · Busco El bosque y El mar',0,0)")
                db.execute("""INSERT OR IGNORE INTO comment_routes VALUES('123',
                  'https://www.facebook.com/permalink.php?story_fbid=112&id=100064161546206&comment_id=123',?)""",(time.time(),))
        return key

    def post(self,kind,permit,**data):
        self.assertTrue(permit())
        self.log.append(kind)
        self.snap={**self.snap,'messages':self.snap['messages']+[
            dict(id='mid.out'+str(len(self.log)),role='assistant',**data)]}
        return self.snap

    def photo(self,driver,reader,snap,url,permit):
        return self.post('photo',permit,image_attachment=True,content='')

    def text(self,driver,reader,snap,text,permit):
        return self.post('quote',permit,content=text.replace('📖','').replace('🚚','').replace('💰',''))

    def public(self,driver,reader,cid,author,text,permit):
        self.assertTrue(permit())
        self.log.append('public')
        return [('987',cid,'Los libros de la buena memoria',text,1)]

    def run_turn(self,chat='42'):
        with patch.object(evidence,'read_direct'):
            runner.execute(self.reader,None,chat,lambda s:None)

    def state(self,key):
        with jobs.transaction(read=True) as db:
            return dict(db.execute("SELECT * FROM delivery_tasks WHERE request=?",(key,)).fetchone())

    def test_historical_triage_dry_run_and_restart(self):
        # A real QuoteBook has no Firestore availability/priceIncludesShipping keys.
        first=self.add(photos=1)
        second=self.add('El mar',chat='43')
        held=self.add('El bosque',public=True,price=1700)
        broken=self.add('El mar',public=True)
        now=time.time()
        with jobs.transaction() as db:
            # Starting a search is not a submit attempt.
            db.execute("UPDATE customer_requests SET started=?",(now-90000,))
            db.execute("UPDATE delivery_tasks SET created=? WHERE request=?",(now-90000,first))
            db.execute("UPDATE publication_outbox SET payload=json_set(payload,'$.stock',0) WHERE book_id=?",(broken,))
        with jobs.transaction(read=True) as db:
            counts=runner.triage_pending(db,now)
            self.assertEqual(counts,dict(total=4,eligible=2,review=2,reconcile=0,waiting_route=0,deferred=0))
            self.assertEqual(db.total_changes,0)
        with jobs.transaction() as db:
            self.assertEqual(runner.triage_pending(db,now,apply=True),counts)
            runner.setup(db)
            self.assertEqual(runner.triage_pending(db,now,apply=True),counts)
            self.assertEqual(runner.next_delivery(db,self.reader,now),'42')
        self.assertEqual(self.state(held)['state'],'review')
        self.assertEqual(self.state(broken)['state'],'review')
        self.assertEqual(self.state(first)['attempts'],0)
        self.assertEqual(self.state(second)['attempts'],0)
        self.assertFalse(self.log)
        self.catalog.assert_not_called()
        self.run_turn()
        self.run_turn()
        self.assertEqual(self.log,['photo','quote'])

    def test_dot_delivers_once_with_old_pilot_disabled(self):
        import arepo_dot_queue as dot
        import arepo_autonomy
        key=self.add(photos=1)
        flags=lambda:dict(enabled=True,auto_send_enabled=False)
        with patch.dict(os.environ,AREPO_PILOT='0'),patch.object(dot,'owner',self.reader.owner),patch.object(
                jobs.stages,'transport',lambda:arepo_autonomy.transport(self.reader,flags)):
            self.run_turn()
            self.run_turn()
            self.assertEqual(self.log,['photo','quote'])
            self.assertEqual(self.state(key)['state'],'sent')
            self.assertEqual(jobs.detail(key)['proof'],'mid.out2')
            self.assertEqual(jobs.detail(key)['photos'][0]['message_id'],'mid.out1')

    def test_dot_cannot_transfer_permission_to_another_reader(self):
        import arepo_dot_queue as dot
        import arepo_autonomy
        self.add()
        flags=lambda:dict(enabled=True,auto_send_enabled=False)
        with patch.dict(os.environ,AREPO_PILOT='0'),patch.object(dot,'owner','another'),patch.object(
                jobs.stages,'transport',lambda:arepo_autonomy.transport(self.reader,flags)):
            self.run_turn()
            self.assertEqual(self.log,[])

    def test_rejected_notice_does_not_block_published_quote(self):
        import arepo_dot_queue as dot
        import arepo_autonomy
        key=self.add(photos=2)
        jobs.register(jobs.Intake(origin='messenger',event=f'{PAGE_ID}:43:mid.other',
                                  conversation='43',title='El mar',customer='Test'))
        flags=lambda:dict(enabled=True,auto_send_enabled=False)
        with patch.dict(os.environ,AREPO_PILOT='0'),patch.object(dot,'owner',self.reader.owner),patch.object(
                jobs.stages,'transport',lambda:arepo_autonomy.transport(self.reader,flags)),patch.object(
                dot,'configured',return_value=True),patch.object(dot,'wake',side_effect=OSError('SMTP rejected')):
            dot.tick()
            with jobs.transaction(read=True) as db:
                self.assertEqual(db.execute('SELECT status FROM dot_wakes').fetchone()[0],'failed')
            self.run_turn()
            self.run_turn()
            self.assertEqual(self.log,['photo','photo','quote'])
            self.assertEqual(jobs.detail(key)['proof'],'mid.out3')
            self.assertEqual(self.state(key)['state'],'sent')

    def test_photo_preflight_reason_is_actionable(self):
        key=self.add(photos=1)
        with patch.object(transport,'send_photo',side_effect=transport.TransportError('Falta editor.')):
            self.run_turn()
        task=self.state(key)
        self.assertEqual(task['state'],'retry')
        self.assertEqual(task['reason'],'Foto 1 (antes del envío). Falta editor.')
        board=next(item for item in jobs.board() if item['id']==key)
        self.assertEqual(board['delivery_reason'],task['reason'])
        self.assertEqual(board['delivery_due'],task['due'])
        self.assertFalse(self.log)

    def test_failed_reference_preview_uses_public_gallery_on_next_clean_turn(self):
        key=self.add(photos=2)
        with patch.object(transport,'send_photo',side_effect=transport.TransportError(
                'Meta no confirmó el paso dentro del plazo.')):
            self.run_turn()
        self.assertEqual(self.state(key)['reason'],runner.REFERENCE_PREVIEW_TIMEOUT)
        self.assertFalse(self.log)
        with jobs.transaction() as db:
            db.execute('UPDATE delivery_tasks SET due=0 WHERE request=?',(key,))
        self.run_turn()
        self.run_turn()
        self.assertEqual(self.log,['quote'])
        self.assertIn(jobs.detail(key)['public_url'],self.snap['messages'][-1]['content'])
        self.assertIn('referencia',self.snap['messages'][-1]['content'])
        self.assertEqual(jobs.detail(key)['proof'],'mid.out1')
        self.assertFalse(any(p.get('message_id') for p in jobs.detail(key)['photos']))

    def test_preview_fallback_never_skips_actual_photos(self):
        key=self.add(photos=2)
        with jobs.transaction() as db:
            db.execute("UPDATE delivery_tasks SET reason=?,attempts=1 WHERE request=?",
                       (runner.REFERENCE_PREVIEW_TIMEOUT,key))
            db.execute("""UPDATE customer_requests SET result=json_set(result,
                '$.verified_photo_urls',json_array('https://example.org/0.jpg')) WHERE id=?""",(key,))
        self.run_turn()
        self.assertEqual(self.log,['photo','photo','quote'])

    def test_priority_reconciles_before_new_submits_and_preserves_backoff(self):
        fresh=self.add()
        unknown=self.add('El mar',chat='43')
        delayed=self.add('El mar',chat='44')
        now=time.time()
        with jobs.transaction() as db:
            db.execute("UPDATE delivery_tasks SET state='uncertain',due=?,attempts=1 WHERE request=?",
                       (now-1,unknown))
            db.execute("UPDATE delivery_tasks SET state='retry',due=?,attempts=1 WHERE request=?",
                       (now+100,delayed))
            summary=runner.triage_pending(db,now,apply=True)
            self.assertEqual((summary['eligible'],summary['deferred'],summary['reconcile']),(1,1,1))
            self.assertEqual(runner.next_delivery(db,self.reader,now),'43')
        self.assertEqual(self.state(unknown)['state'],'uncertain')
        self.assertEqual(self.state(delayed)['due'],now+100)
        self.assertEqual(self.state(fresh)['attempts'],0)

    def test_held_request_cannot_send_even_if_hold_arrives_after_triage(self):
        key=self.add(photos=1)
        with patch.object(runner,'held',return_value=True):
            with jobs.transaction(read=True) as db:
                self.assertEqual(runner.triage_pending(db,time.time())['review'],1)
            self.run_turn()
        self.assertEqual(self.state(key)['state'],'review')
        self.assertFalse(self.log)

    def test_existing_manual_delivery_reconciled_without_sending_photos_or_text(self):
        key=self.add(photos=1)
        with jobs.transaction(read=True) as db:
            quote=runner.group_text(db,[jobs.get(db,key)])
        self.snap['messages'].extend([
            dict(role='assistant',id='mid.photo',content='',image_attachment=True),
            dict(role='assistant',id='mid.actual',content=quote.replace('🚚','')),
            dict(role='user',id='mid.thanks',content='Muchas gracias')])
        self.run_turn()
        self.run_turn()
        self.assertFalse(self.log)
        with jobs.transaction(read=True) as db:
            self.assertEqual(jobs.get(db,key)['proof'],'mid.actual')
            self.assertEqual(jobs.get(db,key)['state'],'sent')
            self.assertFalse(db.execute('SELECT 1 FROM photo_receipts').fetchone())

    def test_batch_and_proofs(self):
        first=self.add(photos=2)
        other=self.add('El mar',photos=1)
        self.run_turn()
        self.assertEqual(self.log,['photo']*3+['quote'],self.state(first))
        self.run_turn()
        self.assertEqual(len(self.log),4)
        with jobs.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM photo_receipts').fetchone()[0],3)
            for key in (first,other):
                self.assertEqual(jobs.get(db,key)['proof'],'mid.out4')
                self.assertEqual(jobs.get(db,key)['state'],'sent')

    def test_ambiguous_click_reconciles_only(self):
        key=self.add()
        def timeout(*args):
            self.text(*args)
            raise TimeoutError()
        with patch.object(transport,'send_text',timeout):
            self.run_turn()
        self.assertEqual(self.state(key)['state'],'uncertain')
        with jobs.transaction() as db:
            db.execute('UPDATE delivery_tasks SET due=0')
        self.snap['messages'].append(dict(role='user',id='mid.after',content='Gracias'))
        self.run_turn()
        self.assertEqual(self.state(key)['state'],'sent')
        self.assertEqual(self.log,['quote'])

    def test_interrupted_photo_keeps_fence(self):
        key=self.add(photos=1)
        def interrupted(*args):
            self.photo(*args)
            raise TimeoutError()
        with patch.object(transport,'send_photo',interrupted):
            self.run_turn()
        with jobs.transaction() as db:
            db.execute("UPDATE delivery_tasks SET due=0")
            db.execute("UPDATE delivery_fence SET expires=0")
        self.run_turn()
        self.assertEqual(self.log,['photo'])
        self.assertEqual(self.state(key)['state'],'uncertain')

    def test_limit_and_explicit_approval(self):
        key=self.add(price=1501)
        self.run_turn()
        self.assertFalse(self.log)
        with jobs.transaction() as db:
            with self.assertRaises(HTTPException):
                runner.approve(db,key,runner.ExceptionApproval(book_id=key,price=1600,authorized=True))
            runner.approve(db,key,runner.ExceptionApproval(book_id=key,price=1501,authorized=True))
        self.run_turn()
        self.assertEqual(self.log,['quote'],self.state(key))

    def test_public_uses_one_reply_for_both_books(self):
        self.reader.profiles=lambda:{'clients':{}}
        key=self.add(public=True,photos=2)
        second=self.add('El mar',public=True)
        self.run_turn('fb-123')
        self.assertEqual(self.log,['public'],self.state(key))
        for k in (key,second):
            self.assertEqual(self.state(k)['state'],'sent')
        with jobs.transaction() as db:
            self.assertEqual(jobs.get(db,key)['proof'],'987')
            self.assertEqual(jobs.get(db,second)['proof'],'987')

    def test_public_waits_for_exact_route_and_checks_it_once_before_posting(self):
        self.reader.profiles=lambda:{'clients':{}}
        key=self.add(public=True)
        with jobs.transaction() as db:
            route=db.execute("SELECT url FROM comment_routes WHERE cid='123'").fetchone()[0]
            db.execute("DELETE FROM comment_routes WHERE cid='123'")
        self.run_turn('fb-123')
        self.assertEqual(self.state(key)['state'],'waiting_route')
        self.assertEqual(self.state(key)['attempts'],0)
        with jobs.transaction() as db:
            db.execute("INSERT INTO comment_routes VALUES('1234',?,0)",(route+'4',))
            self.assertIsNone(runner.next_delivery(db,self.reader,time.time()+86400))
            db.execute("INSERT INTO comment_routes VALUES('123',?,0)",(route,))
            self.assertEqual(runner.next_delivery(db,self.reader,time.time()),'fb-123')
        self.assertFalse(self.log)
        with patch.object(evidence,'read_direct') as read:
            runner.execute(self.reader,None,'fb-123',lambda s:None)
            read.assert_called_once_with(None,route,'123')
        self.run_turn('fb-123')
        self.assertEqual(self.log,['public'])
        self.assertEqual(self.state(key)['state'],'sent')

    def test_missing_public_link_does_not_consume_a_browser_turn(self):
        held=self.add(public=True)
        ready=self.add('El mar')
        with jobs.transaction() as db:
            db.execute("DELETE FROM comment_routes WHERE cid='123'")
            before=queue.state(db)
        with jobs.transaction(read=True) as db:
            self.assertEqual(runner.next_delivery(db,self.reader,time.time()),'42')
        with jobs.transaction() as db:
            self.assertEqual(meta_turns.task(db,before,self.reader,time.time()),('delivery','42'))
            self.assertEqual(queue.state(db),before)
        self.assertEqual(self.state(held)['state'],'waiting_route')
        self.assertEqual(self.state(held)['attempts'],0)
        self.assertEqual(self.state(ready)['state'],'queued')

    def test_route_recovery_on_restart_preserves_other_reviews_and_claims(self):
        key=self.add(public=True)
        other=self.add('El mar',public=True)
        with jobs.transaction() as db:
            db.execute("UPDATE delivery_tasks SET state='review',due=NULL,reason=?",(runner.MISSING_ROUTE,))
            db.execute("UPDATE delivery_tasks SET reason='Revisar identidad' WHERE request=?",(other,))
            db.execute("INSERT INTO public_claims VALUES(?,'123',?)",(key,time.time()))
            runner.setup(db)
            self.assertIsNone(runner.next_delivery(db,self.reader,time.time()))
            db.execute("DELETE FROM public_claims WHERE request=?",(key,))
            runner.setup(db)
        self.assertEqual(self.state(key)['state'],'queued')
        self.assertEqual(self.state(other)['state'],'review')
        self.assertFalse(self.log)

    def test_public_private_conflict(self):
        key=self.add(public=True)
        self.run_turn('fb-123')
        self.assertEqual(self.state(key)['state'],'review')
        self.assertIn('private_context',self.state(key)['reason'])
        self.assertFalse(self.log)

    def test_disabled_no_side_effects_and_one_task(self):
        key=self.add()
        self.flags['auto_send_enabled']=False
        self.run_turn()
        with jobs.transaction() as db:
            db.execute("UPDATE customer_requests SET state='notified'")
            runner.setup(db)
            self.assertEqual(db.execute('SELECT count(*) FROM delivery_tasks').fetchone()[0],1)
        self.assertEqual(self.state(key)['state'],'queued')
        self.assertFalse(self.log)

    def test_changed_context(self):
        key=self.add()
        self.snap['messages'].append(dict(role='user',id='mid.after',content='Ya pagué'))
        self.run_turn()
        self.assertEqual(self.state(key)['state'],'review')
        self.assertFalse(self.log)

    def test_terms_change_blocks_delivery(self):
        key=self.add()
        self.catalog.side_effect=HTTPException(409,'Cambió el stock')
        self.run_turn()
        self.assertEqual(self.state(key)['state'],'review')
        self.assertFalse(self.log)

    def test_private_partial_after_photo_price_changes(self):
        changed=self.add(photos=1)
        ready=self.add('El mar',photos=1)
        def refresh(keys,verify_only):
            if keys==[changed] and len(self.log)==2:
                raise HTTPException(409,'Cambió el precio')
        self.catalog.side_effect=refresh
        self.run_turn()
        self.assertEqual(self.log,['photo','photo','quote'])
        self.assertNotIn(changed,self.snap['messages'][-1]['content'])
        self.assertIn(ready,self.snap['messages'][-1]['content'])
        self.assertEqual(self.state(changed)['state'],'review')
        self.assertEqual(self.state(ready)['state'],'sent')
        with jobs.transaction(read=True) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM photo_receipts').fetchone()[0],2)
            self.assertFalse(jobs.get(db,changed)['proof'])
        self.run_turn()
        self.assertEqual(len(self.log),3)

    def test_private_partial_temporary_failure_skips_unverified_photos(self):
        held=self.add(photos=2)
        ready=self.add('El mar')
        def refresh(keys,verify_only):
            if held in keys:
                raise HTTPException(503,'Catálogo temporalmente inaccesible')
        self.catalog.side_effect=refresh
        self.run_turn()
        self.assertEqual(self.log,['quote'])
        self.assertEqual(self.state(held)['state'],'retry')
        self.assertEqual(self.state(ready)['state'],'sent')
        self.assertNotIn(held,self.snap['messages'][-1]['content'])
        self.catalog.side_effect=None
        with jobs.transaction() as db:
            db.execute('UPDATE delivery_tasks SET due=0 WHERE request=?',(held,))
        self.run_turn()
        self.assertEqual(self.log,['quote','photo','photo','quote'])
        self.assertEqual(self.state(held)['state'],'sent')
        self.assertNotIn(ready,self.snap['messages'][-1]['content'])

    def test_public_partial_omits_changed_first_title(self):
        self.reader.profiles=lambda:{'clients':{}}
        changed=self.add(public=True)
        ready=self.add('El mar',public=True)
        def refresh(keys,verify_only):
            if changed in keys:
                raise HTTPException(409,'Cambió el stock')
        self.catalog.side_effect=refresh
        self.run_turn('fb-123')
        self.assertEqual(self.log,['public'],self.state(ready))
        self.assertEqual(self.state(changed)['state'],'review')
        self.assertEqual(self.state(ready)['state'],'sent')
        with jobs.transaction(read=True) as db:
            body=db.execute("SELECT body FROM ad_comments WHERE id='987'").fetchone()[0]
            self.assertIn(ready,body)
            self.assertNotIn(changed,body)
            self.assertFalse(jobs.get(db,changed)['proof'])

    def test_photo_receipt_after_timeout_advances_exact_book(self):
        first=self.add()
        other=self.add('El mar',photos=1)
        def interrupted(*args):
            self.photo(*args)
            raise TimeoutError()
        with patch.object(transport,'send_photo',interrupted):
            self.run_turn()
        with jobs.transaction() as db:
            a=db.execute('SELECT * FROM meta_attempts').fetchone()
            self.assertEqual(json.loads(a['members']),[other])
            self.assertEqual(a['before_id'],'mid.in')
            db.execute('INSERT INTO photo_receipts VALUES(?,?,?,?,?)',(other,0,'42','mid.out1',time.time()))
            db.execute('UPDATE delivery_tasks SET due=0')
        self.run_turn()
        self.assertEqual(self.log,['photo','quote'])
        with jobs.transaction(read=True) as db:
            for k in (first,other):
                self.assertEqual(jobs.get(db,k)['proof'],'mid.out2')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM meta_attempts').fetchone()[0],0)

    def test_old_outgoing_before_anchor_is_not_proof_of_new_attempt(self):
        key=self.add()
        with jobs.transaction() as db:
            row=jobs.get(db,key)
            text=runner.group_text(db,[row])
            runner.attempt(db,[row],'quote',-1,text,'mid.in')
        self.snap['messages'].insert(0,dict(role='assistant',id='mid.old',content=text))
        self.run_turn()
        self.assertFalse(self.log)
        self.assertEqual(self.state(key)['state'],'uncertain')

    def test_unapproved_sibling_does_not_block_public_delivery(self):
        self.reader.profiles=lambda:{'clients':{}}
        first=self.add(public=True,price=1500)
        other=self.add('El mar',public=True,price=1650)
        with jobs.transaction() as db:
            runner.hold_unapproved(db,time.time())
            self.assertEqual(runner.next_delivery(db,self.reader,time.time()),'fb-123')
        self.run_turn('fb-123')
        self.assertEqual(self.log,['public'])
        self.assertEqual(self.state(first)['state'],'sent')
        self.assertEqual(self.state(other)['state'],'review')
        with jobs.transaction(read=True) as db:
            body=db.execute("SELECT body FROM ad_comments WHERE id='987'").fetchone()[0]
            self.assertNotIn(other,body)
            self.assertNotIn('1,650',body)
            self.assertIsNone(runner.next_delivery(db,self.reader,time.time()))

    def test_pause_and_reauthorize_read_never_arms_dispatch(self):
        self.add()
        with jobs.transaction() as db:
            queue.halt(db,'paused',owner=self.reader.owner)
            self.reader.owner=queue.acquire(db,time.time())
            self.assertFalse(runner.enabled(db))
        self.run_turn()
        self.assertFalse(self.log)

    def test_legacy_reservation_cannot_compete_with_dispatch(self):
        import asyncio
        key=self.add()
        with patch.object(evidence,'reader',self.reader),self.assertRaises(HTTPException) as err:
            asyncio.run(jobs.private_action(key,None))
        self.assertEqual(err.exception.status_code,409)
        self.run_turn()
        self.assertEqual(self.log,['quote'])

    def test_wrong_live_profile_is_not_written_over(self):
        self.add()
        old=dict(self.snap,name='Otra persona')
        self.reader.profiles=lambda:{'clients':{'meta:'+PAGE_ID+':42':{'meta':old}}}
        runner.execute(self.reader,None,'42',lambda _:self.fail('Se guardó una identidad incompatible'))
        self.assertFalse(self.log)

    def test_stop_between_photo_and_text_prevents_submit(self):
        self.add(photos=1)
        def stop(*args):
            result=self.photo(*args)
            self.reader.stop_event.set()
            return result
        with patch.object(transport,'send_photo',stop):
            self.run_turn()
        self.assertEqual(self.log,['photo'])
        self.reader.stop_event.clear()
        self.run_turn()
        self.assertEqual(self.log,['photo','quote'])
