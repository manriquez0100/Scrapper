"""Durable customer requests. Runs locally, without an LLM or a public Python API."""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import threading
import unicodedata
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from google.cloud.firestore_v1.base_query import FieldFilter
from firebase_admin import firestore
from catalog_jobs import SOURCES, ACTIVE as JOB_ACTIVE

logger = logging.getLogger(__name__)
ACTIVE = ('pendiente', 'iniciando', 'en_proceso')
TERMINAL = ('terminado', 'cancelado', 'error', 'revision')


def utcnow():
    return datetime.now(timezone.utc)


def query_key(query):
    text = ''.join(c for c in unicodedata.normalize('NFKD', query.casefold()) if not unicodedata.combining(c))
    return hashlib.sha256(' '.join(text.split()).encode()).hexdigest()


class RequestStore:
    def __init__(self, db):
        self.db = db
        self.requests = db.collection('solicitudes_busqueda')
        self.cache = db.collection('busquedas_profundas')
        self.history = db.collection('solicitudes_historial')

    def cancel(self, identifier, request_id, archive=False):
        ref = self.requests.document(identifier)

        @firestore.transactional
        def transaction(tx):
            row = ref.get(transaction=tx).to_dict() or {}
            if not row:
                raise HTTPException(404, 'Solicitud no encontrada.')
            if row.get('requestId') != request_id:
                raise HTTPException(409, 'El cliente ya tiene otra solicitud. Actualiza la lista.')
            if row.get('status') == 'cancelado':
                return row
            if row.get('status') not in ACTIVE:
                raise HTTPException(409, 'La solicitud ya finalizó.')
            now = utcnow()
            fields = dict(status='cancelado', cancelRequested=True, updatedAt=now,
                          message='Solicitud cancelada por la librería.')
            if archive:
                fields['sellerArchivedAt'] = now
            tx.update(ref, fields)
            final = {**row, **fields}
            if self.history is not self.requests:
                tx.set(self.history.document(request_id), {k:v for k,v in final.items()
                       if k not in ('workerId', 'leaseUntil', 'jobs')})
            return final

        return transaction(self.db.transaction())

    def claim(self, identifier, worker):
        ref = self.requests.document(identifier)
        @firestore.transactional
        def transaction(tx):
            snap = ref.get(transaction=tx)
            row = snap.to_dict() or {}
            if row.get('status') not in ACTIVE:
                return None
            if row.get('leaseUntil', utcnow()) > utcnow() and row.get('workerId') != worker:
                return None
            claim = {'workerId': worker, 'leaseUntil': utcnow() + timedelta(minutes=2),
                     'status': 'en_proceso' if row.get('status') == 'en_proceso' else 'iniciando'}
            tx.update(ref, {**claim, 'updatedAt': firestore.SERVER_TIMESTAMP})
            return {**row, **claim}
        return transaction(self.db.transaction())

    def update(self, identifier, request_id, worker, fields):
        ref = self.requests.document(identifier)
        @firestore.transactional
        def transaction(tx):
            row = ref.get(transaction=tx).to_dict() or {}
            if row.get('requestId') != request_id or row.get('workerId') != worker:
                raise RuntimeError('La solicitud ya pertenece a otra ejecuciÃ³n.')
            if row.get('cancelRequested') and fields.get('status') != 'cancelado':
                return False
            tx.update(ref, {'leaseUntil': utcnow() + timedelta(minutes=2), **fields,
                            'updatedAt': firestore.SERVER_TIMESTAMP})
            if fields.get('status') in TERMINAL or 'startNotificationStatus' in fields:
                archived = {**row, **fields, 'updatedAt': firestore.SERVER_TIMESTAMP}
                for key in ('workerId', 'leaseUntil', 'jobs'): archived.pop(key, None)
                tx.set(self.history.document(request_id), archived)
            return True
        return transaction(self.db.transaction())

    def cached(self, query):
        row = self.cache.document(query_key(query)).get(timeout=20).to_dict() or {}
        return row if row.get('expiresAt', utcnow()) > utcnow() else None

    def save_cache(self, query, result):
        self.cache.document(query_key(query)).set({**result, 'expiresAt': utcnow() + timedelta(hours=6)}, timeout=20)

    def notified(self, request_id, stage="results"):
        ref = self.history.document(request_id)
        @firestore.transactional
        def transaction(tx):
            row = ref.get(transaction=tx).to_dict() or {}
            field = 'startNotificationStatus' if stage == 'started' else 'notificationStatus'
            if not row.get('whatsappConsent') or not row.get('whatsapp') or row.get(field) not in ('pendiente', 'avisado'):
                raise HTTPException(409, 'No hay un aviso autorizado pendiente.')
            current = self.requests.document(row['ownerId'])
            latest = current.get(transaction=tx).to_dict() or {}
            update = {field: 'avisado', 'updatedAt': firestore.SERVER_TIMESTAMP}
            tx.update(ref, update)
            if latest.get('requestId') == request_id: tx.update(current, update)
        transaction(self.db.transaction())


class DeepSearchWorker:
    def __init__(self, db, jobs):
        self.db, self.jobs = db, jobs
        self.store = RequestStore(db) if db is not None else None
        self.worker_id = str(uuid4())
        self.rows, self.history, self.lock = {}, {}, threading.Lock()
        self.task = self.watch = self.event = None
        self.error = ''
        self.current = None
        self.stopping = False
        self.busy_timeout = 120

    def snapshot(self, documents, changes, read_time):
        removed = []
        for change in changes:
            if change.type.name == 'REMOVED':
                try:
                    removed.append(change.document.reference.get(timeout=20))
                except Exception:
                    logger.exception('No se pudo recuperar el estado final de una solicitud')
        with self.lock:
            for doc in documents:
                value = doc.to_dict()
                # A pending snapshot may arrive just after a local cancellation.
                if self.history.get(value.get('requestId'), {}).get('status') == 'cancelado':
                    continue
                self.rows[doc.id] = {**value, 'id': doc.id}
            # Removed rows are fetched once: a terminal transition must remain visible
            # to the sales panel, but deleted documents must not be executed again.
            for doc in removed:
                if doc.exists:
                    self.rows[doc.id] = {'id': doc.id, **doc.to_dict()}
                    value = doc.to_dict()
                    if value.get('status') in TERMINAL:
                        self.history[value['requestId']] = {**value, 'id': value['requestId']}
                else: self.rows.pop(doc.id, None)
            if len(self.rows) > 200:
                for key in list(self.rows):
                    if len(self.rows) <= 200: break
                    if self.rows[key].get('status') in TERMINAL: self.rows.pop(key, None)
        self.loop.call_soon_threadsafe(self.event.set)

    async def start(self):
        if not self.store: self.error = 'Firestore no estÃ¡ disponible.'; return
        self.loop, self.event = asyncio.get_running_loop(), asyncio.Event()
        self.task = asyncio.create_task(self.run())

    async def connect(self):
        recent = await asyncio.to_thread(lambda: list(self.store.history.order_by('updatedAt', direction='DESCENDING').limit(50).stream(timeout=20)))
        # Pending notices survive restarts and are not hidden by the recent-history limit.
        pending = []
        for field in ('startNotificationStatus', 'notificationStatus'):
            pending.extend(await asyncio.to_thread(lambda field=field: list(self.store.history.where(filter=FieldFilter(field, '==', 'pendiente')).stream(timeout=20))))
        with self.lock:
            self.history.update({d.id: {**d.to_dict(), 'id': d.id} for d in [*recent, *pending]})
        query = self.store.requests.where(filter=FieldFilter('status', 'in', list(ACTIVE))).limit(100)
        self.watch = query.on_snapshot(self.snapshot)
        self.error = ''

    def row(self, identifier):
        with self.lock: return dict(self.rows.get(identifier, {}))

    async def claim_current(self, row):
        claimed = await asyncio.to_thread(self.store.claim, row['id'], self.worker_id)
        if not claimed: return None
        with self.lock:
            current = self.rows.get(row['id'], {})
            if (current.get('requestId') != claimed.get('requestId') or
                    current.get('status') not in ACTIVE or claimed.get('requestId') != row.get('requestId')):
                return None
            merged = {**current, **claimed, 'id': row['id']}
            if current.get('cancelRequested'): merged['cancelRequested'] = True
            self.rows[row['id']] = merged
            return dict(merged)

    async def cancel_request(self, identifier, request_id, archive=False):
        if not self.store:
            raise HTTPException(503, 'Firestore no está disponible.')
        final = await asyncio.to_thread(self.store.cancel, identifier, request_id, archive)
        with self.lock:
            if self.rows.get(identifier, {}).get('requestId', request_id) == request_id:
                self.rows[identifier] = {**final, 'id':identifier}
            self.history[request_id] = {**final, 'id':request_id}
        if self.event: self.event.set()
        for job in list(self.jobs.jobs.values()):
            if job.get('deep_request_id') == request_id and job['status'] in JOB_ACTIVE:
                await self.jobs.cancel(job['id'])
        return {'ok': True, 'requestId': request_id, 'status': 'cancelado'}

    async def archive_active(self):
        with self.lock:
            active = [(key, row['requestId']) for key, row in self.rows.items()
                      if row.get('status') in ACTIVE and not row.get('sellerArchivedAt')]
        count = 0
        for identifier, request_id in active:
            try:
                await self.cancel_request(identifier, request_id, archive=True)
                count += 1
            except HTTPException as error:
                if error.status_code not in (404, 409): raise
        return {'archived': count}

    async def write(self, identifier, row, **fields):
        accepted = await asyncio.to_thread(self.store.update, identifier, row['requestId'], self.worker_id, fields)
        if not accepted: raise RequestCancelled()
        with self.lock:
            if self.rows.get(identifier, {}).get('requestId') == row['requestId']:
                if self.rows[identifier].get('cancelRequested') and fields.get('status') != 'cancelado':
                    raise RequestCancelled()
                self.rows[identifier].update(fields)
                if fields.get('status') in TERMINAL or 'startNotificationStatus' in fields:
                    self.history[row['requestId']] = {**self.rows[identifier], 'id': row['requestId']}

    def check(self, identifier, request_id):
        row = self.row(identifier)
        if row.get('requestId') != request_id or row.get('cancelRequested') or self.stopping:
            raise RequestCancelled()

    async def wait_job(self, identifier, row, job_id):
        deadline = self.loop.time() + 20 * 60
        renewed = self.loop.time()
        while self.jobs.get(job_id)['status'] in JOB_ACTIVE:
            self.check(identifier, row['requestId'])
            await self.publish_live_results(identifier, row)
            if self.loop.time() > deadline:
                await self.jobs.cancel(job_id)
                raise RuntimeError('La tienda excediÃ³ el tiempo disponible; se conserva su avance.')
            if self.loop.time() - renewed > 60:
                await self.write(identifier, row, status='en_proceso')
                renewed = self.loop.time()
            await asyncio.sleep(2)

    async def publish_live_results(self, identifier, row):
        """Publish changed IDs from committed local records; no catalog cloud scan."""
        from catalog_cache import get_catalog_cache
        try:
            result=await asyncio.to_thread(get_catalog_cache().page,1,row['query'])
        except RuntimeError:
            return  # The first local catalog import may still be preparing.
        ids=[book['id'] for book in result['books']][:20]
        if ids != self.row(identifier).get('resultIds',[]):
            await self.write(identifier,row,resultIds=ids)

    async def process(self, identifier, row):
        owned_job = None
        self.current = identifier
        try:
            if not isinstance(row.get('query'), str) or not 3 <= len(row['query'].strip()) <= 200:
                raise ValueError('El tÃ­tulo debe tener entre 3 y 200 caracteres.')
            self.check(identifier, row['requestId'])
            # Create a single durable reminder when the local worker takes over.
            # An interrupted execution keeps its acknowledged/pending notice.
            if row.get('whatsappConsent') and row.get('whatsapp') and not row.get('startNotificationStatus'):
                await self.write(identifier, row, startNotificationStatus='pendiente', startedAt=utcnow())
            cached = await asyncio.to_thread(self.store.cached, row['query'])
            if cached:
                await self.write(identifier, row, **{k: cached[k] for k in ('resultIds', 'sources', 'failures')}, status='terminado', progress=100, message='Consulta reciente recuperada. Revisa los resultados.', notificationStatus='pendiente' if row.get('whatsappConsent') else 'no_solicitado')
                return
            sources, failures = list(row.get('sources', [])), dict(row.get('failures', {}))
            jobs = dict(row.get('jobs', {}))
            # Recover the tiny crash window between creating a local job and
            # publishing its ID to Firebase. Only the queue resumes these jobs.
            for saved in self.jobs.jobs.values():
                if saved.get('deep_request_id') == row['requestId']:
                    jobs[saved['kind']] = saved['id']
            pending = [kind for kind in SOURCES if kind not in sources]
            waiting_since = None
            waiting_renewed = 0
            while pending:
                self.check(identifier, row['requestId'])
                # A manual task owns only its own store, not the entire queue.
                ready = [kind for kind in pending if not any(
                    job.get('kind') == kind and job['status'] in JOB_ACTIVE
                    and job['id'] != jobs.get(kind) for job in self.jobs.jobs.values())]
                if not ready:
                    waiting_since = waiting_since if waiting_since is not None else self.loop.time()
                    if self.loop.time() - waiting_since >= self.busy_timeout:
                        for kind in pending:
                            failures[kind] = 'Esta tienda continúa ocupada con otra consulta. Se muestran los resultados de las demás.'
                            sources.append(kind)
                        break
                    if self.loop.time()-waiting_renewed>=30 or self.row(identifier).get('message') != 'Esperando las tiendas ocupadas; las demás ya se consultaron.':
                        await self.write(identifier, row, message='Esperando las tiendas ocupadas; las demás ya se consultaron.', status='en_proceso')
                        waiting_renewed=self.loop.time()
                    await asyncio.sleep(2)
                    continue
                kind = ready[0]
                pending.remove(kind)
                waiting_since = None
                try:
                    existing = jobs.get(kind)
                    job = self.jobs.resume(existing) if existing and existing in self.jobs.jobs else self.jobs.start(kind, row['query'], restart=True)
                    owned_job = job['id']; jobs[kind] = owned_job
                    self.jobs.get(owned_job)['deep_request_id'] = row['requestId']
                    self.jobs.persist()
                    await self.write(identifier, row, status='en_proceso', jobs=jobs, message='Buscando alrededor del mundo.', progress=round(len(sources) / len(SOURCES) * 100))
                    await self.wait_job(identifier, row, owned_job)
                    state = self.jobs.get(owned_job)['status']
                    if state == 'cancelled': raise RequestCancelled()
                    if state != 'completed': failures[kind] = 'No se pudo completar esta tienda.'
                except (RequestCancelled, asyncio.CancelledError):
                    raise
                except Exception:
                    logger.exception('No se pudo completar una fuente de la bÃºsqueda')
                    if owned_job and self.jobs.get(owned_job)['status'] in JOB_ACTIVE:
                        await self.jobs.cancel(owned_job)
                    failures[kind] = 'No se pudo completar esta tienda.'
                sources.append(kind); owned_job = None
                await self.publish_live_results(identifier, row)
                await self.write(identifier, row, sources=sources, failures=failures, progress=round(len(sources) / len(SOURCES) * 100))
            # Search the local catalog mirror, populated by the scrapers; no full
            # Firestore scan and no 7 x 15 extra reads just to construct results.
            from catalog_cache import get_catalog_cache
            from public_catalog_index import publish_public_index
            cache = get_catalog_cache()
            result = await asyncio.to_thread(cache.page, 1, row['query'])
            ids = [b['id'] for b in result['books']][:20]
            await asyncio.to_thread(publish_public_index, self.db, cache)
            if len(failures) == len(SOURCES):
                raise RuntimeError('No se pudo completar ninguna tienda. Puedes reintentar mÃ¡s tarde.')
            output = {'resultIds': ids, 'sources': sources, 'failures': failures}
            # Partial failures are not cached: another visitor can reattempt them.
            if not failures: await asyncio.to_thread(self.store.save_cache, row['query'], output)
            await self.write(identifier, row, **output, status='terminado', progress=100, message=('BÃºsqueda terminada. Algunas librerÃ­as no pudieron consultarse.' if failures else 'BÃºsqueda terminada.') + (' Encontramos opciones para revisar.' if ids else 'No encontramos ejemplares por ahora.'), notificationStatus='pendiente' if row.get('whatsappConsent') else 'no_solicitado')
        except RequestCancelled:
            if owned_job and self.jobs.get(owned_job)['status'] in JOB_ACTIVE: await self.jobs.cancel(owned_job)
            if not self.stopping:
                await self.write(identifier, row, status='cancelado', message='BÃºsqueda cancelada. Se conservaron los libros ya encontrados.')
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('FallÃ³ una bÃºsqueda a profundidad')
            try: await self.write(identifier, row, status='error', message='No pudimos completar la bÃºsqueda. Puedes reintentar mÃ¡s tarde.')
            except RequestCancelled: await self.write(identifier, row, status='cancelado', message='BÃºsqueda cancelada.')
        finally:
            self.current = None

    async def run(self):
        while not self.stopping:
            try:
                if self.watch is None: await self.connect()
                with self.lock: rows = list(self.rows.values())
                rows.sort(key=lambda row: row.get('createdAt', utcnow()))
                for row in rows:
                    if row.get('status') not in ACTIVE: continue
                    claimed = await self.claim_current(row)
                    if claimed:
                        await self.process(row['id'], claimed)
                self.error = ''
                self.event.clear()
                try: await asyncio.wait_for(self.event.wait(), timeout=60)
                except asyncio.TimeoutError: pass
            except asyncio.CancelledError: break
            except Exception as error:
                self.error = 'No se pudo sincronizar la cola de Firebase. Se reintentarÃ¡ automÃ¡ticamente.'
                logger.exception(self.error)
                await asyncio.sleep(300 if '429' in str(error) or 'quota' in str(error).lower() else 60)

    async def stop(self):
        current = self.current
        row = self.row(current) if current else {}
        self.stopping = True
        if self.watch: await asyncio.to_thread(self.watch.unsubscribe)
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if current:
            try:
                # Release only our own lease. The saved source jobs remain resumable.
                await asyncio.to_thread(self.store.update, current, row['requestId'], self.worker_id, {'leaseUntil': utcnow()})
            except Exception: logger.exception('No se pudo liberar la bÃºsqueda interrumpida')

    def router(self):
        router = APIRouter(prefix='/scrapers/requests')
        @router.get('')
        async def requests():
            with self.lock:
                combined = dict(self.history)
                for row in self.rows.values():
                    if row.get('status') in ACTIVE: combined[row['requestId']] = row
                rows = list(combined.values())
            safe = [{k: v for k, v in r.items() if k not in ('workerId', 'leaseUntil', 'jobs')} for r in rows if not r.get('sellerArchivedAt')]
            return {'requests': sorted(safe, key=lambda r: r.get('updatedAt', utcnow()), reverse=True), 'error': self.error, 'listening': self.watch is not None}

        @router.get('/notifications')
        async def notifications():
            with self.lock:
                combined = dict(self.history)
                for row in self.rows.values():
                    combined[row['requestId']] = row
                count = sum(int(r.get('startNotificationStatus') == 'pendiente') + int(r.get('notificationStatus') == 'pendiente')
                            for r in combined.values() if r.get('whatsappConsent') and r.get('whatsapp'))
            return {'pending': count}

        @router.post('/{identifier}/cancel')
        async def cancel(identifier: str, request_id: str = ''):
            expected = request_id or self.row(identifier).get('requestId')
            if not expected: raise HTTPException(404, 'Solicitud no encontrada.')
            return await self.cancel_request(identifier, expected)

        router.post('/archive-active')(self.archive_active)

        @router.post('/{identifier}/notified')
        async def notified(identifier: str, stage: str = 'results'):
            if stage not in ('started', 'results'): raise HTTPException(422, 'Tipo de aviso invÃ¡lido.')
            await asyncio.to_thread(self.store.notified, identifier, stage)
            with self.lock:
                field = 'startNotificationStatus' if stage == 'started' else 'notificationStatus'
                if identifier in self.history: self.history[identifier][field] = 'avisado'
                for row in self.rows.values():
                    if row.get('requestId') == identifier: row[field] = 'avisado'
            return {'ok': True}
        return router


class RequestCancelled(Exception):
    pass
