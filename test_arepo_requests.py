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
        self.assertIn('El libro que le mostramos es el que usted recibirá en su domicilio.',quote['text'])
        self.assertNotIn('son de referencia',quote['text'])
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
        messages.append(dict(id='new',role='user',content='Gracias'))
        a.reconcile_profiles(profiles)
        self.assertEqual(self.c.get(url).json()['state'],'notified')
        messages.pop()
        for _ in range(2):
            a.reconcile_profiles(profiles)
            self.assertEqual(self.c.get(url).json()['proof'],quote['id'])
            self.assertEqual(self.c.get(self.path+'/'+second['id']+'/reply').json()['step'],'photo')
            self.assertEqual(self.c.get(self.path+'/'+second['id']).json()['state'],'published')
