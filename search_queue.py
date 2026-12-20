"""Version 2 queue: independent requests, FIFO among runnable work and durable notices.

The test namespace is the default on this feature branch. No WhatsApp is sent here:
the outbox is reviewed in the seller panel and acknowledged after manual sending.
"""
import asyncio
import unicodedata
from datetime import datetime, timezone, timedelta
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit
from fastapi import APIRouter, HTTPException
from firebase_admin import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from deep_search import DeepSearchWorker, RequestStore, RequestCancelled, utcnow, ACTIVE
from catalog_jobs import SOURCES, ACTIVE as JOB_ACTIVE
from catalog_formats import digital_reason

logger = logging.getLogger(__name__)
FINAL = ('terminado', 'revision', 'error', 'cancelado')

def normalized_query(value):
    plain = unicodedata.normalize('NFD', str(value or ''))
    return ' '.join(''.join(char for char in plain if not unicodedata.combining(char)).casefold().split())

def created_at(row):
    value = row.get('createdAt')
    if isinstance(value, str):
        try: value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError: return None
    return value.astimezone(timezone.utc) if isinstance(value, datetime) and value.tzinfo else value.replace(tzinfo=timezone.utc) if isinstance(value, datetime) else None

def prefix():
    return '' if os.getenv('SEARCH_QUEUE_MODE', 'test') == 'live' else 'test_'

class QueueStore(RequestStore):
    def __init__(self, db, namespace):
        self.db = db
        self.requests = db.collection(namespace + 'search_queue')
        self.history = self.requests
        self.notices = db.collection(namespace + 'search_queue_notices')
        self.push_outbox = db.collection(namespace + 'search_push_outbox')

    def update(self, identifier, request_id, worker, fields):
        ref = self.requests.document(identifier)
        @firestore.transactional
        def transaction(tx):
            row = ref.get(transaction=tx).to_dict() or {}
            if row.get('requestId') != request_id or row.get('workerId') != worker:
                raise RuntimeError('La solicitud pertenece a otra ejecución.')
            if row.get('cancelRequested') and fields.get('status') != 'cancelado': return False
            updates = dict(fields)
            final = {**row, **updates}
            notice_ref = self.notices.document(request_id + '_results')
            push_ref = self.push_outbox.document(request_id)
            needs_push = final.get('status') == 'terminado' and final.get('pushConsent') and final.get('pushToken')
            push_exists = push_ref.get(transaction=tx).exists if needs_push else False
            needs_notice = final.get('status') == 'terminado' and final.get('whatsappConsent') and final.get('whatsapp')
            notice = notice_ref.get(transaction=tx).to_dict() if needs_notice else None
            if needs_notice and not notice:
                updates['notificationStatus'] = 'pendiente'
                tx.create(notice_ref, {'requestId': request_id, 'query': row['query'], 'whatsapp': row['whatsapp'],
                    'trackingUrl': row['trackingUrl'], 'status': 'pendiente', 'createdAt': firestore.SERVER_TIMESTAMP,
                    'consentVersion': row.get('consentVersion', 'search-result-only-v1')})
            if needs_push and not push_exists:
                tx.create(push_ref, {'requestId':request_id,'pushToken':row['pushToken'],
                    'trackingUrl':row['trackingUrl'],'outcome':final.get('outcome','not_found'),
                    'status':'pendiente','createdAt':firestore.SERVER_TIMESTAMP})
            tx.update(ref, {**updates, 'leaseUntil': updates.get('leaseUntil', utcnow() if final.get('status') in FINAL else utcnow() + timedelta(minutes=2)), 'updatedAt': firestore.SERVER_TIMESTAMP})
            return True
        return transaction(self.db.transaction())

    def acknowledge(self, identifier):
        notice = self.notices.document(identifier + '_results')
        ref = self.requests.document(identifier)
        @firestore.transactional
        def transaction(tx):
            row = notice.get(transaction=tx).to_dict() or {}
            if row.get('status') not in ('pendiente', 'avisado'): raise HTTPException(409, 'No hay un aviso pendiente.')
            if row['status'] == 'avisado': return
            tx.update(notice, {'status': 'avisado', 'acknowledgedAt': firestore.SERVER_TIMESTAMP})
            tx.update(ref, {'notificationStatus': 'avisado', 'updatedAt': firestore.SERVER_TIMESTAMP})
        transaction(self.db.transaction())

def verified(book, row):
    """Only explicit physical, current, in-stock, Mexico-shipping evidence can confirm."""
    try:
        checked = book.get('updatedAt')
        checked = datetime.fromisoformat(checked.replace('Z', '+00:00')) if isinstance(checked, str) else checked
        created = row.get('createdAt')
        created = datetime.fromisoformat(created.replace('Z', '+00:00')) if isinstance(created, str) else created
        source = str(book.get('source') or '').lower()
        host = (urlsplit(str(book.get('url') or '')).hostname or '').lower()
        shipping_to_mexico = (
            book.get('shippingDestination') == 'MX' or book.get('shipsToMexico') is True
            # AbeBooks only returns listings whose Mexico shipping was priced.
            or (source == 'abebooks' and book.get('shippingPriceUSD') is not None
                and 'mexico' in str(book.get('shippingNotes') or '').lower())
            # The Amazon scraper prices shipping from the Mexican storefront.
            or (source == 'amazon' and host in ('amazon.com.mx', 'www.amazon.com.mx')
                and bool(book.get('delivery')))
        )
        return (not digital_reason(book) and bool(book.get('format')) and book['format'] != 'No disponible'
            and float(book.get('price', 0)) > 0 and int(book.get('stock', 0)) > 0
            and book.get('priceIncludesShipping') is True and shipping_to_mexico and bool(book.get('condition'))
            and book['condition'] != 'No disponible' and bool(checked and created and checked >= created))
    except (ValueError, TypeError): return False

class SearchQueueWorker(DeepSearchWorker):
    def __init__(self, db, jobs):
        super().__init__(None, jobs)
        self.db = db
        self.store = QueueStore(db, prefix()) if db is not None else None
        self.test_mode = bool(prefix())
        self.test_cache = Path(__file__).with_name('data') / 'search-queue-test.sqlite3'
        self.notice_watch = None
        self.notice_rows = {}

    async def connect(self):
        recent = await asyncio.to_thread(lambda: list(self.store.requests.order_by('updatedAt', direction='DESCENDING').limit(50).stream(timeout=20)))
        pending = await asyncio.to_thread(lambda: list(self.store.requests.where(filter=FieldFilter('notificationStatus', '==', 'pendiente')).stream(timeout=20)))
        with self.lock: self.history.update({d.id: {'id': d.id, **d.to_dict()} for d in [*recent, *pending]})
        query = self.store.requests.where(filter=FieldFilter('status', 'in', list(ACTIVE)))
        self.watch = query.on_snapshot(self.snapshot)
        self.notice_watch = self.store.notices.where(filter=FieldFilter('status', '==', 'pendiente')).on_snapshot(self.notice_snapshot)
        self.error = ''

    def notice_snapshot(self, documents, changes, read_time):
        notices = {doc.to_dict()['requestId']:doc.to_dict() for doc in documents}
        with self.lock: missing = [identifier for identifier in notices if identifier not in self.rows and identifier not in self.history]
        extra = {}
        for identifier in missing:
            try: extra[identifier] = self.store.requests.document(identifier).get(timeout=20).to_dict() or {}
            except Exception: logger.exception('No se pudo cargar la solicitud del aviso')
        with self.lock:
            removed = set(self.notice_rows) - set(notices)
            self.notice_rows = notices
            for identifier, row in extra.items():
                if row: self.history[identifier] = {'id':identifier, **row}
            for identifier, notice in notices.items():
                for records in (self.rows, self.history):
                    if identifier in records: records[identifier].update(notificationStatus='pendiente',whatsapp=notice['whatsapp'],whatsappConsent=True)
            for identifier in removed:
                for records in (self.rows, self.history):
                    if identifier in records: records[identifier]['notificationStatus'] = 'avisado'

    async def stop(self):
        if self.notice_watch: await asyncio.to_thread(self.notice_watch.unsubscribe)
        await super().stop()

    def ready(self, row):
        jobs = dict(row.get('jobs', {}))
        for saved in self.jobs.jobs.values():
            if saved.get('deep_request_id') == row['requestId']: jobs[saved['kind']] = saved['id']
        return [kind for kind in SOURCES if kind not in row.get('sources', []) and not any(
            job.get('kind') == kind and job.get('status') in JOB_ACTIVE and job['id'] != jobs.get(kind)
            for job in self.jobs.jobs.values())]

    async def publish_live_results(self, identifier, row, failures=None):
        try: books = await self.candidate_books(row['query'])
        except RuntimeError:
            if not self.row(identifier).get('resultLookupFailed'): await self.write(identifier, row, resultLookupFailed=True)
            return
        candidates = [book['id'] for book in books][:20]
        failed = set(row.get('failures', {}) if failures is None else failures)
        ids = [book['id'] for book in books if book.get('source') not in failed and verified(book, row)][:20]
        old = self.row(identifier)
        if ids != old.get('resultIds', []) or candidates != old.get('candidateIds', []) or old.get('resultLookupFailed'):
            await self.write(identifier, row, resultIds=ids, candidateIds=candidates, resultLookupFailed=False)

    async def candidate_books(self, query):
        from catalog_cache import CatalogCache, get_catalog_cache
        cache = CatalogCache(self.test_cache) if self.test_mode else get_catalog_cache()
        if self.test_mode and cache.state('ready') != '1': cache.set_state('ready', '1')
        return (await asyncio.to_thread(cache.page, 1, query))['books']

    async def process(self, identifier, row):
        self.current = identifier
        owned = None
        try:
            self.check(identifier, row['requestId'])
            ready = self.ready(row)
            if not ready: return  # Occupied sources remain pending, without timeout or false failure.
            sources, failures, jobs = list(row.get('sources', [])), dict(row.get('failures', {})), dict(row.get('jobs', {}))
            kind = ready[0]
            for saved in self.jobs.jobs.values():
                if saved.get('deep_request_id') == row['requestId']: jobs[saved['kind']] = saved['id']
            existing = jobs.get(kind)
            if existing and existing in self.jobs.jobs:
                old = self.jobs.get(existing)
                job = old if old['status'] in JOB_ACTIVE or old['status'] == 'completed' else self.jobs.resume(existing)
            else:
                environment = {'FIREBASE_CATALOG_COLLECTION':'test_books','FIREBASE_PUBLIC_INDEX_COLLECTION':'test_search_catalog_index','CATALOG_CACHE_PATH':str(self.test_cache)} if self.test_mode else None
                job = self.jobs.start(kind, row['query'], restart=True, environment=environment)
            owned = job['id']; jobs[kind] = owned
            self.jobs.get(owned)['deep_request_id'] = row['requestId']; self.jobs.persist()
            await self.write(identifier, row, status='en_proceso', jobs=jobs, message='Buscando en librerías de México y otros países.')
            await self.wait_job(identifier, row, owned)
            if self.jobs.get(owned)['status'] == 'cancelled': raise RequestCancelled()
            if self.jobs.get(owned)['status'] != 'completed': failures[kind] = 'No se pudo verificar esta fuente.'
            sources.append(kind)
            await self.publish_live_results(identifier, row, failures)
            fields = {'leaseUntil':utcnow(), 'sources': sources, 'failures': failures, 'progress': round(len(sources) / len(SOURCES) * 100)}
            if len(sources) == len(SOURCES):
                latest = self.row(identifier)
                review = bool(failures or latest.get('resultLookupFailed') or set(latest.get('candidateIds', [])) - set(latest.get('resultIds', [])))
                found = bool(latest.get('resultIds'))
                fields.update(status='terminado' if found or not review else 'revision', reviewRequired=review,
                    outcome='found' if found else 'review' if review else 'not_found',
                    message='Encontramos ejemplares disponibles para tu búsqueda.' if found else
                        'Por ahora no encontramos ejemplares con precio y envío confirmados.' if review else
                        'Concluimos la búsqueda y no encontramos coincidencias en las fuentes consultadas.')
            await self.write(identifier, row, **fields)
        except RequestCancelled:
            if owned and self.jobs.get(owned)['status'] in JOB_ACTIVE: await self.jobs.cancel(owned)
            if not self.stopping: await self.write(identifier, row, status='cancelado', message='Solicitud cancelada.')
        except asyncio.CancelledError: raise
        except Exception:
            logger.exception('La solicitud necesita revisión del vendedor')
            await self.write(identifier, row, status='revision', reviewRequired=True, outcome='review', message='La librería revisará esta búsqueda antes de confirmar el resultado.')
        finally: self.current = None

    def shared_search(self, row, rows):
        """Reuse one recent search for identical titles, including its live progress."""
        when = created_at(row)
        if when is None: return None
        matches = [other for other in rows if other.get('requestId') != row.get('requestId')
            and normalized_query(other.get('query')) == normalized_query(row.get('query'))
            and other.get('status') in (*ACTIVE, 'terminado')
            and (other_when := created_at(other)) is not None
            and abs((when - other_when).total_seconds()) <= 86400]
        if not matches: return None
        # A completed search wins. Otherwise the request already furthest along
        # does the work; ties keep the earliest request as the shared worker.
        candidates = [row, *matches]
        donor = max(candidates, key=lambda other: (
            other.get('status') == 'terminado',
            len(other.get('sources') or []),
            -created_at(other).timestamp()))
        return donor if donor.get('requestId') != row.get('requestId') else None

    async def copy_shared_progress(self, row, donor):
        status = donor.get('status')
        terminal = status == 'terminado'
        fields = {key: donor[key] for key in (
            'progress', 'sources', 'failures', 'resultIds', 'candidateIds',
            'reviewRequired', 'resultLookupFailed', 'outcome', 'message') if key in donor}
        fields['status'] = status if terminal else 'en_proceso' if status == 'en_proceso' else 'pendiente'
        if not terminal and all(row.get(key) == value for key, value in fields.items()): return False
        claimed = await asyncio.to_thread(self.store.claim, row['id'], self.worker_id)
        if not claimed: return False
        with self.lock: self.rows[row['id']] = {**row, **claimed}
        await self.write(row['id'], self.row(row['id']), **fields)
        return True

    async def run_once(self):
        with self.lock: rows = list(self.rows.values()); history = list(self.history.values())
        rows.sort(key=lambda r: (created_at(r) or datetime.max.replace(tzinfo=timezone.utc),
                                 str(r.get('requestId', r.get('id', '')))))
        if self.event: self.event.clear()
        # Reconcile completed and running copies before starting another title.
        # Otherwise a newer, unrelated job can leave an already answered copy
        # displaying "En espera" for hours.
        for row in rows:
            if row.get('status') not in ACTIVE or row.get('cancelRequested'): continue
            donor = self.shared_search(row, [*rows, *history])
            if donor and await self.copy_shared_progress(row, donor): return True
        for row in rows:
            if row.get('status') not in ACTIVE: continue
            if not row.get('cancelRequested'):
                if self.shared_search(row, [*rows, *history]): continue
            if not (row.get('cancelRequested') or self.ready(row)): continue
            claimed = await asyncio.to_thread(self.store.claim, row['id'], self.worker_id)
            if claimed:
                with self.lock: self.rows[row['id']] = {**row, **claimed}
                await self.process(row['id'], self.row(row['id']))
                return True
        return False

    async def run(self):
        while not self.stopping:
            try:
                if self.watch is None: await self.connect()
                advanced = await self.run_once()
                if not advanced:
                    try: await asyncio.wait_for(self.event.wait(), timeout=5)
                    except asyncio.TimeoutError: pass
                self.error = ''
            except asyncio.CancelledError: break
            except Exception:
                self.error = 'La cola no pudo sincronizarse; conserva sus solicitudes y reintentará.'
                logger.exception(self.error)
                await asyncio.sleep(30)

    def router(self):
        router = APIRouter(prefix='/scrapers/search-queue')
        @router.get('')
        async def requests():
            with self.lock:
                combined = {**self.history, **{r['requestId']: r for r in self.rows.values()}}
            return {'requests': [{k:v for k,v in r.items() if k not in ('statusTokenHash','workerId','leaseUntil','jobs','_updateTime','_name')} for r in combined.values()], 'error': self.error, 'mode': os.getenv('SEARCH_QUEUE_MODE', 'test')}
        @router.get('/notifications')
        async def notifications():
            with self.lock: combined = {**self.history, **{r['requestId']: r for r in self.rows.values()}}
            return {'pending':sum(bool(row.get('whatsappConsent') and row.get('whatsapp') and row.get('notificationStatus') == 'pendiente') for row in combined.values())}
        @router.get('/{identifier}/candidates')
        async def candidates(identifier: str):
            row = (await asyncio.to_thread(self.store.requests.document(identifier).get)).to_dict() or {}
            if not row: raise HTTPException(404, 'Solicitud no encontrada.')
            books = []
            for book_id in row.get('candidateIds', [])[:20]:
                book = (await asyncio.to_thread(self.db.collection(prefix() + 'books').document(book_id).get)).to_dict() or {}
                books.append({'id':book_id, **{key:book.get(key) for key in ('title','price','format','condition','source','url')}})
            return {'books':books}
        @router.post('/{identifier}/cancel')
        async def cancel(identifier: str):
            ref = self.store.requests.document(identifier)
            row = (await asyncio.to_thread(ref.get)).to_dict() or {}
            if row.get('status') not in ACTIVE: raise HTTPException(409, 'La solicitud ya no está en proceso.')
            await asyncio.to_thread(ref.update, {'cancelRequested':True})
            return {'ok':True}
        @router.post('/{identifier}/notified')
        async def notified(identifier: str):
            await asyncio.to_thread(self.store.acknowledge, identifier)
            with self.lock:
                for items in (self.rows, self.history):
                    if identifier in items: items[identifier]['notificationStatus'] = 'avisado'
            return {'ok': True}
        @router.post('/{identifier}/review')
        async def review(identifier: str, body: dict):
            row = (await asyncio.to_thread(self.store.requests.document(identifier).get)).to_dict() or {}
            ids = body.get('resultIds', [])
            if body.get('confirmed') is not True or row.get('status') != 'revision' or not isinstance(ids, list) or any(i not in row.get('candidateIds', []) for i in ids): raise HTTPException(409, 'Revisa edición, condición, precio y envío a México antes de confirmar.')
            # Explicit seller approval covers edition, condition and shipping to Mexico.
            await asyncio.to_thread(self.store.update, identifier, identifier, row.get('workerId'), {'status':'terminado','reviewRequired':False,'resultIds':ids,'outcome':'found' if ids else 'not_found','message':'La librería confirmó los ejemplares.' if ids else 'La librería confirmó que no hubo coincidencias.'})
            refreshed = (await asyncio.to_thread(self.store.requests.document(identifier).get)).to_dict() or {}
            with self.lock:
                self.history[identifier] = {'id':identifier, **refreshed}
                if identifier in self.rows: self.rows[identifier].update(refreshed)
            return {'ok': True}
        return router
