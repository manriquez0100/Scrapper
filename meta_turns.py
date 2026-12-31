"""One authorized Meta session. All reads and sends consume the same turn budget."""
import asyncio
import json
import re
import time
import uuid
from urllib.parse import parse_qs, urlsplit
from fastapi import APIRouter, Depends, HTTPException
from selenium.webdriver.support.ui import WebDriverWait
import meta_incremental as queue
import arepo_requests as jobs
from scrappers.meta_inbox import INBOX_URL, THREAD_TITLE, DEFAULT_URL, PAGE_ID, validate_url


class Restricted(RuntimeError):
    pass


def restriction(text):
    return bool(re.search(r'captcha|temporarily blocked|temporarily restricted|bloquead[oa] temporalmente|'
        r'restricci[oó]n temporal|temporalmente restringid[oa]|uso indebido|acceso denegado|access denied|'
        r'too many requests|demasiadas solicitudes|(?:http|error|status)\s*[:=]?\s*(?:429|403)\b|'
        r'limitamos la frecuencia|we limit how often|suspendimos tu cuenta|confirma que eres humano',
        text or '',re.I))


def guard(driver):
    path=urlsplit(driver.current_url).path
    if path.startswith(('/checkpoint','/login','/two_step_verification')):
        raise Restricted('Meta requiere acceso autorizado.')
    warning=driver.execute_script("""
        const list=[...document.querySelectorAll('[role=alert],[role=dialog],h1,[id*=captcha],iframe[src*=captcha]')];
        const errors=list.filter(e=>e.getClientRects().length && !e.closest('[data-message-id],[role=article]'));
        return (document.title+' '+errors.map(e=>e.id+' '+(e.src||'')+' '+e.innerText).join(' ')).slice(0,5000)
    """)
    if restriction(warning):
        raise Restricted('Meta limitó el acceso. Comprueba la sesión antes de reanudar.')
    for entry in driver.get_log('performance'):
        msg=json.loads(entry['message'])['message']
        if msg.get('method')!='Network.responseReceived':
            continue
        response=msg['params']['response']
        host=urlsplit(response['url']).hostname or ''
        if (host=='facebook.com' or host.endswith('.facebook.com')) and response['status'] in (403,429):
            raise Restricted('Meta denegó el acceso o limitó la frecuencia.')


def initialize(reader):
    import arepo_dispatch as dispatch
    import arepo_search_recovery, meta_intake
    reader.incremental=True
    reader.owner=None
    reader.check_once=None
    with jobs.transaction() as db:
        queue.setup(db)
        meta_intake.setup(db)
        arepo_search_recovery.setup(db)
        dispatch.setup(db)
        s=queue.state(db)
        if not s['restriction_active'] and s['lease']<=time.time() and s['status'] in ('reading','waiting'):
            queue.halt(db,'stopped','El servicio se reinició. Autoriza el inicio para continuar.')


def stop_reader(reader):
    with jobs.transaction() as db:
        state=queue.state(db)
        if not state['owner'] or state['lease']<=time.time():
            queue.halt(db,'stopped')
        elif getattr(reader,'owner',None):
            queue.halt(db,'stopped',owner=reader.owner)


def check_target(url):
    """Select a numeric chat only. Never navigate to a caller-provided URL."""
    try:
        parts=urlsplit(url)
        query=parse_qs(parts.query,keep_blank_values=True)
        ids=query.get('selected_item_id',[])
        if (parts.scheme=='https' and parts.netloc=='business.facebook.com'
                and re.fullmatch('/latest/inbox/(?:all|messenger)/?',parts.path)
                and query.get('asset_id')==[PAGE_ID]
                and query.get('mailbox_id') in (None,[''],[PAGE_ID])
                and query.get('thread_type') in (None,['FB_MESSAGE'])
                and len(ids)==1 and re.fullmatch('[1-9][0-9]{0,29}',ids[0])):
            return ids[0]
    except ValueError:
        pass
    raise HTTPException(422,'Usa el enlace a un chat de Messenger de la página de la librería.')


def install(parent,reader,activate,stop):
    api=APIRouter(prefix='/incremental',dependencies=[Depends(jobs.local)])

    @api.get('')
    def status():
        with jobs.transaction(read=True) as db:
            return queue.view(db)

    @api.post('/settings')
    def settings(body:queue.Schedule):
        with jobs.transaction() as db:
            return queue.save_schedule(db,body)

    def require_consent(body):
        if not body.authorized or not body.access_allowed:
            raise HTTPException(409,'Necesitas autorizar la lectura y confirmar el acceso.')
        if reader.thread and reader.thread.is_alive():
            raise HTTPException(409,'Espera a que termine el lector anterior.')

    @api.post('/check')
    async def check(body:queue.Check):
        require_consent(body)
        cid=check_target(body.url)
        if cid in reader.excluded_ids:
            raise HTTPException(409,'Este chat está excluido de las lecturas.')
        with jobs.transaction() as db:
            s=queue.state(db)
            now=time.time()
            if s['status']!='stopped' or s['restriction_active']:
                raise HTTPException(409,'La prueba requiere el lector apagado y el acceso permitido.')
            if s['next_allowed_read_at']>now:
                raise HTTPException(409,'Espera al próximo turno de lectura.')
            owner=queue.acquire(db,now)
            token=queue.begin(db,owner,'check',now)
            if not token:
                raise HTTPException(409,'No hay un turno de lectura disponible.')
            db.execute("UPDATE meta_reader SET pause_reason='Prueba de un solo chat en curso.' WHERE owner=?",(owner,))
        reader.owner=owner
        reader.check_once=(cid,token,now)
        try:
            # Do not enable monitoring, register the chat or supply an intake callback.
            reader.start([],None)
        except Exception as exc:
            reader.check_once=None
            failed(reader,exc)
            raise HTTPException(503,'No se pudo iniciar la prueba de lectura.') from exc
        return status()

    @api.post('/start')
    async def start(body:queue.Consent):
        require_consent(body)
        with jobs.transaction() as db:
            owner=queue.acquire(db,time.time())
        reader.owner=owner
        reader.check_once=None
        try:
            await activate([],authorized=True)
        except Exception:
            with jobs.transaction() as db:
                queue.halt(db,'error','No fue posible iniciar la sesión.',owner)
            raise
        return status()

    @api.post('/stop')
    async def stop_now():
        await stop()
        return status()

    @api.post('/pause')
    async def pause():
        await stop()
        with jobs.transaction() as db:
            if not queue.state(db)['owner']:
                queue.halt(db,'paused','Pausa solicitada desde el panel.')
            return queue.view(db)

    @api.post('/manual')
    def manual(body:queue.Manual):
        if not body.customer.strip() or not body.title.strip():
            raise HTTPException(422,'Indica el cliente y el título.')
        with jobs.transaction() as db:
            preferences='Captura manual. No enviar automáticamente. '+body.preferences.strip()
            # A repeated save while the form is submitting must not create a second order.
            duplicate=db.execute("""SELECT id FROM customer_requests WHERE origin='messenger'
                AND conversation LIKE 'manual-%' AND state='review' AND received>=?
                AND customer=? AND title=? AND json_extract(details,'$.preferences')=? LIMIT 1""",
                (time.time()-300,body.customer.strip(),body.title.strip(),preferences)).fetchone()
            if duplicate:
                return dict(id=duplicate[0],state='review')
            cid='manual-'+uuid.uuid4().hex
            r=jobs.register_one(db,jobs.Intake(origin='messenger',event=PAGE_ID+':'+cid+':manual',
                conversation=cid,customer=body.customer.strip(),title=body.title.strip(),
                preferences=preferences))
            db.execute("UPDATE customer_requests SET state='review',error='Captura manual, comprobar contacto' WHERE id=?",(r['id'],))
            return dict(id=r['id'],state='review')
    parent.include_router(api)


def metadata(driver):
    rows=driver.execute_script(r"""
      return Array.from(document.querySelectorAll(arguments[0])).map(t=>{
        const r=t.closest('[role=row],[role=listitem],a[href*="selected_item_id"],[data-thread-id],[data-conversation-id]')||t.parentElement.parentElement;
        if(r.querySelectorAll(arguments[0]).length>1) return null;
        const link=t.closest('a[href*="selected_item_id"]')||r.querySelector('a[href*="selected_item_id"]');
        return {url:link?.href,id:r.dataset.threadId||r.dataset.conversationId,name:t.innerText.trim(),
          activity:r.querySelector('time')?.dateTime||r.dataset.timestamp,
          mid:r.dataset.lastMessageId,unread:r.dataset.unreadCount||!!r.querySelector('[aria-label*="no leído" i],[aria-label*="unread" i]'),
          preview:r.querySelector('[data-surface*="snippet"],[data-surface*="preview"]')?.innerText
            ||r.innerText.split('\n').map(s=>s.trim()).filter(s=>s!==t.innerText.trim()
              && !/^(?:ahora|now|hace )?\d*\s*(?:min|h|s|d|sem|minutos?|horas?)?\.?$/i.test(s)).join(' ').slice(0,500)}
      }).filter(Boolean)""",THREAD_TITLE)
    out=[]
    for row in rows:
        if row.get('url'):
            try:
                tid=validate_url(row['url'])
            except ValueError:
                continue
            if row.get('id') and tid!=row['id']:
                continue
            row['id']=tid
        if (row.get('id') or '').isdigit() and row.get('name'):
            out.append(row)
    return out


def discover(reader,driver,full):
    guard(driver)
    if full:
        reader.list_position(driver,0)
    rows={}
    for _ in range(18 if full else 1):
        guard(driver)
        for r in metadata(driver):
            if r['id'] not in reader.excluded_ids:
                rows[r['id']]=r
        if not full or reader.stop_event.is_set() or len(rows)>=100:
            break
        pos=reader.list_position(driver)
        if pos['top']+pos['height']>=pos['total']-1:
            break
        reader.list_position(driver,pos['top']+int(.8*pos['height']))
        reader.stop_event.wait(.4)
    if full:
        reader.list_position(driver,0)
    if not rows and full and driver.find_elements('css selector',THREAD_TITLE) and not metadata(driver):
        raise ValueError('No hay identificadores estables en la bandeja.')
    extras=[]
    while not reader.priority_history.empty():
        cid=reader.priority_history.get_nowait()
        if cid not in reader.excluded_ids:
            extras.append(dict(id=cid,force=True,name=reader.discovered_names.get(cid,'')))
    with jobs.transaction() as db:
        queue.discover(db,list(rows.values())[:100]+extras,time.time())
        if full:
            # Keep the inbox tab at the top. Scan the remaining metadata only at a
            # batch boundary, or hourly when a quiet inbox never fills a batch.
            db.execute("UPDATE meta_reader SET scan_due=? WHERE page_id=?",(time.time()+max(reader.poll_seconds,3600),PAGE_ID))


def task(db,s,reader,now):
    import arepo_dispatch, arepo_followups
    chat=queue.next_chat(db,now)
    if chat and s['streak']>=2:
        return 'chat',chat
    due=s['comments_due']<=now and getattr(reader,'comment_scan',None)
    if s['dispatch'] and (s['last_kind']!='delivery' or (not chat and not due and reader.commands.empty())):
        arepo_dispatch.hold_unapproved(db,now)
        arepo_dispatch.park_missing_routes(db,now)
        target=arepo_dispatch.next_delivery(db,reader,now)
        if target:
            return 'delivery',target
    if due:
        return 'comments',None
    if s['last_kind']!='command' and not reader.commands.empty():
        return 'command',None
    if s['dispatch'] and chat and not chat['priority'] and s['last_kind']=='chat':
        cid=arepo_followups.next_followup(db,reader,now)
        if cid:
            return 'followup',dict(conversation_id=cid,customer_name='')
    if chat:
        return 'chat',chat
    if not reader.commands.empty():
        return 'command',None
    if s['dispatch']:
        cid=arepo_followups.next_followup(db,reader,now)
        if cid:
            return 'followup',dict(conversation_id=cid,customer_name='')
    return None,None


def visit(reader,driver,callback,kind,data):
    import arepo_evidence as evidence
    if kind=='command':
        reader.process_commands(driver,one=True)
        return
    original=driver.current_window_handle
    driver.switch_to.new_window('tab')
    try:
        if kind=='comments':
            driver.get(evidence.INBOX)
            guard(driver)
            WebDriverWait(driver,12).until(lambda d: guard(d) or d.find_elements('css selector','a[href*="comment_id"]'))
            items=evidence.visible_comments(driver,set())
            evidence.save_comments(items)
            import meta_intake
            with jobs.transaction() as db:
                meta_intake.comments(db,{item[0] for item in items})
                from arepo_followups import reconcile_public_status
                for cid,parent,_,_,own in items:
                    if own and parent:
                        reconcile_public_status(db,parent)
                    event=f'{PAGE_ID}:fb-{cid}:{cid}'
                    db.execute("""INSERT OR IGNORE INTO meta_processed
                        VALUES(?,'facebook',?,?,?,?,?,(SELECT request FROM events WHERE event=? AND origin='messenger'),'observed')""",
                        (PAGE_ID,parent or cid,cid,'assistant' if own else 'user',time.time(),time.time(),event))
        elif kind=='delivery':
            import arepo_dispatch
            arepo_dispatch.execute(reader,driver,data,callback)
        else:
            import arepo_followups
            cid=data['conversation_id']
            if cid in reader.excluded_ids:
                return
            if kind=='followup':
                if cid.startswith('fb-'):
                    arepo_followups.on_comment(reader,driver,cid)
                    return
                with jobs.transaction(read=True) as db:
                    if not arepo_followups.can_visit(db,reader,cid):
                        return
            snap=reader.read_conversation(driver,DEFAULT_URL.replace('100017556138096',cid))
            guard(driver)
            if (not snap or snap.get('page_id')!=PAGE_ID or snap.get('thread_id')!=cid or not snap['name']
                    or (data['customer_name'] and snap['name']!=data['customer_name'])):
                raise ValueError('Identidad sin comprobar')
            callback(dict(snap,incremental=True,recent_inbox=True))
            reader.state.update(last_recent_read_at=time.time(),imported=reader.state['imported']+1)
            arepo_followups.on_chat(reader,driver,snap,callback)
    finally:
        try:
            guard(driver)
        finally:
            driver.close()
            driver.switch_to.window(original)


def check_session(reader,driver,owner):
    """Read exactly the selected thread. Report counts only and stop."""
    from scrappers.meta_inbox import parse_conversation, REGION
    cid,token,started=reader.check_once
    with jobs.transaction() as db:
        s=queue.state(db)
        if (not queue.active(db,owner) or s['turn']!=token or s['last_kind']!='check'
                or s['dispatch'] or cid in reader.excluded_ids or reader.stop_event.is_set()):
            queue.halt(db,'stopped','Prueba cancelada.',owner)
            return
        # Edge startup can be slow. Charge the interval from the actual opening.
        db.execute('UPDATE meta_reader SET next_allowed_read_at=next_allowed_read_at+? WHERE owner=?',
                   (max(0,time.time()-started),owner))
    driver.get(DEFAULT_URL.replace('100017556138096',cid))

    def read(d):
        guard(d)
        if reader.stop_event.is_set():
            raise RuntimeError('Prueba detenida.')
        if not d.find_elements('css selector',REGION):
            return False
        if check_target(d.current_url)!=cid:
            raise ValueError('Meta abrió otra conversación.')
        try:
            return parse_conversation(d.page_source,d.current_url)
        except ValueError:
            return False

    snap=WebDriverWait(driver,40).until(read)
    guard(driver)
    messages=snap.get('messages',[])
    ids=[m.get('id') for m in messages]
    if (not snap.get('name') or snap.get('thread_id')!=cid or snap.get('page_id')!=PAGE_ID
            or not ids or not all(re.fullmatch(r'mid\.\S+',m or '') for m in ids)
            or len(set(ids))!=len(ids)):
        raise ValueError('Identidad o comprobantes incompletos.')
    incoming=sum(m['role']=='user' for m in messages)
    with jobs.transaction() as db:
        if queue.active(db,owner) and queue.state(db)['turn']==token and not reader.stop_event.is_set():
            queue.finish(db,owner,token,time.time())
            queue.halt(db,'stopped',f'Lectura comprobada. Mensajes visibles {len(ids)} · Entrantes {incoming}. '
                       'No se guardaron mensajes ni se enviaron respuestas.',owner)


def session(reader,driver,callback):
    owner=reader.owner
    with jobs.transaction(read=True) as db:
        if not queue.active(db,owner):
            reader.check_once=None
            return
    if getattr(reader,'check_once',None):
        try:
            return check_session(reader,driver,owner)
        finally:
            reader.check_once=None
    # A bounded local run must never fall through to the general dispatcher.
    if getattr(reader,'pilot_once',None) is not None:
        return reader.pilot_once(reader,driver)
    first=True
    while not reader.stop_event.is_set():
        reader.wake_event.clear()
        now=time.time()
        with jobs.transaction() as db:
            if not queue.active(db,owner,now):
                return
            db.execute("UPDATE meta_reader SET lease=? WHERE owner=?",(now+180,owner))
            s=queue.state(db)
        if not first:
            guard(driver)
        delay=s['next_allowed_read_at']-now
        if delay>0:
            reader.wake_event.wait(min(delay,15))
            continue
        if first:
            # A restart or a one-chat check must not bypass the current cooldown.
            driver.get(INBOX_URL)
            guard(driver)
            WebDriverWait(driver,25).until(lambda d: guard(d) or d.find_elements('css selector',THREAD_TITLE))
        full=first or s['scan_due']<=now
        discover(reader,driver,full)
        first=False
        with jobs.transaction() as db:
            now=time.time()
            kind,data=task(db,s,reader,now)
            token=queue.begin(db,owner,kind,now) if kind else None
            if kind=='comments' and token:
                db.execute('UPDATE meta_reader SET comments_due=? WHERE page_id=?',(now+max(reader.poll_seconds,600),PAGE_ID))
            if not kind:
                db.execute("""UPDATE meta_reader SET cycle_id=cycle_id+(cycle_count>0),batch_count=0,
                    cycle_count=0,next_allowed_read_at=? WHERE owner=?""",
                    (now+max(s['rest_minutes']*60,180),owner))
        if not token:
            reader.wake_event.wait(10)
            continue
        ok=False
        reader.state.update(status='reading')
        try:
            if not reader.stop_event.is_set():
                visit(reader,driver,callback,kind,data)
                ok=True
        except Restricted:
            raise
        except Exception as exc:
            if restriction(str(exc)):
                raise Restricted('Acceso limitado por Meta.') from exc
            reader.state['error']='Lectura pendiente de revisión ('+type(exc).__name__+').'
        finally:
            with jobs.transaction() as db:
                queue.finish(db,owner,token,time.time(),data if kind=='chat' else None,ok)
            reader.state.update(status='watching')


def failed(reader,exc):
    reader.check_once=None
    restricted=isinstance(exc,Restricted) or restriction(str(exc))
    status='restricted' if restricted else 'error'
    reason=('Acceso limitado por Meta. Requiere autorización para reanudar.' if restricted
            else 'Se detuvo la sesión. Comprueba el acceso y vuelve a autorizar. '+type(exc).__name__)
    with jobs.transaction() as db:
        queue.halt(db,status,reason,reader.owner)
    reader.state.update(status=status,error=reason,session_lost=False)
