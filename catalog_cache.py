"""Persistent, shared store catalog. Browsing/searching never queries Firestore.

The one-time import reads batches of 20 and checkpoints each committed batch.
All subsequent scraper upserts update this mirror after the Firestore transaction.
Keep this file on persistent storage when deploying the backend.
"""
import asyncio
import json
import logging
import os
import sqlite3
import time
import unicodedata
import re
import hashlib
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from scraper_checkpoint import acquire_checkpoint_lock

logger = logging.getLogger(__name__)
PAGE_SIZE = 20


def full_import_due(cache):
    # Initial import remains resumable. A ready mirror is incremental by default.
    period = int(os.getenv('CATALOG_FULL_SYNC_SECONDS', '0'))
    return period > 0 and (bool(cache.state('generation')) or
                           time.time() - float(cache.state('full_sync_at', '0')) >= max(3600, period))


def delta_due(cache):
    return time.time() - float(cache.state('delta_at', '0')) >= max(60, int(os.getenv('CATALOG_DELTA_SYNC_SECONDS', '900')))


class CatalogSyncBusy(Exception):
    pass


def sync_lock(path):
    try:
        return acquire_checkpoint_lock(path)
    except OSError as error:
        raise CatalogSyncBusy('La sincronización del catálogo ya está en curso.') from error


def normalize(value):
    value = unicodedata.normalize('NFD', str(value or ''))
    value = ''.join(c for c in value if not unicodedata.combining(c)).lower()
    return re.sub(r'[^a-z0-9]+', ' ', value).strip()


class CatalogCache:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            # The public-index reader scans the full mirror while seller and
            # scraper processes keep committing books to this local file.
            db.execute('PRAGMA journal_mode=WAL').fetchone()
            db.executescript('''
                CREATE TABLE IF NOT EXISTS books (
                    id TEXT PRIMARY KEY, document TEXT NOT NULL,
                    title TEXT NOT NULL, search TEXT NOT NULL, category TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS quote_search ON books(search,title,id);
                CREATE TABLE IF NOT EXISTS scraper_receipts (
                    scope TEXT NOT NULL, root_id TEXT NOT NULL, listing_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, confirmed_at REAL NOT NULL,
                    PRIMARY KEY(scope, root_id)
                );
                CREATE INDEX IF NOT EXISTS receipts_listing ON scraper_receipts(listing_id);
                CREATE INDEX IF NOT EXISTS receipts_time ON scraper_receipts(confirmed_at);
                CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS scan_seen (id TEXT PRIMARY KEY, generation TEXT NOT NULL);
            ''')

    def connect(self):
        # closing is used by callers: sqlite's transaction context alone doesn't close.
        return closing(sqlite3.connect(self.path, timeout=30))

    @staticmethod
    def _state(db, key, default=''):
        row = db.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
        return row[0] if row else default

    @staticmethod
    def _set_state(db, key, value):
        db.execute('INSERT OR REPLACE INTO state VALUES (?, ?)', (key, str(value)))

    def state(self, key, default=''):
        with self.connect() as db:
            return self._state(db, key, default)

    def set_state(self, key, value):
        with self.connect() as db:
            self._set_state(db, key, value)
            db.commit()

    @staticmethod
    def _record(db, identifier, document):
        document = json.loads(json.dumps(document, default=str, ensure_ascii=False))
        # Do not let an older import batch overwrite a simultaneous scraper commit.
        old = db.execute('SELECT document FROM books WHERE id=?', (identifier,)).fetchone()
        if old:
            previous = json.loads(old[0])
            if str(previous.get('updatedAt', '')) > str(document.get('updatedAt', '')):
                return None
            if previous == document:
                return False
        db.execute('DELETE FROM scraper_receipts WHERE listing_id=? OR root_id=?', (identifier, identifier))
        terms = document.get('searchTerms') or []
        if isinstance(terms, str):
            terms = [terms]
        title = normalize(document.get('title') or document.get('titulo'))
        search = normalize(' '.join(str(x or '') for x in [
            document.get('title') or document.get('titulo'),
            document.get('author') or document.get('autor'), document.get('category'),
            document.get('publisher') or document.get('editorial'), document.get('isbn'),
            document.get('textFromQuery'), *terms,
        ]))
        db.execute('INSERT OR REPLACE INTO books VALUES (?, ?, ?, ?, ?)', (
            identifier, json.dumps(document, ensure_ascii=False), title, search,
            str(document.get('category') or 'Catálogo'),
        ))

        return True

    def scraper_lookup(self, scope, root_id, fingerprint):
        # Only confirmed results qualify. A missing row is a hint, never an
        # authorization to overwrite the cloud copy.
        with self.connect() as db:
            db.execute('BEGIN')
            if self._state(db, 'scope', scope) != scope:
                raise RuntimeError('El catálogo local pertenece a otra colección de Firebase.')
            confirmed = db.execute('''
                SELECT r.listing_id FROM scraper_receipts r JOIN books b ON b.id=r.listing_id
                WHERE r.scope=? AND r.root_id=? AND r.fingerprint=?
                AND r.confirmed_at>? AND r.confirmed_at<=?
            ''', (scope,root_id,fingerprint,time.time()-300,time.time())).fetchone()
            missing = self._state(db,'ready')=='1' and not db.execute(
                'SELECT 1 FROM books WHERE id=?',(root_id,)).fetchone()
            return (confirmed[0] if confirmed else None), missing

    def record(self, identifier, document, *, receipt=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            changed = self._record(db, identifier, document)
            if receipt and changed is not None:
                scope, root_id, fingerprint = receipt
                db.execute('DELETE FROM scraper_receipts WHERE confirmed_at<=?', (time.time()-300,))
                db.execute('INSERT OR REPLACE INTO scraper_receipts VALUES (?,?,?,?,?)',
                           (scope,root_id,identifier,fingerprint,time.time()))
            # Commit the publication request with the book, even in a CLI worker
            # that can exit before the backend has rebuilt the public index.
            version = int(self._state(db, 'public_index_requested', '0'))
            if changed:
                version += 1
                self._set_state(db, 'public_index_requested', version)
                if document.get('source') == 'manual':
                    self._set_state(db, 'manual_index_requested', version)
            generation = self._state(db, 'generation')
            if generation:
                db.execute('INSERT OR REPLACE INTO scan_seen VALUES (?, ?)', (identifier, generation))
            db.commit()
            return version

    def publication_status(self):
        with self.connect() as db:
            rows = dict(db.execute("SELECT key,value FROM state WHERE key IN ('public_index_requested','public_index_completed')"))
        requested = int(rows.get('public_index_requested', 0))
        completed = int(rows.get('public_index_completed', 0))
        return {'requested': requested, 'completed': completed, 'pending': requested > completed}

    def page(self, page=1, query='', selection=0, *, rank_titles=False):
        if self.state('ready') != '1':
            raise RuntimeError('El índice del catálogo todavía no está listo.')
        terms = normalize(query).split()
        where = ' AND '.join('search LIKE ?' for _ in terms) or '1=1'
        parameters = [f'%{term}%' for term in terms]
        title_order = 'CASE WHEN title=? THEN 0 ELSE 1 END'
        order_parameters = [normalize(query)]
        if rank_titles and terms:
            # Administration must distinguish editions before limiting Firebase reads.
            title_matches = ' AND '.join('title LIKE ?' for _ in terms)
            title_order = f'''CASE WHEN title=? THEN 0
                WHEN instr(' '||title||' ', ' '||?||' ')>0 THEN 1
                WHEN {title_matches} THEN 2 ELSE 3 END,
                CASE lower(coalesce(json_extract(document,'$.source'),''))
                    WHEN 'buscalibre' THEN 0 WHEN 'amazon' THEN 1
                    WHEN 'mercadolibre' THEN 2 WHEN 'abebooks' THEN 3
                    WHEN 'gandhi' THEN 4 WHEN 'tobeiradeoza' THEN 5
                    WHEN 'libreroenandanzas' THEN 6 WHEN 'valhalla' THEN 7 ELSE 8 END'''
            order_parameters = [normalize(query), normalize(query), *parameters]
        with self.connect() as db:
            # One SQLite snapshot keeps count, page boundaries and cards consistent.
            db.execute('BEGIN')
            total = db.execute(f'SELECT COUNT(*) FROM books WHERE {where}', parameters).fetchone()[0]
            current = min(max(1, page), max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
            # Stable rotation offers another selection without randomizing every page.
            pivot = hashlib.sha256(str(selection).encode()).hexdigest()[:24] if selection else ''
            rows = db.execute(f'''SELECT id, document FROM books WHERE {where}
                ORDER BY {title_order},
                    CASE WHEN id>=? THEN 0 ELSE 1 END, id LIMIT ? OFFSET ?''',
                [*parameters, *order_parameters, pivot, PAGE_SIZE, (current - 1) * PAGE_SIZE]).fetchall()
            catalog_total = db.execute('SELECT COUNT(*) FROM books').fetchone()[0]
            categories = [r[0] for r in db.execute('SELECT DISTINCT category FROM books ORDER BY category')]
        return {'books': [{'id': row[0], **json.loads(row[1])} for row in rows],
                'total': total, 'catalogTotal': catalog_total, 'page': current,
                'pageSize': PAGE_SIZE, 'categories': categories}

    def quote_candidates(self, query, limit=20):
        """Find relevant SKUs before fetching JSON. No totals or categories needed."""
        if self.state('ready') != '1':
            raise RuntimeError('El índice del catálogo todavía no está listo.')
        key = normalize(query)
        if not key:
            return []
        terms = list(dict.fromkeys(key.split()))[:32]
        where = ' AND '.join('search LIKE ?' for _ in terms)
        order = 'CASE WHEN title=? THEN 0 WHEN instr(title,?)>0 THEN 1 ELSE 2 END'
        with self.connect() as db:
            db.execute('BEGIN')
            ids = db.execute(f"""SELECT id FROM books INDEXED BY quote_search
                WHERE {where} ORDER BY {order}, length(title), id LIMIT ?""",
                [*(f'%{term}%' for term in terms),key,key,min(80,limit)])
            return [{'id':k, **json.loads(db.execute('SELECT document FROM books WHERE id=?',(k,)).fetchone()[0])}
                    for k, in ids]

    def book(self, identifier):
        with self.connect() as db:
            row = db.execute('SELECT document FROM books WHERE id=?', (identifier,)).fetchone()
        return {'id': identifier, **json.loads(row[0])} if row else None

    def bootstrap(self, client, collection='books', refresh=False):
        """Exactly one initial import, resumable after quota/network/process failure."""
        lock = sync_lock(self.path)
        try:
            scope = f'{client.project}/{collection}'
            if self.state('scope', scope) != scope:
                raise RuntimeError('El índice pertenece a otro proyecto/colección de Firebase.')
            if self.state('ready') == '1' and not refresh and not self.state('generation'):
                return
            self.set_state('scope', scope)
            if not self.state('generation'):
                with self.connect() as db:
                    self._set_state(db, 'generation', uuid4().hex)
                    self._set_state(db, 'cursor', '')
                    self._set_state(db, 'scan_started', datetime.now(timezone.utc).isoformat())
                    db.commit()
            generation = self.state('generation')
            source = client.collection(collection)
            while True:
                cursor = self.state('cursor')
                request = source.order_by('__name__').limit(PAGE_SIZE)
                if cursor:
                    request = request.start_after({'__name__': source.document(cursor)})
                # Quota exhaustion is not transient: do not let SDK retries
                # repeat the same billed query for several minutes.
                documents = list(request.stream(retry=None, timeout=20))
                with self.connect() as db:
                    for document in documents:
                        self._record(db, document.id, document.to_dict())
                        db.execute('INSERT OR REPLACE INTO scan_seen VALUES (?, ?)', (document.id, generation))
                    if documents:
                        self._set_state(db, 'cursor', documents[-1].id)
                    if len(documents) < PAGE_SIZE:
                        # A completed full pass also reconciles console deletions.
                        # Scraper writes during the pass are marked by record().
                        db.execute('DELETE FROM books WHERE id NOT IN (SELECT id FROM scan_seen WHERE generation=?)', (generation,))
                        db.execute('DELETE FROM scan_seen')
                        self._set_state(db, 'ready', '1')
                        self._set_state(db, 'error', '')
                        self._set_state(db, 'full_sync_at', time.time())
                        self._set_state(db, 'delta_at', time.time())
                        self._set_state(db, 'delta_since', self._state(db, 'scan_started'))
                        for key in ('cursor', 'generation', 'delta_cursor_id', 'delta_cursor_time', 'delta_started'):
                            self._set_state(db, key, '')
                    db.commit()
                if len(documents) < PAGE_SIZE:
                    return
        finally:
            lock.close()

    def sync_changes(self, client, collection='books'):
        """Indexed incremental query shared by all visitors, with its own cursor."""
        from google.cloud.firestore_v1.base_query import FieldFilter
        lock = sync_lock(self.path)
        try:
            if not self.state('delta_started'):
                self.set_state('delta_started', datetime.now(timezone.utc).isoformat())
            since = datetime.fromisoformat(self.state('delta_since')) - timedelta(seconds=5)
            source = client.collection(collection)
            while True:
                request = source.where(filter=FieldFilter('updatedAt', '>=', since)).order_by('updatedAt').order_by('__name__').limit(PAGE_SIZE)
                cursor_id = self.state('delta_cursor_id')
                if cursor_id:
                    from google.api_core.datetime_helpers import DatetimeWithNanoseconds
                    raw = self.state('delta_cursor_time')
                    cursor_time = DatetimeWithNanoseconds.from_rfc3339(raw) if raw.endswith('Z') else datetime.fromisoformat(raw)
                    request = request.start_after({'updatedAt': cursor_time,
                                                   '__name__': source.document(cursor_id)})
                documents = list(request.stream(retry=None, timeout=20))
                with self.connect() as db:
                    for document in documents:
                        self._record(db, document.id, document.to_dict())
                    if documents:
                        self._set_state(db, 'delta_cursor_id', documents[-1].id)
                        timestamp = documents[-1].to_dict()['updatedAt']
                        self._set_state(db, 'delta_cursor_time', timestamp.rfc3339() if hasattr(timestamp, 'rfc3339') else timestamp.isoformat())
                    if len(documents) < PAGE_SIZE:
                        self._set_state(db, 'delta_since', self._state(db, 'delta_started'))
                        self._set_state(db, 'delta_at', time.time())
                        for key in ('delta_cursor_id', 'delta_cursor_time', 'delta_started', 'error'):
                            self._set_state(db, key, '')
                    db.commit()
                if len(documents) < PAGE_SIZE:
                    return
        finally:
            lock.close()


@lru_cache(maxsize=1)
def get_catalog_cache():
    return CatalogCache(os.getenv('CATALOG_CACHE_PATH', Path(__file__).with_name('data') / 'catalog.sqlite3'))


def catalog_router():
    router = APIRouter(prefix='/catalog', tags=['Catálogo público'])
    task = None

    async def synchronize():
        cache = get_catalog_cache()
        try:
            from firestore_catalog import catalog_writer
            if not getattr(catalog_writer, 'enabled', False):
                raise RuntimeError('Firebase no está configurado en el backend.')
            collection = os.getenv('FIREBASE_CATALOG_COLLECTION', 'books')
            full_due = full_import_due(cache)
            if cache.state('ready') != '1' or full_due:
                await asyncio.to_thread(cache.bootstrap, catalog_writer.db, collection, full_due)
            else:
                await asyncio.to_thread(cache.sync_changes, catalog_writer.db, collection)
        except CatalogSyncBusy:
            # Another backend process owns the shared sync lock.
            logger.info('La sincronización del catálogo ya está en curso en otro proceso.')
        except Exception as error:
            logger.exception('Sincronización del catálogo detenida; se conserva su checkpoint')
            cache.set_state('error', 'No se pudo preparar el catálogo. Firebase puede haber alcanzado su cuota; la importación se reanudará desde el último lote.')
            # Persist the cooldown so browser polling/restarts cannot hammer Firestore.
            cache.set_state('retry_after', time.time() + 3600)

    def ensure_ready():
        nonlocal task
        cache = get_catalog_cache()
        ready = cache.state('ready') == '1'
        cooling_down = float(cache.state('retry_after', '0')) > time.time()
        due = delta_due(cache)
        if not cooling_down and (not ready or due) and (task is None or task.done()):
            task = asyncio.create_task(synchronize())
        if ready:
            return cache
        if cooling_down:
            raise HTTPException(503, cache.state('error'), headers={'Retry-After': '3600'})
        raise HTTPException(503, 'Preparando el índice compartido del catálogo por primera vez. Intenta de nuevo en unos segundos.', headers={'Retry-After': '3'})

    @router.get('/books')
    async def books(page: int = Query(1, ge=1), query: str = Query('', max_length=300),
                    selection: int = Query(0, ge=0)):
        cache = ensure_ready()
        return await asyncio.to_thread(cache.page, page, query, selection)

    @router.get('/books/{identifier}')
    async def book(identifier: str):
        cache = ensure_ready()
        document = await asyncio.to_thread(cache.book, identifier)
        if document is None:
            raise HTTPException(404, 'No encontramos ese libro en el catálogo.')
        return document

    return router
