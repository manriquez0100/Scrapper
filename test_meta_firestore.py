"""Synthetic, offline tests for the Meta mirror and its actual ingest entry point."""
import os
import asyncio
import tempfile
import unittest
from copy import deepcopy
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from meta_firestore import MetaFirestoreMirror, COLLECTION


class Ref:
    def __init__(self, path=""):
        self.path = path
    def collection(self, name):
        return Ref(self.path + "/" + name)
    def document(self, name):
        return Ref(self.path + "/" + name)


class FakeDB:
    project = "test-private-project"
    def __init__(self):
        self.documents = {}
        self.batch_sizes = []
        self.ambiguous = False
        self.on_commit = None
    def collection(self, name):
        return Ref(name)
    def batch(self):
        db = self
        class Batch:
            def __init__(self):
                self.items = []
            def set(self, ref, data):
                self.items.append((ref.path, data))
            def commit(self, *, timeout, retry):
                assert retry is None and timeout == 20
                db.batch_sizes.append(len(self.items))
                db.documents.update(self.items)
                if db.on_commit:
                    db.on_commit()
                if db.ambiguous:
                    raise TimeoutError("test only")
        return Batch()


def message(i, *, role="user", text=None):
    return {"id": str(i), "role": role, "content": text or f"Synthetic message {i}"}


def profile(messages, thread="test-thread"):
    return {"name": "Synthetic reader", "meta": {"page_id": "test-page",
             "thread_id": thread, "messages": messages, "status": "queued",
             "needs_reply": True, "profile_url": "not-exported",
             "url": "not-exported", "response": "private draft"},
            "lifecycle": {"stage": "Searching"}}


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "outbox.sqlite3"
        self.now = 100000.0
        self.db = FakeDB()
        self.mirror = self.make()
    def make(self, **kwargs):
        return MetaFirestoreMirror(self.path, clock=lambda: self.now, jitter=lambda *_: 0, **kwargs)

    def test_250_messages_in_bounded_batches_no_reads_and_restart(self):
        messages = [message(i) for i in range(250)]
        p = profile(messages)
        self.assertEqual(self.mirror.stage(p, messages), 251)
        self.assertEqual(self.mirror.stage(p, messages), 0)
        self.assertEqual(self.mirror.flush_once(self.db), 100)
        self.mirror = self.make()
        self.assertEqual(self.mirror.stage(p, messages), 0)
        self.assertEqual(self.mirror.flush_once(self.db), 100)
        self.assertEqual(self.mirror.flush_once(self.db), 51)
        self.assertEqual(self.mirror.flush_once(self.db), 0)
        self.assertEqual(self.db.batch_sizes, [100, 100, 51])
        self.assertEqual(len(self.db.documents), 251)
        self.assertEqual(self.mirror.stats()["delivered_messages"], 250)
        self.assertEqual(self.mirror.stats()["attempted_writes_24h"], 251)
        self.assertEqual(self.mirror.stats()["mirror_reads"], 0)
        with closing(self.mirror._connect()) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM outbox WHERE payload IS NOT NULL").fetchone()[0], 0)

    def test_changes_summary_only_when_real_state_changes(self):
        p = profile([message(1)])
        self.mirror.stage(p, p["meta"]["messages"])
        self.mirror.flush_once(self.db)
        p["meta"]["imported_at"] = "later"
        p["last_seen"] = "later"
        self.assertEqual(self.mirror.stage(p, []), 0)
        p["meta"]["status"] = "ready"
        self.assertEqual(self.mirror.stage(p, []), 1)
        self.assertEqual(self.mirror.flush_once(self.db), 1)
        self.assertEqual(len(self.db.documents), 2)
        root = next(v for k, v in self.db.documents.items() if "/messages/" not in k)
        self.assertEqual(root["status"], "ready")
        self.assertNotIn("response", root)
        self.assertNotIn("profile_url", root)

    def test_ambiguous_commit_backoff_and_idempotent_replay(self):
        p = profile([message(1)])
        self.mirror.stage(p, p["meta"]["messages"])
        self.db.ambiguous = True
        self.assertEqual(self.mirror.flush_once(self.db), 0)
        self.assertEqual(self.mirror.stats()["pending"], 2)
        self.assertEqual(self.mirror.stats()["attempted_writes_24h"], 2)
        self.mirror = self.make()
        self.assertEqual(self.mirror.flush_once(self.db), 0)
        self.now += 31
        self.db.ambiguous = False
        self.assertEqual(self.mirror.flush_once(self.db), 2)
        self.assertEqual(len(self.db.documents), 2)
        self.assertEqual(self.mirror.stats()["attempted_writes_24h"], 4)
        self.assertEqual(self.mirror.stats()["pending"], 0)

    def test_rolling_budget_and_wrong_project(self):
        self.mirror = self.make(daily_budget=2, expected_project=FakeDB.project)
        self.mirror.stage(profile([message(1), message(2)]), [message(1), message(2)])
        other = FakeDB()
        other.project = "wrong"
        self.assertEqual(self.mirror.flush_once(other), 0)
        self.assertEqual(other.batch_sizes, [])
        self.assertEqual(self.mirror.flush_once(self.db), 2)
        self.assertEqual(self.mirror.flush_once(self.db), 0)
        self.now += 86401
        self.assertEqual(self.mirror.flush_once(self.db), 1)

    def test_different_threads_and_private_metadata(self):
        a = message(1, role="attachment", text="never copy attachment URI")
        b = message(1, text="synthetic text")
        self.mirror.stage(profile([a], "A"), [a])
        self.mirror.stage(profile([b], "B"), [b])
        self.mirror.flush_once(self.db)
        self.assertEqual(len(self.db.documents), 4)
        self.assertTrue(all(k.startswith(COLLECTION + "/") for k in self.db.documents))
        attachment = next(v for v in self.db.documents.values() if v.get("role") == "attachment")
        self.assertNotIn("text", attachment)
        self.assertFalse(any("never copy" in repr(v) for v in self.db.documents.values()))

    def test_newer_summary_during_commit_not_discarded(self):
        p = profile([message(1)])
        self.mirror.stage(p, p["meta"]["messages"])
        def update():
            self.now += 1
            p["meta"]["status"] = "ready"
            self.mirror.stage(p, [])
        self.db.on_commit = update
        self.mirror.flush_once(self.db)
        self.db.on_commit = None
        self.assertEqual(self.mirror.stats()["pending"], 1)
        self.mirror.flush_once(self.db)
        root = next(v for k, v in self.db.documents.items() if "/messages/" not in k)
        self.assertEqual(root["status"], "ready")

    def test_feature_and_rules_gates(self):
        with patch.dict(os.environ, {"META_FIRESTORE_SYNC_ENABLED": "true",
                                     "META_FIRESTORE_RULES_VERIFIED": "false"}, clear=True):
            self.assertIsNone(MetaFirestoreMirror.from_env(self.path))
        with patch.dict(os.environ, {"META_FIRESTORE_SYNC_ENABLED": "true",
                                     "META_FIRESTORE_RULES_VERIFIED": "true",
                                     "FIREBASE_PROJECT_ID": "test-private-project",
                                     "META_FIRESTORE_INCLUDE_TEXT": "false"}, clear=True):
            mirror = MetaFirestoreMirror.from_env(self.path)
            mirror.stage(profile([message(1)]), [message(1)])
            mirror.flush_once(self.db)
            doc = next(v for k, v in self.db.documents.items() if "/messages/" in k)
            self.assertNotIn("text", doc)


class WorkflowMirrorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Actual scanner ingestion, no browser, no Firebase SDK/credentials.
        from meta_workflow import create_meta_workflow
        from scrappers.meta_inbox import PAGE_ID, DEFAULT_URL, validate_url
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Path(self.temp.name) / "monitor.json"
        self.settings.write_text('{"urls":[],"enabled":false,"assistant_enabled":false,"auto_send_enabled":false}', encoding="utf-8")
        self.local = {"clients": {}, "conversations": []}
        async def load():
            return deepcopy(self.local)
        async def save(data):
            self.local = deepcopy(data)
        self.data_path = self.settings.parent / "data" / "meta_firestore_outbox.sqlite3"
        self.env = patch.dict(os.environ, {"META_FIRESTORE_SYNC_ENABLED":"true",
                                           "META_FIRESTORE_RULES_VERIFIED":"true",
                                           "FIREBASE_PROJECT_ID":FakeDB.project}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.load, self.save = load, save
        self.generate = AsyncMock()
        self.db = FakeDB()
        self.router, self.reader, self.ingest = create_meta_workflow(
            load, save, self.generate, self.settings, firestore_db=lambda:self.db)
        self.snapshot = {"page_id":PAGE_ID, "thread_id":validate_url(DEFAULT_URL),
                         "url":DEFAULT_URL, "name":"Synthetic reader", "profile_url":"",
                         "messages":[message(1)]}

    async def test_history_excluded_live_new_id_and_duplicate(self):
        historical = {**self.snapshot, "historical_import": True}
        await self.ingest(historical)
        self.assertFalse(self.data_path.exists())
        live = {**self.snapshot, "messages":[message(1), message(2)]}
        await self.ingest(live)
        await self.ingest(live)
        mirror = MetaFirestoreMirror(self.data_path)
        self.assertEqual(mirror.flush_once(self.db), 2)
        remote = [v for k,v in self.db.documents.items() if "/messages/" in k]
        self.assertEqual([item["sourceMessageId"] for item in remote], ["2"])
        self.generate.assert_not_awaited()

    async def test_attachment_only_is_mirrored_without_generating_reply(self):
        attachment = {**self.snapshot, "messages":[message(9, role="attachment")]}
        await self.ingest(attachment)
        mirror = MetaFirestoreMirror(self.data_path)
        self.assertEqual(mirror.flush_once(self.db), 2)
        remote = [v for k,v in self.db.documents.items() if "/messages/" in k]
        self.assertEqual(remote[0]["role"], "attachment")
        self.assertNotIn("text", remote[0])
        self.generate.assert_not_awaited()

    async def test_restart_worker_replays_durable_local_pending(self):
        from fastapi import FastAPI
        from meta_workflow import create_meta_workflow
        with patch.object(MetaFirestoreMirror, "stage", side_effect=OSError("synthetic")):
            await self.ingest(self.snapshot)
        router, _, _ = create_meta_workflow(self.load, self.save, self.generate,
            self.settings, firestore_db=lambda:self.db)
        app = FastAPI()
        app.include_router(router)
        async with app.router.lifespan_context(app):
            for _ in range(100):
                if len(self.db.documents) == 2:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(len(self.db.documents), 2)
            p = next(iter(self.local["clients"].values()))
            self.assertNotIn("meta_firestore_pending_ids", p)

    async def test_local_staging_failure_persists_pending_ids_until_recovery(self):
        with patch.object(MetaFirestoreMirror, "stage", side_effect=OSError("synthetic")):
            await self.ingest(self.snapshot)
        p = next(iter(self.local["clients"].values()))
        self.assertEqual(p["meta_firestore_pending_ids"], ["1"])
        self.assertEqual(p["meta"]["messages"][0]["id"], "1")
        # Same snapshot is not a new customer message, but the durable local
        # marker must still be replayed on the next import.
        await self.ingest(self.snapshot)
        p = next(iter(self.local["clients"].values()))
        self.assertNotIn("meta_firestore_pending_ids", p)
        self.assertEqual(MetaFirestoreMirror(self.data_path).flush_once(self.db), 2)


if __name__ == "__main__":
    unittest.main()
