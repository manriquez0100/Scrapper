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
STATUS_TEXT = ('Gracias por su paciencia. Aún estamos buscando el libro que nos solicitó. '
               'En cuanto confirmemos un ejemplar, le compartiremos el precio y el plazo de entrega.')
STATUS_TEXT_MULTIPLE = ('Gracias por su paciencia. Aún estamos buscando los libros que nos solicitó. '
                        'Le enviaremos el precio y el plazo de entrega de cada título en cuanto lo confirmemos.')
# Previous text must continue to reconcile after an upgrade.
STATUS_MESSAGES = (STATUS_TEXT, STATUS_TEXT_MULTIPLE,
    'Gracias por su paciencia. Estamos buscando el libro que nos solicitó y aún no '
    'tenemos una cotización confirmada. Le avisaremos cuando tengamos una opción verificada.',
    'Gracias por su paciencia. Estamos buscando los libros que nos solicitó y aún no '
    'tenemos una cotización confirmada. Le avisaremos cuando tengamos opciones verificadas.')
DELAY = 60 * 60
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
        retry REAL DEFAULT 0, message TEXT, error TEXT DEFAULT '', sent_at REAL,
        UNIQUE(conversation,anchor))""")
    if not any(column[1]=='sent_at' for column in db.execute('PRAGMA table_info(search_followups)')):
        # Don't substitute draft creation time for a missing historical confirmation.
        db.execute('ALTER TABLE search_followups ADD COLUMN sent_at REAL')
    from arepo_search_recovery import setup as setup_recovery
    setup_recovery(db)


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


def welcome(message):
    """A single search acknowledgement may precede a status, never a quote or another status."""
    text = message.get('content') or ''
    plain = normalized(text)
    return bool(message.get('role') == 'assistant' and MID.fullmatch(message.get('id') or '')
        and not message.get('image_attachment') and not forbidden(text)
        and not re.search(r'[?$¿]|https?://', text.casefold())
        and not re.search(r'\b(?:mxn|pesos|precio|importe|total|disponible|agotado|'
                          r'confirmado|encontramos|seguimos|aun|todavia|continuamos)\b', plain)
        and re.search(r'\b(?:comenzaremos|iniciaremos|comenzara|buscaremos)\b', plain)
        and re.search(r'\b(?:busca\w*|busqueda|localizar\w*|rastrear\w*)\b', plain))


def intake(profile):
    # Classify only the original request if the last bubble is a verified welcome.
    chat = profile['meta']
    messages = chat['messages']
    if messages and welcome(messages[-1]):
        return dict(profile, meta=dict(chat, messages=messages[:-1]))
    return profile


def pending_books(db, thread, event, name, clock, *, public=False):
    """Only promise continued work while every outstanding title has a real next step."""
    rows = list(db.execute("""SELECT r.*, q.state AS local_state, s.action, s.due, l.expires
        FROM customer_requests r
        LEFT JOIN local_quotes q ON r.id=q.request
        LEFT JOIN search_recovery s ON r.id=s.request
        LEFT JOIN quote_leases l ON r.id=l.request
        WHERE r.conversation=? AND r.origin='messenger'
          AND json_extract(r.details,'$.event')=? AND r.state NOT IN ('merged','superseded')
        ORDER BY r.id""", (thread,event)))
    for row in rows:
        if (row['state'] != 'searching' or not (row['title'] or '').strip()
                or not row['started'] or row['local_state'] not in PENDING
                or row['action'] in ('review', 'verify')
                or row['proof'] or row['public_url'] or row['result'] or row['book_id']
                or not DELAY <= clock - row['received'] <= MAX_AGE
                or normalized(row['customer']) != normalized(name)
                or jobs.is_comment(dict(row)) != public
                or 'no enviar' in normalized(json.loads(row['details']).get('preferences'))
                or 'no enviar' in normalized(row['error'])):
            return []
        if not (row['local_state']=='queued'
                or row['local_state']=='running' and (row['expires'] or 0)>clock
                or row['action']=='retry' and row['due'] is not None):
            return []
    if not rows:
        return []
    # A previous Dotmail task may still be in flight. Do not create a second sender.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='flow_notice'").fetchone():
        if db.execute("SELECT 1 FROM flow_notice WHERE event=? AND state!='failed'",(event,)).fetchone():
            return []
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='flow_outcome'").fetchone():
        if db.execute("""SELECT 1 FROM flow_outcome o JOIN customer_requests r ON r.id=o.request
            WHERE r.conversation=? AND json_extract(r.details,'$.event')=?""",(thread,event)).fetchone():
            return []
    return rows


def candidate(db, profile, clock=None):
    """A result means exactly one current inbound event has unfinished searches.

    Drafts may be visible even while the switch is off; delivery has a separate gate.
    Require a fresh, real MID and at most a verified search acknowledgement. We leave ambiguous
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
            or chat.get('comment_ids')
            or chat.get('progress', {}).get('review_required')
            or not messages or (not chat.get('auto_send_eligible')
                and not (chat.get('followup_anchor') and chat['followup_anchor']==chat.get('last_customer_message_id')))
            or not DELAY <= clock - date(chat.get('last_customer_observed_at')) <= MAX_AGE):
        return None
    try:
        if validate_url(chat['url']) != thread:
            return None
    except (KeyError, ValueError):
        return None
    source = intake(profile)
    ack = messages[-1] if source is not profile else None
    messages = source['meta']['messages']
    if not messages or not (chat.get('needs_reply') or ack):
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
    if forbidden(' '.join(reversed(inbound))) or jobs.stages.classify(source) != 'intake':
        return None
    if any(r.get('status') in ('sending', 'unknown', 'delivery_unknown', 'uncertain')
           or (r.get('status') == 'sent' and (r.get('customer_message_id') == anchor
                                               or r.get('fingerprint') == chat.get('fingerprint'))
               and not (ack and r.get('kind')=='welcome' and r.get('message_id')==ack['id']))
           for r in profile.get('outbound', {}).values()):
        return None

    event = f'{PAGE_ID}:{thread}:{anchor}'
    rows = pending_books(db,thread,event,name,clock)
    if not rows or (ack and (not jobs.acknowledgement(rows[0],ack)
                            or any(m.get('id')==ack['id'] for m in messages))):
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
                welcome=(ack['id'],ack['content']) if ack else None,
                received=min(row['received'] for row in rows), url=chat['url'], name=name,
                content=text, inbound=list(reversed(inbound)), text=STATUS_TEXT_MULTIPLE if len(rows)>1 else STATUS_TEXT)


def allowed(db, profile, settings):
    thread = str((profile.get('meta') or {}).get('thread_id') or '')
    flags = jobs.stages.settings(db)
    from arepo_safety import held
    return (jobs.stages.authorized(settings) and not held(db,'',thread)
            and settings.get('auto_send_enabled') is True
            and thread not in settings.get('excluded_thread_ids',[])
            and flags['intake'] and flags['quote']
            and not jobs.stages.route(db,intake(profile))['manual'])


def put_draft(db, plan, clock):
    db.execute("""INSERT OR IGNORE INTO search_followups
        (id,conversation,anchor,request,text,created) VALUES(?,?,?,?,?,?)""",
        (plan['id'],plan['conversation'],plan['anchor'],plan['request'],plan['text'],clock))
    # If the list of pending titles changed before a reservation, update the draft.
    db.execute("""UPDATE search_followups SET text=?,request=?,error=?,state='draft' WHERE id=?
                  AND (state='obsolete' AND attempts=0 AND message IS NULL
                       OR state='draft' AND (text<>? OR request<>? OR error<>?))""",
               (plan['text'],plan['request'],plan.get('error',''),plan['id'],
                plan['text'],plan['request'],plan.get('error','')))


def public_drafts(db, clock):
    """Draft only. A separate public turn must verify the exact thread before submission."""
    from arepo_public import check_dialog, includes
    from fastapi import HTTPException
    sources = db.execute("""SELECT DISTINCT c.* FROM customer_requests r JOIN ad_comments c
        ON r.conversation='fb-'||c.id WHERE r.origin='messenger' AND r.state='searching'
        AND r.received BETWEEN ? AND ? AND c.own=0 AND coalesce(c.parent,'')=''
        AND NOT EXISTS (SELECT 1 FROM public_claims p WHERE p.cid=c.id)
        AND NOT EXISTS (SELECT 1 FROM delivery_fence f WHERE f.conversation=r.conversation)""",
        (clock-MAX_AGE,clock-DELAY)).fetchall()
    for source in sources:
        cid=source['id']
        if not cid.isdigit() or not source['author'] or not source['body'] or forbidden(source['body']):
            continue
        thread='fb-'+cid
        event=f'{PAGE_ID}:{thread}:{cid}'
        rows=pending_books(db,thread,event,source['author'],clock,public=True)
        if not rows or any(not includes(source['body'],row['title'])
                           or re.findall(r'\bcomment_id\b[\s:=#]*(\d+)\b',
                                      json.loads(row['details'])['preferences']) != [cid] for row in rows):
            continue
        replies=db.execute("SELECT * FROM ad_comments WHERE parent=?",(cid,)).fetchall()
        if any(not r['own'] or forbidden(r['body'])
               or re.search(r'\b(?:seguimos|seguiremos|continuaremos|estamos buscando|aun)\b',normalized(r['body']))
               for r in replies):
            continue
        try:
            check_dialog(source,replies)
        except HTTPException:
            continue
        yield dict(id='status:'+hashlib.sha256(event.encode()).hexdigest(),conversation=thread,
                   anchor=cid,request=rows[0]['id'],text=STATUS_TEXT_MULTIPLE if len(rows)>1 else STATUS_TEXT,
                   error='Revisar el hilo original de Facebook y las respuestas antes de contestar. Solo borrador.')


def claim(db, plan, clock):
    if not plan['conversation'].isdigit() or not MID.fullmatch(plan['anchor']):
        return None
    return _reserve(db,plan,clock)


def _reserve(db,plan,clock):
    put_draft(db,plan,clock)
    row=db.execute("SELECT * FROM search_followups WHERE id=?",(plan['id'],)).fetchone()
    if (row['state'] not in ('draft','failed','reserved') or row['attempts'] >= 2
            or row['message'] is not None or row['sent_at'] is not None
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
    return _confirm_verified(db,identifier,mid)


def _confirm_verified(db,identifier,mid):
    row=db.execute("SELECT * FROM search_followups WHERE id=?",(identifier,)).fetchone()
    if row and row['state']=='sent':
        return row['message']==mid
    if not row or row['state'] not in ('reserved','started','unknown'):
        return False
    if db.execute("SELECT 1 FROM search_followups WHERE message=? AND id!=?",(mid,identifier)).fetchone():
        return False
    if (db.execute("SELECT 1 FROM photo_receipts WHERE message=?",(mid,)).fetchone()
            or db.execute("SELECT 1 FROM delivery_links WHERE message=?",(mid,)).fetchone()
            or db.execute("SELECT 1 FROM customer_requests WHERE proof=?",(mid,)).fetchone()):
        return False
    db.execute("UPDATE search_followups SET state='sent',message=?,sent_at=?,error='' WHERE id=?",
               (mid,time.time(),identifier))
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
        # An identical reply to a later request belongs to that later request.
        start=next(i for i,m in enumerate(messages) if m.get('id')==row['anchor'] and m.get('role')=='user')
        stop=next((i for i,m in enumerate(messages) if i>start and m.get('role')=='user'),len(messages))
        match=outgoing_after(messages[start:stop],row['anchor'],row['text'])
        if match and sum(m.get('id')==match['id'] for m in messages)==1:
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
    preceding = messages[:-1]
    if preceding and welcome(preceding[-1]) and jobs.acknowledgement(row,preceding[-1]):
        preceding = preceding[:-1]
    return (normalized(row['customer'])==normalized(chat.get('name'))==normalized(profile.get('name'))
        and row['text'] in STATUS_MESSAGES
        and not jobs.is_comment(dict(row))
        and 'no enviar' not in normalized(json.loads(row['details']).get('preferences'))
        and sum(m.get('id')==row['anchor'] and m.get('role')=='user' for m in messages)==1
        and chat.get('last_customer_message_id')==row['anchor'] and bool(preceding)
        and preceding[-1].get('id')==row['anchor']
        and outgoing_after(messages,row['anchor'],row['text'])==last)


def live_guard(plan, snapshot):
    messages=snapshot.get('messages') or []
    if plan.get('welcome'):
        if (not messages or not welcome(messages[-1])
                or (messages[-1]['id'],messages[-1]['content'])!=plan['welcome']
                or sum(m.get('id')==messages[-1]['id'] for m in messages)!=1):
            return False
        messages=messages[:-1]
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


def _incremental_enabled(db, reader, now):
    """A busy thread alone is not permission to contact Meta."""
    import arepo_dispatch as dispatch
    import meta_incremental as queue
    return bool(getattr(reader,'incremental',False) is True and getattr(reader,'owner',None)
                and reader.thread and reader.thread.is_alive() and not reader.stop_event.is_set()
                and db.execute("SELECT 1 FROM sqlite_master WHERE name='meta_reader'").fetchone()
                and queue.active(db,reader.owner,now) and dispatch.installed(db)
                and dispatch.enabled(db) and jobs.stages.settings(db)['intake']
                and (settings:=jobs.stages.transport()).get('enabled') is True
                and settings.get('auto_send_enabled') is True)


def _priority_clear(db, reader, now):
    import arepo_dispatch as dispatch
    return (_incremental_enabled(db,reader,now)
            and not dispatch.next_delivery(db,reader,now))


def _due(db, reader, now, thread=None):
    from arepo_safety import held
    # The reader may start before the local draft worker migrates older tables.
    if not any(c[1]=='sent_at' for c in db.execute('PRAGMA table_info(search_followups)')):
        return None
    excluded=set(reader.excluded_ids) | set(jobs.stages.transport().get('excluded_thread_ids',[]))
    rows=db.execute("""SELECT s.conversation FROM search_followups s
        JOIN customer_requests r ON r.id=s.request AND r.conversation=s.conversation
        WHERE (? IS NULL OR s.conversation=?) AND s.state IN ('draft','failed','reserved')
        AND s.message IS NULL AND s.sent_at IS NULL AND s.attempts<2 AND s.retry<=?
        AND (s.state!='reserved' OR s.expires<=?)
        AND r.origin='messenger' AND r.state='searching' AND r.received BETWEEN ? AND ?
        AND NOT EXISTS(SELECT 1 FROM customer_requests x WHERE x.conversation=s.conversation
                       AND x.state IN ('pending_publication','published','notified'))
        AND NOT EXISTS(SELECT 1 FROM delivery_fence f WHERE f.conversation=s.conversation
                       AND (f.started IS NOT NULL OR f.expires>?))
        AND NOT EXISTS(SELECT 1 FROM meta_attempts a WHERE a.conversation=s.conversation)
        ORDER BY max(s.created,s.retry),s.id""",(thread,thread,now,now,now-MAX_AGE,now-DELAY,now))
    for cid, in rows:
        if cid in excluded or held(db,'',cid):
            continue
        if cid.isdigit():
            return cid
        if cid.startswith('fb-') and db.execute("""SELECT 1 FROM comment_routes
                WHERE cid=? AND NOT EXISTS(SELECT 1 FROM ad_comments WHERE parent=?)""",
                (cid[3:],cid[3:])).fetchone():
            return cid
    return None


def _defer_unverified(db, thread, now, reason):
    # A failed live check isn't a submit. Give other customers a turn without
    # releasing a fence, changing the anchor or consuming another send attempt.
    db.execute("""UPDATE search_followups SET retry=?,error=?
        WHERE conversation=? AND state IN ('draft','failed','reserved')
        AND attempts<2 AND retry<=? AND (state!='reserved' OR expires<=?)
        AND message IS NULL AND sent_at IS NULL
        AND NOT EXISTS(SELECT 1 FROM delivery_fence WHERE conversation=?
                       AND (started IS NOT NULL OR expires>?))""",
        (now+1800,reason,thread,now,now,thread,now))


def next_followup(db, reader, now):
    """Return only a candidate. The main scheduler alone starts a turn."""
    import meta_incremental as queue
    if not _priority_clear(db,reader,now):
        return None
    state=queue.state(db)
    if state['turn'] or state['next_allowed_read_at']>now:
        return None
    return _due(db,reader,now)


def _turn(db, reader, thread, now):
    import meta_incremental as queue
    from arepo_safety import held
    if (held(db,'',thread) or not _priority_clear(db,reader,now) or thread in reader.excluded_ids
            or thread in jobs.stages.transport().get('excluded_thread_ids',[])):
        return None
    state=queue.state(db)
    if state['status']=='reading' and state['last_kind'] in ('chat','followup'):
        return state['turn']


def can_visit(db, reader, conversation):
    """Recheck the dispatch switch after selection and before opening a status-only chat."""
    import meta_incremental as queue
    now=time.time()
    return bool(_turn(db,reader,conversation,now) and queue.state(db)['last_kind']=='followup'
                and _due(db,reader,now,conversation)==conversation)


def reconcile_public_status(db,cid):
    """Only a Page reply to the exact parent, with the exact status text, can resolve a click."""
    from arepo_public import plain
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='search_followups'").fetchone():
        return False
    row=db.execute("""SELECT * FROM search_followups WHERE conversation=? AND anchor=?
                      AND state IN ('started','unknown')""",('fb-'+cid,cid)).fetchone()
    if not row:
        return False
    ids=[r['id'] for r in db.execute("SELECT * FROM ad_comments WHERE own=1 AND parent=?",(cid,))
         if r['id'].isdigit() and r['id']!=cid and normalized(r['author'])=='los libros de la buena memoria'
         and plain(r['body'])==plain(row['text'])]
    return len(ids)==1 and _confirm_verified(db,row['id'],ids[0])


def on_comment(reader,driver,thread):
    """One status-only turn. Never move a buyer to Messenger or expose private data."""
    from arepo_transport import send_public
    import arepo_evidence as evidence
    cid=thread.removeprefix('fb-')
    if not cid.isdigit() or thread!='fb-'+cid:
        return False
    with jobs.transaction() as db:
        if not can_visit(db,reader,thread):
            return False
        _defer_unverified(db,thread,time.time(),'Por verificar el hilo de Facebook')
        row=db.execute("""SELECT r.url,c.author FROM comment_routes r JOIN ad_comments c ON r.cid=c.id
            WHERE r.cid=? AND c.parent='' AND c.own=0""",(cid,)).fetchone()
        if not row or not evidence.permalink(row['url']):
            return False
        url,author=row
        turn=_turn(db,reader,thread,time.time())
    evidence.read_direct(driver,url,cid)

    def eligible(db,profiles):
        if (_turn(db,reader,thread,time.time())!=turn or not turn
                or db.execute('SELECT 1 FROM ad_comments WHERE parent=?',(cid,)).fetchone()
                or db.execute('SELECT 1 FROM meta_attempts WHERE conversation=?',(thread,)).fetchone()
                or not db.execute('SELECT 1 FROM comment_routes WHERE cid=? AND url=?',(cid,url)).fetchone()):
            return None
        for profile in profiles['clients'].values():
            chat=profile.get('meta') or {}
            if cid in chat.get('comment_ids',[]) or normalized(chat.get('name',''))==normalized(author):
                return None
        return next((p for p in public_drafts(db,time.time()) if p['conversation']==thread),None)

    profiles=reader.profiles()
    with jobs.transaction() as db:
        plan=eligible(db,profiles)
        if not plan:
            return False
    tokens=[]
    def permit():
        if tokens or reader.stop_event.is_set():
            return False
        latest=reader.profiles()
        with jobs.transaction() as db:
            if eligible(db,latest)!=plan:
                return False
            db.execute("UPDATE search_followups SET retry=0 WHERE id=?",(plan['id'],))
            token=_reserve(db,plan,time.time())
            if not token or not start(db,plan,token,time.time()):
                return False
            tokens.append(token)
        return True
    try:
        items=send_public(driver,reader,cid,author,plan['text'],permit)
        if not tokens:
            raise ValueError('Falta reserva del aviso público')
        evidence.save_comments(items)
        with jobs.transaction() as db:
            if not reconcile_public_status(db,cid):
                raise ValueError('Sin comprobante del aviso público')
        return True
    except Exception:
        if tokens:
            with jobs.transaction() as db:
                failure(db,plan['id'],tokens[0],True,time.time())
        raise


def on_chat(reader, driver, snap, callback):
    """Reuse one authorized chat visit. Never enqueue a second browser operation."""
    from arepo_transport import send_text
    thread=snap.get('thread_id') or ''
    if not thread.isdigit() or snap.get('page_id')!=PAGE_ID:
        return False
    with jobs.transaction(read=True) as db:
        turn=_turn(db,reader,thread,time.time())
        if not turn:
            return False
        # A normal inbox visit should not load the full archive again unless
        # this contact actually has a search old enough for an update.
        now=time.time()
        if not db.execute("""SELECT 1 FROM customer_requests WHERE state='searching'
            AND origin='messenger' AND conversation=? AND received BETWEEN ? AND ?""",
            (thread,now-MAX_AGE,now-DELAY)).fetchone():
            return False
    key=f'meta:{PAGE_ID}:{thread}'
    profile=reader.profiles().get('clients',{}).get(key,{})

    def eligible(db, current):
        now=time.time()
        if (_turn(db,reader,thread,now)!=turn
                or db.execute("SELECT 1 FROM meta_attempts WHERE conversation=?",(thread,)).fetchone()):
            return None
        plan=candidate(db,current,now)
        if (plan and plan['conversation']==thread and live_guard(plan,snap)
                and allowed(db,current,jobs.stages.transport())):
            return plan

    with jobs.transaction() as db:
        setup(db)
        reconcile(db,profile)
        plan=eligible(db,profile)
        token=claim(db,plan,time.time()) if plan else None
        if not token:
            _defer_unverified(db,thread,time.time(),'Por verificar el contexto de Messenger')
            return False

    started=False
    def permit():
        nonlocal started
        if started or reader.stop_event.is_set():
            return False
        latest=reader.profiles().get('clients',{}).get(key,{})
        with jobs.transaction() as db:
            if eligible(db,latest)!=plan or not start(db,plan,token,time.time()):
                return False
            started=True
            return True

    try:
        sent=send_text(driver,reader,snap,plan['text'],permit)
        message=outgoing_after(sent['messages'],plan['anchor'],plan['text'])
        if (not started or not message or sent['thread_id']!=thread or sent['page_id']!=PAGE_ID
                or sent['name']!=plan['name'] or sent['messages']!=snap['messages']+[message]):
            raise ValueError('No se confirmó la entrega del aviso de búsqueda.')
        with jobs.transaction() as db:
            if not confirm(db,plan['id'],message['id']):
                raise ValueError('El comprobante requiere revisión.')
    except Exception:
        with jobs.transaction() as db:
            failure(db,plan['id'],token,started,time.time())
        raise  # including Restricted: the scheduler must halt this session
    callback(dict(sent,incremental=True,recent_inbox=True))
    return True


class PendingFollowups:
    def __init__(self, reader, load, save, lock, settings):
        self.reader,self.load,self.save,self.lock,self.settings=reader,load,save,lock,settings

    async def run_once(self):
        # Only the incremental scheduler may use its reserved turn. This timer
        # prepares drafts locally and never submits a command in that mode.
        incremental=getattr(self.reader,'incremental',False) is True
        if incremental:
            flags=self.settings()
            if flags.get('enabled') is not True or flags.get('auto_send_enabled') is not True:
                return
            with jobs.transaction(read=True) as db:
                if not _incremental_enabled(db,self.reader,time.time()):
                    return
        data=await self.load()
        settings=self.settings()
        clock=time.time()
        selected=None
        with jobs.transaction() as db:
            setup(db)
            profiles=data.get('clients',{})
            plans=[]
            active=set()
            checked=set()
            for plan in public_drafts(db,clock):
                put_draft(db,plan,clock)
                active.add(plan['id'])
            # Don't scan every archived conversation under a write lock.
            threads=db.execute("""SELECT conversation FROM customer_requests
                WHERE origin='messenger' AND state='searching' AND conversation NOT LIKE 'fb-%'
                AND received BETWEEN ? AND ?
                UNION SELECT conversation FROM search_followups
                WHERE state IN ('reserved','started','unknown')""",(clock-MAX_AGE,clock-DELAY)).fetchall()
            for (thread,) in threads:
                key=f'meta:{PAGE_ID}:{thread}'
                profile=profiles.get(key)
                if not profile:
                    continue
                try:
                    if str((profile.get('meta') or {}).get('thread_id'))!=thread:
                        continue
                    reconcile(db,profile)
                    plan=candidate(db,profile,clock)
                    if str(profile['meta'].get('page_id'))==PAGE_ID and profile['meta'].get('messages'):
                        checked.add(thread)
                    if plan:
                        put_draft(db,plan,clock)
                        active.add(plan['id'])
                        if not incremental and allowed(db,profile,settings):
                            plans.append((key,plan))
                except (AttributeError, KeyError, TypeError, ValueError):
                    log.warning('No se pudo verificar el historial de una solicitud de seguimiento.')
            # Failed means the submit never started. A missing profile in an
            # incremental load is not evidence that its old request changed.
            stale=[(r['id'],) for r in db.execute("""SELECT id,state,conversation FROM search_followups s
                WHERE state IN ('draft','failed') AND message IS NULL AND sent_at IS NULL
                AND NOT EXISTS(SELECT 1 FROM delivery_fence f WHERE f.conversation=s.conversation
                    AND (f.started IS NOT NULL OR f.expires>?))""",(clock,))
                   if r['id'] not in active and (r['state']=='draft' or r['conversation'] in checked)]
            db.executemany("""UPDATE search_followups SET state='obsolete',
                error='La búsqueda ya no cumple los requisitos de seguimiento' WHERE id=?""",stale)
            if (not incremental and self.reader.thread and self.reader.thread.is_alive()
                    and not self.reader.stop_event.is_set()):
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
                        and current['welcome']==plan['welcome'] and current['request']==plan['request']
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
