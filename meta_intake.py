"""Local durable intake independent of SMTP. Historic leads require a fresh check."""
import json
import hashlib
import re
import time
import arepo_requests as jobs
from arepo_email_trigger import redact, configured, send_trigger, DeliveryUncertain
from arepo_outbox import eligible
from scrappers.meta_inbox import PAGE_ID


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS meta_intake(
        event TEXT PRIMARY KEY, channel TEXT, request TEXT, context TEXT,
        status TEXT, created REAL, retry REAL DEFAULT 0)""")


def capture(db,event,thread,name,raw,channel,route='pending'):
    if db.execute("SELECT 1 FROM events WHERE origin='messenger' AND event=?",(event,)).fetchone():
        return
    from arepo_match import followup
    if not raw.strip() or followup(raw): return
    if route=='pending' and (len(raw.strip())<4 or re.search(
            r'\b(gracias|deposito|pague|pago|transferencia|ya lo (compre|encontre|recibi)|no me interesa|cancelar|comprobante)\b',
            jobs.normalized(raw)) or jobs.normalized(raw).strip('.! ') in ('hola','buen dia','buenas tardes','buenas noches','de acuerdo','perfecto')):
        route='review'
    decision=jobs.stages.classify({'meta':{'messages':[{'role':'user','content':raw}]}})
    if decision!='intake' or not jobs.stages.settings(db)['intake']:
        route='review'
    text=redact(raw)
    if channel=='facebook':
        text=f"Comentario Facebook · comment_id {event.split(':')[-1]} · "+text
    req=jobs.register_one(db,jobs.Intake(origin='messenger',event=event,conversation=thread,
                      customer=name,preferences=text))
    db.execute('INSERT INTO meta_intake VALUES(?,?,?,?,?,?,0)',(event,channel,req['id'],text,route,time.time()))
    if route=='review':
        db.execute("UPDATE customer_requests SET state='review',error='Revisar contexto en Meta antes de contactar' WHERE id=?",(req['id'],))


def live(event,messages):
    raw=[]
    for m in reversed(messages):
        if m['role']!='user': break
        raw.append(m['content'])
    with jobs.transaction() as db:
        setup(db)
        capture(db,event['id'],event['thread_id'],event['name'],'\n'.join(reversed(raw)),'messenger','live')


def recover(data,settings,closed):
    queued={x['id'] for x in settings.get('arepo_email_pending',[])}
    uncertain=set(settings.get('arepo_email_uncertain',[]))
    with jobs.transaction() as db:
        setup(db)
        for profile in data['clients'].values():
            state=profile.get('meta',{})
            messages=state.get('messages',[])
            thread=state.get('thread_id','')
            if (not messages or not thread or state.get('page_id')!=PAGE_ID
                    or thread in settings.get('excluded_thread_ids',[])): continue
            event=f"{PAGE_ID}:{thread}:{messages[-1]['id']}"
            if messages[-1]['role']=='attachment' and not state.get('status') in ('closed','sent','sending','delivery_unknown') and not closed(profile,state):
                # Meta does not reliably expose the sender of media-only messages.
                if not db.execute("SELECT 1 FROM photo_receipts WHERE message=?",(messages[-1]['id'],)).fetchone():
                    capture(db,event,thread,profile.get('name',''),'[Adjunto sin dirección verificada. Revisar conversación.]','messenger','review')
                continue
            if not eligible(profile,{'id':event},closed): continue
            lines=[]
            for m in reversed(messages):
                if m['role']!='user': break
                lines.append(m['content'])
            if any(db.execute("SELECT 1 FROM events WHERE origin='messenger' AND event=?",
                              (f"{PAGE_ID}:{thread}:{m['id']}",)).fetchone() for m in messages[-len(lines):]):
                continue
            route='live' if event in queued else 'review' if event in uncertain or state.get('status')=='reviewed' else 'pending'
            capture(db,event,thread,profile.get('name',''),'\n'.join(reversed(lines)),'messenger',route)
        comments(db)
        for row in db.execute("""SELECT id,details,title FROM customer_requests r WHERE origin='messenger' AND state='received' AND received<?
                AND NOT EXISTS(SELECT 1 FROM meta_intake m WHERE m.request=r.id)""",(time.time()-900,)):
            details=json.loads(row['details'])
            if details['event'] in uncertain or details['event'] in queued: continue
            db.execute('INSERT OR IGNORE INTO meta_intake VALUES(?,?,?,?,?,?,0)',
                (details['event'],'facebook' if 'comment_id' in details.get('preferences','') else 'messenger',row['id'],redact(row['title']+' '+details.get('preferences','')),'pending',time.time()))


def comments(db, visible_ids=None):
    setup(db)
    if visible_ids is None:
        rows=db.execute("SELECT * FROM ad_comments WHERE own=0 ORDER BY observed")
    else:
        rows=db.execute("""SELECT * FROM ad_comments WHERE own=0
            AND id IN (SELECT value FROM json_each(?)) ORDER BY observed""",(json.dumps(list(visible_ids)),))
    for row in rows:
        cid,parent,name,body=row['id'],row['parent'],row['author'],row['body']
        if not name or jobs.normalized(name)=='los libros de la buena memoria': continue
        if db.execute("SELECT 1 FROM events WHERE origin='messenger' AND event LIKE ?",('%:'+cid,)).fetchone(): continue
        if not parent and db.execute("SELECT 1 FROM ad_comments WHERE parent=? AND own=1",(cid,)).fetchone(): continue
        raw=re.sub(r'^.*?(?:\d+\s*(?:min|h|días?|semanas?|sem|s|meses?)|Ahora)\s+', '',body, count=1,flags=re.I)
        raw=re.split(r'\s*(?:Me gusta )?Responder(?: |$)',raw)[0].strip()
        if not raw or raw in ('Me gusta','Responder See Chat Ocultar') or raw.startswith('Me gusta Responder'):
            raw='[Sin texto visible. Revisar posibles imágenes en Facebook.]'
        review=parent or raw.startswith('[Sin texto visible') or raw.startswith(name) or 'Ver más' in raw or re.search(r'\b(gracias|pagu[eé]|dep[oó]sito|transferencia)\b',raw,re.I)
        thread='fb-'+cid
        capture(db,f'{PAGE_ID}:{thread}:{cid}',thread,name,raw,'facebook','review' if review else 'pending')


def deliver():
    if not configured(): return
    with jobs.transaction() as db:
        setup(db)
        batch=[dict(r) for r in db.execute("""SELECT m.event,m.request,m.channel,m.context
            FROM meta_intake m JOIN customer_requests r ON m.request=r.id
            WHERE m.status='pending' AND m.retry<=? AND r.state='received'
            ORDER BY m.created DESC LIMIT 10""",(time.time(),))]
        if not batch or not jobs.stages.settings(db)['intake']: return
        keys=[(r['event'],) for r in batch]
        db.executemany("UPDATE meta_intake SET status='uncertain' WHERE event=?",keys)
    identity=hashlib.sha256(json.dumps(keys).encode()).hexdigest()
    try:
        ok=jobs.stages.enabled('intake') and send_trigger(dict(id='backfill:'+identity,recovery=batch))
    except DeliveryUncertain:
        return
    except Exception:
        ok=False
    with jobs.transaction() as db:
        db.executemany("UPDATE meta_intake SET status=?,retry=? WHERE event=?",
                       [('accepted' if ok else 'pending',time.time()+600,key) for key, in keys])
