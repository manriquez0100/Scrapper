"""Local quote recovery. Only the holder of a live token may advance a job."""
import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime

import arepo_requests as requests
import arepo_search_recovery as recovery

TTL = 120
MAX_SECONDS = 1800
catalog = None


def migrate(db):
    recovery.setup(db)
    db.execute("""CREATE TABLE IF NOT EXISTS quote_leases(
        request TEXT PRIMARY KEY, owner TEXT, token TEXT UNIQUE, heartbeat REAL, expires REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS source_progress(
        request TEXT, provider TEXT, state TEXT, books TEXT, error TEXT, updated REAL,
        PRIMARY KEY(request,provider))""")
    db.execute("""CREATE TABLE IF NOT EXISTS quote_notices(
        request TEXT PRIMARY KEY, state TEXT, created REAL, retry REAL DEFAULT 0)""")
    db.execute('CREATE INDEX IF NOT EXISTS quote_queue ON local_quotes(state,created)')
    db.execute('CREATE INDEX IF NOT EXISTS quote_group ON local_quotes(criteria,state)')


def criteria(row):
    d=json.loads(row['details'])
    title=(row['title'] or '').strip()
    query=title or d.get('isbn') or d.get('author')
    if not query or not query.strip():
        return None
    return dict(query=query.strip(),author=d.get('author',''),edition=d.get('edition',''),
                language=d.get('language',''),isbn=d.get('isbn',''),target='title' if title or d.get('isbn') else 'author')


def grant(db,key,owner,now):
    token=uuid.uuid4().hex
    db.execute('INSERT INTO quote_leases VALUES(?,?,?,?,?)',(key,owner,token,now,now+TTL))
    return token


def pulse(db,key,token,now):
    return db.execute("""UPDATE quote_leases SET heartbeat=?,expires=? WHERE request=? AND token=?
        AND expires>? AND EXISTS(SELECT 1 FROM customer_requests WHERE id=? AND state='searching')""",
        (now,now+TTL,key,token,now,key)).rowcount==1


def sweep(db,now,profiles=None):
    import arepo_safety
    db.execute("""DELETE FROM quote_leases WHERE expires<=? OR NOT EXISTS(
        SELECT 1 FROM customer_requests WHERE id=quote_leases.request AND state='searching')""",(now,))
    db.execute("""UPDATE local_quotes SET state='obsolete' WHERE state IN ('queued','running')
        AND NOT EXISTS(SELECT 1 FROM customer_requests WHERE id=local_quotes.request AND state IN ('received','searching'))""")
    db.execute("""UPDATE local_quotes SET state='queued' WHERE state='running'
        AND request NOT IN(SELECT request FROM quote_leases)""")
    recovery.recover(db,now,profiles)
    rows=db.execute("""SELECT r.* FROM customer_requests r
        WHERE r.state IN ('received','searching') AND r.result IS NULL AND r.book_id IS NULL
        AND r.public_url IS NULL AND r.proof IS NULL AND r.received<=?
        AND NOT EXISTS(SELECT 1 FROM delivery_links WHERE request=r.id)
        AND NOT EXISTS(SELECT 1 FROM photo_receipts WHERE request=r.id)
        AND NOT EXISTS(SELECT 1 FROM quote_leases WHERE request=r.id)
        AND NOT EXISTS(SELECT 1 FROM local_quotes WHERE request=r.id)
        AND (trim(r.title)!='' OR NOT EXISTS(SELECT 1 FROM quote_notices WHERE request=r.id))
        ORDER BY r.received LIMIT 100""",(now-TTL,)).fetchall()
    flags=requests.stages.settings(db)
    for row in rows:
        if arepo_safety.reserved(db,row['id'],row['conversation'],now):
            continue
        if not flags['quote'] or (row['state']=='received' and not flags['intake']):
            continue
        data=criteria(row)
        if not data:
            # Keep the original intake editable. Never send the raw chat to a scraper.
            if row['state']=='searching':
                db.execute("UPDATE customer_requests SET state='received' WHERE id=?",(row['id'],))
            db.execute("INSERT OR IGNORE INTO quote_notices(request,state,created) VALUES(?,'pending',?)",(row['id'],now))
            continue
        db.execute("DELETE FROM quote_notices WHERE request=? AND state!='uncertain'",(row['id'],))
        db.execute("INSERT OR IGNORE INTO local_quotes(request,criteria,created) VALUES(?,?,?)",
                   (row['id'],json.dumps(data),row['received']))


def reserve(db,owner,now):
    import arepo_safety
    from arepo_match import words, isbn
    db.create_function("title_key",1,lambda value:" ".join(words(value)),deterministic=True)
    db.create_function("isbn_key",1,isbn,deterministic=True)
    db.create_function("reserved_elsewhere",2,lambda key,thread:arepo_safety.reserved(db,key,thread,now))
    flags=requests.stages.settings(db)
    if not flags['quote']:
        return
    job=db.execute("""SELECT q.*,coalesce(s.attempts,0) AS recovery_attempt,r.attempts AS previous_attempts FROM local_quotes q
        JOIN customer_requests r ON r.id=q.request LEFT JOIN search_recovery s ON s.request=q.request
        WHERE r.state IN ('received','searching') AND (r.state!='received' OR ?) AND q.state='queued' AND q.created<=?
        AND (s.action IS NULL OR (s.action='retry' AND q.created>=?))
        AND r.result IS NULL AND r.book_id IS NULL AND r.proof IS NULL AND r.public_url IS NULL
        AND NOT EXISTS(SELECT 1 FROM delivery_links WHERE request=r.id)
        AND NOT EXISTS(SELECT 1 FROM photo_receipts WHERE request=r.id)
        AND NOT EXISTS(SELECT 1 FROM quote_leases WHERE request=q.request)
        AND NOT reserved_elsewhere(r.id,r.conversation)
        AND NOT EXISTS(SELECT 1 FROM local_quotes x WHERE x.state='running' AND
            (x.criteria=q.criteria OR
             title_key(json_extract(x.criteria,'$.query'))=title_key(json_extract(q.criteria,'$.query'))
             OR (isbn_key(json_extract(q.criteria,'$.isbn'))!='' AND
                 isbn_key(json_extract(q.criteria,'$.isbn'))=isbn_key(json_extract(x.criteria,'$.isbn')))))
        AND (SELECT count(*) FROM local_quotes WHERE state='running')<3
        ORDER BY q.created,q.request LIMIT 1""",(flags["intake"],now,now-recovery.QUEUE_FRESHNESS)).fetchone()
    if not job:
        return
    key=job['request']
    if (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='flow_outcome'").fetchone()
            and db.execute("SELECT 1 FROM flow_outcome WHERE request=?",(key,)).fetchone()):
        db.execute("UPDATE local_quotes SET state='obsolete' WHERE request=?",(key,))
        db.execute('DELETE FROM search_recovery WHERE request=?',(key,))
        return
    token=grant(db,key,owner,now)
    db.execute("UPDATE local_quotes SET state='running' WHERE request=?",(key,))
    db.execute("""UPDATE customer_requests SET state='searching',started=coalesce(started,?),attempts=attempts+1
                  WHERE id=?""",(now,key))
    return dict(job,token=token)


class LostLease(Exception):
    pass


class Progress:
    def __init__(self,job):
        self.key=job['request']
        self.token=job['token']
        with requests.transaction(read=True) as db:
            self.previous={p['provider']:dict(p) for p in db.execute(
                'SELECT * FROM source_progress WHERE request=?',(self.key,))}
        self.busy=set()
        self.partial=set()
        self.recovering=bool(job.get('recovery_attempt'))
        if self.recovering:
            recovery.prepare_sources(self.previous,job['created'])
        if catalog is not None:
            from scraper_checkpoint import read_checkpoint
            data=json.loads(job['criteria'])
            queries={requests.normalized(data['query']),requests.normalized(data['query']+' '+data['language'])}
            for old in reversed(list(catalog.jobs.values())):
                kind=old['kind']
                if old['status'] in ('queued','running','stopping'):
                    self.busy.add(kind)
                    continue
                if kind in self.previous or not old.get('query') or requests.normalized(old['query']) not in queries:
                    continue
                if not old.get('finished_at') or old['status'] not in ('completed','failed','interrupted'):
                    continue
                if datetime.fromisoformat(old['finished_at']).timestamp()<job['created']:
                    continue
                checkpoint=read_checkpoint(old['progress_file'])
                if checkpoint.get('saved'):
                    self.partial.add(kind)
                    self.save(kind,'partial',[],f"checkpoint {old['id']}: {checkpoint['saved']}")
                    self.previous[kind]=dict(state='partial',books='[]',error='Resultados guardados, revisar catálogo')
                elif old['status']=='completed' and checkpoint.get('completed') and not checkpoint.get('failures'):
                    self.save(kind,'empty',[],'')
                    self.previous[kind]=dict(state='empty',books='[]',error='')

    def save(self,provider,state,books,error=''):
        with requests.transaction() as db:
            now=time.time()
            if not pulse(db,self.key,self.token,now):
                raise LostLease()
            if self.recovering:
                recovery.preserve(db,self.key,provider)
            db.execute("INSERT OR REPLACE INTO source_progress VALUES(?,?,?,?,?,?)",
                       (self.key,provider,state,json.dumps(books,default=str),str(error)[:300],now))

def finish(db,job,result,now):
    key=job['request']
    if not pulse(db,key,job['token'],now):
        return False
    recovery.setup(db)
    sources=result.get('sources',{})
    if not result.get('books') and 'worker' in sources:
        # A worker crash may follow a durable on_result callback.
        for p in db.execute('SELECT provider,books FROM source_progress WHERE request=?',(key,)):
            if json.loads(p['books']):
                sources[p['provider']]=dict(partial=True,count=len(json.loads(p['books'])))
                db.execute("UPDATE source_progress SET state='partial' WHERE request=? AND provider=?",(key,p['provider']))
    if result.get('books'):
        state='candidate'
    elif any(s.get('count') or s.get('partial') for s in sources.values()):
        state='partial'
    elif not sources or any(s.get('error') for s in sources.values()):
        state='technical_error'
    else:
        state='no_match'
    if not result.get('books') and result.get('busy') and job.get('previous_attempts',0)<3:
        db.execute("UPDATE local_quotes SET state='queued',created=? WHERE request=?",(now+30,key))
    else:
        if state=='no_match' and result.get('busy'):
            state='technical_error'
        targets=db.execute("""SELECT q.request FROM local_quotes q JOIN customer_requests r ON q.request=r.id
            WHERE q.criteria=? AND (q.request=? OR (q.state='queued' AND NOT EXISTS(
              SELECT 1 FROM quote_leases WHERE request=q.request)))
            AND r.state IN ('received','searching')
            AND NOT EXISTS (SELECT 1 FROM search_recovery WHERE request=q.request AND action='review')
            AND r.result IS NULL AND r.public_url IS NULL AND r.book_id IS NULL AND r.proof IS NULL
            AND NOT EXISTS(SELECT 1 FROM delivery_links WHERE request=q.request)
            AND NOT EXISTS(SELECT 1 FROM photo_receipts WHERE request=q.request)""",(job['criteria'],key)).fetchall()
        for (target,) in targets:
            verify=db.execute("SELECT action FROM search_recovery WHERE request=?",(target,)).fetchone()
            db.execute("UPDATE local_quotes SET state=?,result=?,checked=? WHERE request=?",
                       (state,json.dumps(result,default=str),now,target))
            db.execute("UPDATE customer_requests SET state='searching',started=coalesce(started,?) WHERE id=?",(now,target))
            if target!=key:
                db.execute("""INSERT OR REPLACE INTO source_progress
                    SELECT ?,provider,state,books,error,updated FROM source_progress WHERE request=?""",(target,key))
            if state=='candidate' and verify and verify['action']=='retry':
                # New information, previously only a partial/no-match notice was sent.
                db.execute("UPDATE quote_notices SET state='pending',created=?,retry=0 WHERE request=? AND state='sent'",(now,target))
            db.execute("INSERT OR IGNORE INTO quote_notices(request,state,created) VALUES(?,'pending',?)",(target,now))
            recovery.schedule(db,target,state,now)
    db.execute("DELETE FROM quote_leases WHERE token=?",(job['token'],))
    return True


async def execute(job):
    progress=Progress(job)
    router=requests.local_router
    args=json.loads(job['criteria'])
    if getattr(router,'fast_quotes',False) is True:
        result=await router.find_quote(args,progress=progress)
    else:
        result=await router.find_quote(args)
    if progress.partial:
        for provider in progress.partial:
            result['sources'].setdefault(provider,{'partial':True,'count':0})['partial']=True
    completed={p for p,x in progress.previous.items() if x['state'] in ('results','empty','partial')}
    if any(router.source_enabled(p) for p in progress.busy.intersection(getattr(router,'sources',{}))-completed):
        result['busy']=True
    return result


async def monitor(job):
    task=asyncio.create_task(execute(job))
    try:
        started=time.monotonic()
        while not task.done():
            await asyncio.wait([task],timeout=TTL/4)
            if task.done(): break
            if time.monotonic()-started>=MAX_SECONDS:
                raise TimeoutError()
            with requests.transaction() as db:
                if not pulse(db,job['request'],job['token'],time.time()):
                    raise LostLease()
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)


async def worker(stop):
    owner='local-'+uuid.uuid4().hex
    due=0
    while not stop.is_set():
        job=None
        try:
            if requests.local_router and requests.stages.local_search_enabled():
                profiles=None
                if time.time()>=due and requests.load_profiles:
                    with requests.transaction() as db:
                        need_profiles=requests.stages.settings(db)['quote'] and recovery.needs_profiles(db,time.time())
                    if need_profiles:
                        try:
                            profiles=await requests.load_profiles()
                        except Exception:
                            logging.exception('No se pudo validar el contexto para reactivar las búsquedas')
                if not requests.stages.local_search_enabled():
                    continue
                with requests.transaction() as db:
                    now=time.time()
                    if now>=due:
                        sweep(db,now,profiles)
                        due=now+15
                    if requests.stages.settings(db)['quote']:
                        job=reserve(db,owner,now)
                if job:
                    try:
                        result=await monitor(job)
                    except LostLease:
                        continue
                    except Exception as exc:
                        logging.exception('Búsqueda local interrumpida')
                        result=dict(books=[],sources={'worker':dict(error=type(exc).__name__)})
                    with requests.transaction() as db:
                        finish(db,job,result,time.time())
                    continue
        except Exception:
            logging.exception('Error de cola local, se recuperará al vencer la reserva')
        try:
            await asyncio.wait_for(stop.wait(),timeout=2)
        except asyncio.TimeoutError:
            pass


def notify():
    from arepo_email_trigger import send_trigger,configured,DeliveryUncertain
    if not configured(): return
    with requests.transaction() as db:
        recovery.setup(db)
        rows=db.execute("""SELECT r.id AS request,coalesce(q.state,'identify') AS status,n.created
             FROM quote_notices n JOIN customer_requests r ON r.id=n.request
             LEFT JOIN local_quotes q ON q.request=r.id
             WHERE n.state='pending' AND n.created<=strftime('%s','now')-30 AND n.retry<=? AND r.state IN ('received','searching')
             AND (q.request IS NULL OR q.state NOT IN ('queued','running','obsolete'))
             AND NOT EXISTS(SELECT 1 FROM search_recovery s WHERE s.request=r.id AND s.action='review')
             ORDER BY q.state='candidate' DESC,n.created LIMIT 10""",(time.time(),)).fetchall()
        flags=requests.stages.settings(db)
        rows=[r for r in rows if flags['intake' if r['status']=='identify' else 'quote']]
        if not rows: return
        keys=[(r['request'],) for r in rows]
        db.executemany("UPDATE quote_notices SET state='uncertain' WHERE request=?",keys)
    try:
        event='local:'+','.join(f"{r['request']}:{r['created']}" for r in rows)
        ok=all(requests.stages.enabled('intake' if r['status']=='identify' else 'quote') for r in rows) and send_trigger(
            dict(id=event,quotes=[dict(request=r['request'], status=r['status']) for r in rows]))
    except DeliveryUncertain:
        return
    except Exception:
        ok=False
    with requests.transaction() as db:
        db.executemany("UPDATE quote_notices SET state=?,retry=? WHERE request=?",
                       [('sent' if ok else 'pending',time.time()+300,k) for k, in keys])
    return True
