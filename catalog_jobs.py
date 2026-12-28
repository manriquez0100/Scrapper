"""Ejecución de CLI con progreso durable; nunca usa un modelo de lenguaje."""
import asyncio
import json
import sqlite3
from contextlib import closing
import os
from pathlib import Path
import subprocess
import sys
import time
from datetime import datetime, timezone
from uuid import uuid4
from fastapi import APIRouter, HTTPException
from default_queries import DEFAULT_QUERIES
from scraper_capacity import limit, BROWSERS, browser_slots, timestamp
from scraper_session import SessionPool
from quota_recovery import exhausted, PAUSED
from scraper_checkpoint import ScanCheckpoint, read_checkpoint, progress_view, checkpoint_busy

SOURCES = {'buscalibre':'poblar.py', 'mercadolibre':'scrapperMercadoLibre.py',
           'amazon':'scrapperAmazon.py', 'abebooks':'scrapperAbeBooks.py',
           'tobeiradeoza':'scrapperTobeiraDeOza.py', 'gandhi':'scrapperGandhi.py', 'libreroenandanzas':'scrapperLibreroEnAndanzas.py',
           'valhalla':'scrapperValhalla.py', 'patricksrarebooks':'scrapperPatricks.py',
           'porrua':'scrapperPorrua.py'}
SELLER_ONLY = {'barnesandnoble': 'scrapperBarnesNoble.py'}
ACTIVE = {'queued', 'running', 'stopping'}


def now():
    return datetime.now(timezone.utc).isoformat()


class CatalogJobs:
    def __init__(self, folder=None):
        self.backend = Path(__file__).resolve().parent
        self.folder = Path(folder) if folder else self.backend / 'logs' / 'scraper_jobs'
        self.manifest = self.folder / 'jobs.json'
        self.database = self.folder / 'catalog_jobs.sqlite3'
        self.disabled = set()
        self.power_locks = {kind: asyncio.Lock() for kind in SOURCES | SELLER_ONLY}
        self.jobs = self.load_jobs()
        self.revision = 0
        self.tasks, self.processes = {}, {}
        self.owner_lock = None
        self.idle_timeout = 20 * 60
        self.max_concurrent = limit('SCRAPER_CONCURRENCY', 4, 8)
        self.slots = asyncio.Semaphore(self.max_concurrent)
        self.browser_slots = asyncio.Semaphore(limit('SCRAPER_BROWSER_LIMIT', 2, 4))
        self.sessions = SessionPool()

    def load_jobs(self):
        # Import the previous manifest once. Never replace a broken journal with
        # an outdated JSON snapshot. Preserve insertion order for FIFO recovery.
        if self.database.exists():
            with closing(sqlite3.connect(self.database)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='disabled_sources'").fetchone():
                    self.disabled = {row[0] for row in db.execute('SELECT kind FROM disabled_sources')}
                if db.execute('PRAGMA user_version').fetchone()[0]:
                    return {key:json.loads(body) for key,body in db.execute(
                        'SELECT id,body FROM jobs ORDER BY rowid')}
        return read_checkpoint(self.manifest).get('jobs', {})

    def enabled(self, kind):
        return kind not in self.disabled

    def require_enabled(self, kind):
        if not self.enabled(kind):
            raise HTTPException(409, 'El scraper está apagado. Enciéndelo en el panel vendedor para usarlo.')

    async def set_enabled(self, kind, enabled):
        if kind not in self.power_locks:
            raise HTTPException(404, 'Fuente no encontrada.')
        async with self.power_locks[kind]:
            self.folder.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.database, timeout=10)) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS disabled_sources(kind TEXT PRIMARY KEY)')
                db.execute('DELETE FROM disabled_sources WHERE kind=?' if enabled else
                           'INSERT OR IGNORE INTO disabled_sources(kind) VALUES(?)', (kind,))
            if enabled:
                self.disabled.discard(kind)
            else:
                # Block new starts before awaiting process termination. Keep each checkpoint.
                self.disabled.add(kind)
                ids = [j['id'] for j in self.jobs.values() if j['kind']==kind and j['status'] in ACTIVE]
                await asyncio.gather(*(self.cancel(key) for key in ids))
                for proc, (script, _) in list(self.sessions.idle.items()):
                    if Path(script).name == (SOURCES | SELLER_ONLY)[kind]:
                        self.sessions.discard(proc)
            return {'kind':kind,'enabled':enabled}

    def persist(self, job=None):
        self.folder.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database,timeout=10)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('PRAGMA user_version').fetchone()[0]:
                db.execute('CREATE TABLE jobs(id TEXT PRIMARY KEY, body TEXT NOT NULL)')
                db.execute('PRAGMA user_version=1')
                job = None
            items = [(job['id'],job)] if job else self.jobs.items()
            db.executemany('''INSERT INTO jobs(id,body) VALUES(?,?)
                ON CONFLICT(id) DO UPDATE SET body=excluded.body WHERE body<>excluded.body''',
                ((key,json.dumps(value,ensure_ascii=False,separators=(',',':'))) for key,value in items))
        self.revision += 1

    def recover(self, auto_resume=False):
        self.folder.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            import msvcrt
            handle = (self.folder / 'jobs.lock').open('a+b')
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b'1'); handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                handle.close()
                raise RuntimeError('Otro backend ya administra los scrapers del catálogo.')
            self.owner_lock = handle
        for job in self.jobs.values():
            if job['status'] in ACTIVE:
                job.update(status='interrupted', finished_at=now(), error='El backend se detuvo. Puedes reanudar desde el avance guardado.')
            if job['status'] in ('failed','interrupted') and (
                    exhausted(job.get('error')) or read_checkpoint(job['progress_file']).get('firestore_paused')):
                job.update(status='interrupted', error=PAUSED, firebase_pause=True)
            if job['status'] == 'interrupted' and job.get('deep_request_id'):
                progress = self.view(job)['progress']
                if progress['total'] and progress['completed'] == progress['total']:
                    job.update(status='completed', error='')
        self.persist()
        if auto_resume:
            latest={}
            for job in self.jobs.values(): latest[job['kind']]=job
            for job in latest.values():
                if self.enabled(job['kind']) and job['status']=='interrupted' and not job.get('firebase_pause') and not job.get('resume_after_quota') and job.get('resume_on_start',True) and not job.get('deep_request_id') and not checkpoint_busy(job['progress_file']):
                    self.resume(job['id'])

    def view(self, job):
        checkpoint = read_checkpoint(job['progress_file'])
        progress = progress_view(checkpoint)
        if job['status'] in ('failed','interrupted') and progress['saved']:
            progress['outcome']='partial'
        candidates = checkpoint.get('seller_candidates', []) if job['kind'] in SELLER_ONLY else None
        error=job.get('error','')
        if job['status']=='failed' and (not error or error.startswith('Quedan consultas pendientes')):
            error=self.failure_reason(job)
        return {key: value for key,value in {**job, 'error':error,'progress': progress, **({'candidates': candidates} if candidates is not None else {}),
                'resumable': job['status'] not in ACTIVE and progress['pending'] > 0}.items()
                if key not in ('progress_file', 'cancel_requested', 'pid', 'queries','log_offset')}

    def failure_reason(self, job):
        content=''
        try:
            with Path(job['log_file']).open('rb') as log:
                log.seek(0,2);end=log.tell()
                log.seek(max(job.get('log_offset',0),end-12000))
                content=log.read().decode('utf-8',errors='replace').lower()
        except OSError:
            pass
        if 'quota exceeded' in content or 'resourceexhausted' in content:
            return 'Firestore agotó su cuota (429). No se pudo continuar guardando; el checkpoint se conserva para reanudar cuando vuelva a estar disponible.'
        if 'cookies' in content and 'winerror 32' in content:
            return 'Amazon no pudo copiar las cookies porque el perfil habitual de Edge está en uso. Cierra ese perfil y reanuda Amazon; no se reinicia el contador.'
        if 'firestore no está disponible' in content or 'firestore no est' in content:
            return 'Firestore no está disponible para guardar las fichas. Revisa el servicio y su cuota antes de reanudar; el avance se conserva.'
        failures=read_checkpoint(job['progress_file']).get('failures',{})
        if failures:
            return str(list(failures.values())[-1])[:1000]
        return job.get('error') or 'El scraper terminó antes de completar la consulta. Se conserva el checkpoint para reanudar.'

    def dispatch_all(self, query=None, restart=False):
        jobs,errors=[],[]
        requested=query.strip() if query and query.strip() else None
        if requested and len(requested)>2000:
            raise HTTPException(422,'La búsqueda es demasiado larga.')
        requested_sources = [*SOURCES, *(SELLER_ONLY if requested else ())]
        requested_sources = [kind for kind in requested_sources if self.enabled(kind)]
        if not requested_sources:
            raise HTTPException(409, 'Enciende al menos un scraper compatible con la búsqueda.')
        for kind in requested_sources:
            active=next((j for j in self.jobs.values() if j['kind']==kind and j['status'] in ACTIVE),None)
            if active:
                jobs.append({**self.view(active),'dispatch':'already_running'})
                if restart or active['query']!=requested:
                    errors.append({'kind':kind,'detail':'Esta fuente ya tiene otra ejecución activa; no se reemplazó. Paúsala para cambiar la consulta o reiniciar.'})
                continue
            try:
                jobs.append(self.start(kind,requested,restart))
            except Exception as error:
                errors.append({'kind':kind,'detail':str(error.detail) if isinstance(error,HTTPException) else str(error)})
        return {'jobs':jobs,'errors':errors,'requested_sources':requested_sources,'status':'partial' if errors else 'accepted'}

    def get(self, identifier):
        if identifier not in self.jobs:
            raise HTTPException(404, 'Trabajo de scraper no encontrado.')
        return self.jobs[identifier]

    def command(self, job):
        command = [sys.executable, '-u', str(self.backend / 'scrappers' / (SOURCES | SELLER_ONLY)[job['kind']])]
        if not job['query']:
            command.extend(['--limit', str(len(job['queries']))])
        command.extend(['--max-results', '3' if job['kind'] in SELLER_ONLY else '15'])
        if job['kind'] == 'mercadolibre':
            command.extend(['--browser', 'edge'])
            if job.get('deep_request_id'):
                command.append('--quote')
        if job['kind'] == 'amazon' and os.getenv('AMAZON_USE_EDGE_PROFILE', '').lower() in ('1', 'true'):
            command.append('--usar-perfil-edge')
        if job['query']:
            command.extend(['--', job['query']])
        return command

    def recent_listing(self, kind, query, environment):
        """Reuse only product URLs, never cached stock or price. No rolling expiry."""
        from urllib.parse import urlsplit
        if kind != 'buscalibre' or not query:
            return None
        for job in reversed(self.jobs.values()):
            if (job.get('kind') != kind or job.get('status') != 'completed'
                    or job.get('environment') != environment or job.get('listing_reused')
                    or (job.get('query') or '').casefold() != query.casefold()
                    or time.time() - timestamp(job.get('started_at')) >= 6 * 3600):
                continue
            state = read_checkpoint(job['progress_file'])
            urls = state.get('book_plans', {}).get('1', [])
            if not state.get('saved') or not urls:
                return None
            for url in urls:
                parts = urlsplit(url)
                if parts.scheme != 'https' or parts.netloc != 'www.buscalibre.com.mx' or not parts.path.startswith('/libro-'):
                    return None
            return urls[:15]
        return None

    def start(self, kind, query=None, restart=False, environment=None, request_id=None, recheck_urls=None):
        if kind not in (SOURCES | SELLER_ONLY):
            raise HTTPException(404, 'Fuente no encontrada.')
        self.require_enabled(kind)
        existing = [j for j in self.jobs.values() if j['kind'] == kind and j['status'] in ACTIVE]
        parallel = (request_id and kind == 'buscalibre' and len(existing) < limit('SCRAPER_BUSCALIBRE_LIMIT', 2, 2)
                    and all(j.get('deep_request_id') and j['deep_request_id'] != request_id for j in existing))
        if existing and not parallel:
            raise HTTPException(409, f'Ya hay un scraper de {kind} activo. Páusalo antes de iniciar otro.')
        if any(j['kind'] == kind and j['status'] == 'interrupted' and checkpoint_busy(j['progress_file']) for j in self.jobs.values()):
            raise HTTPException(409, 'Un proceso anterior de esta fuente sigue trabajando. Su avance se conserva; espera a que termine antes de iniciar otro.')
        query = query.strip() if query and query.strip() else None
        if query and len(query) > 2000:
            raise HTTPException(422, 'La búsqueda es demasiado larga.')
        previous=next((j for j in reversed(list(self.jobs.values())) if j['kind']==kind and j['query']==query and not j.get('deep_request_id')),None)
        if previous and not restart:
            imported = kind not in SELLER_ONLY or read_checkpoint(previous['progress_file']).get('firebase_persisted')
            if imported or previous['status'] != 'completed':
                return self.resume(previous['id'])
        identifier = str(uuid4())
        if kind in SELLER_ONLY and not query:
            raise HTTPException(422, 'Barnes & Noble requiere un título, autor o ISBN.')
        queries = [query] if query else list(DEFAULT_QUERIES)
        progress_file = self.folder / f'{identifier}.progress.json'
        checkpoint = ScanCheckpoint(queries, progress_file)
        listing = self.recent_listing(kind, query, environment) if request_id else None
        if recheck_urls:
            from quote_validation import listing_url
            if not request_id or kind != 'buscalibre' or not all(listing_url(u) for u in recheck_urls):
                raise HTTPException(422, 'Plan de verificación no válido.')
            listing = [listing_url(u) for u in recheck_urls[:3]]
        if listing:
            checkpoint.state['book_plans'] = {'1': listing}
        checkpoint.write()
        job = {'id': identifier, 'kind': kind, 'query': query, 'queries': queries,
               'status':'queued', 'created_at':now(), 'started_at':None, 'finished_at':None,
               'exit_code':None, 'log_file':str(self.folder / f'{identifier}.log'),
               'progress_file':str(progress_file), 'attempts':1, 'cancel_requested':False,'resume_on_start':True}
        if request_id:
            job['deep_request_id'] = request_id
            job['listing_reused'] = bool(listing)
            job['quote_mode'] = True
            if recheck_urls:
                job['http_only'] = True
        self.jobs[identifier] = job
        if environment:
            job['environment'] = {key: value for key, value in environment.items() if key in ('FIREBASE_CATALOG_COLLECTION','FIREBASE_PUBLIC_INDEX_COLLECTION','CATALOG_CACHE_PATH')}
        self.persist(job)
        self.tasks[identifier] = asyncio.create_task(self.run(job))
        return self.view(job)

    def resume(self, identifier):
        job = self.get(identifier)
        self.require_enabled(job['kind'])
        if job['status'] in ACTIVE:
            return self.view(job)
        if checkpoint_busy(job['progress_file']):
            raise HTTPException(409, 'El proceso original sigue ejecutando esta tarea. No se lanzará una copia; el avance se seguirá actualizando.')
        if any(j['kind'] == job['kind'] and j['status'] in ACTIVE for j in self.jobs.values()):
            raise HTTPException(409, 'Esta fuente ya tiene otro trabajo activo.')
        if not self.view(job)['resumable']:
            return self.view(job)
        job.pop('firebase_pause', None)
        job.pop('resume_after_quota', None)
        job.update(status='queued', finished_at=None, exit_code=None, error='', cancel_requested=False,
                   attempts=job.get('attempts', 1)+1,resume_on_start=True)
        self.persist(job)
        self.tasks[identifier] = asyncio.create_task(self.run(job))
        return self.view(job)

    async def run(self, job):
        if job['kind'] in BROWSERS and not job.get('http_only'):
            async with self.browser_slots:
                async with self.slots:
                    await self.execute(job)
        else:
            async with self.slots:
                await self.execute(job)

    async def execute(self, job):
        identifier = job['id']
        if job.get('cancel_requested') or not self.enabled(job['kind']):
            return
        if job['kind']=='mercadolibre' and job.get('deep_request_id'):
            job['ranked_quote'] = True
        job.update(status='running', started_at=now())
        self.persist(job)
        session = None
        try:
            env = {**os.environ, **job.get('environment', {}),
                   'SCRAPER_QUOTE_MODE':'1' if job.get('deep_request_id') else '0',
                   'SCRAPER_HTTP_ONLY':'1' if job.get('http_only') else '0',
                    'CATALOG_BATCH_WORKER': '0' if (job.get('environment') or {}).get('CATALOG_CACHE_PATH') else '1',
                   'SCRAPER_PROGRESS_FILE': job['progress_file'], 'PYTHONUNBUFFERED':'1', 'PYTHONIOENCODING':'utf-8'}
            command = self.command(job)
            reusable = (job.get('deep_request_id') and not job.get('http_only') and job['kind'] in BROWSERS and not job.get('environment')
                        and '--usar-perfil-edge' not in command and os.getenv('SCRAPER_REUSE_BROWSER','1') != '0')
            with Path(job['log_file']).open('ab') as output:
                job['log_offset']=output.tell()
                if reusable:
                    session = process = self.sessions.take(command, env, self.backend, browser_slots())
                else:
                    if job['kind'] in BROWSERS and not job.get('http_only'):
                        self.sessions.close()
                    process = subprocess.Popen(command, cwd=self.backend, env=env, stdout=output, stderr=subprocess.STDOUT)
                self.processes[identifier] = process
                job['pid'] = process.pid
                self.persist(job)
                if session:
                    job['exit_code'] = await self.sessions.execute(session, command[3:], job, self.idle_timeout)
                else:
                    job['exit_code'] = await self.wait_process(process, job)
            progress = self.view(job)['progress']
            job['status'] = 'cancelled' if job.get('cancel_requested') else 'completed' if progress['completed'] == progress['total'] else 'failed'
            if job['status'] == 'failed':
                job['error'] = self.failure_reason(job)
        except asyncio.CancelledError:
            job.update(status='interrupted', error='Ejecución interrumpida; se conserva el avance.')
            raise
        except Exception as error:
            if session and session.poll() is None:
                await asyncio.to_thread(self.terminate, session)
            job.update(status='failed', error=str(error))
        finally:
            if not job.get('cancel_requested') and job['status'] in ('failed','interrupted'):
                if exhausted(job.get('error')) or read_checkpoint(job['progress_file']).get('firestore_paused'):
                    job.update(status='interrupted', error=PAUSED, firebase_pause=True)
            if job.get('deep_request_id'):
                job['verified_quote'] = bool(read_checkpoint(job['progress_file']).get('verified_quote'))
            if session:
                self.sessions.put(session, command[2], job['status']=='completed' and job.get('exit_code') == 0)
            self.processes.pop(identifier, None)
            self.tasks.pop(identifier, None)
            job['finished_at'] = now()
            self.persist(job)

    @staticmethod
    def terminate(process):
        if process.poll() is not None:
            return
        if os.name == 'nt':
            subprocess.run(['taskkill','/PID',str(process.pid),'/T','/F'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        else:
            process.terminate()

    async def wait_process(self, process, job):
        last_change = time.monotonic()
        path = Path(job['progress_file'])
        stamp = path.stat().st_mtime_ns if path.exists() else None
        while True:
            try:
                return await asyncio.to_thread(process.wait, timeout=min(15, self.idle_timeout))
            except subprocess.TimeoutExpired:
                current = path.stat().st_mtime_ns if path.exists() else None
                if current != stamp:
                    stamp, last_change = current, time.monotonic()
                if time.monotonic() - last_change >= self.idle_timeout:
                    await asyncio.to_thread(self.terminate, process)
                    await asyncio.to_thread(process.wait, timeout=10)
                    raise RuntimeError('El scraper estuvo 20 minutos sin actualizar su avance. Se detuvo para liberar la cola; puedes reanudar su checkpoint.')

    async def cancel(self, identifier):
        job = self.get(identifier)
        if job['status'] not in ACTIVE or job['status'] == 'stopping':
            return self.view(job)
        job.update(cancel_requested=True, status='stopping',resume_on_start=False)
        self.persist(job)
        process = self.processes.get(identifier)
        task = self.tasks.get(identifier)
        if process:
            await asyncio.to_thread(self.terminate, process)
        elif task:
            task.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        self.tasks.pop(identifier, None)
        job.update(status='cancelled', finished_at=now())
        self.persist(job)
        return self.view(job)

    async def shutdown(self):
        self.sessions.close()
        for job in list(self.jobs.values()):
            if job['status'] in ACTIVE:
                await self.cancel(job['id'])
                job.update(status='interrupted',resume_on_start=True)
        self.persist()
        if self.owner_lock:
            self.owner_lock.close()
            self.owner_lock = None

    def router(self):
        router = APIRouter(prefix='/scrapers')

        @router.get('/jobs')
        async def jobs(latest: bool = False):
            # The seller panel polls every 3s. Never read thousands of historical
            # checkpoints on the event loop while a customer is awaiting a cancel.
            rows = []
            seen = set()
            for job in reversed(self.jobs.values()):
                if latest and job['kind'] in seen and job['status'] not in ACTIVE:
                    continue
                rows.append(dict(job))
                seen.add(job['kind'])
            views = await asyncio.to_thread(lambda: [self.view(j) for j in rows])
            return {'jobs':views,'enabled':{kind:self.enabled(kind) for kind in self.power_locks}}

        @router.post('/sources/{kind}/power')
        async def power(kind: str, enabled: bool):
            return await self.set_enabled(kind,enabled)

        @router.get('/jobs/{identifier}')
        async def job(identifier: str):
            return self.view(self.get(identifier))

        @router.post('/jobs/{identifier}/resume', status_code=202)
        async def resume(identifier: str):
            return self.resume(identifier)

        @router.post('/jobs/{identifier}/cancel')
        async def cancel(identifier: str):
            return await self.cancel(identifier)

        @router.post('/cancel-all')
        async def cancel_all():
            return {'jobs': [await self.cancel(j['id']) for j in list(self.jobs.values()) if j['status'] in ACTIVE]}

        @router.post('/resume-all', status_code=202)
        async def resume_all():
            latest = {}
            for item in self.jobs.values():
                latest[item['kind']] = item
            return {'jobs': [self.resume(j['id']) for j in latest.values() if self.enabled(j['kind']) and self.view(j)['resumable']]}

        @router.post('/all', status_code=202)
        async def all_sources(query: str | None = None, restart: bool=False):
            """Incluye todas las fuentes, conserva las activas y arranca o reanuda las demás."""
            return self.dispatch_all(query,restart)

        def individual(kind):
            async def execute(query: str | None=None, restart: bool=False):
                return self.start(kind,query,restart)
            return execute

        for kind in (SOURCES | SELLER_ONLY):
            router.add_api_route('/'+kind,individual(kind),methods=['POST'],status_code=202,
                                 operation_id='scrape_'+kind,summary='Ejecutar o reanudar '+kind,
                                 description='Sin query recorre la lista completa. Conserva el checkpoint; restart=true reinicia explícitamente la cuenta.')
        router.add_api_route('/poblar',individual('buscalibre'),methods=['POST'],status_code=202,
                             operation_id='scrape_poblar',summary='Ejecutar BuscaLibre (alias poblar)')

        @router.post('/{kind}', status_code=202, include_in_schema=False)
        async def source(kind: str, query: str | None = None, restart: bool=False):
            return self.start('buscalibre' if kind == 'poblar' else kind, query,restart)

        return router
