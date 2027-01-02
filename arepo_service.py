"""Local publishing loop owned by the backend lifespan."""
import asyncio
import logging
import os
from pathlib import Path
from threading import Lock

from dotenv import set_key
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool

import arepo_requests
import arepo_dot_queue
import arepo_publisher
from arepo_routing import plan
from arepo_requests import local, transaction
from arepo_email_trigger import configured

router = APIRouter(prefix='/arepo/pilot', dependencies=[Depends(local)])
env_file = Path(__file__).with_name('.env')
lock = Lock()
running = busy = False
failure = ''


class Switch(BaseModel):
    enabled: StrictBool


from arepo_dispatch import ExceptionApproval


@router.get('/operations')
def operations():
    import arepo_operations, arepo_dispatch, meta_incremental
    with transaction(read=True) as db:
        result=arepo_operations.overview(db)
        state=meta_incremental.state(db)
        result['dispatch']=dict(enabled=bool(state['dispatch'] and meta_incremental.active(db,state['owner'])),
                                active=arepo_dispatch.enabled(db))
        return result


@router.post('/dispatch')
def dispatch(body:Switch):
    import arepo_dispatch, meta_incremental
    with transaction() as db:
        state=meta_incremental.state(db)
        if body.enabled and state['turn'] and state['last_kind']=='check':
            raise HTTPException(409,'Prueba de solo lectura. No se admiten entregas.')
        if body.enabled and not meta_incremental.active(db,state['owner']):
            raise HTTPException(409,'Primero autoriza el lector en Scrapers y avisos.')
        db.execute('UPDATE meta_reader SET dispatch=? WHERE page_id=?',(int(body.enabled),arepo_dispatch.PAGE_ID))
        return dict(enabled=body.enabled,active=arepo_dispatch.enabled(db))


@router.post('/exception/{key}')
def exception(key:str,body:ExceptionApproval):
    import arepo_dispatch
    with transaction() as db:
        return arepo_dispatch.approve(db,key,body)


@router.get('')
def status():
    with transaction() as db:
        db.execute('CREATE TABLE IF NOT EXISTS deep_mail(id TEXT PRIMARY KEY, state TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS pilot_activity(id INTEGER PRIMARY KEY, sent REAL)')
        pending, waiting, errors = db.execute("""
            SELECT count(*), count(*) FILTER (WHERE m.id IS NULL AND r.origin='deep'),
                   count(*) FILTER (WHERE m.state IN ('failed','uncertain'))
            FROM customer_requests r LEFT JOIN deep_mail m ON m.id=r.id
            WHERE r.state='received'""").fetchone()
        last = db.execute('SELECT max(sent) FROM pilot_activity').fetchone()[0]
        from arepo_delivery import metrics
        hourly=metrics(db)
        stats=dict(db.execute("""SELECT
          (SELECT count(*) FROM search_ready) search_waiting,
          (SELECT count(*) FROM customer_requests r LEFT JOIN local_quotes q ON r.id=q.request
           WHERE r.state='searching' AND q.request IS NULL) claimed_only,
          (SELECT count(*) FROM local_quotes q JOIN customer_requests r ON q.request=r.id
           WHERE r.state IN ('searching','received') AND q.state='queued') local_waiting,
          (SELECT count(DISTINCT criteria) FROM local_quotes q JOIN customer_requests r ON q.request=r.id
           WHERE r.state='searching' AND q.state='running') local_running,
          (SELECT count(*) FROM local_quotes q JOIN customer_requests r ON q.request=r.id
           WHERE r.state='searching' AND q.state='candidate') candidates_ready,
          (SELECT count(*) FROM delivery_ready) delivery_waiting,
          (SELECT count(*) FROM publication_outbox WHERE state IN ('pending','verify')) publishing,
          count(*) delivered_last_hour
          FROM customer_requests r WHERE origin='messenger' AND state='sent'
          AND responded>=strftime('%s','now')-3600 AND (proof IS NOT NULL OR EXISTS
          (SELECT 1 FROM delivery_links d WHERE d.request=r.id))""").fetchone())
    enabled = os.getenv('AREPO_PILOT') == '1'
    return dict(**stats,hourly=hourly,plan=plan(), enabled=enabled, running=running and enabled, busy=busy,
                publication=publication_enabled(), searches=arepo_requests.stages.local_search_enabled(),
                service_running=running, quote_allowed=arepo_requests.stages.enabled('quote'),
                smtp=configured(), pending=pending, waiting=waiting, errors=errors,
                last=last, failure=failure)


@router.get('/plan')
def search_plan():
    return plan()


@router.post('/hybrid')
def hybrid(body: Switch):
    return configure('AREPO_HYBRID', body)


@router.post('')
def toggle(body: Switch):
    return configure('AREPO_PILOT', body)


def publication_enabled():
    return os.getenv('AREPO_PUBLICATION',os.getenv('AREPO_PILOT','0'))=='1'


@router.post('/publication')
def publication(body: Switch):
    return configure('AREPO_PUBLICATION',body)


@router.post('/searches')
def searches(body: Switch):
    return configure('AREPO_LOCAL_SEARCH',body)


def configure(key, body):
    value = '1' if body.enabled else '0'
    with lock:
        if key=='AREPO_PILOT' and body.enabled and (arepo_dot_queue.enabled() or arepo_dot_queue.opening):
            raise HTTPException(409,'Detén la atención de Dot antes de cambiar de piloto.')
        if key=='AREPO_PILOT':
            # Freeze legacy settings before changing the old master switch.
            for name in ('AREPO_PUBLICATION','AREPO_LOCAL_SEARCH'):
                if name not in os.environ:
                    previous='1' if os.getenv('AREPO_PILOT')=='1' else '0'
                    if not set_key(str(env_file),name,previous,quote_mode='never')[0]:
                        raise HTTPException(500,'No se pudo conservar la configuración')
                    os.environ[name]=previous
        if not set_key(str(env_file), key, value, quote_mode='never')[0]:
            raise HTTPException(500, 'No se pudo guardar el cambio')
        os.environ[key] = value
    return status()


async def run(stop):
    global running, busy, failure
    next_sync = 0
    recovery = None
    async def deliveries():
        next_check=0
        while not stop.is_set():
            if os.getenv('AREPO_PILOT')=='1':
                try:
                    await asyncio.to_thread(arepo_publisher.tick,'delivery')
                    now=asyncio.get_running_loop().time()
                    if now>=next_check:
                        next_check=now+60
                        import arepo_evidence
                        if not getattr(arepo_evidence.reader,'incremental',False):
                            await asyncio.to_thread(arepo_publisher.remind_pending)
                except Exception:
                    logging.exception('Error al notificar cotización')
            try:
                await asyncio.wait_for(stop.wait(),timeout=2)
            except asyncio.TimeoutError:
                pass
    workers=[asyncio.create_task(arepo_requests.quote_worker(stop)) for _ in range(3)]
    workers.append(asyncio.create_task(arepo_dot_queue.run(stop)))
    delivery=asyncio.create_task(deliveries())
    running = True
    try:
        while not stop.is_set():
            if publication_enabled() or os.getenv('AREPO_PILOT') == '1':
                busy = publication_enabled()
                try:
                    now=asyncio.get_running_loop().time()
                    if os.getenv('AREPO_PILOT')=='1' and now>=next_sync and arepo_requests.load_profiles:
                        next_sync=now+60
                        if recovery is None or recovery.done():
                            import arepo_evidence
                            if recovery and not recovery.cancelled() and recovery.exception():
                                logging.warning('Recuperación de comentarios pendiente: %s',type(recovery.exception()).__name__)
                            if not getattr(arepo_evidence.reader,'incremental',False):
                                recovery=asyncio.create_task(arepo_evidence.recover_one())
                        if await asyncio.to_thread(arepo_requests.pending_threads):
                            try:
                                profiles=await arepo_requests.load_profiles()
                                await asyncio.to_thread(arepo_requests.reconcile_profiles, profiles)
                            except Exception:
                                logging.exception('Error al conciliar las solicitudes con Meta')
                    if publication_enabled():
                        await asyncio.to_thread(arepo_publisher.tick,'publication')
                    failure = ''
                except Exception as exc:
                    failure = type(exc).__name__
                    logging.exception('Error del publicador AREPO')
                finally:
                    busy = False
            try:
                await asyncio.wait_for(stop.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
    finally:
        for task in [delivery,*workers]:
            task.cancel()
        await asyncio.gather(delivery,*workers,return_exceptions=True)
        if recovery:
            recovery.cancel()
            await asyncio.gather(recovery,return_exceptions=True)
        running = False


@router.get('/flow')
def flow_summary():
    import arepo_flow
    with arepo_requests.transaction() as db:
        arepo_flow.setup(db)
        queued=set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reconcile_retries'").fetchone():
            queued={x[0] for x in db.execute("SELECT request FROM reconcile_retries")}
        rows=[dict(r) for r in db.execute("""SELECT r.id,r.title,r.customer,r.state,r.received,r.started,
            r.found,r.published,r.responded,o.sale,o.reason,o.recorded,
            (SELECT count(*) FROM flow_retry f WHERE f.request=r.id AND r.state IN ('published','notified')) retry
            FROM customer_requests r LEFT JOIN flow_outcome o ON o.request=r.id
            WHERE origin='messenger' AND r.state!='merged' AND r.title!='' ORDER BY received DESC""")]
    for row in rows:
        if row['id'] in queued: row['retry']=1
    return rows


@router.put('/flow/{key}')
def set_outcome(key:str,body:dict):
    import arepo_flow,sqlite3,time
    from fastapi import HTTPException
    reason=body.get('reason') or ''
    sale=body.get('sale') or None
    if (reason not in ('','Precio','Plazo','Sin disponibilidad','Eligió otra opción','Sin respuesta','Otro')
            or sale and (reason or not isinstance(sale,str) or len(sale)>160)):
        raise HTTPException(422,'Selecciona una venta o un motivo.')
    with arepo_requests.transaction() as db:
        arepo_flow.setup(db)
        r=arepo_requests.get(db,key)
        if r['origin']!='messenger' or (sale and r['state']!='sent'):
            raise HTTPException(409,'Solo puedes vincular ventas a cotizaciones entregadas.')
        try:
            if not sale and not reason:
                db.execute('DELETE FROM flow_outcome WHERE request=?',(key,))
            else:
                db.execute("""INSERT INTO flow_outcome VALUES(?,?,?,?) ON CONFLICT(request)
                    DO UPDATE SET sale=excluded.sale,reason=excluded.reason,recorded=excluded.recorded""",
                    (key,sale,reason,time.time()))
        except sqlite3.IntegrityError:
            raise HTTPException(409,'La venta ya está vinculada a otra cotización.')
    return {'ok':True}
