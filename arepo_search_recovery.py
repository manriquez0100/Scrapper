"""Durable, bounded follow-up for local quotes. No customer messages are sent here."""
import json
import re
from datetime import datetime, timezone

from fastapi import HTTPException

import arepo_requests as jobs

HOUR = 3600
DAY = 24 * HOUR
WINDOW = 3 * DAY
RETRIES = (15 * 60, HOUR, 6 * HOUR, DAY)
QUEUE_FRESHNESS = 5 * 60
REASONS = {
    'candidate': 'Validar el ejemplar antes de publicar',
    'partial': 'Revisar resultados parciales y fuentes pendientes',
    'technical_error': 'Reintentar las fuentes que fallaron',
    'no_match': 'Consultar novedades en el catálogo y otras fuentes',
}


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS search_recovery(
        request TEXT PRIMARY KEY, action TEXT NOT NULL, due REAL,
        attempts INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '')""")
    db.execute("CREATE INDEX IF NOT EXISTS search_due ON search_recovery(action,due)")
    db.execute("""CREATE TABLE IF NOT EXISTS search_evidence(
        request TEXT, provider TEXT, books TEXT, updated REAL,
        PRIMARY KEY(request,provider))""")


def preserve(db, key, provider):
    """Keep the last completed non-empty sample if a second attempt dies or returns no books."""
    db.execute("""INSERT INTO search_evidence
        SELECT request,provider,books,updated FROM source_progress
        WHERE request=? AND provider=? AND state!='running' AND books!='[]'
        ON CONFLICT(request,provider) DO UPDATE SET books=excluded.books,updated=excluded.updated""",
        (key,provider))


def prepare_sources(previous, started):
    """Refresh the index first and allow the router to retry only incomplete/stale sources.

    Change just this attempt's in-memory view. A successful checkpoint newer than
    the claim (for example after restarting the worker) is always reused.
    """
    for source, record in previous.items():
        age = started - record['updated']
        if age <= 0:
            continue
        if source == 'catalog':
            if age >= RETRIES[0]:
                record['state'] = 'running'
            continue
        if age >= HOUR:
            # Old offers may be useful to the seller, never treat them as freshly checked.
            record['books'] = '[]'
        if record['state'] == 'partial' or age >= 6 * HOUR:
            record['state'] = 'running'


def _plan(db, key, action, due, attempts, reason):
    db.execute("""INSERT INTO search_recovery(request,action,due,attempts,reason)
        VALUES(?,?,?,?,?) ON CONFLICT(request) DO UPDATE SET action=excluded.action,
        due=excluded.due,attempts=excluded.attempts,reason=excluded.reason""",
        (key,action,due,attempts,reason))


def schedule(db, key, state, checked):
    # Preserve the counter across process restarts. A new candidate starts its
    # own verification clock, and is never sent through the searcher again.
    row = db.execute('SELECT attempts FROM search_recovery WHERE request=?',(key,)).fetchone()
    attempts = row[0] if row else 0
    if state == 'candidate':
        _plan(db,key,'verify',checked + HOUR,0,REASONS[state])
    elif attempts >= len(RETRIES):
        _plan(db,key,'review',None,attempts,'Búsqueda especializada pendiente de revisión')
    else:
        _plan(db,key,'retry',checked + RETRIES[attempts],attempts,REASONS[state])


def _recent(value, now):
    try:
        stamp = datetime.fromisoformat(value)
        if not stamp.tzinfo:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return 0 <= now - stamp.timestamp() <= DAY
    except (ValueError, TypeError, OverflowError):
        return False


def _valid_context(db, r, profiles, now):
    """Only re-open an identified, current search. Sending has its own stricter gate."""
    from scrappers.meta_inbox import PAGE_ID
    from arepo_public import check_dialog, includes
    data = json.loads(r['details'])
    if not (0 <= now - r['received'] <= WINDOW) or not data.get('event'):
        return False
    # A title, author or edition edited while waiting invalidates the old search.
    from arepo_leases import criteria
    expected = criteria(r)
    prior = json.loads(r['criteria'])
    if not expected or any(prior.get(k,'') != value for k,value in expected.items()):
        return False
    if 'no enviar' in jobs.normalized((r['error'] or '')+' '+data.get('preferences','')):
        return False
    if r['origin'] == 'deep':
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mailbox'").fetchone():
            return False
        return bool(db.execute("""SELECT 1 FROM mailbox WHERE id=?
            AND json_extract(data,'$.status') IN ('pendiente','iniciando','en_proceso')""",
            (data['event'],)).fetchone())
    thread = r['conversation']
    name = jobs.normalized(r['customer'])
    if not name or not thread or profiles is None:
        return False
    if jobs.stages.transport and thread in jobs.stages.transport().get('excluded_thread_ids',[]):
        return False
    page, ref, event = data['event'].split(':',2)
    if page != PAGE_ID or ref != thread:
        return False
    clients = profiles['clients']
    if thread.startswith('fb-'):
        if not event.isdigit() or thread != 'fb-'+event:
            return False
        root = db.execute("SELECT * FROM ad_comments WHERE id=? AND own=0 AND parent=''", (event,)).fetchone()
        if not root or jobs.normalized(root['author']) != name or not includes(root['body'],r['title']):
            return False
        if now - root['observed'] > DAY and not db.execute(
                "SELECT 1 FROM comment_routes WHERE cid=? AND checked>=?",(event,now-DAY)).fetchone():
            return False
        check_dialog(root,list(db.execute("SELECT * FROM ad_comments WHERE parent=?",(event,))))
        # A matching name alone is never used to link a different channel.
        matches = [p for p in clients.values() if event in (p.get('meta') or {}).get('comment_ids',[])]
        if not matches:
            return True
        if len(matches) != 1:
            return False
        profile = matches[0]
        thread = (profile.get('meta') or {}).get('thread_id','')
    else:
        profile = clients.get(f'meta:{PAGE_ID}:{thread}',{})
    chat = profile.get('meta') or {}
    if (not thread.isdigit() or chat.get('thread_id') != thread or chat.get('page_id') != PAGE_ID
            or jobs.normalized(chat.get('name','')) != name or profile.get('automation_closed')
            or chat.get('status') in ('paid','closed','sent','unknown','delivery_unknown','sending','uncertain')
            or profile.get('lifecycle',{}).get('stage') in (
                'Pago confirmado en el chat','Pago reportado por verificar','Envío reportado')
            or any(v.get('status') in ('unknown','delivery_unknown','sending','uncertain')
                   for v in profile.get('outbound',{}).values())
            or not _recent(chat.get('imported_at') or chat.get('last_customer_observed_at'),now)):
        return False
    mid = data.get('messenger_mid') or event
    messages = chat.get('messages') or []
    positions = [i for i,m in enumerate(messages) if m.get('id') == mid and m.get('role') == 'user']
    if not re.fullmatch(r'mid\.\S+',mid) or len(positions) != 1:
        return False
    for msg in messages[positions[0]:]:
        body = jobs.normalized(msg.get('content') or '')
        if re.search(r'\b(pag[oau]\w*|deposit\w*|transfer\w*|cancel\w*|ya no|ya lo compre|no gracias|no me interesa|no quiero|rechazo)\b',body):
            return False
        if msg.get('id') == mid or jobs.acknowledgement(r,msg):
            continue
        if msg.get('role') == 'user' and body.strip(' ¿?!.') in ('precio','cuanto cuesta','cuando llega','alguna novedad'):
            continue
        if msg.get('role') == 'assistant' and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_followups'").fetchone():
            if db.execute("""SELECT 1 FROM search_followups WHERE conversation=? AND anchor=?
                AND message=? AND state='sent'""",(thread,mid,msg.get('id'))).fetchone():
                continue
        return False
    return True


def needs_profiles(db,now):
    setup(db)
    return bool(db.execute("""SELECT 1 FROM search_recovery s JOIN customer_requests r ON r.id=s.request
        JOIN local_quotes q ON q.request=r.id
        WHERE r.state='searching' AND r.origin='messenger' AND
        (s.due<=? OR (s.action='retry' AND q.state='queued' AND q.created<?)) LIMIT 1""",
        (now,now-QUEUE_FRESHNESS)).fetchone())


def recover(db, now, profiles=None):
    """Call inside the existing BEGIN IMMEDIATE, before claiming a job."""
    setup(db)
    db.execute("""DELETE FROM search_recovery WHERE NOT EXISTS(
        SELECT 1 FROM customer_requests r WHERE r.id=search_recovery.request AND r.state='searching')""")
    # Backfill both existing databases and an interrupted scheduling pass.
    for key, state, checked in db.execute("""SELECT q.request,q.state,coalesce(q.checked,q.created)
        FROM local_quotes q JOIN customer_requests r ON q.request=r.id
        WHERE r.state='searching' AND q.state IN ('candidate','partial','technical_error','no_match')
        AND NOT EXISTS (SELECT 1 FROM search_recovery WHERE request=q.request)
        ORDER BY q.checked LIMIT 250""").fetchall():
        schedule(db,key,state,checked)
    if not jobs.stages.settings(db)['quote']:
        return
    slots = max(0,3 - db.execute("""SELECT count(*) FROM local_quotes
        WHERE state IN ('queued','running')""").fetchone()[0])
    ready = db.execute("""SELECT r.*,q.criteria,q.state AS local_state,s.action,s.attempts AS retries FROM search_recovery s
        JOIN customer_requests r ON r.id=s.request JOIN local_quotes q ON q.request=s.request
        WHERE r.state='searching' AND (
            (s.due<=? AND q.state IN ('candidate','partial','technical_error','no_match'))
            OR (s.action='retry' AND q.state='queued' AND q.created<?))
        AND (r.origin!='messenger' OR ?) AND NOT EXISTS (SELECT 1 FROM quote_leases WHERE request=r.id)
        ORDER BY s.action='verify' DESC,s.due,r.id LIMIT 12""",(now,now-QUEUE_FRESHNESS,profiles is not None)).fetchall()
    for row in ready:
        from arepo_safety import reserved
        if reserved(db,row['id'],row['conversation'],now):
            continue
        r = dict(row)
        key = r['id']
        attempts = r['retries']
        waiting = r['local_state']=='queued'
        if not slots and r['action']=='retry' and not waiting:
            continue
        try:
            from arepo_flow import ensure_open
            ensure_open(db,key)
            blocked = (r['proof'] or r['public_url'] or r['book_id'] or r['result']
                or db.execute("""SELECT 1 FROM delivery_links WHERE request=?
                    UNION ALL SELECT 1 FROM photo_receipts WHERE request=?
                    UNION ALL SELECT 1 FROM public_claims WHERE request=?""",(key,key,key)).fetchone()
                or not _valid_context(db,r,profiles,now))
        except (HTTPException, ValueError, TypeError, KeyError, AttributeError):
            blocked = True
        if blocked:
            _plan(db,key,'review',None,attempts,'Revisar vigencia, identidad o cambios en la conversación')
            if waiting:
                db.execute("UPDATE local_quotes SET state='obsolete' WHERE request=?",(key,))
            continue
        if r['action'] == 'verify':
            notice = db.execute('SELECT state FROM quote_notices WHERE request=?',(key,)).fetchone()
            if notice and notice[0] == 'uncertain':
                _plan(db,key,'review',None,attempts,'Comprobar aviso interno pendiente de confirmación')
            elif attempts:
                _plan(db,key,'review',None,attempts,'Validación humana del candidato pendiente')
            else:
                # A single internal reminder. This does not publish or send to Meta.
                db.execute("""INSERT INTO quote_notices(request,state,created) VALUES(?,'pending',?)
                    ON CONFLICT(request) DO UPDATE SET state='pending',created=excluded.created,retry=0
                    WHERE state='sent'""",(key,now))
                _plan(db,key,'verify',now + 6*HOUR,1,REASONS['candidate'])
            continue
        # Preserve progress and the previous diagnostic while the job is waiting.
        db.execute("UPDATE local_quotes SET state='queued',created=? WHERE request=?",(now,key))
        if not waiting:
            slots -= 1
            _plan(db,key,'retry',None,attempts+1,'Reanudación en cola')
