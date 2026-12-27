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
