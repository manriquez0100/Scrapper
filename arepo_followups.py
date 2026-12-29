"""One conservative search-status update; independent of quote and generic AI outboxes.

No external calls are made unless both seller switches and the local pilot allow it.
The conversation fence is shared with the quote sender, and any ambiguous external
action stays fenced until the exact outgoing MID is observed.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone

import arepo_requests as jobs
from arepo_match import words
from scrappers.meta_inbox import PAGE_ID, SendFailure, outgoing_after, validate_url

log = logging.getLogger(__name__)
STATUS_TEXT = ('Gracias por su paciencia. Estamos buscando el libro que nos solicitó y aún no '
               'tenemos una cotización confirmada. Le avisaremos cuando tengamos una opción verificada.')
STATUS_TEXT_MULTIPLE = ('Gracias por su paciencia. Estamos buscando los libros que nos solicitó y aún no '
                        'tenemos una cotización confirmada. Le avisaremos cuando tengamos opciones verificadas.')
DELAY = 15 * 60
MAX_AGE = 12 * 60 * 60  # status, not quote: do not start unsolicited stale conversations
PENDING = frozenset(('queued', 'running', 'partial', 'technical_error', 'no_match'))
BLOCKED = frozenset(('closed', 'paid', 'sent', 'sending', 'delivery_unknown', 'unknown',
                     'uncertain', 'reviewed', 'ready', 'error'))
MID = re.compile(r'mid\.\S+')


def setup(db):
    # Additive table; intentionally independent of quote schema version.
    db.execute("""CREATE TABLE IF NOT EXISTS search_followups (
        id TEXT PRIMARY KEY, conversation TEXT NOT NULL, anchor TEXT NOT NULL,
        request TEXT NOT NULL, text TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'draft',
        created REAL NOT NULL, expires REAL DEFAULT 0, token TEXT, attempts INTEGER DEFAULT 0,
        retry REAL DEFAULT 0, message TEXT, error TEXT DEFAULT '',
        UNIQUE(conversation,anchor))""")


def normalized(text):
    return ' '.join(words(text))


def forbidden(text):
    # An uncertain, changed, payment or purchase-intent context is never automated.
    return bool(re.search(
        r'\b(?:pago|pague|pagado|pagar|pagare|deposit\w*|transfer\w*|comprobante|recibo|'
        r'rechaz\w*|cancel\w*|deja\w*|ya no|ya (?:lo |la )?(?:compre|encontre|recibi)|'
        r'no (?:gracias|me interesa|lo quiero|la quiero|quiero|necesito|deseo)|'
        r'demasiado caro|precio de oro|otra edicion|otro libro|'
        r'lo quiero|la quiero|me lo llevo|me la llevo|quiero comprar|como compro|apartamelo|'
        r'mi pedido|mi guia|no mas mensajes|baja|stop|hasta luego)\b', normalized(text)))


def date(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=timezone.utc).timestamp() if parsed.tzinfo is None else parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0


def candidate(db, profile, clock=None):
    """A result means exactly one current inbound event has unfinished searches.

    Drafts may be visible even while the switch is off; delivery has a separate gate.
    Require a fresh, real MID and no response to that anchor. We leave ambiguous
    linked Facebook contacts and new follow-up questions for manual review.
    """
    clock = time.time() if clock is None else clock
    chat = profile.get('meta') or {}
    thread = str(chat.get('thread_id') or '')
    name = profile.get('name') or ''
    messages = chat.get('messages') or []
    if (not thread.isdigit() or str(chat.get('page_id') or '') != PAGE_ID
            or not name or normalized(name) != normalized(chat.get('name'))
            or profile.get('automation_closed') or chat.get('status') in BLOCKED
            or profile.get('lifecycle', {}).get('stage') in (
                'Pago confirmado en el chat', 'Pago reportado por verificar', 'Envío reportado')
            or profile.get('recommendations', {}).get('status') == 'OPTED_OUT'
            or chat.get('comment_ids') or not chat.get('needs_reply')
            or chat.get('progress', {}).get('review_required')
            or not messages or not chat.get('auto_send_eligible')
            or not 0 <= clock - date(chat.get('last_customer_observed_at')) <= MAX_AGE):
        return None
    try:
        if validate_url(chat['url']) != thread:
            return None
    except (KeyError, ValueError):
        return None
    last = messages[-1]
    anchor = last.get('id') or ''
    text = last.get('content') or ''
    if (last.get('role') != 'user' or not MID.fullmatch(anchor) or not text.strip()
            or chat.get('last_customer_message_id') != anchor or last.get('image_attachment')
            or sum(m.get('id') == anchor for m in messages) != 1):
        return None
    # Include the contiguous inbound block leading to this exact anchor.
    inbound = []
    for item in reversed(messages):
        if item.get('role') != 'user':
            break
        if item.get('image_attachment') or not item.get('content'):
            return None
        inbound.append(item['content'])
    if forbidden(' '.join(reversed(inbound))) or jobs.stages.classify(profile) != 'intake':
        return None
    if any(r.get('status') in ('sending', 'unknown', 'delivery_unknown')
           or (r.get('status') == 'sent' and (r.get('customer_message_id') == anchor
                                               or r.get('fingerprint') == chat.get('fingerprint')))
           for r in profile.get('outbound', {}).values()):
        return None

    event = f'{PAGE_ID}:{thread}:{anchor}'
    rows = list(db.execute("""SELECT r.*, q.state AS local_state FROM customer_requests r
        LEFT JOIN local_quotes q ON r.id=q.request
        WHERE r.conversation=? AND r.origin='messenger'
          AND json_extract(r.details,'$.event')=? AND r.state NOT IN ('merged','superseded')
        ORDER BY r.id""", (thread,event)))
    if not rows or any(
        row['state'] != 'searching' or not (row['title'] or '').strip()
        or not row['started'] or row['local_state'] not in PENDING
        or row['proof'] or row['public_url'] or row['result'] or row['book_id']
        or clock - row['received'] < DELAY or normalized(row['customer']) != normalized(name)
        or jobs.is_comment(dict(row))
        or 'no enviar' in normalized(json.loads(row['details']).get('preferences'))
        or 'no enviar' in normalized(row['error'])
        for row in rows):
        return None
    # Never interrupt a ready quote or unresolved delivery in either channel.
    if db.execute("""SELECT 1 FROM customer_requests WHERE conversation=?
        AND state IN ('pending_publication','published','notified')""",(thread,)).fetchone():
        return None
    if db.execute("""SELECT 1 FROM customer_requests WHERE conversation LIKE 'fb-%'
        AND customer=? COLLATE NOCASE AND state NOT IN ('cancelled','superseded')""",(name,)).fetchone():
        return None
    if db.execute("SELECT 1 FROM ad_comments WHERE own=0 AND author=? COLLATE NOCASE",(name,)).fetchone():
        return None
    if db.execute("""SELECT 1 FROM customer_requests r JOIN photo_receipts p ON r.id=p.request
        WHERE r.conversation=? AND r.state!='sent'""",(thread,)).fetchone():
        return None
    if db.execute("""SELECT 1 FROM customer_requests r JOIN delivery_links l ON r.id=l.request
        WHERE r.conversation=? AND json_extract(r.details,'$.event')=?""",(thread,event)).fetchone():
        return None
    return dict(id='status:'+hashlib.sha256(event.encode()).hexdigest(),
                conversation=thread, anchor=anchor, request=rows[0]['id'],
                received=min(row['received'] for row in rows), url=chat['url'], name=name,
                content=text, inbound=list(reversed(inbound)), text=STATUS_TEXT_MULTIPLE if len(rows)>1 else STATUS_TEXT)


def allowed(db, profile, settings):
    thread = str((profile.get('meta') or {}).get('thread_id') or '')
    flags = jobs.stages.settings(db)
    return (os.getenv('AREPO_PILOT') == '1' and settings.get('enabled') is True
            and settings.get('auto_send_enabled') is True
            and thread not in settings.get('excluded_thread_ids',[])
            and flags['intake'] and flags['quote']
            and not jobs.stages.route(db,profile)['manual'])


def put_draft(db, plan, clock):
    db.execute("""INSERT OR IGNORE INTO search_followups
        (id,conversation,anchor,request,text,created) VALUES(?,?,?,?,?,?)""",
        (plan['id'],plan['conversation'],plan['anchor'],plan['request'],plan['text'],clock))
    # If the list of pending titles changed before a reservation, update the draft.
    db.execute("UPDATE search_followups SET text=? WHERE id=? AND state='draft'",
               (plan['text'],plan['id']))


def claim(db, plan, clock):
    put_draft(db,plan,clock)
    row=db.execute("SELECT * FROM search_followups WHERE id=?",(plan['id'],)).fetchone()
    if (row['state'] not in ('draft','failed','reserved') or row['attempts'] >= 2
            or row['retry'] > clock or row['state']=='reserved' and row['expires']>clock
            or row['text']!=plan['text']):
        return None
    db.execute('DELETE FROM delivery_fence WHERE started IS NULL AND expires<=?',(clock,))
    token=uuid.uuid4().hex
    if not db.execute("INSERT OR IGNORE INTO delivery_fence VALUES(?,?,?,?,?,?,NULL)",
                      (plan['conversation'],plan['id'],token,'search_status',-1,clock+180)).rowcount:
        return None
    db.execute("""UPDATE search_followups SET state='reserved',token=?,expires=?,attempts=attempts+1,
        error='' WHERE id=?""",(token,clock+180,plan['id']))
    return token


def start(db, plan, token, clock):
    row=db.execute("SELECT * FROM search_followups WHERE id=?",(plan['id'],)).fetchone()
    if not row or row['state']!='reserved' or row['token']!=token or row['text']!=plan['text']:
        return False
    if not db.execute("""UPDATE delivery_fence SET started=? WHERE request=? AND token=?
        AND stage='search_status' AND started IS NULL AND expires>?""",
        (clock,plan['id'],token,clock)).rowcount:
        return False
    db.execute("UPDATE search_followups SET state='started' WHERE id=?",(plan['id'],))
    return True


def confirm(db, identifier, mid):
    if not MID.fullmatch(str(mid or '')):
        return False
    row=db.execute("SELECT * FROM search_followups WHERE id=?",(identifier,)).fetchone()
    if not row or row['state'] not in ('reserved','started','unknown'):
        return False
    if db.execute("SELECT 1 FROM search_followups WHERE message=? AND id!=?",(mid,identifier)).fetchone():
        return False
    if (db.execute("SELECT 1 FROM photo_receipts WHERE message=?",(mid,)).fetchone()
            or db.execute("SELECT 1 FROM delivery_links WHERE message=?",(mid,)).fetchone()
            or db.execute("SELECT 1 FROM customer_requests WHERE proof=?",(mid,)).fetchone()):
        return False
    db.execute("UPDATE search_followups SET state='sent',message=?,error='' WHERE id=?",(mid,identifier))
    db.execute("DELETE FROM delivery_fence WHERE request=? AND stage='search_status'",(identifier,))
    return True


def failure(db, identifier, token, uncertain, clock):
    row=db.execute("SELECT state FROM search_followups WHERE id=? AND token=?",(identifier,token)).fetchone()
    if not row or row['state'] not in ('reserved','started'):
        return
    # Even if a transport raises after submitting, the started fence remains.
    if uncertain or row['state']=='started':
        db.execute("UPDATE search_followups SET state='unknown',error='Verifica el MID en Meta; no repitas' WHERE id=?",
                   (identifier,))
        db.execute("UPDATE delivery_fence SET started=coalesce(started,?) WHERE request=? AND token=?",
                   (clock,identifier,token))
    else:
        db.execute("UPDATE search_followups SET state='failed',retry=?,error='No se pulsó enviar; revisar contexto' WHERE id=?",
                   (clock+600,identifier))
        db.execute("DELETE FROM delivery_fence WHERE request=? AND token=? AND started IS NULL",(identifier,token))


def reconcile(db, profile):
    """Exact persisted outgoing proof after the anchor can resolve an uncertain status."""
    chat=profile.get('meta') or {}
    thread=str(chat.get('thread_id') or '')
    if str(chat.get('page_id') or '') != PAGE_ID or not thread.isdigit():
        return
    messages=chat.get('messages') or []
    if not messages:
        return
    for row in db.execute("""SELECT s.*,r.customer FROM search_followups s JOIN customer_requests r ON r.id=s.request
        WHERE s.conversation=? AND s.state IN ('reserved','started','unknown')""",(thread,)).fetchall():
        if (normalized(row['customer'])!=normalized(chat.get('name'))
                or normalized(row['customer'])!=normalized(profile.get('name'))
                or not row['customer']
                or sum(m.get('id')==row['anchor'] and m.get('role')=='user' for m in messages)!=1):
            continue
        match=outgoing_after(messages,row['anchor'],row['text'])
        if match:
            confirm(db,row['id'],match['id'])


def status_continuation(db, profile):
    """Our own verified search status does not turn the resulting quote manual."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_followups'").fetchone():
        return False
    chat=profile.get('meta') or {}
    thread=str(chat.get('thread_id') or '')
    if str(chat.get('page_id') or '')!=PAGE_ID or chat.get('comment_ids'):
        return False
    messages=chat.get('messages') or []
    if not messages or messages[-1].get('role')!='assistant':
        return False
    last=messages[-1]
    rows=list(db.execute("""SELECT s.*,r.customer,r.state AS request_state,r.details FROM search_followups s
        JOIN customer_requests r ON s.request=r.id WHERE s.conversation=? AND s.state='sent'
        AND s.message=? AND r.conversation=? AND r.state IN ('searching','pending_publication','published','notified')""",
        (thread,last.get('id'),thread)))
    if len(rows)!=1:
        return False
    row=rows[0]
    return (normalized(row['customer'])==normalized(chat.get('name'))==normalized(profile.get('name'))
        and row['text'] in (STATUS_TEXT,STATUS_TEXT_MULTIPLE)
        and not jobs.is_comment(dict(row))
        and 'no enviar' not in normalized(json.loads(row['details']).get('preferences'))
        and sum(m.get('id')==row['anchor'] and m.get('role')=='user' for m in messages)==1
        and chat.get('last_customer_message_id')==row['anchor'] and len(messages)>=2
        and messages[-2].get('id')==row['anchor']
        and outgoing_after(messages,row['anchor'],row['text'])==last)


def live_guard(plan, snapshot):
    messages=snapshot.get('messages') or []
    inbound=[]
    for item in reversed(messages):
        if item.get('role')!='user':
            break
        if item.get('image_attachment') or not item.get('content'):
            return False
        inbound.append(item['content'])
    if list(reversed(inbound))!=plan['inbound'] or forbidden(' '.join(reversed(inbound))):
        return False
    return bool(str(snapshot.get('thread_id') or '')==plan['conversation']
        and str(snapshot.get('page_id') or '')==PAGE_ID and snapshot.get('name')==plan['name']
        and not snapshot.get('comment_ids') and messages
        and messages[-1].get('id')==plan['anchor'] and messages[-1].get('role')=='user'
        and not messages[-1].get('image_attachment')
        and messages[-1].get('content')==plan['content']
        and sum(m.get('id')==plan['anchor'] for m in messages)==1)


class PendingFollowups:
    def __init__(self, reader, load, save, lock, settings):
        self.reader,self.load,self.save,self.lock,self.settings=reader,load,save,lock,settings

    async def run_once(self):
        # Keep at most one actual status command each cycle to avoid starving quotes.
        data=await self.load()
        settings=self.settings()
        clock=time.time()
        selected=None
        with jobs.transaction() as db:
            setup(db)
            profiles=data.get('clients',{})
            db.execute("""UPDATE search_followups SET state='obsolete',error='La búsqueda dejó de estar pendiente'
                WHERE state IN ('draft','failed') AND NOT EXISTS(
                    SELECT 1 FROM customer_requests r WHERE r.id=search_followups.request AND r.state='searching')""")
            plans=[]
            for key,profile in profiles.items():
                reconcile(db,profile)
                plan=candidate(db,profile,clock)
                if plan:
                    put_draft(db,plan,clock)
                    if allowed(db,profile,settings):
                        plans.append((key,plan))
            if self.reader.thread and self.reader.thread.is_alive() and not self.reader.stop_event.is_set():
                for key,plan in sorted(plans,key=lambda item:item[1]['received']):
                    token=claim(db,plan,clock)
                    if token:
                        selected=key,plan,token
                        break
        if not selected:
            return
        key,plan,token=selected
        loop=asyncio.get_running_loop()

        async def permission():
            async with self.lock:
                profile=(await self.load()).get('clients',{}).get(key,{})
                with jobs.transaction() as db:
                    current=candidate(db,profile)
                    return bool(current and current['id']==plan['id']
                        and current['content']==plan['content'] and current['text']==plan['text']
                        and current['inbound']==plan['inbound']
                        and allowed(db,profile,self.settings()) and start(db,plan,token,time.time()))

        def permit():
            future=asyncio.run_coroutine_threadsafe(permission(),loop)
            try:
                return future.result(timeout=5)
            except Exception:
                future.cancel()
                return False

        try:
            result=await asyncio.wrap_future(self.reader.enqueue_send(
                plan['url'],plan['text'],plan['anchor'],plan['name'],permit,
                lambda snapshot:live_guard(plan,snapshot)))
        except SendFailure as exc:
            with jobs.transaction() as db:
                failure(db,plan['id'],token,exc.uncertain,time.time())
            return
        except Exception:
            with jobs.transaction() as db:
                failure(db,plan['id'],token,True,time.time())
            return
        mid=result.get('message_id') if isinstance(result,dict) else None
        with jobs.transaction() as db:
            verified=bool(isinstance(result,dict) and result.get('status')=='sent'
                          and confirm(db,plan['id'],mid))
            if not verified:
                failure(db,plan['id'],token,True,time.time())
                return
        async with self.lock:
            # The actual Meta MID is the proof. Preserve all other profile fields.
            data=await self.load()
            chat=data.get('clients',{}).get(key,{}).get('meta',{})
            if chat.get('last_customer_message_id')==plan['anchor'] and chat.get('messages'):
                if not any(m.get('id')==mid for m in chat['messages']):
                    chat['messages'].append(dict(id=mid,role='assistant',content=plan['text']))
                chat['needs_reply']=False
                chat['auto_send_eligible']=False
                await self.save(data)


def drafts():
    """Local seller display only; no operation can send via this endpoint."""
    with jobs.transaction() as db:
        setup(db)
        return [dict(row,send_authorized=False) for row in db.execute(
            """SELECT conversation,anchor,request,text,state,created,attempts,message,error
               FROM search_followups ORDER BY created DESC LIMIT 200""")]
