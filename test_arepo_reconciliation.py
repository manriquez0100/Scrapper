import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock,patch
from fastapi import FastAPI,HTTPException
from fastapi.testclient import TestClient
import arepo_requests as jobs
import arepo_evidence as evidence
import arepo_reconciliation as recon


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher=patch.object(jobs,'DB',Path(tmp.name)/'db.sqlite3')
        patcher.start()
        self.addCleanup(patcher.stop)
        app=FastAPI()
        app.include_router(jobs.router)
        app.include_router(evidence.router)
        self.client=TestClient(app)
        self.path='/arepo/requests'
        self.cid='12345'
        self.thread='98765'
        self.bid='book1'
        self.url=evidence.STORE+self.bid+'/'
        self.book=dict(title='Un libro muy raro',author='Autor',edition='Edicion en espanol',
            condition='Usado',format='Tapa blanda',price=499,delivery_from=7,delivery_to=10,
            delivery_unit='dias habiles',image_urls=['https://example.org/a.jpg'])
        # Use the same actual customer-facing duration template.
        self.book['delivery_unit']='días hábiles'
        self.quote=jobs.quote_text(self.book,self.url)
        self.chat=dict(thread_id=self.thread,page_id=evidence.PAGE_ID,name='Cliente',
            status='queued',comment_ids=[self.cid],messages=[
                dict(role='user',id='mid.in',content='Un libro muy raro'),
                dict(role='assistant',id='mid.out',content=self.quote)])
        self.profiles={'clients':{f'meta:{evidence.PAGE_ID}:{self.thread}':{'meta':self.chat}}}
        with jobs.transaction() as db:
            db.execute("INSERT INTO publication_outbox(book_id,payload,state) VALUES(?,?,'verified')",
                       (self.bid,json.dumps(self.book)))
            db.execute("INSERT INTO ad_comments VALUES(?,?,?,?,?,?)",
                       (self.cid,'','Cliente','Busco Un libro muy raro',0,time.time()))

    def row(self,key,public=False):
        thread='fb-'+self.cid if public else self.thread
        event=f'{evidence.PAGE_ID}:{thread}:{self.cid if public else "mid.missing"}'
        details=dict(event=event,preferences='comment_id '+self.cid if public else '',title=self.book['title'])
        with jobs.transaction() as db:
            db.execute("""INSERT INTO customer_requests(id,origin,conversation,customer,title,details,state,
                received,found,published,result,book_id,public_url)
                VALUES(?,'messenger',?,?,?,?,'notified',?,?,?,?,?,?)""",
                (key,thread,'Cliente',self.book['title'],json.dumps(details),time.time(),time.time(),
                 time.time(),json.dumps(self.book),self.bid,self.url))
        return self.path+'/'+key

    def state(self,key):
        with jobs.transaction(read=True) as db:
            return jobs.get(db,key)

    def test_historical_private_exact_receipt_without_old_anchor(self):
        path=self.row('one')
        with patch.object(jobs,'load_profiles',AsyncMock(return_value=self.profiles)):
            result=self.client.get(path+'/reply')
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()['step'],'done')
            self.assertEqual(self.client.post(path+'/delivery-claim').json()['step'],'done')
        self.assertEqual(self.state('one')['proof'],'mid.out')
        with jobs.transaction(read=True) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM photo_receipts').fetchone()[0],0)

    def test_public_linked_to_verified_private_quote(self):
        path=self.row('pub',True)
        with patch.object(jobs,'load_profiles',AsyncMock(return_value=self.profiles)):
            r=self.client.get(path+'/reply')
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(r.json()['step'],'done')
        self.assertEqual(self.state('pub')['proof'],'mid.out')

    def test_name_alone_not_cross_channel_identity(self):
        self.row('pub',True)
        self.chat['comment_ids']=[]
        recon.reconcile_profiles(self.profiles)
        self.assertEqual(self.state('pub')['state'],'notified')
        self.chat['comment_ids']=[self.cid]
        self.chat['name']='Diferente'
        recon.reconcile_profiles(self.profiles)
        self.assertEqual(self.state('pub')['state'],'notified')

    def test_messenger_receives_existing_public_quote(self):
        path=self.row('private')
        self.chat['messages']=self.chat['messages'][:1]
        with jobs.transaction() as db:
            db.execute("INSERT INTO ad_comments VALUES(?,?,?,?,?,?)",
                       ('12346',self.cid,'Los Libros De La Buena Memoria',self.quote,1,time.time()))
        with patch.object(jobs,'load_profiles',AsyncMock(return_value=self.profiles)):
            result=self.client.get(path+'/reply')
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()['step'],'done')
        self.assertEqual(self.state('private')['proof'],'12346')

    def test_different_price_is_veto_not_receipt(self):
        path=self.row('private')
        self.chat['messages']=self.chat['messages'][:1]
        with jobs.transaction() as db:
            db.execute("INSERT INTO ad_comments VALUES(?,?,?,?,?,?)",
                       ('12346',self.cid,'Los Libros De La Buena Memoria',self.quote.replace('$499','$599'),1,time.time()))
        with patch.object(jobs,'load_profiles',AsyncMock(return_value=self.profiles)):
            result=self.client.get(path+'/reply')
            self.assertEqual(result.status_code,409)
        self.assertEqual(self.state('private')['state'],'notified')

    def test_cross_channel_duplicate_counts_once(self):
        self.row('private')
        recon.reconcile_profiles(self.profiles)
        path=self.row('public',True)
        recon.reconcile_profiles(self.profiles)
        with jobs.transaction(read=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM customer_requests WHERE state='sent'").fetchone()[0],1)
            self.assertEqual(jobs.get(db,'public')['state'],'merged')
            self.assertEqual(jobs.get(db,'public')['proof'],'mid.out')
        self.assertEqual(self.client.get(path+'/reply').json()['step'],'done')

    def test_same_receipt_for_other_identity_is_not_merged(self):
        path=self.row('private')
        with jobs.transaction() as db:
            db.execute("""INSERT INTO customer_requests(id,origin,conversation,customer,title,state,book_id,proof)
                VALUES('other','messenger','555','Otra persona','Un libro muy raro','sent',?,'mid.out')""",(self.bid,))
        with patch.object(jobs,'load_profiles',AsyncMock(return_value=self.profiles)):
            self.assertEqual(self.client.get(path+'/reply').status_code,409)
        self.assertEqual(self.state('private')['state'],'notified')

    def test_retry_is_persistent_bounded_and_read_only(self):
        self.row('private')
        with jobs.transaction() as db:
            # A started reservation remains untouched throughout retry.
            db.execute('INSERT INTO delivery_fence VALUES(?,?,?,?,?,?,?)',
                       (self.thread,'private','token','quote',-1,time.time()+180,time.time()))
            recon.queue(db,'private','messenger','private_read_timeout')
            recon.queue(db,'private','messenger','private_read_timeout')
            recon.queue(db,'private','messenger','intent_changed')
            db.execute('UPDATE reconcile_retries SET due=0')
        self.assertEqual(len(self.client.get(self.path+'/queues/retry').json()),1)
        fail=HTTPException(409,'timeout',headers={'X-Arepo-Reason':'private_read_timeout'})
        with patch.object(evidence,'check',AsyncMock(side_effect=fail)) as reader:
            self.assertTrue(asyncio.run(recon.retry_one()))
            self.assertFalse(asyncio.run(recon.retry_one()))
            reader.assert_awaited_once_with('private')
        with jobs.transaction() as db:
            self.assertEqual(recon.entries(db)[0]['attempts'],1)
            self.assertGreater(recon.entries(db)[0]['due'],time.time())
            self.assertEqual(db.execute('SELECT count(*) FROM delivery_fence').fetchone()[0],1)
            db.execute('UPDATE reconcile_retries SET due=0')
        # A semantic conflict after fresh read ends technical retries, no send.
        with patch.object(evidence,'check',AsyncMock(side_effect=HTTPException(409,'contexto'))):
            self.assertTrue(asyncio.run(recon.retry_one()))
        with jobs.transaction(read=True) as db:
            self.assertEqual(recon.entries(db),[])
            self.assertEqual(db.execute('SELECT count(*) FROM delivery_fence').fetchone()[0],1)
            self.assertEqual(jobs.get(db,'private')['state'],'notified')


if __name__=='__main__':
    unittest.main()
