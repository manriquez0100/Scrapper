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
            db.execute('DROP TABLE delivery_attempts')
            db.execute('DROP TABLE replacements')
            db.execute('PRAGMA user_version=8')
        book=self.c.get(url).json()['result']
        with a.transaction() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],9)
        data=self.observed(book)
        data['observation']['stock']=0
        self.assertEqual(self.c.post(url+'/revalidate',json=data).status_code,422)
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        self.assertEqual(self.c.post(url+'/reject-offer',headers={'Origin':'https://example.org'}).status_code,403)

    def test_invalid_proof_is_not_receipt(self):
        url,messages=self.published_chat([])
        plan=self.c.get(url+'/reply').json()
        messages.append(dict(id='placeholder',role='assistant',content=plan['text']))
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        self.assertIsNone(self.c.get(url).json()['proof'])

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

    def test_revalidate_before_reserving(self):
        import arepo_publisher as worker
        url,messages=self.published_chat([])
        row=self.c.get(url).json()
        with a.transaction() as db:
            db.execute('UPDATE customer_requests SET found=found-86400')
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        self.assertIn(row['id'],self.c.get(self.path+'/queues/ready').json()['verification'])
        book=dict(row['result'],delivery_from=7,delivery_to=9,delivery_unit='días naturales',price=470)
        self.assertEqual(self.c.post(url+'/revalidate',json=self.observed(book)).status_code,200)
        with patch.object(worker,'publish') as publish,patch.object(worker,'verify',side_effect=[False,True]):
            worker.tick('publication')
            self.assertEqual(self.c.get(url+'/reply').status_code,409)
            with a.transaction() as db:
                db.execute('UPDATE publication_outbox SET retry=0')
            worker.tick('publication')
            self.assertEqual(publish.call_args.args[1],row['book_id'])
        self.assertEqual(self.c.get(self.path+'/queues/ready').json()['delivery'],[row['id']])
        plan=self.c.get(url+'/reply').json()
        self.assertEqual(self.c.get(self.path+'/queues/ready').json()['reserved'],[row['id']])
        self.assertIn('7 a 9 días naturales desde el registro del pedido',plan['text'])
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
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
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

    def test_partial_snapshot_and_new_question(self):
        url,messages=self.published_chat([])
        other=self.c.post(self.path,json=dict(origin='messenger',event='p:42:customer',conversation='42',title='Segundo')).json()
        plan=self.c.get(url+'/reply').json()
        self.assertIn('Seguimos buscando: Segundo',plan['text'])
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET state='review' WHERE id=?",(other['id'],))
        messages.extend([dict(id='mid.real',role='assistant',content=plan['text']),
                         dict(id='mid.new',role='user',content='¿precio?')])
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')
        self.assertEqual(self.c.get(url).json()['proof'],'mid.real')
        self.assertEqual(self.c.get(self.path+'/metrics/weekly').json()['delivered'],1)

    def test_reservation_fencing(self):
        url,messages=self.published_chat([])
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(2) as pool:
            responses=list(pool.map(lambda _:self.c.get(url+'/reply'),range(2)))
        self.assertEqual(sorted(r.status_code for r in responses),[200,409])
        plan=next(r.json() for r in responses if r.status_code==200)
        failure=dict(attempt_id=plan['attempt_id'],reason='button_disabled',clicked=False)
        for change in [dict(reason='timeout'),dict(clicked=True),dict(attempt_id='other')]:
            self.assertGreaterEqual(self.c.post(url+'/delivery-failed',json={**failure,**change}).status_code,400)
        self.assertEqual(self.c.get(url+'/reply').status_code,409)
        self.assertEqual(self.c.post(url+'/delivery-failed',json=failure).status_code,200)
        self.assertEqual(self.c.get(url+'/reply').status_code,200)
        self.assertEqual(self.c.post(url+'/delivery-failed',json=failure).status_code,409)

    def test_queue_idempotent(self):
        import os,asyncio
        from unittest.mock import AsyncMock
        async def run():
            stop=asyncio.Event()
            async def lookup(criteria):
                self.assertEqual(criteria['query'],'Un libro')
                stop.set()
                return {'books':[{'title':'Un libro'}]}
            with patch.object(a,'local_router') as router, patch.dict(os.environ,AREPO_PILOT='1'):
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

    def published_chat(self,photos):
        import arepo_publisher as worker
        from unittest.mock import AsyncMock
        body=dict(origin='messenger',event='p:42:customer',conversation='42',customer='Test')
        key=self.c.post(self.path,json=body).json()['id']
        url=self.path+'/'+key
        book=dict(title='Un libro',author='Autor',seller_name='Librería',cost=200,price=400,
                  url='https://example.org/book',image_urls=photos,edition='Segunda edición',
                  condition='Nuevo',format='Tapa dura',delivery_unit='semanas',delivery_from=1,
                  delivery_to=2,confirmed=True,stock=1)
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
            for n,key in enumerate((first,'second'),1):
                title='Un libro, tomo '+str(n)
                db.execute("UPDATE customer_requests SET title=?,result=json_set(result,'$.title',?),details=json_set(details,'$.title',?) WHERE id=?",(title,title,title,key))
            db.execute("UPDATE customer_requests SET found=? WHERE id='second'",(a.time.time(),))
            a.repair_public(db)
            a.repair_public(db)
            self.assertEqual(a.get(db,first)['conversation'],'fb-123')
            self.assertEqual(a.get(db,'second')['conversation'],'fb-123')
            data=e.public_step(db,first,dict(clients={}),reserve=False)
            self.assertEqual(data['step'],'public_review')
            self.assertEqual(data['requests'],[first,'second'])
            self.assertEqual(data['text'].count('$400'),2)
            e.public_step(db,'second',dict(clients={}))
            with self.assertRaises(a.HTTPException):
                e.public_step(db,first,dict(clients={}))
        for _ in range(2):
            e.save_comments([('127','123','Los Libros De La Buena Memoria',data['text'],1)])
        for key in (first,'second'):
            self.assertEqual(self.c.get(self.path+'/'+key).json()['proof'],'127')

    def test_delivery_priority_and_metric(self):
        import arepo_publisher as publisher
        import arepo_service as service
        url,chat,profiles,event=self.synthetic_comment()
        key=url.split('/')[-1]
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET state='published',error='' WHERE id=?",(key,))
            db.execute("INSERT INTO publication_outbox(book_id,payload) VALUES('waiting','{}')")
            db.execute("UPDATE customer_requests SET state='pending_publication',book_id='waiting',found=? WHERE id=?",(a.time.time(),self.key))
        with patch.object(publisher,'send_trigger',return_value=True) as send, patch.object(publisher,'publish') as publish:
            publisher.tick('delivery')
            send.assert_called_once()
            publish.assert_not_called()
        self.assertEqual(service.status()['delivered_last_hour'],0)
        self.assertEqual(self.c.get(url).json()['state'],'notified')

    def test_public_ack_and_preclick_only(self):
        import arepo_evidence as e
        url,chat,profiles,event=self.synthetic_comment()
        key=url.split('/')[-1]
        route='https://www.facebook.com/permalink.php?story_fbid=112&id=100064161546206&comment_id=123'
        with a.transaction() as db:
            db.execute("INSERT INTO comment_routes VALUES('123',?,?)",(route,a.time.time()))
            db.execute("INSERT INTO ad_comments VALUES('222','123','Librería','Buscaremos Un libro.',1,0)")
            plan=e.public_step(db,key,dict(clients={}))
        failure=dict(attempt_id=plan['attempt_id'],reason='timeout',clicked=False)
        self.assertEqual(self.c.post(url+'/delivery-failed',json=failure).status_code,422)
        self.assertEqual(self.c.post(url+'/delivery-failed',json=dict(failure,reason='composer_missing')).status_code,200)
        with a.transaction() as db:
            plan=e.public_step(db,key,dict(clients={}))
        e.save_comments([('345','123','Los libros de la buena memoria',plan['text'],1)])
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')
        self.assertEqual(self.c.get(url).json()['proof'],'345')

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
        for i in range(3):
            a.reconcile_profiles(profiles)
            self.assertEqual(self.c.get(url+'/reply').status_code,409 if i else 200)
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

    def test_photos_before_quote(self):
        photos=['https://example.org/a.jpg','https://example.org/b.jpg']
        url,messages=self.published_chat(photos+[photos[0]])
        for position,photo in enumerate(photos):
            step=self.c.get(url+'/reply').json()
            self.assertEqual(step['step'],'photo')
            self.assertEqual(step['image_url'],photo)
            self.assertNotIn('public_url',step)
            receipt=dict(conversation='42',position=position,message_id=f'mid.{position}',verified_outgoing=True)
            self.assertEqual(self.c.post(url+'/photo-sent',json=receipt).status_code,409)
            messages.append(dict(id=receipt['message_id'],role='assistant',image_attachment=True))
            self.assertEqual(self.c.get(url+'/reply').status_code,409)
            for _ in range(2):
                self.assertEqual(self.c.post(url+'/photo-sent',json=receipt).status_code,200)
        quote=self.c.get(url+'/reply').json()
        self.assertEqual(quote['step'],'quote')
        self.assertTrue(quote['text'].endswith(quote['public_url']))
        self.assertIn('$400 MXN',quote['text'])
        self.assertIn('El libro que le mostramos es el que usted recibirá en su domicilio.',quote['text'])
        self.assertNotIn('son de referencia',quote['text'])
        self.assertNotIn('example.org',quote['text'])
        messages.append(dict(id='mid.last',role='assistant',content=quote['text']))
        receipt=dict(message_id='mid.last',public_url=quote['public_url'],conversation='42')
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
        messages.append(dict(id='mid.proof',role='assistant',content=plan['text']))
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')
        other=self.c.post(self.path,json=dict(origin='messenger',event='p:42:customer',conversation='42',title='Otro')).json()
        self.assertNotEqual(other['id'],url.split('/')[-1])
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET state='published',result=(SELECT result FROM customer_requests WHERE proof='mid.proof'),published=123456,found=?,book_id='otro',public_url='https://example.org/otro' WHERE id=?",(a.time.time(),other['id']))
            db.execute("INSERT INTO publication_outbox(book_id,state) VALUES('otro','verified')")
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
            db.execute("UPDATE customer_requests SET state='published',found=?,book_id='otro',result=?,published=?,public_url='https://example.org/otro' WHERE id=?",
                       (a.time.time(),a.json.dumps(first['result']),first['published'],second['id']))
            db.execute("INSERT INTO publication_outbox(book_id,state) VALUES('otro','verified')")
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
        messages.append(dict(id='new',role='user',content='Gracias'))
        a.reconcile_profiles(profiles)
        self.assertEqual(self.c.get(url).json()['state'],'sent')
        self.assertEqual(self.c.get(self.path+'/'+second['id']+'/reply').status_code,409)
        messages.pop()
        for _ in range(2):
            a.reconcile_profiles(profiles)
            self.assertEqual(self.c.get(url).json()['proof'],quote['id'])
            self.assertEqual(self.c.get(self.path+'/'+second['id']+'/reply').status_code,200 if _==0 else 409)
            self.assertEqual(self.c.get(self.path+'/'+second['id']).json()['state'],'published')
