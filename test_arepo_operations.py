import json
import sqlite3
import unittest
from unittest.mock import patch

from arepo_operations import DAY, HOUR, overview


class OperationsTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.now = 500000 * HOUR + 120
        self.db.executescript("""
            CREATE TABLE customer_requests(id TEXT PRIMARY KEY, customer, conversation, title,
                state, received, found, published, responded, public_url, book_id, error, result, proof, origin);
            CREATE TABLE local_quotes(request, state, created);
            CREATE TABLE reconciliation(request, reason);
            CREATE TABLE public_tracking(request, phase, reason);
            CREATE TABLE delivery_links(request, message);
            CREATE TABLE publication_outbox(book_id, error, retry);
        """)

    def request(self, key, state, **extra):
        fields = dict(id=key, conversation='187', title='Ejemplo', state=state,
                      received=self.now-300, origin='messenger')
        fields.update(extra)
        sql = 'INSERT INTO customer_requests ('+','.join(fields)+') VALUES ('+','.join('?' for _ in fields)+')'
        self.db.execute(sql, tuple(fields.values()))

    def read(self):
        self.db.execute('PRAGMA query_only=ON')
        try:
            with patch('arepo_operations.time.time', return_value=self.now):
                return overview(self.db)
        finally:
            self.db.execute('PRAGMA query_only=OFF')

    def test_receipts_use_event_hour_even_for_older_requests(self):
        self.request('old','sent',received=self.now-3*DAY,published=self.now-240,responded=self.now-60,proof='mid.abc')
        self.request('group','sent',published=self.now-210,responded=self.now-150)
        self.db.execute("INSERT INTO delivery_links VALUES('group','mid.group')")
        self.request('unverified','sent',responded=self.now-10)
        self.request('late','sent',responded=self.now+20, proof='mid.later')
        self.request('merged','merged')
        self.request('web','published',origin='deep')
        self.request('empty','review',title=' ')
        result = self.read()
        self.assertEqual(len(result['hourly']), 24)
        self.assertEqual(result['hourly'][-1]['delivered'], 1)
        self.assertEqual(result['hourly'][-2]['delivered'], 1)
        self.assertEqual(result['totals']['delivered_hour'], 2)
        self.assertEqual(result['totals']['wait_to_delivery'], 120)
        self.assertEqual([r['id'] for r in result['items']], ['unverified'])
        self.assertTrue(result['items'][0]['review'])

    def test_confirmed_terms_per_book_include_shipping_not_other_sales(self):
        self.request('delivered','sent',responded=self.now-30,proof='mid.ok',
            result=json.dumps(dict(cost=215,shipping=80,price=499)))
        self.request('pending','published',published=self.now-80,public_url='book')
        self.request('old','sent',responded=self.now-DAY-20,proof='mid.old')
        report=self.read()
        self.assertEqual(len(report['confirmed']),1)
        book=report['confirmed'][0]
        self.assertEqual((book['price'],book['cost'],book['margin']),(499,295,204))
        self.assertEqual(report['items'][0]['published'],self.now-80)

    def test_legacy_schema_and_active_work_are_read_only(self):
        self.request('a','notified',conversation='fb-103',published=self.now-4000,
                     received=self.now-5000,found=self.now-4400,public_url='book')
        self.request('b','review',conversation='manual-1')
        self.request('c','searching')
        self.db.execute("INSERT INTO local_quotes VALUES('c','partial',1)")
        totals = self.read()['totals']
        self.assertEqual((totals['public'],totals['private'],totals['over_hour']), (1,0,1))
        self.assertEqual((totals['partial'],totals['review'],totals['scheduled']), (1,1,0))
        self.assertEqual(totals['wait_to_quote'], 600)
        self.assertIsNone(totals['wait_to_delivery'])
        self.db.execute('CREATE TABLE search_recovery(request,action,due,reason)')
        self.db.execute("INSERT INTO search_recovery VALUES('c','retry',?,'Revisar fuentes')",(self.now+600,))
        self.assertEqual(self.read()['totals']['scheduled'],1)
        self.db.execute("UPDATE search_recovery SET action='review',due=NULL")
        self.assertEqual(self.read()['totals']['review'],2)

    def test_price_approval_applies_only_to_exact_book_and_price(self):
        self.db.executescript("""
            CREATE TABLE delivery_tasks(request,state,due,reason,avoided,conflicts);
            CREATE TABLE delivery_exceptions(request,book_id,price,authorized);
            INSERT INTO delivery_tasks VALUES('one','review',NULL,'Importe pendiente',3,2);
        """)
        self.request('one','notified',public_url='book',book_id='current',
                     result=json.dumps(dict(price=1501,cost='999.95',shipping='100')))
        self.request('two','published',public_url='other',book_id='other',
                     result=json.dumps(dict(price=1500,cost=310)))
        self.db.execute("INSERT INTO delivery_exceptions VALUES('one','old',1501,?)",(self.now-50,))
        result = self.read()
        one, two = result['items']
        self.assertEqual((result['totals']['avoided'],result['totals']['conflicts']),(3,2))
        self.assertTrue(one['exception'])
        self.assertEqual((one['cost'],one['margin']), (1099.95,401.05))
        self.assertFalse(two['exception'])
        self.assertIsNone(two['margin'])
        self.db.execute("UPDATE delivery_exceptions SET book_id='current', price=1600")
        self.assertTrue(self.read()['items'][0]['exception'])
        self.db.execute('UPDATE delivery_exceptions SET price=1501')
        self.assertFalse(self.read()['items'][0]['exception'])

    def test_only_confirmed_followups_and_linked_sales_use_their_own_hour(self):
        self.db.executescript("""
            CREATE TABLE search_followups(state,message,sent_at);
            CREATE TABLE flow_outcome(request,recorded,sale);
        """)
        self.request('closed','review')
        self.db.executemany('INSERT INTO search_followups VALUES (?,?,?)', [
            ('sent','mid.1',self.now-60), ('sent','mid.1',self.now-55),
            ('draft',None,self.now-20), ('sent','mid.2',None), ('unknown','mid.3',self.now-50)])
        self.db.executemany('INSERT INTO flow_outcome VALUES (?,?,?)', [
            ('linked',self.now-250,'sale-1'), ('closed',self.now-1,None)])
        report = self.read()
        self.assertEqual(report['items'], [])
        self.assertEqual(report['totals']['followups_day'],1)
        self.assertEqual(report['hourly'][-1]['followups'],1)
        self.assertEqual(report['hourly'][-2]['sales'],1)
        self.assertEqual(report['hourly'][-1]['sales'],0)
