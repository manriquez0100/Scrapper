"""Offline acceptance tests spanning the inbox, offer, publisher, reader and dashboard."""
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import arepo_dispatch as dispatch
import arepo_operations as operations
import arepo_publisher as publisher
import arepo_requests as jobs
import arepo_transport as transport
import meta_incremental as inbox
import meta_turns
from scrappers.meta_inbox import PAGE_ID


class IncrementalCycle(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(jobs, 'DB', Path(root) / 'cycle.sqlite3'))
        self.enterContext(patch.dict(os.environ, AREPO_PILOT='1', AREPO_EMAIL_ENABLED='false'))
        self.enterContext(patch.object(jobs.stages, 'transport',
            return_value=dict(enabled=True, auto_send_enabled=True)))
        self.clock = self.enterContext(patch.object(time, 'time', return_value=int(time.time())))
        self.enterContext(patch.object(meta_turns, 'guard'))
        self.mail = self.enterContext(patch.object(publisher, 'send_trigger'))
        # Fake only the catalog boundary. Keep SQLite publication and pre-send checks real.
        self.catalog = Mock()
        self.enterContext(patch.dict(sys.modules, firestore_catalog=SimpleNamespace(
            catalog_document_id=lambda book: 'ab' * 12, catalog_writer=self.catalog)))
        self.publish = self.enterContext(patch.object(publisher, 'publish'))
        self.verify = self.enterContext(patch.object(publisher, 'verify', return_value=True))
        self.snap = dict(page_id=PAGE_ID, thread_id='42', name='Lector de prueba',
                         messages=[dict(role='user', id='mid.in', content='Busco El bosque')])
        self.photo = self.enterContext(patch.object(transport, 'send_photo', side_effect=self.send_photo))
        self.text = self.enterContext(patch.object(transport, 'send_text', side_effect=self.send_text))
        self.timeout = False
        self.start_reader()

    def start_reader(self):
        self.reader = SimpleNamespace(excluded_ids=set(), commands=Queue(), stop_event=Event(),
            read_conversation=lambda *_: self.snap,
            profiles=lambda: {'clients': {f'meta:{PAGE_ID}:42': {'meta': self.snap}}})
        meta_turns.initialize(self.reader)
        with jobs.transaction() as db:
            self.reader.owner = inbox.acquire(db, time.time())
            db.execute('UPDATE meta_reader SET dispatch=1 WHERE page_id=?', (PAGE_ID,))

    def record(self, snap):
        with jobs.transaction() as db:
            return inbox.record(db, snap, time.time())

    def append_message(self, permit, **message):
        self.assertTrue(permit())
        self.snap = dict(self.snap, messages=[*self.snap['messages'], dict(role='assistant', **message)])
        return self.snap

    def send_photo(self, driver, reader, snap, url, permit):
        return self.append_message(permit, id='mid.photo', image_attachment=True, content='')

    def send_text(self, driver, reader, snap, text, permit):
        result = self.append_message(permit, id='mid.quote', content=text)
        if self.timeout:
            raise TimeoutError('Lost acknowledgement after submit')
        return result

    def test_manual_publication_only(self):
        import asyncio, arepo_service as service
        key=self.publish_request(pending_only=True)
        meta_turns.stop_reader(self.reader)
        async def cycle():
            stop=asyncio.Event()
            original=publisher.tick
            def tick(lane):
                try:
                    self.assertEqual(lane,'publication')
                    original(lane)
                finally:
                    loop.call_soon_threadsafe(stop.set)
            loop=asyncio.get_running_loop()
            with patch.object(publisher,'tick',side_effect=tick) as calls:
                await asyncio.wait_for(service.run(stop),5)
                calls.assert_called_once_with('publication')
        with patch.dict(os.environ,AREPO_PUBLICATION='1',AREPO_LOCAL_SEARCH='0',AREPO_PILOT='0'):
            asyncio.run(cycle())
            publisher.tick('publication')
        with jobs.transaction(read=True) as db:
            self.assertEqual(jobs.get(db,key)['state'],'published')
            self.assertEqual(inbox.state(db)['status'],'stopped')
            self.assertEqual(db.execute("SELECT count(*) FROM publication_events WHERE request=? AND event='BOOK_PUBLISHED'",(key,)).fetchone()[0],1)
        self.publish.assert_called_once()
        self.verify.assert_called_once()
        self.mail.assert_not_called()
        self.photo.assert_not_called()
        self.text.assert_not_called()

    def publish_request(self,pending_only=False):
        with jobs.transaction() as db:
            inbox.discover(db, [dict(id='42', name=self.snap['name'], unread=1)], time.time())
            kind, chat = meta_turns.task(db, inbox.state(db), self.reader, time.time())
            self.assertEqual((kind, chat['conversation_id']), ('chat', '42'))
            token = inbox.begin(db, self.reader.owner, kind, time.time())
            self.assertTrue(token)
            key = inbox.record(db, self.snap, time.time())
            self.assertTrue(key)
            inbox.finish(db, self.reader.owner, token, time.time(), chat)
        self.assertIsNone(self.record(self.snap))
        intent = jobs.BookIntent(title='El bosque', author='Autora')
        self.assertEqual(jobs.split_books(key, [intent]), [
            dict(id=key, title=intent.title, state='received')])
        self.assertEqual(jobs.claim(key)['state'], 'searching')
        self.clock.return_value += 20
        offer = jobs.QuoteBook(title=intent.title, author=intent.author, seller_name='Librería',
            url='https://example.org/book', image_urls=['https://example.org/cover.jpg'],
            format='Tapa dura', condition='Nuevo', stock=1, cost=200, shipping=50, price=499,
            delivery_from=1, delivery_to=2, delivery_unit='semanas', confirmed=True)
        row = jobs.save(key, offer)
        self.assertEqual(row['state'], 'pending_publication')
        if pending_only:
            return key
        with jobs.transaction(read=True) as db:
            self.assertIsNone(dispatch.next_delivery(db, self.reader, time.time()))
        self.clock.return_value += 5
        publisher.tick('publication')
        self.publish.assert_called_once()
        self.verify.assert_called_once()
        document = self.catalog.db.collection.return_value.document
        document.return_value.get.return_value.to_dict.return_value = dict(
            title=offer.title, author=offer.author, stock=1, availability=True,
            priceIncludesShipping=True, price=499, delivery='1 a 2 semanas')
        with jobs.transaction(read=True) as db:
            self.assertEqual(jobs.get(db, key)['state'], 'published')
            self.assertEqual(operations.overview(db)['totals']['ready'], 1)
        return key

    def delivery_turn(self):
        # Resume the persistent queue with a fresh reader at the next allowed turn.
        meta_turns.stop_reader(self.reader)
        self.clock.return_value += 300
        self.start_reader()
        with jobs.transaction() as db:
            kind, target = meta_turns.task(db, inbox.state(db), self.reader, time.time())
            self.assertEqual((kind, target), ('delivery', '42'))
            token = inbox.begin(db, self.reader.owner, kind, time.time())
            self.assertTrue(token)
            self.assertIsNone(inbox.begin(db, self.reader.owner, 'chat', time.time()))
        dispatch.execute(self.reader, None, target, self.record)
        with jobs.transaction() as db:
            inbox.finish(db, self.reader.owner, token, time.time())

    def assert_delivered_once(self, key, elapsed):
        meta_turns.stop_reader(self.reader)
        self.start_reader()
        self.assertIsNone(self.record(self.snap))
        publisher.tick('publication')
        with jobs.transaction(read=True) as db:
            self.assertIsNone(dispatch.next_delivery(db, self.reader, time.time()))
            row = jobs.get(db, key)
            self.assertEqual((row['state'], row['proof']), ('sent', 'mid.quote'))
            self.assertIn(row['public_url'], self.snap['messages'][-1]['content'])
            receipts = db.execute('SELECT stage, message FROM meta_attempt_proofs ORDER BY rowid')
            self.assertEqual([tuple(r) for r in receipts], [('photo', 'mid.photo'), ('quote', 'mid.quote')])
            report = operations.overview(db)
            totals = report['totals']
            self.assertEqual((totals['ready'], totals['delivered_hour']), (0, 1))
            self.assertEqual((totals['wait_to_quote'], totals['wait_to_delivery']), (20, elapsed))
            self.assertEqual(len(report['confirmed']), 1)
            quote = report['confirmed'][0]
            self.assertEqual((quote['id'], quote['cost'], quote['price'], quote['margin']),
                             (key, 250, 499, 249))
        self.publish.assert_called_once()
        self.photo.assert_called_once()
        self.text.assert_called_once()
        self.mail.assert_not_called()

    def test_delivery_survives_restart(self):
        key = self.publish_request()
        self.delivery_turn()
        self.assert_delivered_once(key, 300)

    def test_restart_reconciles_lost_acknowledgement_without_replay(self):
        key = self.publish_request()
        self.timeout = True
        self.delivery_turn()
        with jobs.transaction(read=True) as db:
            task = db.execute('SELECT state FROM delivery_tasks WHERE request=?', (key,)).fetchone()
            self.assertEqual(task[0], 'uncertain')
            self.assertEqual(operations.overview(db)['totals']['delivered_hour'], 0)
        self.delivery_turn()
        self.assert_delivered_once(key, 600)
