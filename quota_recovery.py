"""Local, restart-safe pause and minimal seller view during a Firestore outage."""
import time
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from scraper_checkpoint import read_checkpoint

PAUSED = 'Cuota de Firebase agotada. Las cotizaciones quedan guardadas y se reanudarán automáticamente.'


def exhausted(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        text = str(error).lower()
        if (type(error).__name__ in ('ResourceExhausted', 'TooManyRequests')
                or 'resource_exhausted' in text or 'quota exceeded' in text
                or 'resourceexhausted' in text or '429' in text and any(
                    word in text for word in ('quota', 'cuota', 'firestore', 'firebase'))):
            return True
        error = getattr(error, '__cause__', None) or getattr(error, '__context__', None)
    return False


class Recovery:
    def __init__(self, folder, namespace):
        self.path = Path(folder) / (namespace + 'quote_recovery.sqlite3') if folder else None
        self.namespace = namespace
        self.state = {}
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, position INTEGER, payload TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS recovery (id INTEGER PRIMARY KEY, payload TEXT)")
            saved = db.execute("SELECT payload FROM recovery WHERE id=1").fetchone()
            if saved:
                self.state = json.loads(saved[0])
                self.state['requests'] = [json.loads(r[0]) for r in db.execute(
                    "SELECT payload FROM pending ORDER BY position")]
                return
        # One-time migration from the previous checkpoint. Keep it as a backup.
        self.state = read_checkpoint(self.path.with_suffix('.json'))
        self.save()

    def save(self):
        if not self.path:
            return
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR REPLACE INTO recovery VALUES(1,?)',
                       (json.dumps({k:v for k,v in self.state.items() if k != 'requests'}),))
            removed = {r[0] for r in db.execute('SELECT id FROM pending')}
            for position, row in enumerate(self.state.get('requests', [])):
                removed.discard(row['requestId'])
                db.execute("""INSERT INTO pending VALUES(?,?,?) ON CONFLICT(id) DO UPDATE
                    SET position=excluded.position, payload=excluded.payload
                    WHERE position<>excluded.position OR payload<>excluded.payload""",
                    (row['requestId'], position, json.dumps(row, ensure_ascii=False, sort_keys=True)))
            db.executemany('DELETE FROM pending WHERE id=?', [(key,) for key in removed])

    def checkpoint(self, rows):
        # Never execute a local snapshot. Only a fresh Firestore lease authorizes work.
        fields = ('requestId','query','status','progress','sources','resultIds','candidateIds','jobs')
        items = [{k:r[k] for k in fields if k in r} for r in rows if r.get('requestId')]
        if self.state.get('requests') != items:
            previous = self.state.get('requests', [])
            self.state['requests'] = items
            try:
                self.save()
            except Exception:
                self.state['requests'] = previous
                raise

    def pause(self):
        seconds = min(3600, max(300, self.state.get('delay', 0)*2))
        self.state.update(delay=seconds, retryAt=time.time()+seconds)
        self.save()

    def remaining(self):
        return max(0, self.state.get('retryAt', 0)-time.time())

    def probe(self, db):
        # A successful read alone does not mean writes have recovered.
        ref = db.collection(self.namespace+'search_queue_health').document('recovery')
        ref.get(retry=None, timeout=10)
        ref.set({'checkedAt':time.time()}, retry=None, timeout=10)
        self.state.update(delay=0, retryAt=0)
        self.save()
