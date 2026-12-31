"""Read-only Meta retry and strict proof matching across linked channels.

A retry never releases delivery fences, reserves an attempt, or sends a message.
Names alone are never enough to link a public comment and a private thread.
"""
import json
import re
import time
from fastapi import HTTPException
from arepo_public import includes, plain


TECHNICAL = {'timeout','dom_changed','queue_timeout','reader_offline','reader_error','private_read_timeout','private_reader_error'}
MAX_ATTEMPTS = 8


def _setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS reconcile_retries(
        request TEXT PRIMARY KEY, channel TEXT NOT NULL, reason TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL, updated REAL NOT NULL)""")


def _exists(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reconcile_retries'").fetchone())


def reason_code(exc):
    headers=getattr(exc,'headers',None) or {}
    if headers.get('X-Arepo-Reason'):
        return headers['X-Arepo-Reason']
    return ''


def queue(db,key,channel,code):
    if code not in TECHNICAL or channel not in ('facebook','messenger'):
        return
    _setup(db)
    now=time.time()
    db.execute("""INSERT INTO reconcile_retries VALUES(?,?,?,0,?,?)
        ON CONFLICT(request) DO UPDATE SET reason=excluded.reason,updated=excluded.updated""",
        (key,channel,code,now+60,now))


def clear(db,key):
    if _exists(db):
        db.execute('DELETE FROM reconcile_retries WHERE request=?',(key,))


def entries(db):
    if not _exists(db):
        return []
    return [dict(x, status='manual_review' if x['attempts']>=MAX_ATTEMPTS else 'scheduled')
            for x in db.execute("""SELECT q.* FROM reconcile_retries q
        JOIN delivery_ready r ON r.id=q.request ORDER BY q.due,q.request""")]


def take(db):
    if not _exists(db):
        return None
    now=time.time()
    db.execute("DELETE FROM reconcile_retries WHERE request NOT IN (SELECT id FROM delivery_ready)")
    row=db.execute("""SELECT * FROM reconcile_retries WHERE due<=? AND attempts<?
        ORDER BY due,request LIMIT 1""",(now,MAX_ATTEMPTS)).fetchone()
    if not row:
        return None
    # Advance due before leaving the transaction: simultaneous workers cannot retry twice.
    attempts=row['attempts']+1
    db.execute("UPDATE reconcile_retries SET attempts=?,due=?,updated=? WHERE request=?",
        (attempts,now+min(3600,60*2**attempts),now,row['request']))
    return dict(row,attempts=attempts)


async def retry_one():
    import arepo_requests as jobs
    import arepo_evidence as evidence
    with jobs.transaction() as db:
        row=take(db)
    if not row:
        return False
    key=row['request']
    try:
        if row['channel']=='facebook':
            await evidence.public_reconcile(key)
        else:
            await evidence.check(key)
    except HTTPException as exc:
        if reason_code(exc) in TECHNICAL:
            return True  # due/backoff advanced already; no uncertain action retried.
        with jobs.transaction() as db:
            clear(db,key)
    else:
        with jobs.transaction() as db:
            clear(db,key)
    return True


def _profile(profiles,thread,name):
    from arepo_evidence import PAGE_ID
    from arepo_requests import normalized
    if not thread.isdigit():
        return None
    p=profiles.get('clients',{}).get(f'meta:{PAGE_ID}:{thread}')
    if not p:
        return None
    c=p.get('meta') or {}
    if (str(c.get('thread_id'))!=thread or str(c.get('page_id'))!=PAGE_ID
            or not name or normalized(str(c.get('name') or ''))!=normalized(name)):
        return None
    return c


def _root(db,cid,name):
    from arepo_requests import normalized
    if not isinstance(cid,str) or not cid.isdigit():
        return None
    root=db.execute("SELECT * FROM ad_comments WHERE id=? AND own=0 AND parent=''",(cid,)).fetchone()
    return root if root and name and normalized(root['author'])==normalized(name) else None


def _links(db,row,profiles):
    """A concrete Meta comment_ids relation plus the same named author."""
    from arepo_evidence import PAGE_ID
    thread=row['conversation']
    info=json.loads(row['details'])
    event=info.get('event','').split(':',2)
    if len(event)!=3 or event[:2]!=[PAGE_ID,thread]:
        return None, []
    name=row['customer']
    if thread.startswith('fb-'):
        cid=thread[3:]
        root=_root(db,cid,name)
        if (not root or event[2]!=cid or re.findall(r'\bcomment_id\b[\s:=#]*(\d+)\b',info.get('preferences',''))!=[cid]):
            return None,[]
        hits=[]
        for p in profiles.get('clients',{}).values():
            chat=p.get('meta') or {}
            if cid in chat.get('comment_ids',[]):
                candidate=_profile(profiles,str(chat.get('thread_id') or ''),name)
                if candidate:
                    hits.append(candidate)
        # More than one associated private profile is an identity conflict.
        return (hits[0] if len(hits)==1 else None),[root]
    chat=_profile(profiles,thread,name)
    if not chat:
        return None,[]
    roots=[]
    for cid in dict.fromkeys(chat.get('comment_ids',[])):
        root=_root(db,cid,name)
        if root:
            roots.append(root)
    return chat,roots


def _verified(db,row):
    from arepo_evidence import STORE
    return (row['origin']=='messenger' and row['state'] in ('published','notified')
        and row['book_id'] and row['public_url']==STORE+row['book_id']+'/'
        and db.execute("SELECT 1 FROM publication_outbox WHERE book_id=? AND state='verified'",(row['book_id'],)).fetchone())


def _exact(row,body):
    import arepo_requests as jobs
    try:
        book=json.loads(row['result'])
        expected=jobs.quote_text(book,row['public_url'])
        return jobs.quote_matches(body,expected,row)
    except (ValueError,KeyError,TypeError):
        return False


def _public_exact(row,body):
    """Pair the price and duration only with the exact linked product."""
    import arepo_requests as jobs
    from arepo_evidence import STORE,public_match
    try:
        book=json.loads(row['result'])
        if not public_match(body,book,row['public_url']):
            return False
        text=jobs.normalize_quote_text(body)
        target=row['public_url']
        before=text.split(target,1)[0]
        part=re.split(r'https?://\S+',before)[-1]+' '+target
        return jobs.arepo_terms.essential(part,row,book) or _exact(row,text)
    except (ValueError,KeyError,TypeError):
        return False


def _prior_quote(row,body):
    # A different amount/edition is NOT proof of this quote. It is a veto.
    return (row['public_url'] in body or
            (includes(body,row['title']) and bool(re.search(r'\$\s*\d',body))))


def _record(db,row,mid,body,channel,parent,thread):
    import arepo_requests as jobs
    from arepo_evidence import link
    # One exact quote for one book, even if there are two channel requests. A
    # repeated receipt is a merged duplicate, not another conversion.
    if db.execute('SELECT 1 FROM delivery_links WHERE request=?',(row['id'],)).fetchone():
        # This state is inconsistent; never overwrite a previously recorded receipt.
        return False
    prior=db.execute("""SELECT r.* FROM customer_requests r LEFT JOIN delivery_links d ON d.request=r.id
        WHERE r.id!=? AND r.state IN ('sent','merged')
        AND (r.proof=? OR d.message=?)""",(row['id'],mid,mid)).fetchall()
    if prior:
        # A MID is globally unique. Reject an unrelated customer or product,
        # and merge only into the one canonical delivered request.
        if any(p['book_id']!=row['book_id'] or jobs.normalized(p['customer'] or '')!=jobs.normalized(row['customer'] or '')
               or p['conversation'] not in (row['conversation'],thread,'fb-'+parent if parent else '')
               for p in prior):
            return False
        prior=[p for p in prior if p['state']=='sent']
        if len(prior)!=1 or jobs.normalized(prior[0]['customer'] or '')!=jobs.normalized(row['customer'] or ''):
            return False
        if prior[0]['conversation'] not in (row['conversation'],thread,'fb-'+parent if parent else ''):
            return False
        db.execute('INSERT INTO delivery_links VALUES(?,?,?,?,?)',(row['id'],mid,parent,channel,body))
        db.execute("UPDATE customer_requests SET state='merged',responded=?,error='' WHERE id=?",(time.time(),row['id']))
        db.execute("DELETE FROM reconciliation WHERE request=?",(row['id'],))
        db.execute("DELETE FROM delivery_fence WHERE request=?",(row['id'],))
        clear(db,row['id'])
        return True
    # Never infer missing photo receipts: the actual outbound quote is enough
    # to stop duplicate delivery, not to claim any unobserved photo was sent.
    link(db,row,mid,body,parent)
    clear(db,row['id'])
    return True


def inspect(db,row,profiles):
    """Return done, conflict, or none; only linked exact outgoing proof can write."""
    import arepo_requests as jobs
    if not _verified(db,row):
        return 'none'
    chat,roots=_links(db,row,profiles)
    candidates=[]
    conflict=False
    is_public=row['conversation'].startswith('fb-')
    if chat:
        messages=chat.get('messages',[])
        for m in messages:
            mid=m.get('id','')
            body=m.get('content') or ''
            if m.get('role')!='assistant' or not re.fullmatch(r'mid\.\S+',mid):
                continue
            if sum(n.get('id')==mid for n in messages)!=1:
                continue
            if _exact(row,body):
                candidates.append((mid,body,'messenger','',str(chat['thread_id'])))
            elif is_public and _prior_quote(row,body):
                conflict=True
    for root in roots:
        cid=root['id']
        for m in db.execute("SELECT * FROM ad_comments WHERE parent=? AND own=1",(cid,)):
            if not m['id'].isdigit() or m['id']==cid or jobs.normalized(m['author'])!='los libros de la buena memoria':
                continue
            if _public_exact(row,m['body']):
                candidates.append((m['id'],m['body'],'facebook',cid,str(chat['thread_id']) if chat else ''))
            elif not is_public and _prior_quote(row,m['body']):
                conflict=True
    if len(candidates)>1:
        # Multiple real quotes are not a safe one-to-one reconciliation.
        return 'conflict'
    if len(candidates)==1:
        return 'done' if _record(db,row,*candidates[0]) else 'conflict'
    return 'conflict' if conflict else 'none'


def reconcile_profiles(profiles):
    import arepo_requests as jobs
    with jobs.transaction() as db:
        rows=[dict(r) for r in db.execute("SELECT * FROM delivery_ready")]
        for row in rows:
            try:
                outcome=inspect(db,row,profiles)
            except (ValueError,KeyError,TypeError):
                continue
            if outcome=='conflict':
                db.execute("INSERT OR REPLACE INTO reconciliation VALUES(?,?)",
                    (row['id'],'Hay una cotizacion previa o evidencia ambigua en Meta. No reenviar.'))


def check_request(db,row,profiles):
    status=inspect(db,row,profiles)
    if status=='conflict':
        raise HTTPException(409,'Hay una cotizacion previa o evidencia ambigua en Meta. No reenviar.')
    return status=='done'
