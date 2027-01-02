import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import arepo_requests as a


class Pilot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = patch.object(a,'DB',Path(tmp.name)/'requests.db')
        db.start()
        self.addCleanup(db.stop)
        app = FastAPI()
        app.include_router(a.router)
        import arepo_evidence
        app.include_router(arepo_evidence.router)
        self.c = TestClient(app)
        self.path='/arepo/requests'
        self.body=dict(origin='deep',event='request1',title='Un libro')
        self.key=self.c.post(self.path,json=self.body).json()['id']
        self.url=self.path+'/'+self.key

    def observed(self,book):
        data={k:book[k] for k in a.offers.Observation.model_fields if k not in ('variant','checked')}
        return dict(book,observation=dict(data,variant='copy-1',checked=a.time.time()))

    def test_previous_schema_and_invalid_observation(self):
        url,_=self.published_chat([])
        with a.transaction() as db:
            db.execute('DROP TABLE replacements')
            db.execute('PRAGMA user_version=11')
        book=self.c.get(url).json()['result']
        with a.transaction() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],12)
        data=self.observed(book)
        data['observation']['stock']=0
        self.assertEqual(self.c.post(url+'/revalidate',json=data).status_code,422)
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
        self.assertEqual(self.c.post(url+'/reject-offer',headers={'Origin':'https://example.org'}).status_code,403)

    def test_exact_variant_and_format(self):
        self.test_saved()
        book=self.c.get(self.url).json()['result']
        row=self.c.post(self.path,json=dict(self.body,event='ovni',isbn='978-1',edition='Tapa dura')).json()
        path=self.path+'/'+row['id']+'/results'
        book.update(isbn='9781',seller_name='Amazon',url='https://amazon.example/book')
        self.assertEqual(self.c.post(path,json=book).status_code,422)
        offer=self.observed(book)
        offer['observation']['condition']='Usado'
        self.assertEqual(self.c.post(path,json=offer).status_code,422)
        offer['condition']='Usado'
        self.assertEqual(self.c.post(path,json=offer).status_code,200)

    def test_stage_switches_and_history(self):
        import arepo_stages as stages
        route=self.path+'/stages/settings'
        initial=self.c.get(route).json()
        self.assertEqual(initial,dict.fromkeys(stages.DRAFTS,True))
        for key in initial:
            self.assertEqual(self.c.put(route+'/'+key,json={'enabled':False}).json(),dict(initial,**{key:False}))
            self.assertFalse(self.c.get(route).json()[key])
            self.assertTrue(self.c.put(route+'/'+key,json={'enabled':True}).json()[key])
        self.assertEqual(self.c.put(route+'/bad',json={'enabled':True}).status_code,404)
        self.assertEqual(self.c.put(route+'/quote',json={'enabled':'true'}).status_code,422)
        self.assertEqual(self.c.put(route+'/quote',json={'enabled':False},headers={'origin':'https://example.invalid'}).status_code,403)
        history=[]
        profile={'meta':{'messages':history,'thread_id':'123'}}
        async def load():
            return {'clients':{'meta:123':profile}}
        with patch.object(a,'load_profiles',load):
            for msg,expected in [('Hola','welcome'),('Busco un libro','intake'),('¿Precio?','intake'),('Lo quiero','intent'),('Ya pagué',''),('Adjunto comprobante','')]:
                history.extend([{'role':'assistant','content':'respuesta'},{'role':'user','content':msg}])
                data=self.c.get(self.path+'/stages/context/123').json()
                self.assertEqual(data['stage'],expected or None)
                self.assertFalse(data['send_authorized'])
                self.assertTrue(data['draft'])
                if expected:
                    self.c.put(route+'/'+expected,json={'enabled':False})
                    self.assertTrue(self.c.get(self.path+'/stages/context/123').json()['manual'])
                    self.c.put(route+'/'+expected,json={'enabled':True})
                else:
                    self.assertTrue(data['manual'])
            history[-1]['content']='¿Precio?'
            self.assertEqual(stages.classify(profile,True),'quote')

    def test_paid_drafts(self):
        from arepo_stages import followup
        order=dict(mode='live',id='synthetic',paymentStatus='approved',paidAt=123,paymentId='receipt',fulfillmentStatus='new')
        self.assertTrue(followup(order,True)['draft'])
        self.assertFalse(followup(order,True)['send_authorized'])
        self.assertFalse(followup(order,False)['draft'])
        for key,val in [('mode','test'),('paymentReview',True),('paymentStatus','refunded'),('paidAt',None),('paymentId','')]:
            self.assertIsNone(followup(dict(order,**{key:val}),True))

    def test_meta_stage_guards(self):
        import os
        flags=dict(enabled=True,auto_send_enabled=True)
        profile=dict(meta=dict(thread_id='t',messages=[dict(role='user',content='Hola')]))
        with patch.dict(os.environ,AREPO_PILOT='1'):
            self.assertTrue(a.stages.meta_allowed(profile,flags))
            self.assertFalse(a.stages.meta_allowed(profile,dict(flags,excluded_thread_ids=['t'])))
            self.assertFalse(a.stages.meta_allowed(profile,dict(flags,auto_send_enabled=False)))
            self.c.put(self.path+'/stages/settings/welcome',json={'enabled':False})
            self.assertFalse(a.stages.meta_allowed(profile,flags))
            profile['meta']['messages'][0]['content']='Quiero comprar el libro'
            self.assertTrue(a.stages.meta_allowed(profile,flags))
            self.c.put(self.path+'/stages/settings/intent',json={'enabled':False})
            self.assertFalse(a.stages.meta_allowed(profile,flags))
            profile['meta']['messages'][0]['content']='Busco el libro'
            self.assertTrue(a.stages.meta_allowed(profile,flags))
            self.c.put(self.path+'/stages/settings/intake',json={'enabled':False})
            self.assertFalse(a.stages.meta_allowed(profile,flags))
            self.assertEqual(self.c.post(self.path+'/abc/triage',json={'reason':'manual'}).status_code,409)

    def test_pause_reserved_quote(self):
        url,_=self.published_chat([])
        token=self.c.post(url+'/delivery-claim').json()['token']
        switch=self.path+'/stages/settings/quote'
        self.c.put(switch,json={'enabled':False})
        self.assertEqual(self.c.post(url+'/delivery-start',json={'token':token}).status_code,409)
        with a.transaction(read=True) as db:
            self.assertIsNone(db.execute('select started from delivery_fence where token=?',(token,)).fetchone()[0])
        self.c.put(switch,json={'enabled':True})
        self.assertEqual(self.c.post(url+'/delivery-start',json={'token':token}).status_code,200)
        self.assertEqual(self.c.post(url+'/delivery-start',json={'token':token}).status_code,409)

    def test_old_verified_quote_can_reserve_without_age_limit(self):
        url,messages=self.published_chat([])
        row=self.c.get(url).json()
        with a.transaction() as db:
            db.execute('UPDATE customer_requests SET found=found-86400')
        self.assertIn(row['id'],self.c.get(self.path+'/queues/ready').json()['delivery'])
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,200)
        self.assertIn(row['id'],self.c.get(self.path+'/queues/ready').json()['reserved'])
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)

    def test_revalidate_before_reserving(self):
        import arepo_publisher as worker
        url,messages=self.published_chat([])
        row=self.c.get(url).json()
        with a.transaction() as db:
            db.execute('UPDATE customer_requests SET found=NULL')
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
        self.assertIn(row['id'],self.c.get(self.path+'/queues/ready').json()['verification'])
        book=dict(row['result'],delivery_from=7,delivery_to=9,delivery_unit='días naturales',price=470)
        self.assertEqual(self.c.post(url+'/revalidate',json=self.observed(book)).status_code,200)
        with patch.object(worker,'publish') as publish,patch.object(worker,'verify',side_effect=[False,True]):
            worker.tick('publication')
            self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
            with a.transaction() as db:
                db.execute('UPDATE publication_outbox SET retry=0')
            worker.tick('publication')
            self.assertEqual(publish.call_args.args[1],row['book_id'])
        self.assertEqual(self.c.get(self.path+'/queues/ready').json()['delivery'],[row['id']])
        token=self.c.post(url+'/delivery-claim').json()['token']
        plan=self.c.post(url+'/delivery-start',json={'token':token}).json()
        self.assertEqual(self.c.get(self.path+'/queues/ready').json()['reserved'],[row['id']])
        self.assertIn('7 a 9 días naturales desde el registro de su pedido',plan['text'])
        self.assertIn('$470',plan['text'])
        self.assertEqual(self.c.get(url).json()['public_url'],row['public_url'])

    def test_replacement_after_photo(self):
        url,messages=self.published_chat(['https://example.org/a.jpg'])
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'photo')
        messages.append(dict(role='attachment',id='mid.photo',image_attachment=True))
        receipt=dict(position=0,conversation='42',message_id='mid.photo',verified_outgoing=True)
        self.assertEqual(self.c.post(url+'/photo-sent',json=receipt).status_code,200)
        new=self.c.post(url+'/reject-offer').json()['id']
        self.assertEqual(new,self.c.post(url+'/reject-offer').json()['id'])
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
        book=self.c.get(url).json()['result']
        path=self.path+'/'+new+'/results'
        self.assertEqual(self.c.post(path,json=book).status_code,409)
        book.update(condition='Usado',image_urls=['https://example.org/b.jpg'])
        self.assertEqual(self.c.post(path,json=book).status_code,200)
        import arepo_publisher as worker
        with patch.object(worker,'publish'),patch.object(worker,'verify',return_value=True):
            worker.tick('publication')
        self.assertEqual(self.c.get(self.path+'/'+new+'/reply').json()['image_url'],book['image_urls'][0])
        with a.transaction() as db:
            self.assertEqual(db.execute('SELECT message FROM photo_receipts').fetchone()[0],'mid.photo')


    def test_integration_protocol(self):
        url,messages=self.published_chat([])
        for _ in range(2):
            self.assertEqual(self.c.get(url+'/reply').json()['step'],'quote')
        claim=self.c.post(url+'/delivery-claim').json()
        self.assertIn('token',claim)
        self.assertNotIn('text',claim)
        self.assertEqual(self.c.post(url+'/reject-offer').status_code,409)
        token={'token':claim['token']}
        plan=self.c.post(url+'/delivery-start',json=token).json()
        self.assertEqual(plan['step'],'quote')
        self.assertEqual(self.c.post(url+'/delivery-start',json=token).status_code,409)
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
        messages.extend([dict(id='mid.proof',role='assistant',content=plan['text']),
                         dict(id='mid.question',role='user',content='precio?')])
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')
        self.assertEqual(self.c.get(url).json()['proof'],'mid.proof')
        self.assertEqual(self.c.get(self.path+'/metrics/weekly').json()['delivered'],1)


    def test_failure_route_token_and_timeout(self):
        import arepo_evidence as e
        from unittest.mock import AsyncMock
        url,_=self.published_chat([])
        token=self.c.post(url+'/delivery-claim').json()['token']
        self.assertEqual(self.c.post(url+'/delivery-start',json=dict(token=token)).status_code,200)
        with patch.object(e,'reader',object()),patch.object(e,'refresh',AsyncMock()):
            body=dict(token=token,failed_before_submit=True)
            for change in [dict(token='stale'),dict(reason='timeout'),dict(clicked=True),dict(failed_before_submit=False)]:
                self.assertEqual(self.c.post(url+'/delivery-failed',json={**body,**change}).status_code,409)
                self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
            self.assertEqual(self.c.post(url+'/delivery-failed',json=body).json()['step'],'quote')
            self.assertNotEqual(self.c.post(url+'/delivery-claim').json()['token'],token)

    def test_quote_age_does_not_cancel_reservation(self):
        url,_=self.published_chat([])
        token=self.c.post(url+'/delivery-claim').json()['token']
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET found=found-86400")
        self.assertEqual(self.c.post(url+'/delivery-start',json=dict(token=token)).status_code,200)
        self.assertEqual(self.c.post(url+'/delivery-start',json=dict(token=token)).status_code,409)

    def test_missing_verification_between_claim_and_start(self):
        url,_=self.published_chat([])
        token=self.c.post(url+'/delivery-claim').json()['token']
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET found=NULL")
        self.assertEqual(self.c.post(url+'/delivery-start',json=dict(token=token)).status_code,409)
        with a.transaction() as db:
            self.assertIsNone(db.execute('SELECT started FROM delivery_fence').fetchone()[0])

    def test_claim_competition(self):
        from concurrent.futures import ThreadPoolExecutor
        url,_=self.published_chat([])
        with ThreadPoolExecutor(2) as pool:
            statuses=list(pool.map(lambda _:self.c.post(url+'/delivery-claim').status_code,range(2)))
        self.assertEqual(sorted(statuses),[200,409])

    def test_queue_idempotent(self):
        import os,asyncio
        from unittest.mock import AsyncMock
        async def run():
            stop=asyncio.Event()
            async def lookup(criteria):
                self.assertEqual(criteria['query'],'Un libro')
                stop.set()
                return {'books':[{'title':'Un libro'}]}
            with patch.object(a,'local_router') as router, patch.dict(os.environ,AREPO_PILOT='0',AREPO_LOCAL_SEARCH='1'):
                router.find_quote=AsyncMock(side_effect=lookup)
                self.c.post(self.url+'/claim')
                for _ in range(2):
                    self.assertEqual(self.c.post(self.url+'/local-quote').json()['state'],'queued')
                await asyncio.wait_for(a.quote_worker(stop),3)
                self.assertEqual(self.c.post(self.url+'/local-quote').json()['state'],'candidate')
                router.find_quote.assert_awaited_once()
        asyncio.run(run())

    def test_duplicates(self):
        self.assertEqual(self.c.post(self.path,json=self.body).json()['id'],self.key)
        self.assertEqual(self.c.post(self.url+'/claim').status_code,200)
        self.assertEqual(self.c.post(self.url+'/claim').status_code,409)
        self.assertEqual(len(self.c.get(self.path).json()),1)

    def test_saved(self):
        book=dict(title='Un libro',author='Autor',seller_name='Librería',cost=200,price=400,
                  url='https://example.org/book',image_urls=['https://example.org/book.jpg'],
                  condition='Nuevo',format='Tapa dura',delivery_unit='semanas',delivery_from=1,
                  delivery_to=2,confirmed=True,stock=1)
        for _ in range(2):
            r=self.c.post(self.url+'/results',json=book)
            self.assertEqual(r.status_code,200,r.text)
        with a.transaction() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM publication_outbox').fetchone()[0],1)
        self.assertEqual(self.c.get(self.url).json()['result']['price'],400)

    def test_publication(self):
        import arepo_publisher as worker
        self.test_saved()
        with patch.object(worker,'publish',side_effect=[RuntimeError('429'),None]) as publish, patch.object(worker,'verify',side_effect=[False,True]), patch.object(worker,'send_trigger') as mail:
            worker.tick()
            worker.tick()
            self.assertEqual(publish.call_count,1)
            with a.transaction() as db:
                db.execute('UPDATE publication_outbox SET retry=0')
            worker.tick()
            self.assertFalse(self.c.get(self.url).json()['public_url'])
            with a.transaction() as db:
                db.execute('UPDATE publication_outbox SET retry=0')
            worker.tick()
            worker.tick()
            self.assertEqual(publish.call_count,2)
            self.assertEqual(self.c.get(self.url).json()['state'],'published')
            mail.assert_not_called()

    def test_messenger(self):
        import arepo_publisher as worker
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET origin='messenger',conversation='42'")
        self.test_saved()
        with patch.object(worker,'publish'), patch.object(worker,'verify',return_value=True), patch.object(worker,'send_trigger',return_value=True) as send:
            worker.tick()
            worker.tick()
            worker.tick()
            send.assert_called_once()
            payload = send.call_args.args[0]['publication']
            self.assertEqual(payload['book']['price'],400)
            self.assertEqual(payload['public_url'],worker.STORE+'/libro/'+payload['book_id']+'/')
            receipt = dict(public_url=payload['public_url'],conversation='42',message_id='m')
            from unittest.mock import AsyncMock
            with patch.object(a,'load_profiles',AsyncMock(return_value={'clients':{}})):
                self.assertEqual(self.c.post(self.url+'/response-sent',json=receipt).status_code,409)

    def published_chat(self,photos,verified=None):
        import arepo_publisher as worker
        from unittest.mock import AsyncMock
        body=dict(origin='messenger',event='p:42:customer',conversation='42',customer='Test')
        key=self.c.post(self.path,json=body).json()['id']
        url=self.path+'/'+key
        book=dict(title='Un libro',author='Autor',seller_name='Librería',cost=200,price=400,
                  url='https://example.org/book',image_urls=photos,edition='Segunda edición',
                  condition='Nuevo',format='Tapa dura',delivery_unit='semanas',delivery_from=1,
                  delivery_to=2,confirmed=True,stock=1)
        if verified is not None:
            book['verified_photo_urls']=verified
        self.assertEqual(self.c.post(url+'/results',json=book).status_code,200)
        messages=[dict(id='customer',role='user',content='Un libro')]
        profiles={'clients':{'meta:p:42':{'meta':{'messages':messages}}}}
        mock=patch.object(a,'load_profiles',AsyncMock(return_value=profiles))
        mock.start()
        self.addCleanup(mock.stop)
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        with patch.object(worker,'publish'),patch.object(worker,'verify',return_value=True),patch.object(worker,'send_trigger',return_value=True):
            worker.tick()
            worker.tick()
        return url,messages

    def linked_comment(self,photos):
        from scrappers.meta_inbox import PAGE_ID,DEFAULT_URL
        url,messages=self.published_chat(photos)
        key=url.split('/')[-1]
        event=f'{PAGE_ID}:42:123'
        with a.transaction() as db:
            data=dict(event=event,preferences='comment_id 123',conversation='42',origin='messenger',title='Un libro')
            db.execute("UPDATE customer_requests SET title='Un libro',details=? WHERE id=?",(a.json.dumps(data),key))
            db.execute("INSERT INTO ad_comments VALUES('123','','Test','Test · Un libro de Autor',0,0)")
        messages[:]=[dict(id='mid.old',role='user',content='¿Tienen un libro de Autor?'),
                     dict(id='mid.in',role='user',content='Un libro de Autor'),
                     dict(id='mid.ack',role='assistant',content='Con gusto le ayudaremos a localizar Un libro.')]
        chat=dict(thread_id='42',page_id=PAGE_ID,url=DEFAULT_URL.replace('100017556138096','42'),
                  name='Test',messages=messages,status='history')
        profiles={'clients':{f'meta:{PAGE_ID}:42':{'meta':chat}}}
        a.load_profiles.return_value=profiles
        return url,chat,profiles

    def test_comment_to_messenger(self):
        url,chat,profiles=self.linked_comment(['https://example.org/photo.jpg'])
        a.reconcile_profiles(profiles)
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'photo')
        details=self.c.get(url).json()['details']
        self.assertEqual(details['messenger_mid'],'mid.in')
        self.assertTrue(details['event'].endswith(':123'))
        photo=dict(conversation='42',position=0,message_id='mid.photo',verified_outgoing=True)
        self.assertEqual(self.c.post(url+'/photo-sent',json=photo).status_code,409)
        chat['messages'].append(dict(role='attachment',id='mid.photo',image_attachment=True))
        self.assertEqual(self.c.post(url+'/photo-sent',json=photo).status_code,200)
        quote=self.c.get(url+'/reply').json()
        self.assertEqual(quote['step'],'quote')
        chat['messages'].append(dict(role='assistant',id='mid.quote',content=quote['text']))
        a.reconcile_profiles(profiles)
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')
        self.assertEqual(self.c.get(url).json()['proof'],'mid.quote')
        receipt=dict(conversation='42',message_id='mid.quote',public_url=quote['public_url'])
        self.assertEqual(self.c.post(url+'/response-sent',json=receipt).json()['state'],'sent')

    def synthetic_comment(self):
        url,chat,profiles=self.linked_comment(['https://example.org/photo.jpg'])
        key=url.split('/')[-1]
        chat['comment_ids']=['123']
        event=chat['page_id']+':fb-123:123'
        with a.transaction() as db:
            db.execute("""UPDATE customer_requests SET conversation='fb-123',
                details=json_set(details,'$.event',?,'$.conversation','fb-123') WHERE id=?""",(event,key))
            db.execute("UPDATE events SET event=? WHERE request=?",(event,key))
        return url,chat,profiles,event

    def test_numeric_comment_two_volumes(self):
        import arepo_evidence as e
        import json
        url,chat,profiles,event=self.synthetic_comment()
        first=url.split('/')[-1]
        old=f'{e.PAGE_ID}:123:123'
        route='https://business.facebook.com/permalink.php?story_fbid=pfbidXYZ&id=100064161546206&comment_id=123'
        self.assertEqual(e.permalink(route.replace('business','fake')),None)
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET conversation='123', details=json_set(details,'$.conversation','123','$.event',?) WHERE id=?",(old,first))
            db.execute("UPDATE events SET event=? WHERE request=?",(old,first))
            db.execute("UPDATE ad_comments SET body='Test · Un libro de Autor' WHERE id='123'")
            db.execute("INSERT INTO ad_comments VALUES('124','123','Los Libros De La Buena Memoria','Buscaremos Un libro. ¿Busca el primer tomo, el segundo o ambos?',1,0)")
            db.execute("INSERT INTO ad_comments VALUES('125','123','Test','Los Libros De La Buena Memoria me encantaría los 2',0,0)")
            db.execute("INSERT INTO comment_routes VALUES('123',?,?)",(e.permalink(route),a.time.time()))
            db.execute("""INSERT INTO customer_requests(id,origin,conversation,customer,title,state,details,book_id,result,public_url)
                SELECT 'second',origin,conversation,customer,title,state,details,'second',result,? FROM customer_requests WHERE id=?""",(e.STORE+'second/',first))
            db.execute("INSERT INTO publication_outbox(book_id,state) VALUES('second','verified')")
            db.execute("UPDATE customer_requests SET found=? WHERE book_id='second'",(a.time.time(),))
            for n,key in enumerate((first,'second'),1):
                title='Un libro, tomo '+str(n)
                db.execute("UPDATE customer_requests SET title=?,result=json_set(result,'$.title',?),details=json_set(details,'$.title',?) WHERE id=?",(title,title,title,key))
            for request in (first,'second'):
                book=a.QuoteBook.model_validate_json(a.get(db,request)['result'])
                payload=book.catalog_payload()
                payload.pop('verified_photo_urls',None)
                db.execute('UPDATE publication_outbox SET payload=? WHERE book_id=?',
                           (a.json.dumps(payload),a.get(db,request)['book_id']))
            a.repair_public(db)
            a.repair_public(db)
            self.assertEqual(a.get(db,first)['conversation'],'fb-123')
            self.assertEqual(a.get(db,'second')['conversation'],'fb-123')
            data=e.public_step(db,first,dict(clients={}),reserve=False)
            self.assertEqual(data['step'],'public_review')
            self.assertEqual(data['requests'],[first,'second'])
            self.assertEqual(data['text'].count('$400'),2)
            a.stages.set_stage(db,'quote',False)
            with self.assertRaises(a.HTTPException):
                e.public_step(db,'second',dict(clients={}))
            self.assertEqual(db.execute('SELECT count(*) FROM public_claims').fetchone()[0],0)
            a.stages.set_stage(db,'quote',True)
            e.public_step(db,'second',dict(clients={}))
            with self.assertRaises(a.HTTPException):
                e.public_step(db,first,dict(clients={}))
        for _ in range(2):
            e.save_comments([('127','123','Los Libros De La Buena Memoria',data['text'],1)])
        for key in (first,'second'):
            self.assertEqual(self.c.get(self.path+'/'+key).json()['proof'],'127')

    def test_mail_uncertainty_only_reserves_the_legacy_notice(self):
        import arepo_publisher as publisher
        url,_=self.published_chat([])
        key=url.split('/')[-1]
        with a.transaction() as db:
            # published_chat has already notified for the first publication.
            db.execute("UPDATE customer_requests SET state='published',published=?,error='' WHERE id=?",(a.time.time(),key))
        with patch.object(publisher,'send_trigger',side_effect=publisher.DeliveryUncertain) as send,patch(
                'arepo_email_trigger.configured',return_value=False):
            publisher.tick('delivery')
            publisher.tick('delivery')
            send.assert_called_once()
        with a.transaction() as db:
            self.assertEqual(db.execute('SELECT status FROM publication_notices ORDER BY published DESC').fetchone()[0],'uncertain')
            self.assertEqual(a.editable(db,key)['error'],'')
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'quote')

    def test_delivery_priority_and_metric(self):
        import arepo_publisher as publisher
        import arepo_service as service
        url,chat,profiles,event=self.synthetic_comment()
        key=url.split('/')[-1]
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET state='published',published=?,error='' WHERE id=?",(a.time.time(),key))
            db.execute("INSERT INTO publication_outbox(book_id,payload) VALUES('waiting','{}')")
            db.execute("UPDATE customer_requests SET state='pending_publication',book_id='waiting',found=? WHERE id=?",(a.time.time(),self.key))
        with patch.object(publisher,'send_trigger',return_value=True) as send, patch.object(publisher,'publish') as publish:
            publisher.tick('delivery')
            send.assert_called_once()
            publish.assert_not_called()
        self.assertEqual(service.status()['delivered_last_hour'],0)
        self.assertEqual(self.c.get(url).json()['state'],'notified')

    def test_public_ack_group_and_receipts(self):
        import arepo_evidence as e
        url,_,_,_=self.synthetic_comment()
        key=url.split('/')[-1]
        route='https://www.facebook.com/permalink.php?story_fbid=112&id=100064161546206&comment_id=123'
        with a.transaction() as db:
            db.execute("INSERT INTO comment_routes VALUES('123',?,?)",(route,a.time.time()))
            db.execute("UPDATE ad_comments SET body='Test · Busco Un libro y No te enojes Pamela' WHERE id='123'")
            db.execute("INSERT INTO ad_comments VALUES('222','123','Los libros de la buena memoria','¡Hola! Ya registramos la búsqueda de sus libros.',1,0)")
            db.execute("""INSERT INTO customer_requests(id,origin,conversation,customer,title,state,details,book_id,result,public_url)
                SELECT 'other',origin,conversation,customer,'No te enojes, Pamela',state,details,'two',
                json_set(result,'$.title','No te enojes, Pamela'),? FROM customer_requests WHERE id=?""",(e.STORE+'two/',key))
            db.execute("INSERT INTO publication_outbox(book_id,state) VALUES('two','verified')")
            db.execute("UPDATE customer_requests SET found=? WHERE book_id='two'",(a.time.time(),))
            book=a.QuoteBook.model_validate_json(a.get(db,'other')['result'])
            payload=book.catalog_payload()
            payload.pop('verified_photo_urls',None)
            db.execute('UPDATE publication_outbox SET payload=? WHERE book_id=?',
                       (a.json.dumps(payload),a.get(db,'other')['book_id']))
            preview=e.public_step(db,key,dict(clients={}),False)
            self.assertEqual(preview['step'],'public_review')
            plan=e.public_step(db,key,dict(clients={}))
            self.assertEqual(set(plan['requests']),{key,'other'})
            with self.assertRaises(a.HTTPException) as err:
                e.public_step(db,'other',dict(clients={}))
            self.assertIn('reserved_unconfirmed',err.exception.detail)
        for _ in range(2):
            e.save_comments([('333','123','Los libros de la buena memoria',plan['text'],1)])
            for k in (key,'other'):
                self.assertEqual(a.detail(k)['proof'],'333')

    def test_public_intent_and_metadata(self):
        from arepo_public import plain,check_dialog
        text='Test · viernes, 25 de diciembre de 2026 a las 2:27 pm 2 días Busco Un libro Me gusta Responder'
        self.assertEqual(plain(text),plain(text.replace('2 días','3 días')))
        root=dict(author='Test',body=text)
        check_dialog(root,[dict(author='Page',own=True,body='¡Buenos días, Ana!')])
        check_dialog(root,[dict(author='Page',own=True,body='¿Se refiere a Un libro?'),dict(author='Test',own=False,body='Así es')])
        for who,body in [('Test','Ya pagué'),('Otro','Sí'),('Test','Ahora quiero otro libro'),('Test','No gracias'),('Test','Cancelar')]:
            with self.assertRaises(a.HTTPException):
                check_dialog(root,[dict(author=who,own=False,body=body)])

    def test_public_timeout_persists(self):
        import asyncio,arepo_evidence as e
        from concurrent.futures import Future
        from unittest.mock import MagicMock
        url,_,_,_=self.synthetic_comment()
        key=url.split('/')[-1]
        with a.transaction() as db:
            db.execute("INSERT INTO comment_routes VALUES('123','https://www.facebook.com/permalink.php?story_fbid=112&id=100064161546206&comment_id=123',?)",(a.time.time(),))
        f=Future()
        f.set_exception(TimeoutError('timeout'))
        mock=MagicMock()
        mock.thread.is_alive.return_value=True
        mock.enqueue_read.return_value=f
        with patch.object(e,'reader',mock),self.assertLogs(level='ERROR'),self.assertRaises(a.HTTPException):
            asyncio.run(e.public_reconcile(key))
        row=next(i for i in a.board() if i['id']==key)
        self.assertIn('timeout',row['public_reason'])
        self.assertEqual(row['public_phase'],'review')
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'public_reconcile')

    def test_public_delivery_without_messenger(self):
        import arepo_evidence as e
        url,chat,profiles,event=self.synthetic_comment()
        key=url.split('/')[-1]
        route='https://www.facebook.com/permalink.php?story_fbid=112&id=100064161546206&comment_id=123'
        self.assertIsNone(e.permalink(route.replace('www.facebook.com','example.org')))
        with a.transaction() as db:
            db.execute("INSERT INTO comment_routes VALUES('123',?,?)",(route,a.time.time()))
            with self.assertRaises(a.HTTPException):
                e.public_step(db,key,profiles)
            step=e.public_step(db,key,dict(clients={}))
            self.assertEqual(step['channel'],'facebook')
            with self.assertRaises(a.HTTPException):
                e.public_step(db,key,dict(clients={}))
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        e.save_comments([('344','123','Los libros de la buena memoria',step['text'].replace('$400','$399'),1)])
        self.assertNotEqual(self.c.get(url).json()['state'],'sent')
        item=('345','123','Los libros de la buena memoria',step['text'],1)
        e.save_comments([item])
        e.save_comments([item])
        self.assertEqual(self.c.get(url).json()['proof'],'345')
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')

    def test_recover_synthetic(self):
        url,chat,profiles,event=self.synthetic_comment()
        a.reconcile_profiles(profiles)
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'photo')
        result=self.c.get(url).json()
        self.assertEqual(result['conversation'],'42')
        self.assertEqual(result['details']['original_event'],event)
        self.assertEqual(result['details']['messenger_mid'],'mid.in')
        body=dict(origin='messenger',conversation='fb-123',event=event,preferences='comment_id 123')
        self.assertEqual(self.c.post(self.path,json=body).json()['id'],result['id'])

    def test_recovery_preserves_safety(self):
        url,chat,profiles,event=self.synthetic_comment()
        for field,value in [('status','paid'),('status','closed'),('name','Other'),('comment_ids',['999']),('comment_ids',[])]:
            old=chat[field]
            chat[field]=value
            with self.subTest(field=field,value=value):
                self.assertEqual(self.c.get(url+'/reply').status_code,409)
                self.assertEqual(self.c.get(url).json()['conversation'],'fb-123')
            chat[field]=old
        for _ in range(3):
            a.reconcile_profiles(profiles)
            self.assertEqual(self.c.get(url+'/reply').json()['step'],'photo')
            self.assertEqual(self.c.get(url).json()['details']['original_event'],event)

    def test_recovery_rolls_back(self):
        url,chat,profiles,event=self.synthetic_comment()
        cases=[('assistant','Ya está disponible por $479'),('user','Ya pagué'),('attachment','imagen')]
        for role,text in cases:
            chat['messages'].append(dict(id='mid.later',role=role,content=text))
            self.assertEqual(self.c.get(url+'/reply').status_code,409)
            chat['messages'].pop()
        profiles['clients']['meta:'+chat['page_id']+':43']={'meta':dict(chat,thread_id='43')}
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        row=self.c.get(url).json()
        self.assertEqual(row['conversation'],'fb-123')
        self.assertNotIn('messenger_mid',row['details'])
        self.assertEqual(row['details']['event'],event)

    def test_comment_guards(self):
        url,chat,_=self.linked_comment([])
        for field,value in [('status','paid'),('status','closed'),('name','Otra persona'),('thread_id','77')]:
            old=chat[field]
            chat[field]=value
            self.assertEqual(self.c.get(url+'/reply').status_code,409)
            chat[field]=old
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'quote')
        for role,text in [('user','Ahora otro libro'),('assistant','Le ayudaremos a localizar Un libro por $499')]:
            chat['messages'].append(dict(role=role,content=text,id='mid.more'))
            self.assertEqual(self.c.get(url+'/reply').status_code,409)
            chat['messages'].pop()
        chat['messages'][1]['id']='mid.changed'
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        chat['messages'][1]['id']='mid.in'
        with a.transaction() as db:
            db.execute("INSERT INTO ad_comments VALUES('456','123','Librería','Un libro $499',1,0)")
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        with a.transaction() as db:
            db.execute('DELETE FROM ad_comments')
        self.assertEqual(self.c.get(url+'/reply').status_code,409)

    def test_existing_listing_is_never_republished(self):
        import firestore_catalog as fc
        import arepo_publisher as worker
        from unittest.mock import MagicMock
        ref=MagicMock()
        ref.collection.return_value.document.return_value.get.return_value.to_dict.return_value=dict(
            title='Un libro',author='Autor',availability=True,priceIncludesShipping=True,price=400,stock=1,format='Tapa dura',condition='Nuevo',delivery='1 a 2 semanas',edition='Segunda edición')
        book=dict(title='Un libro',author='Autor',seller_name='Librería',cost=200,price=400,
                  url='https://example.org/book',edition='Segunda edición',
                  condition='Nuevo',format='Tapa dura',delivery_unit='semanas',delivery_from=1,
                  delivery_to=2,confirmed=True,stock=1)
        with patch.object(fc.catalog_writer,'db',ref),patch.object(worker,'publish') as publish,patch.object(worker,'verify',return_value=True):
            resp=self.c.post(self.url+'/results?catalog_id=original',json=book)
            self.assertEqual(resp.status_code,200,resp.text)
            worker.tick('publication')
            publish.assert_not_called()
            self.assertEqual(self.c.get(self.url).json()['book_id'],'original')

    def test_relative_delivery_and_history(self):
        url,ms=self.published_chat([])
        row=self.c.get(url).json()
        book=row['result']
        self.assertEqual(a.quote_text(book,row['public_url'],1),a.quote_text(book,row['public_url'],999999999))
        self.assertIn('7 a 14 días naturales desde el registro',self.c.get(url+'/reply').json()['text'])
        ms.extend([dict(id='mid.out',role='assistant',content='Un libro, Segunda edición. $400 MXN, envío incluido, de 7 a 14 días naturales. '+row['public_url']),
                   dict(id='mid.after',role='user',content='¿Tienen otros libros?')])
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')
        self.assertEqual(self.c.get(url).json()['proof'],'mid.out')

    def test_historical_dates_still_reconcile(self):
        url,ms=self.published_chat([])
        row=self.c.get(url).json()
        text=a.quote_text(row['result'],row['public_url'],row['published'],historical=True)
        ms.append(dict(id='mid.old',role='assistant',content=text))
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')

    def test_failed_attempt_rechecks_before_release(self):
        import arepo_evidence as e,asyncio
        from unittest.mock import AsyncMock
        url,ms=self.published_chat([])
        token=self.c.post(url+'/delivery-claim').json()['token']
        plan=self.c.post(url+'/delivery-start',json={'token':token}).json()
        key=url.split('/')[-1]
        with patch.object(e,'reader',object()),patch.object(e,'refresh',AsyncMock()):
            with self.assertRaises(a.HTTPException):
                asyncio.run(e.failed_before_submit(key,dict(token=token)))
            self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
            self.assertEqual(asyncio.run(e.failed_before_submit(key,dict(token=token,failed_before_submit=True)))['step'],'quote')
            fresh=self.c.post(url+'/delivery-claim').json()['token']
            self.assertNotEqual(token,fresh)
            self.c.post(url+'/delivery-start',json={'token':fresh})
            ms.append(dict(id='mid.receipt',role='assistant',content=plan['text']))
            self.assertEqual(asyncio.run(e.failed_before_submit(key,dict(token=fresh,failed_before_submit=True)))['step'],'done')

    def test_public_failure_requires_fresh_read(self):
        import asyncio,arepo_evidence as e
        from concurrent.futures import Future
        from unittest.mock import AsyncMock,MagicMock
        url,_,_,_=self.synthetic_comment()
        key=url.split('/')[-1]
        route='https://www.facebook.com/permalink.php?story_fbid=112&id=100064161546206&comment_id=123'
        with a.transaction() as db:
            db.execute("INSERT INTO comment_routes VALUES('123',?,?)",(route,a.time.time()))
            step=e.public_step(db,key,dict(clients={}))
        mock=MagicMock()
        failed=Future()
        failed.set_exception(TimeoutError())
        ok=Future()
        ok.set_result(None)
        mock.enqueue_read.side_effect=[failed,ok]
        body=dict(attempt=step['attempt'],failed_before_submit=True)
        with patch.object(e,'reader',mock),patch.object(a,'load_profiles',AsyncMock(return_value=dict(clients={}))):
            with self.assertLogs(level='ERROR'),self.assertRaises(a.HTTPException):
                asyncio.run(e.failed_before_submit(key,body))
            with a.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM public_claims").fetchone()[0],1)
            result=asyncio.run(e.failed_before_submit(key,body))
            self.assertEqual(result['step'],'public_review')
            with self.assertRaises(a.HTTPException):
                asyncio.run(e.failed_before_submit(key,body))

    def test_cross_channel_private_proof(self):
        import arepo_flow as flow
        url,chat,profiles,_=self.synthetic_comment()
        key=url.split('/')[-1]
        row=self.c.get(url).json()
        chat['messages'].extend([dict(id='mid.photo',role='attachment',image_attachment=True),
            dict(id='mid.out',role='assistant',content=a.quote_text(row['result'],row['public_url']))])
        chat['comment_ids']=[]
        flow.cross_channel(profiles)
        self.assertNotEqual(self.c.get(url).json()['state'],'sent')
        chat['comment_ids']=['123']
        for _ in range(2):
            flow.cross_channel(profiles)
            self.assertEqual(self.c.get(url).json()['proof'],'mid.out')

    def test_live_terms_and_retry(self):
        import arepo_flow as flow
        book=dict(title='Libro',author='Alba',description='Llega el 4 de enero')
        doc=dict(title='Libro',author='Alba',price=499,availability=True,priceIncludesShipping=True,stock=3,delivery='4 a 7 días hábiles')
        updated=flow.validated(book,doc)
        self.assertEqual((updated['price'],updated['stock'],updated['delivery_to'],updated['description']),(499,3,7,''))
        for bad in [dict(stock=0),dict(delivery='5 de enero'),dict(availability=False),dict(priceIncludesShipping=False)]:
            with self.assertRaises(a.HTTPException): flow.validated(book,{**doc,**bad})
        flow.retry(self.key,'timeout')
        flow.retry(self.key,'timeout')
        with a.transaction(read=True) as db:
            row=db.execute('SELECT * FROM flow_retry').fetchone()
            self.assertEqual(row['tries'],2)
            self.assertGreater(row['due'],a.time.time()+100)

    def test_followup_and_conversion(self):
        import arepo_flow as flow,arepo_service
        import arepo_followups  # The local dispatcher owns followups. Never also email them.
        from unittest.mock import Mock
        key=self.c.post(self.path,json=dict(origin='messenger',event='p:45:in',conversation='45',customer='Test',title='Un libro')).json()['id']
        with a.transaction() as db:
            db.execute('UPDATE customer_requests SET received=? WHERE id=?',(a.time.time()-8100,key))
        send=Mock(return_value=True)
        with patch('arepo_email_trigger.configured',return_value=True),patch('arepo_email_trigger.send_trigger',send),patch.object(flow.Path,'read_text',return_value='{"enabled":true,"auto_send_enabled":true}'):
            flow.followup()
            flow.followup()
        send.assert_not_called()
        arepo_service.set_outcome(key,dict(reason='Plazo'))
        self.assertEqual(arepo_service.flow_summary()[0]['reason'],'Plazo')
        with self.assertRaises(a.HTTPException):arepo_service.set_outcome(key,dict(sale='123'))

    def test_partial_public(self):
        import arepo_evidence as e
        url,_,_,_=self.synthetic_comment()
        key=url.split('/')[-1]
        route='https://www.facebook.com/permalink.php?story_fbid=112&id=100064161546206&comment_id=123'
        with a.transaction() as db:
            db.execute("INSERT INTO comment_routes VALUES('123',?,?)",(route,a.time.time()))
            db.execute("UPDATE ad_comments SET body='Test · Un libro y Otra novela' WHERE id='123'")
            db.execute("""INSERT INTO customer_requests(id,origin,conversation,customer,title,state,details)
              SELECT 'pending',origin,conversation,customer,'Otra novela','searching',details FROM customer_requests WHERE id=?""",(key,))
            step=e.public_step(db,key,dict(clients={}))
            self.assertIn('Seguimos buscando: «Otra novela»',step['text'])
        e.save_comments([('721','123','Los libros de la buena memoria',step['text'],1)])
        with a.transaction() as db:
            db.execute("INSERT INTO publication_outbox(book_id,state) VALUES('second','verified')")
            db.execute("UPDATE customer_requests SET found=? WHERE book_id='second'",(a.time.time(),))
            db.execute("""UPDATE customer_requests SET state='published',result=json_set((SELECT result FROM customer_requests WHERE id=?),'$.title','Otra novela'),book_id='second',public_url=? WHERE id='pending'""",(key,e.STORE+'second/'))
            db.execute("UPDATE customer_requests SET found=? WHERE id='pending'",(a.time.time(),))
            book=a.QuoteBook.model_validate_json(a.get(db,'pending')['result'])
            payload=book.catalog_payload()
            payload.pop('verified_photo_urls',None)
            db.execute('UPDATE publication_outbox SET payload=? WHERE book_id=?',
                       (a.json.dumps(payload),a.get(db,'pending')['book_id']))
            later=e.public_step(db,'pending',dict(clients={}))
            self.assertEqual(later['requests'],['pending'])
            self.assertNotIn(step['public_url'],later['text'])

    def test_delivery_resume(self):
        url,messages=self.published_chat(['https://example.org/photo.jpg'])
        claim=lambda:self.c.post(url+'/delivery-claim')
        first=claim().json()
        self.assertEqual(claim().status_code,409)
        with a.transaction() as db:
            db.execute('UPDATE delivery_fence SET expires=0')
        second=claim().json()
        start=lambda c:self.c.post(url+'/delivery-start',json={'token':c['token']})
        self.assertEqual(start(first).status_code,409)
        self.assertEqual(start(second).json()['step'],'photo')
        self.assertEqual(start(second).status_code,409)
        with a.transaction() as db:
            db.execute('UPDATE delivery_fence SET expires=0')
        self.assertEqual(claim().status_code,409)
        messages.append(dict(id='mid.photo',role='assistant',image_attachment=True))
        receipt=dict(conversation='42',position=0,message_id='mid.photo',verified_outgoing=True)
        self.assertEqual(self.c.post(url+'/photo-sent',json=receipt).status_code,200)
        plan=start(claim().json()).json()
        self.assertEqual(plan['step'],'quote')
        messages.append(dict(id='mid.quote',role='assistant',content=plan['text'].replace('📖','').replace('💰','').replace('🚚','')))
        for _ in range(2):
            self.assertEqual(claim().json()['step'],'done')
        with a.transaction() as db:
            self.assertFalse(db.execute('SELECT * FROM delivery_fence').fetchall())

    def test_reference_and_match(self):
        import arepo_match as m
        self.assertTrue(m.edition('Página Indómita 2023','','Editorial Pagina Indomita','2023'))
        self.assertFalse(m.edition('Página Indómita 2024','','Página Indómita','2023'))
        self.assertEqual(m.isbn('ISBN-13: 978-84-126489-0-4'),'9788412648904')
        self.assertTrue(m.authors('García, Ana y Paz, Luis','Luis Paz & Ana Garcia'))
        self.assertTrue(m.followup('¿Cuándo llega mi pedido?'))
        self.assertFalse(m.followup('Gracias, busco también Martín Edén'))

    def deliver_album(self,photos,verified):
        url,messages=self.published_chat(photos,verified)
        for i,photo in enumerate(photos):
            plan=self.c.get(url+'/reply').json()
            self.assertEqual(plan['actual_photo'],photo in verified)
            token=self.c.post(url+'/delivery-claim').json()['token']
            step=self.c.post(url+'/delivery-start',json={'token':token}).json()
            self.assertEqual(step['actual_photo'],photo in verified)
            mid=f'mid.photo{i}'
            messages.append(dict(role='attachment',image_attachment=True,id=mid))
            receipt=dict(position=i,message_id=mid,conversation='42',verified_outgoing=True)
            for _ in range(2):
                self.assertEqual(self.c.post(url+'/photo-sent',json=receipt).json()['actual_photo'],photo in verified)
        self.assertEqual([p['message_id'] for p in self.c.get(url).json()['photos']],[m['id'] for m in messages[1:]])
        return url,messages

    def test_verified_album_price_and_redirect(self):
        from urllib.parse import quote
        photos=[f'https://example.org/{i}.jpg' for i in range(15)]
        url,ms=self.deliver_album(photos,photos)
        ms.append(dict(id='mid.question',role='user',content='¿Precio?'))
        plan=self.c.get(url+'/reply').json()
        self.assertTrue(plan['follow_up'])
        self.assertIn('recibirá',plan['text'])
        wrapped='https://l.facebook.com/l.php?u='+quote(plan['public_url'],safe='')
        text=plan['text'].replace(plan['public_url'],wrapped).replace('🚚','').replace('\n','  ')
        ms.append(dict(role='assistant',id='mid.final',content=text))
        for _ in range(2):
            self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')
        self.assertEqual(self.c.get(url).json()['proof'],'mid.final')

    def test_exact_price_after_registered_photo_and_stage(self):
        from arepo_evidence import PAGE_ID
        from unittest.mock import AsyncMock
        url,ms=self.deliver_album(['https://example.org/a.jpg'],['https://example.org/a.jpg'])
        key=url.split('/')[-1]
        # Match the production shape: the photo has unknown direction in the DOM,
        # but its actual outgoing MID was previously registered.
        ms[0]['id']='mid.customer'
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET details=json_set(details,'$.event',?) WHERE id=?",
                       (f'{PAGE_ID}:42:mid.customer',key))
        chat=dict(thread_id='42',page_id=PAGE_ID,name='Test',status='queued',messages=ms)
        profile=dict(meta=chat)
        profiles={'clients':{f'meta:{PAGE_ID}:42':profile}}
        ctx=self.path+'/stages/context/42'
        with patch.object(a,'load_profiles',AsyncMock(return_value=profiles)):
            d=self.c.get(ctx).json()
            self.assertEqual(d['stage'],'quote')
            self.assertFalse(d['manual'])
            self.assertTrue(d['continuation'])
            self.assertFalse(d['send_authorized'])
            ms.append(dict(id='mid.question',role='user',content='Exactamente , cuánto cuesta ?'))
            self.assertEqual(self.c.get(ctx).json()['stage'],'quote')
            result=self.c.get(url+'/reply')
            self.assertEqual(result.status_code,200,result.text)
            plan=result.json()
            self.assertEqual(plan['step'],'quote')
            self.assertTrue(plan['follow_up'])
            self.assertIn('$400 MXN',plan['text'])
            self.assertEqual(len(self.c.get(url).json()['photos']),1)
            self.c.put(self.path+'/stages/settings/quote',json={'enabled':False})
            self.assertTrue(self.c.get(ctx).json()['manual'])
            self.c.put(self.path+'/stages/settings/quote',json={'enabled':True})
            with patch.dict('os.environ',AREPO_PILOT='1'):
                self.assertFalse(a.stages.meta_allowed(profile,dict(enabled=True,auto_send_enabled=True),True))
            for changed in ('Cuanto cuesta otro libro?','Ya pague','No gracias','Demasiado caro','Quiero otra edicion'):
                ms[-1]['content']=changed
                self.assertFalse(self.c.get(ctx).json()['continuation'])
                self.assertEqual(self.c.get(url+'/reply').status_code,409)
            ms[-1]['content']='Exactamente , cuánto cuesta ?'
            ms[1]['id']='mid.unverified'
            self.assertFalse(self.c.get(ctx).json()['continuation'])
            self.assertEqual(self.c.get(url+'/reply').status_code,409)
            ms[1]['id']='mid.photo0'
            profile['automation_closed']=True
            self.assertTrue(self.c.get(ctx).json()['manual'])
            self.assertEqual(self.c.get(url+'/reply').status_code,409)
            profile['automation_closed']=False
            ms.append(dict(id='mid.final',role='assistant',content=plan['text']))
            self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')
            self.assertEqual(self.c.get(url).json()['proof'],'mid.final')
            self.assertEqual(len(self.c.get(url).json()['photos']),1)

    def test_public_search_ack_not_previous_quote(self):
        from arepo_public import check_dialog
        root=dict(author='Persona',body='Busco Un libro')
        check_dialog(root,[dict(author='Page',own=True,body='Con gusto buscamos el libro.')])
        for text in ('Con gusto buscamos. El precio es $500 MXN.',
                     'Con gusto buscamos por Messenger.',
                     'Con gusto buscamos, ya lo encontramos.',
                     'Con gusto buscamos, pero el pedido fue cancelado.'):
            with self.assertRaises(a.HTTPException):
                check_dialog(root,[dict(author='Page',own=True,body=text)])

    def test_reference_note_is_not_quote(self):
        url,ms=self.deliver_album(['https://example.org/1.jpg'],[])
        ms.append(dict(id='mid.note',role='assistant',content='Imagen de referencia de la edición de Un libro.'))
        step=self.c.get(url+'/reply').json()
        self.assertEqual(step['step'],'quote')
        self.assertIn('son de referencia',step['text'])
        ms.append(dict(id='mid.new',role='user',content='Precio de otro libro'))
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        ms[-1]=dict(id='mid.ok',role='assistant',content=step['text'])
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')

    def test_historical_price_question(self):
        import arepo_album
        expected='Llegada estimada del 8 de enero de 2027 al 28 de enero de 2027.'
        row={'public_url':'https://store.example/libro/abc/'}
        book=dict(price=549,title='El nombre de la rosa',edition='Pasta dura')
        text='El nombre de la rosa en pasta dura, $549 MXN con envío a su domicilio incluido. Calculamos una entrega del 8 al 28 de enero. '+row['public_url']
        self.assertTrue(arepo_album.dated_receipt(text,expected,row,book))
        for before,after in [('549','540'),('28','27'),('abc','def'),('dura','blanda')]:
            self.assertFalse(arepo_album.dated_receipt(text.replace(before,after),expected,row,book))

    def test_mixed_album(self):
        photos=['https://example.org/a.jpg','https://example.org/b.jpg']
        url,_=self.deliver_album(photos,photos[1:])
        self.assertIn('recibirá: 2. Las demás',self.c.get(url+'/reply').json()['text'])

    def test_photos_before_quote(self):
        photos=['https://example.org/a.jpg','https://example.org/b.jpg']
        url,messages=self.published_chat(photos+[photos[0]])
        for position,photo in enumerate(photos):
            step=self.c.get(url+'/reply').json()
            self.assertEqual(step['step'],'photo')
            self.assertEqual(step['image_url'],photo)
            self.assertNotIn('public_url',step)
            receipt=dict(conversation='42',position=position,message_id=f'm{position}',verified_outgoing=True)
            self.assertEqual(self.c.post(url+'/photo-sent',json=receipt).status_code,409)
            messages.append(dict(id=receipt['message_id'],role='assistant',image_attachment=True))
            self.assertEqual(self.c.get(url+'/reply').status_code,409)
            for _ in range(2):
                self.assertEqual(self.c.post(url+'/photo-sent',json=receipt).status_code,200)
        quote=self.c.get(url+'/reply').json()
        self.assertEqual(quote['step'],'quote')
        self.assertTrue(quote['text'].endswith(quote['public_url']))
        self.assertIn('$400 MXN',quote['text'])
        self.assertNotIn('El libro que le mostramos es el que usted recibirá en su domicilio.',quote['text'])
        self.assertIn('son de referencia',quote['text'])
        self.assertNotIn('example.org',quote['text'])
        messages.append(dict(id='last',role='assistant',content=quote['text']))
        receipt=dict(message_id='last',public_url=quote['public_url'],conversation='42')
        self.assertEqual(self.c.post(url+'/response-sent',json=receipt).json()['state'],'sent')
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')

    def test_no_photos_goes_to_quote_and_new_message_blocks(self):
        url,messages=self.published_chat([])
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'quote')
        messages.append(dict(id='new',role='user',content='Ya lo compré'))
        self.assertEqual(self.c.get(url+'/reply').status_code,409)

    def test_unauthorized(self):
        self.assertEqual(self.c.get(self.path,headers={'Origin':'https://example.org'}).status_code,403)

    def test_ten_titles_same_event(self):
        event=dict(origin='messenger',event='p:42:m1',conversation='42',customer='Test')
        key=self.c.post(self.path,json=event).json()['id']
        books=[{'title':'Título '+str(i)} for i in range(10)]
        a1=self.c.post(self.path+'/'+key+'/books',json=books+[{'title':' titulo  1 '}]).json()
        self.assertEqual(len(a1),10)
        self.assertEqual(key,a1[0]['id'])
        self.assertEqual(a1,self.c.post(self.path+'/'+key+'/books',json=books).json())
        self.assertEqual(self.c.post(self.path+'/'+key+'/claim').status_code,200)
        self.assertEqual(self.c.get(self.path+'/'+a1[1]['id']).json()['state'],'received')
        self.assertEqual(self.c.post(self.path,json=dict(event,title='Título 2')).json()['id'],a1[2]['id'])
        self.assertEqual(self.c.post(self.path,json=dict(event,event='p:42:m2',title='Título 2')).json()['id'],a1[2]['id'])
        self.assertEqual(len(self.c.get(self.path).json()),11)

    def test_auto_receipt_and_sibling(self):
        url,messages=self.published_chat([])
        plan=self.c.get(url+'/reply').json()
        messages.append(dict(id='proof',role='assistant',content=plan['text']))
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')
        other=self.c.post(self.path,json=dict(origin='messenger',event='p:42:customer',conversation='42',title='Otro')).json()
        self.assertNotEqual(other['id'],url.split('/')[-1])
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET state='published',result=(SELECT result FROM customer_requests WHERE proof='proof'),published=123456,public_url='https://example.org/otro' WHERE id=?",(other['id'],))
        self.assertEqual(self.c.get(self.path+'/'+other['id']+'/reply').json()['step'],'quote')

    def test_unconfirmed_outgoing_stays_blocked(self):
        url,messages=self.published_chat([])
        messages.append(dict(id='x',role='assistant',content='Una cotización diferente'))
        self.assertEqual(self.c.get(url+'/reply').status_code,409)

    def test_edge_reconnects_after_failed_start(self):
        from selenium.common.exceptions import SessionNotCreatedException
        from scrappers.meta_inbox import MetaInboxReader
        import os
        profile=patch.dict(os.environ,META_BROWSER_PROFILE_DIR=str(a.DB.parent/'test-profile'))
        profile.start()
        self.addCleanup(profile.stop)
        reader=MetaInboxReader()
        reader.auto_discover=True
        with patch('scrappers.meta_inbox.webdriver.Edge',side_effect=SessionNotCreatedException('failed')),patch.object(reader.stop_event,'wait',side_effect=[False,False,False,False,True]) as wait:
            reader.run(lambda s:None)
        self.assertEqual([i.args[0] for i in wait.call_args_list],[60,120,240,300,300])

    def test_legacy_title_and_acknowledgement(self):
        row={'id':'legacy','conversation':'42','details':'{"event":"p:42:0123456789abcdef"}',
             'title':'Un libro muy raro','customer':'Persona'}
        msgs=[dict(role='user',id='mid.a',content='Busco Un libro muy raro y otro'),
              dict(role='assistant',id='mid.b',content='Con gusto buscaremos esos títulos')]
        profiles={'clients':{'meta:p:42':{'meta':{'name':'Persona','messages':msgs}}}}
        self.assertEqual(a.conversation(row,profiles)[0],[])
        msgs.append(dict(role='user',id='mid.c',content='Un libro muy raro'))
        with self.assertRaises(a.HTTPException):
            a.conversation(row,profiles)

    def test_email_list_idempotency(self):
        import os
        from arepo_email_trigger import send_trigger
        event=dict(id='p:77:m1',thread_id='77',name='Test',url='https://example.org',
                   messages=[dict(role='user',content='\n'.join(f'{i}. Libro {i}' for i in range(1,11)))])
        with patch.dict(os.environ,AREPO_PILOT='1',AREPO_EMAIL_ENABLED='true',AREPO_EMAIL_TO='test@example.org',AREPO_EMAIL_FROM='test@example.org',AREPO_SMTP_HOST='example.org',AREPO_SMTP_USER='test',AREPO_SMTP_PASSWORD='test',AREPO_SMTP_SECURITY='starttls'), patch('smtplib.SMTP'):
            for _ in range(2):
                send_trigger(event)
        self.assertEqual(len(self.c.get(self.path).json()),11)

    def test_reads_do_not_block_writes(self):
        with a.transaction(read=True) as db:
            before=db.execute('SELECT count(*) FROM customer_requests').fetchone()[0]
            a.register(a.Intake(origin='deep',event='new',title='Otro'))
            self.assertEqual(db.execute('SELECT count(*) FROM customer_requests').fetchone()[0],before)
        self.assertEqual(len(a.board()),before+1)

    def test_meta_rendering_and_strict_receipt(self):
        import unicodedata
        url,messages=self.published_chat([])
        plan=self.c.get(url+'/reply').json()
        original=unicodedata.normalize('NFD','\r\n\u00a0'.join(plan['text'].translate(str.maketrans('','','📖💰🚚')).split()))
        receipt=dict(conversation='42',public_url=plan['public_url'],message_id='mid.$real')
        messages.append(dict(role='assistant',id=receipt['message_id'],content=original))
        for change in (dict(conversation='43'),dict(public_url='https://example.org'),dict(message_id='other')):
            self.assertEqual(self.c.post(url+'/response-sent',json={**receipt,**change}).status_code,409)
        for old,new in [('$400','$401'),('Un libro','Otro libro'),('Llegada estimada','Llegada estimada mañana'),
                        (plan['public_url'],'https://example.org/')]:
            messages[-1]['content']=plan['text'].replace(old,new)
            self.assertEqual(self.c.post(url+'/response-sent',json=receipt).status_code,409)
            self.assertEqual(self.c.get(url+'/reply').status_code,409)
        messages[-1]['content']=original
        for _ in range(2):
            response=self.c.post(url+'/response-sent',json=receipt)
            self.assertEqual(response.json()['proof'],receipt['message_id'])
        self.assertEqual(self.c.post(url+'/response-sent',json={**receipt,'message_id':'wrong'}).status_code,409)

    def test_background_requires_ordered_photos_and_releases_sibling(self):
        url,messages=self.published_chat(['https://example.org/a.jpg','https://example.org/b.jpg'])
        first=self.c.get(url).json()
        second=self.c.post(self.path,json=dict(origin='messenger',event='p:42:customer',conversation='42',title='Otro')).json()
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET state='published',result=?,published=?,public_url='https://example.org/otro' WHERE id=?",
                       (a.json.dumps(first['result']),first['published'],second['id']))
        text=a.quote_text(first['result'],first['public_url'],first['published']).translate(str.maketrans('','','📖💰🚚'))
        quote=dict(id='mid.$quote',role='assistant',content=text)
        messages.append(quote)
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        messages.pop()
        for pos in range(2):
            mid=f'mid.$image{pos}'
            messages.append(dict(id=mid,role='attachment',image_attachment=True))
            receipt=dict(conversation='42',position=pos,message_id=mid,verified_outgoing=True)
            self.assertEqual(self.c.post(url+'/photo-sent',json=receipt).status_code,200)
        messages.append(quote)
        messages[1],messages[2]=messages[2],messages[1]
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        messages[1],messages[2]=messages[2],messages[1]
        profiles={'clients':{'meta:p:42':{'meta':{'messages':messages}}}}
        for status in ('paid','closed','sending','delivery_unknown'):
            profiles['clients']['meta:p:42']['meta']['status']=status
            a.reconcile_profiles(profiles)
            self.assertEqual(self.c.get(url).json()['state'],'notified')
        profiles['clients']['meta:p:42']['meta']['status']='queued'
        messages.append(dict(id='mid.new',role='user',content='Gracias'))
        a.reconcile_profiles(profiles)
        self.assertEqual(self.c.get(url).json()['state'],'sent')
        self.assertEqual(self.c.get(self.path+'/'+second['id']+'/reply').status_code,409)
        messages.pop()
        for _ in range(2):
            a.reconcile_profiles(profiles)
            self.assertEqual(self.c.get(url).json()['proof'],quote['id'])
            self.assertEqual(self.c.get(self.path+'/'+second['id']+'/reply').json()['step'],'photo')
            self.assertEqual(self.c.get(self.path+'/'+second['id']).json()['state'],'published')


class PublicCardRegression(unittest.TestCase):
    def test_live_card_after_preview(self):
        from unittest.mock import MagicMock,patch
        from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException
        import arepo_publisher as worker
        book=dict(title='Libro',author='Autor',format='Tapa dura',condition='Usado',
                  edition='Primera',isbn='123',delivery_estimate='7 a 9 dias naturales',
                  stock=1,image_urls=['img'],price=468)
        url='https://example.invalid/libro/1/'
        driver=MagicMock(current_url=url)
        card=MagicMock()
        attrs={'data-delivery':'1 a 3 dias naturales','data-stock':'1','data-images':'["img"]'}
        card.get_attribute.side_effect=attrs.get
        fields=[]
        for label,key in [('FORMATO','format'),('CONDICI\u00d3N','condition'),('EDICI\u00d3N','edition'),('ISBN','isbn')]:
            node=MagicMock()
            node.find_element.side_effect=lambda by,tag,l=label,v=book[key]: MagicMock(text=l if tag=='dt' else v)
            fields.append(node)
        card.find_elements.return_value=fields
        def find(by,selector):
            if 'data-ready' in selector:
                return card
            return MagicMock(text={'.detail-copy h1':'Libro','.detail-copy h2 a':'Autor',
                                  '.purchase-card .book-price strong':'$468'}[selector])
        driver.find_element.side_effect=find
        def poll(predicate):
            from selenium.common.exceptions import TimeoutException
            if not predicate(driver):
                raise TimeoutException()
            return True
        with patch('selenium.webdriver.Edge') as edge,patch('selenium.webdriver.support.ui.WebDriverWait') as wait:
            edge.return_value.__enter__.return_value=driver
            wait.return_value.until.side_effect=poll
            self.assertFalse(worker.verify(url,book))
            attrs['data-delivery']=book['delivery_estimate']
            self.assertTrue(worker.verify(url,book))
            for key,value in [('price',469),('stock',2),('image_urls',[]),('condition','Nuevo'),('isbn','999')]:
                self.assertFalse(worker.verify(url,dict(book,**{key:value})))
        with patch('selenium.webdriver.Edge') as edge:
            edge.return_value.__enter__.return_value=driver
            seq=iter([NoSuchElementException(),StaleElementReferenceException()])
            def delayed(by,selector):
                if 'data-ready' in selector:
                    exc=next(seq,None)
                    if exc: raise exc
                return find(by,selector)
            driver.find_element.side_effect=delayed
            self.assertTrue(worker.verify(url,book))
