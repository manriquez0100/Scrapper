"""SQLite working queue. The public mailbox holds only intake, status and delivery data."""
import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException

from arepo_requests import Intake, local, transaction

ACTIVE = ('pendiente','iniciando','en_proceso')
log = logging.getLogger(__name__)


def remote():
    load_dotenv(Path(__file__).with_name('mercadopago.cloud.env'), override=False)
    url = os.getenv('MP_CLOUD_URL','').rstrip('/')
    parsed = urlparse(url)
    token = os.getenv('MP_CLOUD_ADMIN_TOKEN','')
    if (parsed.scheme!='https' or not (parsed.hostname or '').endswith('.workers.dev')
            or parsed.username or parsed.path or parsed.query or parsed.fragment or len(token)<40):
        raise RuntimeError('Falta configurar el servicio de Cloudflare')
    return url+'/admin/search/', {'Authorization':'Bearer '+token}


def setup(db):
    db.execute('CREATE TABLE IF NOT EXISTS mailbox(id TEXT PRIMARY KEY, data TEXT NOT NULL, pending TEXT)')
    db.execute('CREATE TABLE IF NOT EXISTS sync_position(mode TEXT PRIMARY KEY, cursor INTEGER)')


def update(db, key, patch):
    item = db.execute('SELECT data,pending FROM mailbox WHERE id=?',(key,)).fetchone()
    if not item:
        raise HTTPException(404,'Solicitud desconocida')
    row = json.loads(item['data'])
    if 'status' in patch and row['status'] not in (*ACTIVE,'revision'):
        raise HTTPException(409,'La solicitud ya terminó')
    row.update(patch)
    pending = {**json.loads(item['pending'] or '{}'),**patch}
    db.execute('UPDATE mailbox SET data=?,pending=? WHERE id=?',(json.dumps(row),json.dumps(pending),key))
    if patch.get('status') in ('cancelado','terminado','revision'):
        state = {'cancelado':'cancelled','terminado':'closed','revision':'review'}[patch['status']]
        db.execute("""UPDATE customer_requests SET state=? WHERE id IN
            (SELECT request FROM events WHERE origin='deep' AND event=?) AND state!='published'""",(state,key))
    return row


def prepare(mode):
    with transaction() as db:
        setup(db)
        old = db.execute('SELECT mode,cursor FROM sync_position').fetchone()
        if old and old['mode']!=mode:
            raise RuntimeError('Entorno SQLite distinto')
        for item in db.execute("""SELECT m.id,m.data,r.state,r.book_id FROM mailbox m
            JOIN events e ON e.origin='deep' AND e.event=m.id JOIN customer_requests r ON r.id=e.request
            WHERE json_extract(m.data,'$.status') IN ('pendiente','iniciando','en_proceso')""").fetchall():
            row = json.loads(item['data'])
            state = item['state']
            if state=='published' and item['book_id']:
                update(db,item['id'],dict(status='terminado',progress=100,resultIds=[item['book_id']],
                    outcome='found',message='Encontramos un ejemplar con precio y entrega confirmados.'))
            elif state in ('searching','pending_publication'):
                progress = max(row.get('progress',0),85 if state=='pending_publication' else 15)
                if progress!=row.get('progress') or row['status']!='en_proceso':
                    update(db,item['id'],dict(status='en_proceso',progress=progress,
                        message='Verificando la ficha.' if state=='pending_publication' else 'Estamos buscando tu libro.'))
        pending = db.execute('SELECT id,pending FROM mailbox WHERE pending IS NOT NULL ORDER BY rowid LIMIT 30')
        return {'mode':mode,'after':old['cursor'] if old else 0,
                'updates':[dict(requestId=r['id'],patch=json.loads(r['pending'])) for r in pending]}


def receive(sent, result):
    # The cursor and accepted requests commit together. Replaying a lost response is safe.
    with transaction() as db:
        setup(db)
        for entry in sent['updates']:
            db.execute('UPDATE mailbox SET pending=NULL WHERE id=? AND pending=?',
                       (entry['requestId'],json.dumps(entry['patch'])))
        for row in result['rows']:
            key = row['requestId']
            existing = db.execute('SELECT data,pending FROM mailbox WHERE id=?',(key,)).fetchone()
            if existing:
                previous = json.loads(existing['data'])
                if previous['status'] in ('terminado','cancelado','error') and row['status'] in ACTIVE:
                    continue
                row.update(json.loads(existing['pending'] or '{}'))
            db.execute("""INSERT INTO mailbox(id,data) VALUES(?,?)
                ON CONFLICT(id) DO UPDATE SET data=excluded.data""",(key,json.dumps(row)))
            if row['status'] not in ACTIVE:
                db.execute('''UPDATE customer_requests SET state=? WHERE id IN
                    (SELECT request FROM events WHERE origin='deep' AND event=?)
                    AND state IN ('received','searching','pending_publication')''',
                    ('cancelled' if row['status']=='cancelado' else 'closed',key))
                continue
            if db.execute("SELECT 1 FROM events WHERE origin='deep' AND event=?",(key,)).fetchone():
                continue
            body = Intake(origin='deep',event=key,title=row['query'])
            received = datetime.fromisoformat(row['createdAt'].replace('Z','+00:00')).timestamp()
            db.execute("""INSERT INTO customer_requests(id,origin,conversation,customer,title,details,received)
                VALUES(?,'deep','','',?,?,?)""",(key,body.title,body.model_dump_json(),received))
            db.execute("INSERT INTO events VALUES('deep',?,?)",(key,key))
        db.execute('INSERT OR REPLACE INTO sync_position VALUES(?,?)',(sent['mode'],result['cursor']))


class LocalSearchQueue:
    def __init__(self):
        self.mode = os.getenv('SEARCH_QUEUE_MODE','test')
        self.task = None
        self.error = ''
        self.changed = asyncio.Event()
        self.last_sync = None

    async def start(self):
        self.task = asyncio.create_task(self.run())

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)

    async def run(self):
        delay = 10
        async with httpx.AsyncClient(timeout=20) as client:
            while True:
                self.changed.clear()
                try:
                    url, headers = remote()
                    sent = await asyncio.to_thread(prepare,self.mode)
                    response = await client.post(url+'sync',headers=headers,json=sent)
                    response.raise_for_status()
                    data = response.json()
                    await asyncio.to_thread(receive,sent,data)
                    self.last_sync = time.time()
                    self.error = ''
                    delay = 10
                    if len(data['rows'])>=50 or len(sent['updates'])>=30:
                        continue
                except Exception as exc:
                    self.error = 'Sin sincronización con el buzón de Cloudflare. Se conserva la cola local.'
                    log.warning('Buzón SQLite: %s',type(exc).__name__)
                    delay = min(600,delay*2)
                try:
                    await asyncio.wait_for(self.changed.wait(),timeout=delay)
                except asyncio.TimeoutError:
                    pass

    def router(self):
        router = APIRouter(prefix='/scrapers/search-queue',dependencies=[Depends(local)])

        @router.get('')
        def requests():
            with transaction() as db:
                setup(db)
                rows = [{**json.loads(r['data']),'localOnly':bool(r['pending'])}
                        for r in db.execute("SELECT * FROM mailbox WHERE json_extract(data,'$.sellerArchivedAt') IS NULL")]
            return {'requests':rows,'mode':self.mode,'error':self.error,'storage':'sqlite','lastSync':self.last_sync,'pilot':os.getenv('AREPO_PILOT')=='1'}

        @router.get('/notifications')
        def notifications():
            with transaction() as db:
                setup(db)
                return {'pending':db.execute("""SELECT count(*) FROM mailbox
                    WHERE json_extract(data,'$.notificationStatus')='pendiente'""").fetchone()[0]}

        @router.post('/archive-active')
        async def archive():
            with transaction() as db:
                setup(db)
                keys = [r[0] for r in db.execute("""SELECT id FROM mailbox
                    WHERE json_extract(data,'$.status') IN ('pendiente','iniciando','en_proceso')""")]
                for key in keys:
                    update(db,key,dict(status='cancelado',message='Búsqueda cancelada.',
                                       sellerArchivedAt=datetime.now(timezone.utc).isoformat()))
            self.changed.set()
            return {'cancelled':len(keys)}

        @router.get('/{key}/candidates')
        def candidates(key:str):
            from catalog_cache import get_catalog_cache
            with transaction() as db:
                setup(db)
                item = db.execute('SELECT data FROM mailbox WHERE id=?',(key,)).fetchone()
                if not item:
                    raise HTTPException(404,'Solicitud desconocida')
                ids = json.loads(item[0]).get('candidateIds',[])[:20]
            with get_catalog_cache().connect() as cache:
                books = [json.loads(r[0]) for i in ids for r in cache.execute('SELECT document FROM books WHERE id=?',(i,))]
            return {'books':books}

        @router.post('/{key}/{action}')
        async def action(key:str,action:str,body:dict|None=None):
            with transaction() as db:
                setup(db)
                item = db.execute('SELECT data FROM mailbox WHERE id=?',(key,)).fetchone()
                if not item:
                    raise HTTPException(404,'Solicitud desconocida')
                row = json.loads(item[0])
                if action=='cancel' and row['status'] in ACTIVE:
                    patch = dict(status='cancelado',message='Búsqueda cancelada.')
                elif action=='notified' and row.get('notificationStatus')=='pendiente':
                    patch = dict(notificationStatus='avisado')
                elif action=='review' and row['status']=='revision' and body and body.get('confirmed') is True:
                    ids = body.get('resultIds')
                    if not isinstance(ids,list) or any(i not in row.get('candidateIds',[]) for i in ids):
                        raise HTTPException(422,'Comprueba los ejemplares elegidos')
                    patch = dict(status='terminado',progress=100,resultIds=ids,reviewRequired=False,
                                 outcome='found' if ids else 'not_found',
                                 message='Revisión completada por la librería.')
                else:
                    raise HTTPException(409,'Revisa el estado de la solicitud')
                update(db,key,patch)
            self.changed.set()
            return {'ok':True,**patch}
        return router
