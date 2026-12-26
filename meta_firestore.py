"""Private, incremental Meta mirror. Local SQLite is the durable outbox.

The scanner's local conversations remain authoritative. No Firebase reads,
leases, or history rewrites. Deterministic document IDs make uncertain commits
safe to retry (an ambiguous retry can still consume a second billed write).
Only enable after verifying the deployed Firestore rules deny client access.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)
COLLECTION = "meta_private_chats"
ROLES = {"user", "assistant", "attachment"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    item_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, kind TEXT NOT NULL,
    digest TEXT NOT NULL, payload TEXT, pending INTEGER NOT NULL,
    staged_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox(pending, staged_at);
CREATE TABLE IF NOT EXISTS budget (at REAL NOT NULL, writes INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS budget_at ON budget(at);
CREATE TABLE IF NOT EXISTS retry_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    failures INTEGER NOT NULL, next_at REAL NOT NULL
);
INSERT OR IGNORE INTO retry_state VALUES (1, 0, 0);
"""


def env_flag(name, default=False):
    return os.environ.get(name, str(default)).strip().lower() == "true"


def env_int(name, default, low, high):
    try:
        return max(low, min(high, int(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _iso(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat()


class MetaFirestoreMirror:
    """One scanner process / one outbox; all transactions are local and short."""

    def __init__(self, path, *, batch_size=100, daily_budget=2000,
                 include_text=True, expected_project=None, clock=time.time, jitter=random.uniform):
        self.path = Path(path)
        self.batch_size = max(1, min(250, int(batch_size)))
        self.daily_budget = max(1, int(daily_budget))
        self.include_text = include_text
        self.expected_project = expected_project
        self.clock = clock
        self.jitter = jitter

    @classmethod
    def from_env(cls, path):
        if not env_flag("META_FIRESTORE_SYNC_ENABLED"):
            return None
        if not env_flag("META_FIRESTORE_RULES_VERIFIED"):
            log.warning("Meta mirror disabled: private Firestore rules not verified")
            return None
        expected = os.environ.get("FIREBASE_PROJECT_ID", "").strip()
        if not expected:
            log.warning("Meta mirror disabled: FIREBASE_PROJECT_ID is required")
            return None
        return cls(path, expected_project=expected,
                   batch_size=env_int("META_FIRESTORE_BATCH_SIZE", 100, 1, 250),
                   daily_budget=env_int("META_FIRESTORE_WRITE_BUDGET_24H", 2000, 1, 20000),
                   include_text=env_flag("META_FIRESTORE_INCLUDE_TEXT", True))

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path, timeout=5)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA synchronous=FULL")
        con.execute("PRAGMA secure_delete=ON")
        con.executescript(SCHEMA)
        return con

    def stage(self, profile, messages):
        """Atomically stage new IDs and a changed summary, never scan timestamps.

        Caller supplies only newly observed live messages (plus any failed local
        staging IDs). For an unknown thread without a live message, do nothing.
        The ledger keeps sent IDs, but removes their text after delivery.
        """
        state = profile.get("meta", {})
        page_id = str(state.get("page_id") or "")
        thread_id = str(state.get("thread_id") or "")
        if not page_id or not thread_id or len(page_id) > 256 or len(thread_id) > 256:
            return 0
        chat_id = _digest([page_id, thread_id])
        now = self.clock()
        added = 0
        with closing(self._connect()) as con, con:
            for message in messages:
                source_id = str(message.get("id") or "")
                role = message.get("role")
                if not source_id or len(source_id) > 512 or role not in ROLES:
                    continue
                item_id = _digest([chat_id, source_id])
                payload = {"sourceMessageId": source_id, "role": role,
                           "registeredAt": _iso(now)}
                if self.include_text and role != "attachment":
                    content = str(message.get("content") or "")
                    payload["text"] = content[:12000]
                    if len(content) > 12000:
                        payload["textTruncated"] = True
                # Never copy attachment URLs/files, profiles, tokens, payment fields,
                # whole snapshots, LLM prompts or draft responses to this mirror.
                # Existing rows are immutable, including already acknowledged IDs.
                cursor = con.execute(
                    "INSERT OR IGNORE INTO outbox VALUES (?,?,?,?,?,1,?)",
                    (item_id, chat_id, "message", _digest([chat_id, source_id]),
                     _json(payload), now))
                added += cursor.rowcount
            summary_id = "chat:" + chat_id
            previous = con.execute("SELECT digest FROM outbox WHERE item_id=?",
                                   (summary_id,)).fetchone()
            if not added and previous is None:
                return 0
            history = state.get("messages", [])
            summary = {
                "pageId": page_id,
                "threadId": thread_id,
                "displayName": str(profile.get("name") or "")[:200],
                "lastMessageId": str(history[-1].get("id") or "")[:512] if history else "",
                "observedMessageCount": len(history),
                "status": str(state.get("status") or "")[:80],
                "needsReply": bool(state.get("needs_reply")),
                "lifecycleStage": str(profile.get("lifecycle", {}).get("stage") or "")[:100],
                "searchCount": len(profile.get("searches", [])),
                "resultCount": len(state.get("results", [])),
            }
            digest = _digest(summary)
            if previous is None or previous["digest"] != digest:
                payload = _json({**summary, "updatedAt": _iso(now)})
                con.execute(
                    """INSERT INTO outbox VALUES (?,?,?,?,?,1,?)
                       ON CONFLICT(item_id) DO UPDATE SET digest=excluded.digest,
                       payload=excluded.payload, pending=1, staged_at=excluded.staged_at""",
                    (summary_id, chat_id, "chat", digest, payload, now))
                added += 1
        return added

    def _reserve(self):
        now = self.clock()
        with closing(self._connect()) as con, con:
            # BEGIN IMMEDIATE makes the rolling budget reservation atomic.
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM budget WHERE at<=?", (now - 86400,))
            attempt = con.execute("SELECT * FROM retry_state WHERE singleton=1").fetchone()
            if attempt["next_at"] > now:
                return []
            spent = con.execute("SELECT COALESCE(SUM(writes),0) FROM budget").fetchone()[0]
            limit = min(self.batch_size, max(0, self.daily_budget - spent))
            if not limit:
                return []
            rows = con.execute(
                "SELECT * FROM outbox WHERE pending=1 ORDER BY staged_at,item_id LIMIT ?",
                (limit,)).fetchall()
            if rows:
                # Count attempted document writes, even when a timeout prevents
                # us from knowing whether the server committed the batch.
                con.execute("INSERT INTO budget VALUES (?,?)", (now, len(rows)))
            return rows

    def flush_once(self, db):
        """Commit one bounded batch; no reads or internal SDK retries."""
        if db is None or not self.path.exists():
            return 0
        if self.expected_project and getattr(db, 'project', None) != self.expected_project:
            return 0
        rows = self._reserve()
        if not rows:
            return 0
        try:
            batch = db.batch()
            for row in rows:
                chat = db.collection(COLLECTION).document(row["chat_id"])
                ref = chat if row["kind"] == "chat" else chat.collection("messages").document(row["item_id"])
                batch.set(ref, json.loads(row["payload"]))
            batch.commit(timeout=20, retry=None)
        except Exception as error:
            # No server exception message, URL, customer text, or document ID
            # in logs. A global cooldown covers outages/rate limit responses.
            with closing(self._connect()) as con, con:
                failures = con.execute("SELECT failures FROM retry_state WHERE singleton=1").fetchone()[0] + 1
                delay = min(900, 30 * (2 ** min(failures - 1, 5))) + self.jitter(0, 15)
                con.execute("UPDATE retry_state SET failures=?, next_at=? WHERE singleton=1",
                            (failures, self.clock() + delay))
            log.warning("Meta mirror commit failed (%s); pending retained", type(error).__name__)
            return 0
        with closing(self._connect()) as con, con:
            for row in rows:
                # A newer summary may have arrived while Firebase was busy.
                # Compare digest and staging timestamp, never clear that newer row.
                con.execute(
                    """UPDATE outbox SET pending=0,payload=NULL
                       WHERE item_id=? AND digest=? AND staged_at=?""",
                    (row["item_id"], row["digest"], row["staged_at"]))
            con.execute("UPDATE retry_state SET failures=0,next_at=0 WHERE singleton=1")
        return len(rows)

    def stats(self):
        """Aggregate only; no network calls and no customer data."""
        if not self.path.exists():
            return {"pending": 0, "attempted_writes_24h": 0, "delivered_messages": 0,
                    "mirror_reads": 0, "retry_after": 0}
        with closing(self._connect()) as con:
            pending = con.execute("SELECT COUNT(*) FROM outbox WHERE pending=1").fetchone()[0]
            delivered = con.execute("SELECT COUNT(*) FROM outbox WHERE pending=0 AND kind='message'").fetchone()[0]
            spent = con.execute("SELECT COALESCE(SUM(writes),0) FROM budget WHERE at>?",
                                (self.clock() - 86400,)).fetchone()[0]
            next_at = con.execute("SELECT next_at FROM retry_state WHERE singleton=1").fetchone()[0]
        return {"pending": pending, "attempted_writes_24h": spent,
                "delivered_messages": delivered, "mirror_reads": 0,
                "retry_after": max(0, round(next_at - self.clock()))}
