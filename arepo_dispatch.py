"""The Meta reader is the sole transport. Durable jobs and per-step write-ahead fences."""
import json
import os
import re
import time
import uuid
from fastapi import HTTPException
from pydantic import BaseModel, StrictBool, StrictInt
import arepo_requests as jobs
import arepo_evidence as evidence
import arepo_reconciliation as reconciliation
import arepo_flow as flow
import meta_incremental as queue
from arepo_safety import held
from scrappers.meta_inbox import DEFAULT_URL, PAGE_ID

LIMIT = 1500
MISSING_ROUTE = 'Falta el enlace verificado del comentario.'
REFERENCE_PREVIEW_TIMEOUT = 'Foto 1 (antes del envío). Meta no confirmó el paso dentro del plazo.'


_NO_PUBLIC_ATTEMPT = """NOT EXISTS(SELECT 1 FROM meta_attempts a WHERE a.conversation=delivery_tasks.conversation)
        AND NOT EXISTS(SELECT 1 FROM public_claims p WHERE p.cid=substr(delivery_tasks.conversation,4))
        AND NOT EXISTS(SELECT 1 FROM delivery_fence f WHERE f.conversation=delivery_tasks.conversation)
        AND NOT EXISTS(SELECT 1 FROM delivery_links d WHERE d.request=delivery_tasks.request)
        AND EXISTS(SELECT 1 FROM delivery_ready r WHERE r.id=delivery_tasks.request
                   AND r.conversation=delivery_tasks.conversation AND r.proof IS NULL)"""


def _route_recovery(db):
    # Finding a link only makes the task eligible for a fresh, guarded thread read.
    # It never verifies the recipient, clears a reservation or authorizes a post.
    wake = f"""UPDATE delivery_tasks SET state='queued',due=0,reason='',updated=unixepoch()
        WHERE state='waiting_route' AND {_NO_PUBLIC_ATTEMPT}"""
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS wake_comment_delivery AFTER INSERT ON comment_routes
        WHEN length(trim(NEW.url))>0 BEGIN
          {wake} AND conversation='fb-'||NEW.cid;
        END""")
    # Recover only this specific pre-submit failure from older installations.
    db.execute(f"""UPDATE delivery_tasks SET state='waiting_route',due=NULL
        WHERE state='review' AND reason=? AND conversation LIKE 'fb-%' AND {_NO_PUBLIC_ATTEMPT}""",(MISSING_ROUTE,))
    db.execute(wake+""" AND EXISTS(SELECT 1 FROM comment_routes c
        WHERE c.cid=substr(delivery_tasks.conversation,4) AND length(trim(c.url))>0)""")


def setup(db):
    flow.setup(db)
    db.execute("""CREATE TABLE IF NOT EXISTS delivery_tasks(
        request TEXT PRIMARY KEY, conversation TEXT, state TEXT, due REAL, attempts INTEGER DEFAULT 0,
        reason TEXT DEFAULT '', created REAL, updated REAL, avoided INTEGER DEFAULT 0, conflicts INTEGER DEFAULT 0)""")
    db.execute("CREATE INDEX IF NOT EXISTS due_delivery ON delivery_tasks(state,due)")
    db.execute("""CREATE TABLE IF NOT EXISTS delivery_exceptions(
        request TEXT PRIMARY KEY, book_id TEXT, price INTEGER, authorized REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS meta_attempts(
        conversation TEXT PRIMARY KEY, token TEXT UNIQUE, members TEXT, stage TEXT,
        position INTEGER, expected TEXT, started REAL, before_id TEXT)""")
    if 'before_id' not in {item[1] for item in db.execute('PRAGMA table_info(meta_attempts)')}:
        db.execute('ALTER TABLE meta_attempts ADD COLUMN before_id TEXT')
    db.execute("""CREATE TABLE IF NOT EXISTS meta_attempt_proofs(
        token TEXT PRIMARY KEY, stage TEXT, message TEXT, confirmed REAL, members TEXT)""")
    for action in ('INSERT','UPDATE'):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS ready_delivery_{action} AFTER {action} ON customer_requests
            WHEN NEW.origin='messenger' AND NEW.state IN ('published','notified') AND NEW.public_url IS NOT NULL
            BEGIN
            INSERT INTO delivery_tasks(request,conversation,state,due,created,updated)
            VALUES(NEW.id,NEW.conversation,'queued',0,NEW.published,unixepoch())
            ON CONFLICT(request) DO UPDATE SET conversation=excluded.conversation, state='queued',
            due=0, attempts=0, reason='',updated=unixepoch()
            WHERE delivery_tasks.state='cancelled' OR delivery_tasks.conversation!=excluded.conversation;
            END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS close_delivery AFTER UPDATE OF state ON customer_requests
        WHEN NEW.state NOT IN ('published','notified') BEGIN
        UPDATE delivery_tasks SET state=CASE WHEN NEW.state IN ('sent','merged') THEN 'sent' ELSE 'cancelled' END,
        due=NULL,updated=unixepoch(),reason='',avoided=avoided+(NEW.state IN ('sent','merged') AND state!='active')
        WHERE request=NEW.id AND state!='sent';
        END""")
    db.execute("""INSERT OR IGNORE INTO delivery_tasks(request,conversation,state,due,created,updated)
        SELECT id,conversation,'queued',0,published,unixepoch() FROM delivery_ready""")
    _route_recovery(db)
    db.execute("""UPDATE delivery_tasks SET state='retry',due=0,reason='Conciliar al reanudar'
        WHERE state='active' AND NOT EXISTS(SELECT 1 FROM meta_reader WHERE lease>unixepoch() AND owner IS NOT NULL)""")


def installed(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_tasks'").fetchone())


def price_guard(db,row):
    try:
        price=json.loads(row['result'])['price']
    except (TypeError,KeyError,ValueError) as exc:
        raise HTTPException(409,'Precio no verificado.') from exc
    if type(price)!=int or price<=0:
        raise HTTPException(409,'Precio no verificado.')
    if price>LIMIT and (not installed(db) or not db.execute("""SELECT 1 FROM delivery_exceptions
        WHERE request=? AND book_id=? AND price=?""",(row['id'],row['book_id'],price)).fetchone()):
        raise HTTPException(409,'El ejemplar supera $1,500. Requiere autorización específica.')


def enabled(db):
    s=queue.state(db)
    flags=jobs.stages.transport() if jobs.stages.transport else {}
    return bool(s['dispatch'] and queue.active(db,s['owner']) and jobs.stages.authorized(flags)
        and jobs.stages.settings(db)['quote'] and flags.get('dot_session',s['owner'])==s['owner'])


def validate(db,row,reader):
    if (not enabled(db) or not queue.active(db,reader.owner) or reader.stop_event.is_set()
        or row['conversation'] in reader.excluded_ids or row['state'] not in ('published','notified')
        or not row['book_id'] or row['public_url']!=evidence.STORE+row['book_id']+'/'
        or not row['customer'] or not row['title'] or row['proof']
        or 'no enviar' in jobs.normalized(json.loads(row['details']).get('preferences',''))
        or db.execute('SELECT 1 FROM delivery_links WHERE request=?',(row['id'],)).fetchone()):
        raise HTTPException(409,'Se requiere comprobar permisos, ficha y destinatario.')
    if held(db,row['id'],row['conversation']):
        raise HTTPException(409,'Revisión obligatoria de la solicitud o de un envío anterior.')
    jobs.stages.check_transport(row['conversation'])
    flow.ensure_open(db,row['id'])
    jobs.offers.available(db,row)


def triage_pending(db, now, *, apply=False):
    """Classify the durable backlog locally. Never grants permission to send.

    apply=True must run in the same write transaction as scheduling. Do not
    resurrect a hold, renew a retry, or replace a previous attempt/receipt.
    """
    counts=dict(total=0, eligible=0, review=0, waiting_route=0, reconcile=0, deferred=0)
    flags=jobs.stages.transport() if jobs.stages.transport else {}
    excluded=set(flags.get('excluded_thread_ids',[]))
    rows=db.execute("""SELECT r.*, t.conversation AS destination, t.state AS task_state, t.due,
        EXISTS(SELECT 1 FROM meta_attempts a WHERE a.conversation=t.conversation)
        OR EXISTS(SELECT 1 FROM delivery_fence f WHERE f.conversation=t.conversation)
        OR EXISTS(SELECT 1 FROM public_claims p WHERE p.request=t.request
                  OR t.conversation='fb-'||p.cid)
        OR EXISTS(SELECT 1 FROM photo_receipts ph WHERE ph.request=t.request) AS delivery_started,
        EXISTS(SELECT 1 FROM delivery_links d WHERE d.request=t.request) AS linked,
        EXISTS(SELECT 1 FROM comment_routes c WHERE c.cid=substr(t.conversation,4)
               AND length(trim(c.url))>0) AS has_route
        FROM delivery_tasks t JOIN delivery_ready r ON t.request=r.id""").fetchall()
    for row in rows:
        counts['total']+=1
        state=row['task_state']
        if state not in ('queued','retry'):
            counts[{'active':'reconcile','uncertain':'reconcile','review':'review',
                    'waiting_route':'waiting_route'}.get(state,'deferred')]+=1
            continue
        if row['due'] is None or row['due']>now:
            counts['deferred']+=1
            continue
        if row['delivery_started']:
            counts['reconcile']+=1
            continue
        outcome='review'
        try:
            if (held(db,row['id'],row['conversation']) or row['conversation'] in excluded
                    or 'no enviar' in jobs.normalized(json.loads(row['details']).get('preferences',''))):
                raise HTTPException(409,'Revisión obligatoria de la solicitud o de un envío anterior.')
            if row['proof'] or row['linked']:
                raise HTTPException(409,'Existe un comprobante previo. Conciliar sin reenviar.')
            if (not row['conversation'] or row['conversation']!=row['destination']
                    or not row['book_id'] or row['public_url']!=evidence.STORE+row['book_id']+'/'):
                raise HTTPException(409,'Comprueba la conversación y la ficha publicada.')
            flow.ensure_open(db,row['id'])
            # result is a supplier offer. The publication payload carries
            # availability and price_includes_shipping; validate both together.
            jobs.offers.available(db,row)
        except HTTPException as exc:
            if exc.status_code!=409:
                raise
            reason=str(exc.detail)
        except (ValueError,KeyError,TypeError,AttributeError,ArithmeticError):
            reason='Datos incompletos en la oferta. Revisa la ficha antes de enviar.'
        else:
            if row['conversation'].startswith('fb-') and not row['has_route']:
                outcome,reason='waiting_route',MISSING_ROUTE
            else:
                counts['eligible']+=1
                continue
        counts[outcome]+=1
        if apply:
            db.execute("""UPDATE delivery_tasks SET state=?,due=NULL,reason=?,updated=?
                          WHERE request=? AND state=? AND due<=?""",
                       (outcome,reason[:220],now,row['id'],state,now))
    return counts


def hold_unapproved(db,now):
    triage_pending(db,now,apply=True)


_WAIT_FOR_LINK = f"""delivery_tasks.state IN ('queued','retry') AND delivery_tasks.conversation LIKE 'fb-%'
    AND NOT EXISTS(SELECT 1 FROM comment_routes c WHERE c.cid=substr(delivery_tasks.conversation,4))
    AND {_NO_PUBLIC_ATTEMPT}"""


def park_missing_routes(db,now):
    # Park these entirely in SQLite, before consuming a 3–5 minute browser turn.
    db.execute(f"""UPDATE delivery_tasks SET state='waiting_route',due=NULL,reason=?,updated=?
        WHERE due<=? AND {_WAIT_FOR_LINK}""",(MISSING_ROUTE,now,now))


def next_delivery(db,reader,now):
    if not enabled(db):
        return None
    # Fairly revisit technical failures, never advance past a submit without evidence.
    target=db.execute(f"""SELECT conversation FROM delivery_tasks
        WHERE state IN ('queued','retry','uncertain','active') AND due<=?
        AND EXISTS(SELECT 1 FROM delivery_ready r WHERE r.id=delivery_tasks.request
            AND r.conversation=delivery_tasks.conversation)
        AND NOT ({_WAIT_FOR_LINK})
        AND NOT EXISTS(SELECT 1 FROM delivery_fence f WHERE f.conversation=delivery_tasks.conversation
            AND f.started IS NULL AND f.expires>?)
        ORDER BY CASE WHEN state IN ('uncertain','active') OR EXISTS(
            SELECT 1 FROM meta_attempts a WHERE a.conversation=delivery_tasks.conversation)
            THEN 0 ELSE 1 END,
                 CASE WHEN state='queued' THEN created ELSE due END,
                 attempts,request LIMIT 1""",(now,now)).fetchone()
    if target:
        return target[0]


def take(db,chat,reader):
    if not enabled(db) or not queue.active(db,reader.owner):
        return []
    ids=[r[0] for r in db.execute("""SELECT t.request FROM delivery_tasks t JOIN delivery_ready r
        ON r.id=t.request AND r.conversation=t.conversation
        WHERE t.conversation=? AND t.state IN ('queued','active','retry','uncertain')
        AND t.due<=? ORDER BY r.received,r.id""",(chat,time.time()))]
    db.executemany("""UPDATE delivery_tasks SET state='active',updated=?,due=?,attempts=attempts+1
        WHERE request=?""",[(time.time(),time.time()+600,k) for k in ids])
    return ids


def postpone(db,keys,reason,technical=False,uncertain=False):
    now=time.time()
    for key in keys:
        t=db.execute('SELECT attempts,state FROM delivery_tasks WHERE request=?',(key,)).fetchone()
        if not t or t['state']!='active':
            continue
        retry=(technical or uncertain) and t['attempts']<6
        due=now+min(3600,180*2**min(t['attempts']-1,5)) if retry else None
        state=('uncertain' if uncertain else 'retry') if retry else 'review'
        db.execute("""UPDATE delivery_tasks SET state=?,reason=?,due=?,updated=?,conflicts=conflicts+?,
            avoided=avoided+? WHERE request=?""",(state,reason[:220],due,now,int(not technical),int(uncertain),key))


def rows_for(db,keys):
    return [jobs.get(db,k) for k in keys if db.execute('SELECT 1 FROM delivery_ready WHERE id=?',(k,)).fetchone()]


def group_text(db,rows):
    return '\n\n'.join(jobs.quote_text(json.loads(r['result']),r['public_url']) for r in rows)+jobs.arepo_terms.pending(db,rows[0],rows)


def verify_profile(profiles,snap):
    chat=snap['thread_id']
    if not chat.isdigit() or snap.get('page_id')!=PAGE_ID or not snap.get('name'):
        raise HTTPException(409,'Identidad del chat pendiente.')
    profile=profiles['clients'].get(f'meta:{PAGE_ID}:{chat}',{})
    meta=profile.get('meta',{})
    if (meta.get('thread_id')!=chat or meta.get('page_id')!=PAGE_ID or meta.get('name')!=snap['name']
        or profile.get('automation_closed') or meta.get('status') in ('closed','paid','delivery_unknown','unknown','sending','uncertain')
        or any(x.get('status') in ('sending','unknown','delivery_unknown') for x in profile.get('outbound',{}).values())
        or profile.get('lifecycle',{}).get('stage') in ('Pago confirmado en el chat','Pago reportado por verificar','Envío reportado')):
        raise HTTPException(409,'Estado privado, identidad o pago por revisar.')
    return meta


def private_plan(db,rows,profiles,snap,omitted=()):
    """A single ordered album per thread. Ignore only proven photos and exact benign clarifications."""
    chat=snap['thread_id']
    meta=verify_profile(profiles,snap)
    messages=snap['messages']
    mids=[m['id'] for m in messages]
    if len(set(mids))!=len(mids) or not all(re.fullmatch(r'mid\.\S+',m or '') for m in mids):
        raise HTTPException(409,'Historial de mensajes incompleto.')
    anchors=set()
    receipts=[]
    missing=[]
    for r in rows:
        if r['conversation']!=chat or r['customer']!=snap['name']:
            raise HTTPException(409,'Identidad del destinatario diferente.')
        info=json.loads(r['details'])
        parts=info['event'].split(':',2)
        if len(parts)!=3 or parts[:2]!=[PAGE_ID,chat]:
            raise HTTPException(409,'El mensaje original no corresponde a este chat.')
        if jobs.is_comment(r):
            jobs.check_comment(db,r)
            if not info.get('messenger_mid') or parts[2] not in meta.get('comment_ids',[]):
                raise HTTPException(409,'Verificar vínculo del comentario.')
        anchor=info.get('messenger_mid') or parts[2]
        if anchor not in mids or messages[mids.index(anchor)]['role']!='user':
            raise HTTPException(409,'No se ve el mensaje original verificado.')
        anchors.add(anchor)
        book=json.loads(r['result'])
        album=jobs.arepo_album.album(book)
        prior=db.execute('SELECT * FROM photo_receipts WHERE request=? ORDER BY position',(r['id'],)).fetchall()
        if len(prior)>len(album):
            raise HTTPException(409,'El álbum cambió.')
        for i,p in enumerate(prior):
            if p['position']!=i or p['conversation']!=chat:
                raise HTTPException(409,'Revisar posiciones de fotos.')
            receipts.append(p['message'])
        # Keep checking the complete history even if a sibling's terms just
        # expired. Its confirmed photos are evidence, never a reason to resend.
        if r['id'] not in omitted:
            # A fresh, independently checked turn can use the verified gallery
            # instead of decorative images. Never skip evidence of an actual
            # copy, a partially sent album, or any ambiguous submit.
            if (len(rows)==1 and album and not prior and not book.get('actual_photo')
                    and not any(p['actual_photo'] for p in album)
                    and db.execute("""SELECT 1 FROM delivery_tasks t
                        WHERE t.request=? AND t.conversation=? AND t.state='active'
                          AND t.attempts>1 AND t.reason=?
                          AND NOT EXISTS(SELECT 1 FROM meta_attempts a WHERE a.conversation=t.conversation)
                          AND NOT EXISTS(SELECT 1 FROM delivery_fence f WHERE f.conversation=t.conversation)
                          AND NOT EXISTS(SELECT 1 FROM meta_attempt_proofs p,json_each(p.members) m
                                         WHERE m.value=t.request)""",
                                   (r['id'],chat,REFERENCE_PREVIEW_TIMEOUT)).fetchone()):
                continue
            for i in range(len(prior),len(album)):
                missing.append((r['id'],i,album[i]['image_url']))
    start=min(mids.index(mid) for mid in anchors)
    siblings=set()
    for r in rows:
        event=json.loads(r['details'])['event']
        siblings.update(x[0] for x in db.execute("""SELECT coalesce(proof,d.message) FROM customer_requests r
            LEFT JOIN delivery_links d ON d.request=r.id WHERE r.conversation=? AND r.state='sent'
            AND json_extract(r.details,'$.event')=? UNION SELECT p.message FROM photo_receipts p
            JOIN customer_requests r ON p.request=r.id WHERE r.conversation=? AND r.state='sent'
            AND json_extract(r.details,'$.event')=?""",(chat,event,chat,event)))
    seen=[]
    for m in messages[start:]:
        if m['role']=='user':
            text=jobs.normalized(m.get('content','')).strip(' .!¡¿?')
            if m['id'] in anchors:
                if jobs.stages.classify({'meta':{'messages':[m]}})!='intake':
                    raise HTTPException(409,'La conversación cambió de intención.')
                continue
            if not m.get('image_attachment') and (jobs.arepo_album.clarification(text)
                    or text in ('hola','buenas tardes','buenos dias','buenas noches','ya lo encontraron')):
                continue
            raise HTTPException(409,'El cliente respondió. Revisa el nuevo contexto.')
        if m['id'] in siblings:
            continue
        if m.get('image_attachment') and m['role'] in ('assistant','attachment'):
            seen.append(m['id'])
        elif not jobs.acknowledgement(rows[0],m):
            raise HTTPException(409,'Hay mensajes sin conciliar. Verifica la conversación.')
    if seen!=receipts:
        raise HTTPException(409,'Revisar el orden y el origen de las fotos.')
    if missing:
        return ('photo',*missing[0])
    ready=[r for r in rows if r['id'] not in omitted]
    return ('quote',ready[0]['id'],-1,group_text(db,ready))


def attempt(db,rows,stage,pos,expected,before_id=None):
    token=uuid.uuid4().hex
    if not db.execute('INSERT OR IGNORE INTO meta_attempts VALUES(?,?,?,?,?,?,?,?)',
            (rows[0]['conversation'],token,json.dumps([r['id'] for r in rows]),stage,pos,expected,time.time(),before_id)).rowcount:
        raise HTTPException(409,'Comprobante pendiente. No repetir.')
    return token


def close_attempt(db,token,mid):
    rec=db.execute('SELECT * FROM meta_attempts WHERE token=?',(token,)).fetchone()
    if not rec:
        raise HTTPException(409,'Cambió el intento de entrega.')
    db.execute("INSERT INTO meta_attempt_proofs VALUES(?,?,?,?,?)",(token,rec['stage'],mid,time.time(),rec['members']))
    db.execute('DELETE FROM meta_attempts WHERE token=?',(token,))


def reconcile_attempt(db,chat,messages):
    a=db.execute('SELECT * FROM meta_attempts WHERE conversation=?',(chat,)).fetchone()
    if not a:
        return
    keys=json.loads(a['members'])
    ids=[m.get('id') for m in messages]
    after=ids.index(a['before_id'])+1 if a['before_id'] in ids else None
    if a['stage']=='photo' and len(keys)==1:
        # A missing photo acknowledgement cannot be inferred from an arbitrary attachment.
        row=jobs.get(db,keys[0])
        receipt=db.execute("""SELECT message FROM photo_receipts
            WHERE request=? AND conversation=? AND position=?""",(keys[0],chat,a['position'])).fetchone()
        album=jobs.arepo_album.album(json.loads(row['result']))
        if (receipt and row['conversation']==chat and 0<=a['position']<len(album)
                and album[a['position']]['image_url']==a['expected']
                and re.fullmatch(r'mid\.\S+',receipt[0]) and ids.count(receipt[0])==1
                and after is not None and ids.index(receipt[0])>=after):
            photo=messages[ids.index(receipt[0])]
            if photo.get('role')=='assistant' and photo.get('image_attachment'):
                close_attempt(db,a['token'],receipt[0])
                return
    if a['stage']=='quote':
        hits=[m for m in (messages[after:] if after is not None else [])
              if m.get('role')=='assistant' and re.fullmatch(r'mid\.\S+',m.get('id',''))
              and (jobs.normalize_quote_text(m.get('content',''))==jobs.normalize_quote_text(a['expected'])
                   or len(keys)==1 and jobs.quote_matches(m.get('content',''),a['expected'],jobs.get(db,keys[0])))]
        if len(hits)==1:
            mid=hits[0]['id']
            if len(set(m['id'] for m in messages))!=len(messages):
                raise HTTPException(409,'Hay mensajes ambiguos.')
            for key in keys:
                r=jobs.get(db,key)
                if (r['conversation']!=chat or r['public_url'] not in a['expected'].split()
                    or r['public_url']!=evidence.STORE+r['book_id']+'/'
                    or r['state']=='sent' and r['proof']!=mid):
                    raise HTTPException(409,'La ficha cambió durante la entrega.')
                if r['state']=='sent':
                    continue
                if r['state'] not in ('published','notified'):
                    raise HTTPException(409,'Revisa el estado de la cotización.')
                evidence.link(db,r,mid,hits[0]['content'])
            close_attempt(db,a['token'],mid)
            return
    if a['stage']!='photo':
        records=[jobs.get(db,k) for k in keys]
        proofs=[r['proof'] for r in records if r['state']=='sent' and r['conversation']==chat]
        pattern=r'\d+' if a['stage']=='public' else r'mid\.\S+'
        if len(proofs)==len(keys) and len(set(proofs))==1 and re.fullmatch(pattern,proofs[0] or ''):
            close_attempt(db,a['token'],proofs[0])
            return
    raise HTTPException(409,'Intento sin comprobante real. Solo conciliación.')


def check_snapshot(db,old):
    current=jobs.get(db,old['id'])
    if (current['state'] not in ('published','notified') or current['proof'] or
            any(current[k]!=old[k] for k in ('details','result','public_url','book_id','conversation','customer','title'))):
        raise HTTPException(409,'Cambió la solicitud durante la entrega. Revisa el contexto.')
    return current


def refresh_ready(rows):
    """Isolate stock/terms failures. Identity and context conflicts still stop the turn."""
    ready=[]
    for row in rows:
        try:
            flow.refresh_catalog([row['id']],True)
        except HTTPException as exc:
            if exc.status_code not in (409,503):
                raise
            with jobs.transaction() as db:
                check_snapshot(db,row)
                postpone(db,[row['id']],str(exc.detail),technical=exc.status_code==503)
        else:
            ready.append(row)
    return ready


def private(reader,driver,keys,callback,chat):
    from arepo_transport import send_photo,send_text,TransportError,stable_snapshot
    from meta_turns import guard
    if not chat.isdigit():
        raise HTTPException(409,'Requiere contacto verificado.')
    snap=reader.read_conversation(driver,DEFAULT_URL.replace('100017556138096',chat))
    guard(driver)
    if not snap or snap['thread_id']!=chat or snap['page_id']!=PAGE_ID:
        raise HTTPException(409,'Verificar destinatario.')
    if driver is not None:
        snap=stable_snapshot(driver,reader,snap)
    previous=reader.profiles()
    original=previous['clients'].get(f'meta:{PAGE_ID}:{chat}',{}).get('meta',{})
    if original.get('name')!=snap.get('name') or original.get('thread_id')!=chat or original.get('page_id')!=PAGE_ID:
        raise HTTPException(409,'Verifica la identidad antes de actualizar el historial.')
    callback(dict(snap,incremental=True,recent_inbox=True))
    profiles=reader.profiles()
    with jobs.transaction() as db:
        reconcile_attempt(db,chat,snap['messages'])
        rows=[]
        for r in rows_for(db,keys):
            if reconciliation.check_request(db,r,profiles):
                continue
            try:
                validate(db,r,reader)
            except HTTPException as ex:
                postpone(db,[r['id']],str(ex.detail))
                continue
            rows.append(r)
        if not rows:
            return
        verify_profile(previous,snap)
        if db.execute('SELECT 1 FROM delivery_fence WHERE conversation=? AND (started IS NOT NULL OR expires>?)',
                      (chat,time.time())).fetchone():
            raise HTTPException(409,'Reserva anterior. Verifica el comprobante.')
        private_plan(db,rows,profiles,snap)
    omitted=set()
    while len(omitted)<len(rows):
        with jobs.transaction(read=True) as db:
            if reader.stop_event.is_set() or not enabled(db):
                raise HTTPException(503,'Entrega en pausa. Se conserva el último paso confirmado.')
            stage,key,pos,payload=private_plan(db,rows,profiles,snap,omitted)
        targets=[r for r in rows if r['id'] not in omitted and (stage=='quote' or r['id']==key)]
        checked=refresh_ready(targets)
        if len(checked)!=len(targets):
            omitted.update(r['id'] for r in targets if r not in checked)
            if not checked:
                continue
            with jobs.transaction(read=True) as db:
                stage,key,pos,payload=private_plan(db,rows,profiles,snap,omitted)
        tokens=[]
        def permit():
            if tokens:
                return False
            current=reader.profiles()
            with jobs.transaction() as db:
                if private_plan(db,rows,current,snap,omitted)!=(stage,key,pos,payload):
                    return False
                for old in rows:
                    new=check_snapshot(db,old)
                    if old['id'] not in omitted:
                        validate(db,new,reader)
                r=jobs.get(db,key)
                from arepo_delivery import reserve
                plan=dict(step=stage,position=pos)
                lease=reserve(db,r,plan)
                reserve(db,r,plan,lease['token'])
                tokens.append(attempt(db,checked,stage,pos,payload,snap['messages'][-1]['id']))
            return True
        try:
            sent=(send_photo if stage=='photo' else send_text)(driver,reader,snap,payload,permit)
        except TransportError as exc:
            step=f'Foto {pos+1}' if stage=='photo' else 'Texto'
            phase='conciliar antes de repetir' if tokens else 'antes del envío'
            raise TransportError(f'{step} ({phase}). {exc}') from exc
        if (not tokens or sent['thread_id']!=chat or sent['page_id']!=PAGE_ID or sent['name']!=snap['name']):
            raise HTTPException(409,'Comprobante sin destinatario confirmado.')
        with jobs.transaction() as db:
            if stage=='photo':
                old={m['id'] for m in snap['messages']}
                added=[m for m in sent['messages'] if m['id'] not in old]
                if (len(added)!=1 or added[0]['role']!='assistant' or not added[0].get('image_attachment')
                    or not re.fullmatch(r'mid\.\S+',added[0]['id'])):
                    raise HTTPException(409,'Revisar comprobante de fotografía.')
                db.execute('INSERT INTO photo_receipts VALUES(?,?,?,?,?)',(key,pos,chat,added[0]['id'],time.time()))
                close_attempt(db,tokens[0],added[0]['id'])
            else:
                reconcile_attempt(db,chat,sent['messages'])
        snap=sent
        callback(dict(snap,incremental=True,recent_inbox=True))
        if stage=='quote':
            return


def public(reader,driver,keys,chat):
    import arepo_transport
    from meta_turns import guard
    cid=chat[3:]
    # Check and park in one write transaction so an arriving route cannot miss the wake-up.
    with jobs.transaction() as db:
        route=db.execute('SELECT url FROM comment_routes WHERE cid=?',(cid,)).fetchone()
        if not route:
            if db.execute("""SELECT 1 FROM meta_attempts WHERE conversation=?
                    UNION ALL SELECT 1 FROM public_claims WHERE cid=?
                    UNION ALL SELECT 1 FROM delivery_fence WHERE conversation=?""",(chat,cid,chat)).fetchone():
                raise HTTPException(409,'Reserva anterior sin enlace. Verifica el comprobante.')
            db.executemany("""UPDATE delivery_tasks SET state='waiting_route',due=NULL,reason=?,
                updated=unixepoch(),attempts=max(attempts-1,0)
                WHERE request=? AND conversation=? AND state='active'""",[(MISSING_ROUTE,k,chat) for k in keys])
            return
    evidence.read_direct(driver,route[0],cid)
    guard(driver)
    profiles=reader.profiles()
    with jobs.transaction() as db:
        db.execute("UPDATE comment_routes SET checked=? WHERE cid=? AND url=?",(time.time(),cid,route[0]))
        from arepo_followups import reconcile_public_status
        reconcile_public_status(db,cid)
        if db.execute('SELECT 1 FROM delivery_fence WHERE conversation=? AND (started IS NOT NULL OR expires>?)',
                      (chat,time.time())).fetchone():
            raise HTTPException(409,'Aviso de seguimiento pendiente de conciliación.')
        reconcile_attempt(db,chat,[])
        rows=[]
        for r in rows_for(db,keys):
            try:
                validate(db,r,reader)
            except HTTPException as exc:
                postpone(db,[r['id']],str(exc.detail))
                continue
            rows.append(r)
        if not rows:
            return
        key=rows[0]['id']
        eligible={r['id'] for r in rows}
        plan=evidence.public_step(db,key,profiles,False,eligible)
        if plan['step']=='done':
            return
        rows=rows_for(db,plan['requests'])
        for r in rows:
            validate(db,r,reader)
        if plan['requires_manual_approval']:
            raise HTTPException(409,'El comentario exige aprobación individual.')
    checked=refresh_ready(rows)
    if not checked:
        return
    if len(checked)!=len(rows):
        key=checked[0]['id']
        eligible={r['id'] for r in checked}
        with jobs.transaction() as db:
            for old in rows:
                check_snapshot(db,old)
            plan=evidence.public_step(db,key,profiles,False,eligible)
            if plan['step']=='done':
                return
            if plan['requires_manual_approval'] or set(plan['requests'])!=eligible:
                raise HTTPException(409,'El grupo de cotizaciones cambió. Verifica el comentario.')
        rows=checked
    tokens=[]
    def permit():
        if tokens:
            return False
        latest=reader.profiles()
        with jobs.transaction() as db:
            for r in rows:
                current=check_snapshot(db,r)
                validate(db,current,reader)
            action=evidence.public_step(db,key,latest,True,eligible)
            if (action['step']!='quote' or action['text']!=plan['text']
                or action['requests']!=plan['requests'] or action['requires_manual_approval']):
                raise HTTPException(409,'Se modificó el comentario o la cotización.')
            tokens.append(attempt(db,rows,'public',-1,plan['text']))
            for r in rows:
                evidence.track(db,r['id'],'reserved')
        return True
    items=arepo_transport.send_public(driver,reader,cid,rows[0]['customer'],plan['text'],permit)
    if not tokens:
        raise HTTPException(409,'No se pudo confirmar la reserva.')
    evidence.save_comments(items)
    with jobs.transaction() as db:
        reconcile_attempt(db,chat,[])


def execute(reader,driver,chat,callback):
    from meta_turns import Restricted,restriction
    with jobs.transaction() as db:
        ids=take(db,chat,reader)
    if not ids:
        return
    try:
        if chat in reader.excluded_ids:
            raise HTTPException(409,'Conversación excluida.')
        if chat.startswith('fb-'):
            public(reader,driver,ids,chat)
        else:
            private(reader,driver,ids,callback,chat)
        with jobs.transaction() as db:
            postpone(db,ids,'Pendiente de conciliación.',technical=True)
    except Exception as exc:
        code=reconciliation.reason_code(exc)
        transient=(not isinstance(exc,HTTPException) or exc.status_code==503 or
                   code in reconciliation.TECHNICAL|{'selector_missing','thread_incomplete'})
        from arepo_transport import TransportError
        reason=(str(exc) if isinstance(exc,TransportError)
                else exc.detail if isinstance(exc,HTTPException) and isinstance(exc.detail,str)
                else 'Error de transporte: '+type(exc).__name__)
        with jobs.transaction() as db:
            uncertain=bool(db.execute("""SELECT 1 FROM meta_attempts WHERE conversation=?
                UNION SELECT 1 FROM delivery_fence WHERE conversation=? AND started IS NOT NULL
                UNION SELECT 1 FROM public_claims WHERE cid=?""",(chat,chat,chat.removeprefix('fb-'))).fetchone())
            if not uncertain and (reader.stop_event.is_set() or not enabled(db)):
                db.executemany("""UPDATE delivery_tasks SET state='queued',due=0,
                    reason='Pausa antes de enviar',updated=?,attempts=max(attempts-1,0)
                    WHERE request=? AND state='active'""",[(time.time(),k) for k in ids])
            else:
                postpone(db,ids,reason,transient,uncertain)
        if isinstance(exc,Restricted) or restriction(str(exc)):
            raise Restricted('Acceso limitado por Meta.') from exc
        if not isinstance(exc,HTTPException):
            import logging
            logging.warning('AREPO: entrega en espera (%s)',reason[:220])


class ExceptionApproval(BaseModel):
    price: StrictInt
    book_id:str
    authorized:StrictBool


def approve(db,key,body):
    row=jobs.get(db,key)
    if (not body.authorized or body.price<=LIMIT or row['state'] not in ('published','notified')
            or row['book_id']!=body.book_id or json.loads(row['result'])['price']!=body.price):
        raise HTTPException(409,'Revisa el precio y el ejemplar antes de autorizar.')
    db.execute('INSERT OR REPLACE INTO delivery_exceptions VALUES(?,?,?,?)',(key,body.book_id,body.price,time.time()))
    db.execute("""UPDATE delivery_tasks SET state='queued',due=0,reason='',attempts=0 WHERE request=?
        AND state='review' AND reason LIKE 'El ejemplar supera%'""",(key,))
    return dict(authorized=True)
