"""Version 2 queue: independent requests, FIFO among runnable work and durable notices.

The test namespace is the default on this feature branch. No WhatsApp is sent here:
the outbox is reviewed in the seller panel and acknowledged after manual sending.
"""
import asyncio
from collections import Counter
from scraper_capacity import Capacity, preferred
import unicodedata
from datetime import datetime, timezone, timedelta
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from fastapi import APIRouter, HTTPException
from firebase_admin import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from deep_search import DeepSearchWorker, RequestStore, RequestCancelled, utcnow, ACTIVE
from catalog_jobs import SOURCES, ACTIVE as JOB_ACTIVE
from quota_recovery import Recovery, exhausted, PAUSED
from catalog_formats import digital_reason
from quote_validation import recent_quote, recheck_urls, valid_buscalibre, matching_request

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
        requested = normalized_query(row.get('query'))
        if book.get('availability') is False or book.get('supplierAvailability') is False:
            return False
        if source == 'buscalibre':
            if not valid_buscalibre(requested,book):
                return False
            checked = book.get('checkedAt',checked)
        elif source == 'mercadolibre':
            from meli_quotes import valid_listing
            if not valid_listing(requested, book):
                return False
            checked = book.get('checkedAt', checked)
        elif book.get('title') and not matching_request(requested,book):
            return False
        edition = re.findall(r'\b(?:isbn\s*[-:]?\s*\d[\d -]{8,16}|(?:tomo|volumen|vol\.?|edicion)\s*\d+|(?:18|19|20)\d{2})\b', requested)
        details = normalized_query(' '.join(str(book.get(key) or '') for key in
            ('title', 'isbn', 'edition', 'volume', 'year', 'editorial', 'description')))
        delivery = book.get('delivery') or book.get('deliveryEstimate') or book.get('delivery_estimate') or book.get('deliveryDates')
        return (not digital_reason(book) and bool(book.get('format')) and book['format'] != 'No disponible'
            and float(book.get('price', 0)) > 0 and int(book.get('stock', 0)) > 0
            and book.get('priceIncludesShipping') is True and shipping_to_mexico and bool(book.get('condition'))
            and book['condition'] != 'No disponible' and bool(delivery)
            and not any(term in str(delivery).casefold() for term in ('no disponible', 'por confirmar', 'pendiente'))
            and (source in ('buscalibre','mercadolibre') or all(term in details for term in edition))
            and bool(checked and created and checked >= created))
    except (ValueError, TypeError): return False

class SearchQueueWorker(DeepSearchWorker):
    def __init__(self, db, jobs):
        super().__init__(None, jobs)
        self.db = db
        self.store = QueueStore(db, prefix()) if db is not None else None
        self.test_mode = bool(prefix())
        self.test_cache = Path(__file__).with_name('data') / 'search-queue-test.sqlite3'
        self.notice_watch = None
        self.last_progress = {}
        self.next_preview = {}
        self.rechecks = {}
        self.prechecked = set()
        self.renew_at = {}
        self.notice_rows = {}
        self.recovery = Recovery(getattr(jobs, 'folder', None), prefix())
        self.synced = asyncio.Event()

    def snapshot(self, documents, changes, read_time):
        super().snapshot(documents, changes, read_time)
        self.loop.call_soon_threadsafe(self.synced.set)

    async def disconnect(self):
        for listener in (self.watch, self.notice_watch):
            if listener:
                try:
                    await asyncio.to_thread(listener.unsubscribe)
                except Exception:
                    logger.warning('El lector de Firebase ya estaba desconectado')
        self.watch = self.notice_watch = None
        self.synced.clear()
        with self.lock:
            self.rows.clear()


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

        if self.recovery.state.get('retryAt'): return
        for identifier, row in list(self.rows.items()):
            if row.get('status') in ACTIVE and row.get('workerId') == self.worker_id:
                try:
                    await asyncio.to_thread(self.store.update, identifier, row['requestId'], self.worker_id, {'leaseUntil': utcnow()})
                except Exception:
                    logger.exception('No se pudo liberar la solicitud %s', identifier)

    async def prepare_quotes(self, rows, capacity):
        """One bounded local lookup per request, including pre-upgrade jobs."""
        if not hasattr(self.jobs,'database'):
            return
        owners = {r['requestId'] for r in rows}
        self.prechecked.intersection_update(owners)
        self.rechecks = {k:v for k,v in self.rechecks.items() if k in owners}
        batch = []
        for row in rows:
            owner = row['requestId']
            if owner in self.prechecked:
                continue
            previous = capacity.owned[owner].get('buscalibre',{})
            if previous.get('http_only') and previous['status']=='interrupted':
                self.rechecks[owner] = 'resume'
            elif (not previous.get('quote_mode') and 'buscalibre' in row.get('sources',())
                    and row.get('candidateIds') and previous.get('status') in (None,'completed')):
                batch.append(row)
            self.prechecked.add(owner)
            if len(batch)>=6:
                break
        if not batch:
            return
        def find_urls():
            from catalog_cache import CatalogCache, get_catalog_cache
            cache = CatalogCache(self.test_cache) if self.test_mode else get_catalog_cache()
            return [(row['requestId'],recheck_urls(cache,row)) for row in batch]
        try:
            for owner,urls in await asyncio.to_thread(find_urls):
                if urls:
                    self.rechecks[owner] = urls
        except Exception:
            logger.exception('No se pudo preparar la revisión local. Continúa la cola normal.')

    def plan(self, rows, capacity):
        """Each source has a FIFO. Share slots across clients without overtaking a queue head."""
        from collections import defaultdict, deque
        queues, assigned, running = defaultdict(deque), defaultdict(list), Counter()
        for row in rows:
            owner = row['requestId']
            owned = capacity.owned[owner]
            if row.get('resultIds') or any(job['status'] in JOB_ACTIVE or job['status'] == 'completed'
                                            and kind not in row.get('sources', []) for kind, job in owned.items()):
                continue
            if (owner in self.rechecks and not capacity.busy['buscalibre']
                    and 'buscalibre' not in capacity.cooldown and sum(capacity.busy.values()) < capacity.limit):
                assigned[owner].append('recheck')
                capacity.busy['buscalibre'] += 1
                capacity.http_active += 1
                continue
            for rank, kind in enumerate(preferred(normalized_query(row['query']), SOURCES)):
                if kind in row.get('sources', []):
                    continue
                job = owned.get(kind)
                if job and job['status'] in JOB_ACTIVE:
                    running[owner] += 1
                elif not job or job['status'] == 'interrupted':
                    if kind not in capacity.cooldown:
                        queues[kind].append((owner, -1 if job else rank))
        order = {r['requestId']: i for i,r in enumerate(rows)}
        while True:
            heads = [(running[q[0][0]], order[q[0][0]], q[0][1], kind)
                     for kind, q in queues.items() if q and capacity.available(kind)]
            if not heads:
                return assigned
            # Reserve the last browser for ML only while ML actually has demand.
            # At low memory alternate browser families between completed jobs.
            kind = capacity.choose(heads)
            owner, _ = queues[kind].popleft()
            if assigned[owner]:
                continue
            assigned[owner].append(kind)
            running[owner] += 1
            capacity.busy[kind] += 1

    async def live_result_changes(self, identifier, row, failures=None):
        try: books = await self.candidate_books(row['query'])
        except RuntimeError:
            return {} if self.row(identifier).get('resultLookupFailed') else {'resultLookupFailed': True}
        candidates = [book['id'] for book in books][:20]
        failed = set(row.get('failures', {}) if failures is None else failures)
        ids = [book['id'] for book in books if book.get('source') not in failed and verified(book, row)][:20]
        old = self.row(identifier)
        if ids != old.get('resultIds', []) or candidates != old.get('candidateIds', []) or old.get('resultLookupFailed'):
            return dict(resultIds=ids, candidateIds=candidates, resultLookupFailed=False)
        return {}

    async def candidate_books(self, query):
        from catalog_cache import CatalogCache, get_catalog_cache
        cache = CatalogCache(self.test_cache) if self.test_mode else get_catalog_cache()
        if self.test_mode and cache.state('ready') != '1': cache.set_state('ready', '1')
        def lookup():
            from meli_quotes import recent_candidate
            books = cache.quote_candidates(query)
            # A verified SKU can be outside the first page of a broad search.
            for recent in (recent_candidate(cache,query),recent_quote(cache,query)):
                if recent:
                    books = [recent] + [b for b in books if b['id'] != recent['id']]
            return books[:20]
        return await asyncio.to_thread(lookup)

    async def advance(self, row, assigned, owned, cooldown):
        """One writer per request. Never wait for a scraper in the dispatcher."""
        identifier, owner = row['id'], row['requestId']
        sources = list(row.get('sources', []))
        failures = dict(row.get('failures', {}))
        jobs = dict(row.get('jobs', {}))
        env = {'FIREBASE_CATALOG_COLLECTION':'test_books','FIREBASE_PUBLIC_INDEX_COLLECTION':'test_search_catalog_index',
               'CATALOG_CACHE_PATH':str(self.test_cache)} if self.test_mode else None
        # Check before spending a browser slot. The request lease is held here.
        if assigned and not jobs and not sources:
            initial = await self.live_result_changes(identifier,row)
            if initial.get('resultIds'):
                self.check(identifier,owner)
                await self.write(identifier,row,**initial,status='terminado',progress=100,
                                 outcome='found',reviewRequired=False,
                                 message='Encontramos un ejemplar con precio y entrega confirmados.')
                return True
            self.check(identifier,owner)
        for kind in assigned:
            self.check(identifier, owner)
            if kind=='recheck':
                plan = self.rechecks.get(owner)
                try:
                    if plan=='resume':
                        job = self.jobs.resume(owned['buscalibre']['id'])
                    else:
                        job = self.jobs.start('buscalibre',row['query'],restart=True,environment=env,
                                              request_id=owner,recheck_urls=plan)
                except HTTPException as exc:
                    if exc.status_code!=409:
                        self.rechecks.pop(owner,None)
                    continue
                self.rechecks.pop(owner,None)
                owned['buscalibre'] = self.jobs.get(job['id'])
                if 'buscalibre' in sources:
                    sources.remove('buscalibre')
                failures.pop('buscalibre',None)
                continue
            if kind in sources:
                continue
            try:
                if kind in owned:
                    job = self.jobs.resume(owned[kind]['id'])
                else:
                    job = self.jobs.start(kind, row['query'], restart=True, environment=env, request_id=owner)
                owned[kind] = self.jobs.get(job['id'])
                task = getattr(self.jobs, 'tasks', {}).get(job['id'])
                if task and self.event:
                    task.add_done_callback(lambda _: self.event.set())
            except HTTPException as exc:
                if exc.status_code == 409:
                    continue  # Manual job or an old CLI still holds its lock.
                failures[kind] = str(exc.detail)
                sources.append(kind)
        active = []
        # Reconcile even if the process died between starting and publishing.
        check = owned.get('buscalibre',{})
        if (check.get('http_only') and 'buscalibre' in sources
                and jobs.get('buscalibre') != check['id']):
            sources.remove('buscalibre')
        for kind in SOURCES:
            if kind in sources:
                continue
            job = owned.get(kind)
            if job:
                jobs[kind] = job['id']
                if job['status'] in JOB_ACTIVE:
                    active.append(job)
                    continue
                if job['status'] == 'interrupted' and kind not in cooldown:
                    continue
                if job['status'] != 'completed':
                    failures[kind] = 'No se pudo verificar esta fuente.'
            elif kind in cooldown:
                failures[kind] = 'Fuente en pausa temporal. Requiere verificación.'
            else:
                continue
            sources.append(kind)
        changed = sources != row.get('sources', []) or jobs != row.get('jobs', {})
        now = asyncio.get_running_loop().time()
        complete = all(k in sources for k in SOURCES)
        stamps = []
        for job in active:
            try:
                stamps.append((job['id'], Path(job['progress_file']).stat().st_mtime_ns))
            except (KeyError, OSError):
                pass
        # Send one transaction for status, results and lease. Intermediate file
        # updates are coalesced, but completion always includes the latest books.
        preview = {}
        if complete or changed or (stamps != self.last_progress.get(owner, []) and now >= self.next_preview.get(owner, 0)):
            preview = await self.live_result_changes(identifier, row, failures)
            self.last_progress[owner] = stamps
            self.next_preview[owner] = now + 20
        if not preview and not changed and not complete and not row.get('resultIds') and now < self.renew_at.get(owner, 0):
            return False
        fields = dict(sources=sources, failures=failures, jobs=jobs,
                      progress=round(len(set(sources) & set(SOURCES)) / len(SOURCES) * 100),
                      status='en_proceso', message='Buscando en librerías de México y otros países.')
        fields.update(preview)
        latest = {**self.row(identifier), **preview}
        found = bool(latest.get('resultIds'))
        if found:
            for job in active:
                await self.jobs.cancel(job['id'])
            complete = True
            fields.update(status='terminado', progress=100, reviewRequired=False,
                          outcome='found', message='Encontramos un ejemplar con precio y entrega confirmados.')
        elif complete:
            review = bool(failures or latest.get('resultLookupFailed') or set(latest.get('candidateIds', [])) - set(latest.get('resultIds', [])))
            fields.update(status='terminado' if found or not review else 'revision', reviewRequired=review,
                outcome='found' if found else 'review' if review else 'not_found',
                message='Encontramos ejemplares disponibles para tu búsqueda.' if found else
                    'Por ahora no encontramos ejemplares con precio y envío confirmados.' if review else
                    'Concluimos la búsqueda y no encontramos coincidencias en las fuentes consultadas.')
        elif not active:
            fields['leaseUntil'] = utcnow()
        await self.write(identifier, row, **fields)
        if complete:
            self.last_progress.pop(owner, None)
            self.next_preview.pop(owner, None)
            self.renew_at.pop(owner, None)
        else:
            self.renew_at[owner] = now + 55
        return changed or complete

    def shared_search(self, row, rows):
        """Reuse one recent search for identical titles, including its live progress."""
        when = created_at(row)
        if when is None: return None
        if row.get('sharedFrom'):
            for other in rows:
                if (row['sharedFrom'] == other.get('requestId') and other.get('status') in ('terminado', 'revision')
                        and normalized_query(other.get('query')) == normalized_query(row.get('query'))):
                    return other
        # Never orphan work in progress if a different request finishes first.
        if row.get('jobs'):
            return None
        matches = [other for other in rows if other.get('requestId') != row.get('requestId')
            and normalized_query(other.get('query')) == normalized_query(row.get('query'))
            and not other.get('cancelRequested') and other.get('status') in (*ACTIVE, 'terminado')
            and (other_when := created_at(other)) is not None
            and (other.get('status') in ACTIVE or (
                not other.get('sharedFrom') and not other.get('reviewRequired') and not other.get('failures')
                and utcnow() - other_when <= timedelta(hours=1 if other.get('resultIds') else 2)))]
        if not matches: return None
        # A completed search wins. Otherwise the request already furthest along
        # does the work; ties keep the earliest request as the shared worker.
        candidates = [row, *matches]
        donor = min(candidates, key=lambda other: (
            other.get('status') != 'terminado',
            -len(other.get('sources') or []),
            not bool(other.get('jobs')), created_at(other).timestamp(), str(other['requestId'])))
        return donor if donor.get('requestId') != row.get('requestId') else None

    async def copy_shared_progress(self, row, donor):
        status = donor.get('status')
        terminal = status in ('terminado', 'revision')
        fields = {key: donor[key] for key in (
            'progress', 'sources', 'failures', 'resultIds', 'candidateIds',
            'reviewRequired', 'resultLookupFailed', 'outcome', 'message') if key in donor}
        fields['status'] = status if terminal else 'en_proceso' if status == 'en_proceso' else 'pendiente'
        fields['sharedFrom'] = donor['requestId']
        if not terminal and all(row.get(key) == value for key, value in fields.items()): return False
        claimed = await self.claim_current(row)
        if not claimed: return False
        try:
            await self.write(row['id'], claimed, **fields)
        except RequestCancelled:
            return False
        return True

    async def run_once(self):
        with self.lock: rows = list(self.rows.values()); history = list(self.history.values())
        rows.sort(key=lambda r: (created_at(r) or datetime.max.replace(tzinfo=timezone.utc),
                                 str(r.get('requestId', r.get('id', '')))))
        if self.event: self.event.clear()
        active_rows = [r for r in rows if r.get('status') in ACTIVE]
        self.recovery.checkpoint(active_rows)
        import os as env
        published = {}
        if env.getenv('AREPO_PILOT')=='1' and not self.test_mode:
            from arepo_requests import register, Intake, deep_results
            published = await asyncio.to_thread(deep_results)
            seen = self.__dict__.setdefault('_arepo_registered',set())
            seen.intersection_update(r['requestId'] for r in active_rows)
            for request in active_rows:
                rid = request['requestId']
                if rid not in seen:
                    await asyncio.to_thread(register, Intake(origin='deep',event=rid,title=request['query']))
                    seen.add(rid)
        owners = {r['requestId'] for r in active_rows}
        # A manual job must not supersede another request for the same source.
        manual = {}
        for job in self.jobs.jobs.values():
            if not job.get('deep_request_id'):
                manual[job['kind']] = job
        blocked = [job for job in self.jobs.jobs.values() if job.get('firebase_pause')
                   and job['status']=='interrupted' and (job.get('deep_request_id') in owners or
                       (manual.get(job['kind']) is job and job.get('resume_on_start')))]
        if blocked:
            self.recovery.pause()
            for job in blocked:
                job.pop('firebase_pause', None)
                if not job.get('deep_request_id'):
                    job['resume_after_quota'] = True
            self.jobs.persist()
            self.error = PAUSED
            return False
        for job in manual.values():
            if job.get('resume_after_quota') and job['status']=='interrupted' and job.get('resume_on_start'):
                try:
                    self.jobs.resume(job['id'])
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
        # Reconcile completed and running copies before starting another title.
        # Otherwise a newer, unrelated job can leave an already answered copy
        # displaying "En espera" for hours.
        candidates = []
        by_title = {}
        for item in [*history, *rows]:
            by_title.setdefault(normalized_query(item.get('query')), {})[item.get('requestId')] = item
        for row in rows:
            if row.get('status') not in ACTIVE:
                continue
            if row.get('cancelRequested'):
                await self.cancel_request(row['id'], row['requestId'])
                return True
            if (row.get('workerId') != self.worker_id and row.get('leaseUntil') and row['leaseUntil'] > utcnow()):
                continue
            if row['requestId'] in published:
                claimed = await self.claim_current(row)
                if claimed:
                    self.check(row['id'],row['requestId'])
                    await self.write(row['id'],claimed,status='terminado',progress=100,outcome='found',
                        reviewRequired=False,resultIds=[published[row['requestId']]],
                        message='Encontramos un ejemplar con precio y entrega confirmados.')
                    for job in list(self.jobs.jobs.values()):
                        if job.get('deep_request_id')==row['requestId'] and job['status'] in JOB_ACTIVE:
                            await self.jobs.cancel(job['id'])
                    return True
                continue
            donor = self.shared_search(row, by_title[normalized_query(row['query'])].values())
            if donor:
                if await self.copy_shared_progress(row, donor):
                    return True
                continue
            candidates.append(row)
        if not candidates:
            return False
        capacity = Capacity(self.jobs, JOB_ACTIVE, SOURCES)
        await self.prepare_quotes(candidates,capacity)
        assigned = self.plan(candidates, capacity)
        advanced = False
        for row in candidates:
            owner = row['requestId']
            owned = capacity.owned[owner]
            pending = set(SOURCES) - set(row.get('sources', []))
            check = owned.get('buscalibre',{})
            unreconciled = check.get('http_only') and row.get('jobs',{}).get('buscalibre') != check['id']
            if not assigned[owner] and not unreconciled and pending and not any(
                    k in pending and j['status'] != 'interrupted' for k, j in owned.items()) and not pending.issubset(capacity.cooldown):
                continue
            try:
                if row.get('workerId') != self.worker_id or not row.get('leaseUntil') or row['leaseUntil'] <= utcnow():
                    row = await self.claim_current(row)
                    if not row:
                        continue
                self.check(row['id'], owner)
                if await self.advance(row, assigned[owner], owned, capacity.cooldown):
                    advanced = True
            except RequestCancelled:
                for job in owned.values():
                    if job['status'] in JOB_ACTIVE and not self.stopping:
                        await self.jobs.cancel(job['id'])
            except Exception as exc:
                if exhausted(exc):
                    raise
                logger.exception('Se conserva el avance para reintentar la solicitud %s', owner)
        return advanced

    async def cycle(self):
        if self.recovery.remaining():
            self.error = PAUSED
            return False
        try:
            if self.recovery.state.get('retryAt'):
                await asyncio.to_thread(self.recovery.probe, self.db)
                await self.disconnect()
            if self.watch is not None and (not getattr(self.watch, 'is_active', True)
                                           or not getattr(self.notice_watch, 'is_active', True)):
                await self.disconnect()
            if self.watch is None:
                await self.connect()
            if not self.synced.is_set():
                await asyncio.wait_for(self.synced.wait(), timeout=45)
            advanced = await self.run_once()
            if not self.recovery.remaining():
                self.error = ''
            return advanced
        except Exception as exc:
            if not exhausted(exc) and not self.recovery.state.get('retryAt'):
                raise
            self.recovery.pause()
            self.error = PAUSED
            return False

    async def run(self):
        while not self.stopping:
            try:
                advanced = await self.cycle()
                if self.recovery.remaining():
                    await asyncio.sleep(self.recovery.remaining())
                elif not advanced:
                    try: await asyncio.wait_for(self.event.wait(), timeout=2)
                    except asyncio.TimeoutError: pass
            except asyncio.CancelledError: break
            except Exception:
                self.error = 'La cola no pudo sincronizarse; conserva sus solicitudes y reintentará.'
                logger.exception(self.error)
                if not self.synced.is_set():
                    await self.disconnect()
                await asyncio.sleep(30)

    def review_books(self, ids):
        """Local seller preview only. Approval still checks the remote request."""
        if not ids:
            return []
        from catalog_cache import CatalogCache, get_catalog_cache
        import json
        collection = 'test_books' if self.test_mode else 'books'
        cache = CatalogCache(self.test_cache) if self.test_mode else get_catalog_cache()
        scope = f"{getattr(self.db, 'project', '')}/{collection}"
        books = {}
        if cache.state('scope') == scope:
            with cache.connect() as conn:
                placeholders = ','.join('?' for _ in ids)
                books = {key:json.loads(raw) for key,raw in conn.execute(
                    f'SELECT id,document FROM books WHERE id IN ({placeholders})', ids)}
        for key in dict.fromkeys(ids):
            if key not in books:
                doc = self.db.collection(collection).document(key).get(timeout=10, retry=None)
                books[key] = doc.to_dict() or {}
        fields = ('title','price','format','condition','source','url')
        return [{'id':key, **{k:books[key].get(k) for k in fields}} for key in ids]

    def router(self):
        router = APIRouter(prefix='/scrapers/search-queue')
        @router.get('')
        async def requests():
            with self.lock:
                combined = {**self.history, **{r['requestId']: r for r in self.rows.values()}}
            if not self.synced.is_set():
                for row in self.recovery.state.get('requests', []):
                    combined.setdefault(row['requestId'], {**row, 'id':row['requestId'], 'localOnly':True})
            active = [r for r in combined.values() if r.get('status') in ACTIVE]
            metrics = Capacity(self.jobs, JOB_ACTIVE, SOURCES).metrics(active, SOURCES)
            return {'quotaRetryAt':self.recovery.state.get('retryAt'), 'metrics': metrics, 'requests': [{k:v for k,v in r.items() if k not in ('statusTokenHash','workerId','leaseUntil','jobs','sharedFrom','_updateTime','_name')} for r in combined.values() if not r.get('sellerArchivedAt')], 'error': self.error, 'mode': os.getenv('SEARCH_QUEUE_MODE', 'test')}
        @router.get('/notifications')
        async def notifications():
            with self.lock: combined = {**self.history, **{r['requestId']: r for r in self.rows.values()}}
            return {'pending':sum(bool(row.get('whatsappConsent') and row.get('whatsapp') and row.get('notificationStatus') == 'pendiente') for row in combined.values())}
        @router.get('/{identifier}/candidates')
        async def candidates(identifier: str):
            with self.lock:
                row = self.rows.get(identifier) or self.history.get(identifier)
            if not row and not self.synced.is_set():
                row = next((r for r in self.recovery.state.get('requests', [])
                            if r['requestId'] == identifier and 'candidateIds' in r), None)
            if not row:
                row = (await asyncio.to_thread(self.store.requests.document(identifier).get)).to_dict()
            if not row: raise HTTPException(404, 'Solicitud no encontrada.')
            return {'books':await asyncio.to_thread(self.review_books, row.get('candidateIds', [])[:20])}
        @router.post('/{identifier}/cancel')
        async def cancel(identifier: str):
            return await self.cancel_request(identifier, identifier)

        router.post('/archive-active')(self.archive_active)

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
