"""Explicitly armed Dot session. No new reader, browser or customer transport."""
import asyncio
import os
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool

import arepo_dispatch as delivery
import arepo_dot_queue as dot
import arepo_requests as jobs
import arepo_safety as safety
import arepo_service as service
import meta_incremental as queue
import meta_turns


class Start(queue.Consent):
    send_verified: StrictBool
    stop_at: int | None = Field(default=None, strict=True, gt=0)


class Priority(BaseModel):
    url: str = Field(min_length=1,max_length=2048)


def transport(reader,settings):
    # Keep consent out of meta_monitor.json, including after power loss.
    flags=dict(settings())
    flags.pop('dot_session',None)
    if dot.owner and dot.owner==getattr(reader,'owner',None) and not reader.stop_event.is_set():
        flags.update(dot_session=dot.owner,auto_send_enabled=True)
    return flags


def blocker(reader,settings,db):
    if os.getenv('AREPO_PILOT')=='1' or settings.get('auto_send_enabled') or settings.get('assistant_enabled'):
        return 'Apaga el piloto anterior y el contestador antes de iniciar Dot.'
    if (reader.thread and reader.thread.is_alive()) or queue.active(db,queue.state(db)['owner']):
        return 'Detén el lector anterior y espera a que cierre.'
    if not service.running or not service.publication_enabled():
        return 'Activa la publicación de fichas en el backend.'
    stages=jobs.stages.settings(db)
    if not stages['intake'] or not stages['quote']:
        return 'Activa las etapas de registro y cotización.'
    # SMTP wakes Dot for new work. Existing verified deliveries use Meta only.
    return ''


def install(parent,reader,start_reader,stop_reader,settings):
    api=APIRouter(prefix='/autonomy',dependencies=[Depends(jobs.local)])
    lock=asyncio.Lock()
    timers=set()

    async def expire(session, deadline):
        # The DB deadline already fences each submit. Also shut down this
        # reader at the deadline, without stopping a later authorized session.
        while session==dot.owner and session==reader.owner:
            remaining=deadline-time.time()
            if remaining<=0:
                async with lock:
                    if session==dot.owner and session==reader.owner:
                        dot.owner=None
                        await stop_reader()
                return
            await asyncio.sleep(min(15,remaining))

    @api.get('')
    def status():
        with jobs.transaction(read=True) as db:
            state=queue.view(db)
            active=bool(dot.owner and dot.owner==getattr(reader,'owner',None) and delivery.enabled(db))
            why='' if dot.enabled() else blocker(reader,settings(),db)
            counts=delivery.triage_pending(db,time.time())
        return dict(enabled=dot.enabled(),active=active,configured=dot.configured(),
                    reader=state['status'],restriction=state['restriction_active'],
                    reason=why or state['pause_reason'] or ('Entrega pausada. Detén Dot y revisa el lector.'
                        if dot.enabled() and not active else ''),
                    ready=not dot.enabled() and not why,publication=service.publication_enabled(),
                    searches=jobs.stages.local_search_enabled(),delivery=counts,dot=dot.status())

    @api.post('/start')
    async def start(body:Start):
        if not (body.authorized and body.access_allowed and body.send_verified):
            raise HTTPException(409,'Confirma el acceso a Meta y el envío real de cotizaciones verificadas.')
        async with lock:
            if dot.enabled():
                raise HTTPException(409,'Ya existe una sesión de Dot.')
            holds=await asyncio.to_thread(safety.legacy_holds, jobs.DB.parent.parent)
            with jobs.transaction() as db:
                why=blocker(reader,settings(),db)
                if why:
                    raise HTTPException(409,why)
                safety.import_holds(db,holds)
            dot.opening=True
            try:
                await start_reader(body)
                with jobs.transaction() as db:
                    if (not queue.active(db,reader.owner) or reader.stop_event.is_set()
                            or os.getenv('AREPO_PILOT')=='1' or not service.publication_enabled()):
                        raise HTTPException(409,'No se pudo confirmar el lector autorizado.')
                    dot.owner=reader.owner
                    db.execute('UPDATE meta_reader SET dispatch=1 WHERE owner=?',(dot.owner,))
                    if not delivery.enabled(db):
                        raise HTTPException(409,'No se pudo confirmar el permiso de entrega.')
                    counts=delivery.triage_pending(db,time.time(),apply=True)
                    # A previous browser session cannot submit a decision after re-arming.
                    db.execute("UPDATE dot_work SET expires=0 WHERE state='claimed'")
                    dot.sync(db,time.time())
                if body.stop_at is not None:
                    timer=asyncio.create_task(expire(dot.owner,body.stop_at))
                    timers.add(timer)
                    timer.add_done_callback(timers.discard)
                reader.wake_event.set()
                return dict(enabled=True,delivery=counts)
            except BaseException:
                dot.owner=None
                if getattr(reader,'owner',None):
                    await stop_reader()
                raise
            finally:
                dot.opening=False

    @api.post('/stop')
    async def stop():
        async with lock:
            if dot.owner and dot.owner==reader.owner:
                dot.owner=None
                await stop_reader()
            return dict(enabled=dot.enabled())

    @api.post('/priority')
    def priority(body:Priority):
        cid=meta_turns.check_target(body.url.strip())
        with jobs.transaction() as db:
            if (not dot.owner or dot.owner!=reader.owner or not delivery.enabled(db)
                    or cid in reader.excluded_ids or safety.held(db,'',cid)):
                raise HTTPException(409,'La sesión está apagada o el chat requiere revisión.')
            # A link schedules a guarded read, never a message or a second order.
            now=time.time()
            existing=db.execute("""SELECT status FROM meta_conversations WHERE page_id=?
                AND channel='messenger' AND conversation_id=?""",(queue.PAGE_ID,cid)).fetchone()
            if not existing:
                queue.discover(db,[dict(id=cid,force=True)],now)
            db.execute("""UPDATE meta_conversations SET priority=1,queued_at=0,status='queued'
                WHERE page_id=? AND channel='messenger' AND conversation_id=?""",(queue.PAGE_ID,cid))
        reader.wake_event.set()
        return {'queued':True}

    parent.include_router(api)
