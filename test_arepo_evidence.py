import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import arepo_evidence as evidence
import arepo_requests as jobs


class EvidenceTests(unittest.TestCase):
    def test_comment_reference_must_be_from_meta(self):
        from scrappers.meta_inbox import parse_conversation, DEFAULT_URL
        link='<a href="https://www.facebook.com/permalink.php?id=100064161546206&amp;comment_id=123">View comment</a>'
        for fragment,expected in [(link,['123']), (link.replace('facebook.com','example.org'),[]),
                (link.replace('100064161546206','99'),[]),
                ('<div data-message-id="mid.fake">'+link+'</div>',[])]:
            html='<div role="region" aria-label="Message list">'+fragment+'</div>'
            result=parse_conversation(html,DEFAULT_URL,allow_empty=True,expected_name="Test")
            self.assertEqual(result.get('comment_ids',[]),expected)

    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db=patch.object(jobs,'DB',Path(tmp.name)/'requests.db')
        db.start()
        self.addCleanup(db.stop)
        self.messages=[dict(id='mid.in',role='user',content='Libros')]
        body=''
        with jobs.transaction() as conn:
            for i in range(5):
                title=f'Libro {i}'
                link=f'{evidence.STORE}{i}/'
                photos=[f'https://example.org/{i}/{j}.jpg' for j in range(2 if i==4 else 1)]
                data=dict(title=title,price=499,delivery_from=3,delivery_to=6,delivery_unit='días',image_urls=photos)
                conn.execute("""INSERT INTO customer_requests(id,origin,conversation,state,public_url,details,result)
                    VALUES(?,'messenger','42','notified',?,?,?)""",
                    (str(i),link,json.dumps(dict(event=f'{evidence.PAGE_ID}:42:mid.in')),json.dumps(data)))
                for url in photos:
                    self.messages.append(dict(id=f'mid.p{len(self.messages)}',role='attachment',image_attachment=True))
                body+=f'{title} $499 3 a 6 días {link} '
        self.messages.append(dict(id='mid.out',role='assistant',content=body))
        self.profiles={'clients':{f'meta:{evidence.PAGE_ID}:42':{'meta':dict(messages=self.messages,thread_id='42',page_id=evidence.PAGE_ID)}}}

    def check(self,expected):
        evidence.reconcile_bundles(self.profiles)
        with jobs.transaction(read=True) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM customer_requests WHERE state='sent'").fetchone()[0],expected)

    def test_shared_receipt(self):
        self.check(5)
        self.check(5)
        with jobs.transaction(read=True) as db:
            self.assertEqual({jobs.get(db,str(i))['proof'] for i in range(5)},{'mid.out'})
            self.assertEqual(db.execute('SELECT count(*) FROM photo_receipts').fetchone()[0],6)

    def test_changed_offer(self):
        original=self.messages[-1]['content']
        for value in ('$499','3 a 6','Libro 0','/0/'):
            self.messages[-1]['content']=original.replace(value,'incorrecto')
            self.check(0)

    def test_missing_photo(self):
        self.messages.pop(1)
        self.check(0)

    def test_wrong_sender(self):
        self.messages[-1]['role']='user'
        self.check(0)

    def test_shortened_public_links(self):
        first,second=[evidence.STORE+str(n)+'/' for n in (1,2)]
        short=evidence.STORE.split('/libro/')[0]+'/...'
        text=f'Libro tomo 1 $499 {short} Libro tomo 2 $599 {short} {first} {second} {first}'
        book=dict(title='Libro tomo 1',price=499)
        self.assertTrue(evidence.public_match(text,book,first))
        self.assertFalse(evidence.public_match(text,book,second))
        self.assertFalse(evidence.public_match(text.replace('$499','$599'),book,first))

    def test_public_reply_id(self):
        url=evidence.STORE+'0/'
        html=f'<div role="article">Los Libros De La Buena Memoria · Autor <a href="?id=100064161546206&comment_id=12&reply_comment_id=13">fecha</a>Libro 0 $499 <a href="{url}">...</a></div>'
        items=evidence.parse_comments(html,100)
        self.assertEqual(items[0][:2],('13','12'))
        with jobs.transaction() as db:
            db.execute("UPDATE customer_requests SET details=? WHERE id='0'",(json.dumps(dict(event=f'{evidence.PAGE_ID}:42:12')),))
        evidence.save_comments(items)
        evidence.save_comments(items)
        with jobs.transaction(read=True) as db:
            self.assertEqual(jobs.get(db,'0')['proof'],'13')
