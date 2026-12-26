"""Webhook retries import each customer message only once into the sales workflow."""
import asyncio
import unittest
from copy import deepcopy
from types import SimpleNamespace

from meta_webhook_bridge import sync_once
from scrappers.meta_inbox import PAGE_ID


class Document:
    def __init__(self, id, row):
        self.id, self.row = id, row
        self.reference = SimpleNamespace(update=self.update)

    def to_dict(self):
        return deepcopy(self.row)

    def update(self, changes):
        self.row.update(changes)


class Collection:
    def __init__(self, documents):
        self.documents = documents

    def where(self, field, operator, value):
        assert (field, operator, value) == ('status', '==', 'pending')
        return self

    def limit(self, count):
        self.count = count
        return self

    def stream(self):
        return [doc for doc in self.documents if doc.row['status'] == 'pending'][:self.count]


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_imports_and_acknowledges_only_after_ingest(self):
        docs = [Document('second', {'status': 'pending', 'pageId': PAGE_ID, 'psid': '123', 'messageId': 'm2', 'text': 'En español', 'sentAt': '2026-12-19T12:01:00Z'}),
                Document('first', {'status': 'pending', 'pageId': PAGE_ID, 'psid': '123', 'messageId': 'm1', 'text': 'Busco un libro', 'sentAt': '2026-12-19T12:00:00Z'})]
        db = SimpleNamespace(collection=lambda _: Collection(docs))
        snapshots = []

        async def ingest(snapshot):
            snapshots.append(snapshot)

        async def load():
            return {'clients': {f'meta:{PAGE_ID}:123': {'name': 'Cliente real'}}}

        self.assertEqual(await sync_once(db, ingest, load), 2)
        self.assertEqual([row['messages'][0]['id'] for row in snapshots], ['m1', 'm2'])
        self.assertEqual(snapshots[0]['name'], 'Cliente real')
        self.assertEqual(await sync_once(db, ingest, load), 0)
        self.assertTrue(all(doc.row['status'] == 'processed' for doc in docs))

    async def test_failed_ingest_remains_pending_for_retry(self):
        document = Document('failed', {'status': 'pending', 'pageId': PAGE_ID, 'psid': '123', 'messageId': 'm1', 'text': 'Libro', 'sentAt': '2026-12-19T12:00:00Z'})
        db = SimpleNamespace(collection=lambda _: Collection([document]))

        async def fail(_):
            raise RuntimeError('disk unavailable')

        async def load():
            return {'clients': {}}

        with self.assertRaisesRegex(RuntimeError, 'disk unavailable'):
            await sync_once(db, fail, load)
        self.assertEqual(document.row['status'], 'pending')


if __name__ == '__main__':
    unittest.main()
