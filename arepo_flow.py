"""Local operational state. Never replay an external send on a timer."""
import sqlite3,asyncio,json,logging,os,re,time
from pathlib import Path
from fastapi import HTTPException
import arepo_requests as jobs


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS flow_retry(
        request TEXT PRIMARY KEY, tries INTEGER, due REAL, reason TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS flow_notice(
        event TEXT PRIMARY KEY, created REAL, state TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS flow_outcome(
        request TEXT PRIMARY KEY, sale TEXT UNIQUE, reason TEXT, recorded REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS flow_snapshot(
        request TEXT PRIMARY KEY, original TEXT, checked REAL)""")


def ensure_open(db,key):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='flow_outcome'").fetchone():
        if db.execute("SELECT 1 FROM flow_outcome WHERE request=?",(key,)).fetchone():
            raise HTTPException(409,'Solicitud con resultado registrado. Comprueba el cierre.')


def cross_channel(profiles):
    from arepo_evidence import PAGE_ID,STORE,link,public_match
    from arepo_public import includes,plain
    with jobs.transaction(read=True) as db:
        rows=[dict(r) for r in db.execute("SELECT * FROM delivery_ready")]
        sources={c['id']:dict(c) for c in db.execute("SELECT * FROM ad_comments WHERE own=0 AND parent=''")}
    for row in rows:
        try:
            event=json.loads(row['details'])['event'].split(':',2)
            if event[:2]!=[PAGE_ID,row['conversation']] or row['public_url']!=STORE+row['book_id']+'/':
                continue
            public=row['conversation'].startswith('fb-')
            chats=[p['meta'] for k,p in profiles['clients'].items() if (c:=p.get('meta',{}))
                   and c.get('page_id')==PAGE_ID and str(c.get('thread_id','')).isdigit()
                   and k==f"meta:{PAGE_ID}:{c['thread_id']}" and jobs.normalized(c.get('name') or '')==jobs.normalized(row['customer'])
                   and (event[2] in c.get('comment_ids',[]) if public else c['thread_id']==row['conversation'])]
            if len(chats)!=1: continue
            chat=chats[0]
            ids=[cid for cid in chat.get('comment_ids',[]) if cid in sources
                 and jobs.normalized(sources[cid]['author'])==jobs.normalized(row['customer'])
                 and includes(plain(sources[cid]['body']),row['title'])]
            if len(ids)!=1 or public and ids[0]!=event[2]: continue
            cid=ids[0]
            ms=chat.get('messages',[])
            anchors=[i for i,m in enumerate(ms) if m.get('role')=='user' and re.fullmatch(r'mid\.\S+',m.get('id',''))
                     and includes(m.get('content',''),row['title']) and (public or m['id']==event[2])]
            if public and len(anchors)>1:
                anchors=[i for i in anchors if jobs.normalized(ms[i]['content']).strip(' .!?¡¿')==plain(sources[cid]['body']).strip(' .!?¡¿')]
            if len(anchors)!=1: continue
            book=json.loads(row['result'])
            with jobs.transaction() as db:
                current=jobs.get(db,row['id'])
                if any(current[k]!=row[k] for k in ('state','details','conversation','result','public_url')): continue
                if not db.execute("SELECT 1 FROM publication_outbox WHERE state='verified' AND book_id=?",(row['book_id'],)).fetchone(): continue
                if public:
                    tail=ms[anchors[0]+1:]
                    while tail and jobs.acknowledgement(row,tail[0]): tail=tail[1:]
                    expected=jobs.quote_text(book,row['public_url'])
                    hits=[i for i,m in enumerate(tail) if m.get('role')=='assistant' and re.fullmatch(r'mid\.\S+',m.get('id',''))
                          and jobs.quote_matches(m.get('content',''),expected,row)]
                    if len(hits)!=1: continue
                    tail=tail[:hits[0]+1]
                    photos=jobs.arepo_album.album(book)
                    tail,_=jobs.arepo_album.context(tail,len(photos),book)
                    if len(tail)!=len(photos)+1: continue
                    if any(m.get('role') not in ('attachment','assistant') or not m.get('image_attachment') or
                           not re.fullmatch(r'mid\.\S+',m.get('id','')) for m in tail[:-1]): continue
                    if len(set(m['id'] for m in tail))!=len(tail): continue
                    mid=tail[-1]['id']
                    if db.execute("SELECT 1 FROM delivery_links WHERE message=? UNION SELECT 1 FROM customer_requests WHERE proof=?",(mid,mid)).fetchone(): continue
                    for i,m in enumerate(tail[:-1]):
                        db.execute('INSERT INTO photo_receipts VALUES(?,?,?,?,?)',(row['id'],i,chat['thread_id'],m['id'],time.time()))
                    link(db,row,mid,tail[-1]['content'])
                else:
                    hits=[m for m in db.execute("SELECT * FROM ad_comments WHERE parent=? AND own=1",(cid,))
                          if m['id'].isdigit() and jobs.normalized(m['author'])=='los libros de la buena memoria'
                          and public_match(m['body'],book,row['public_url'])]
                    if len(hits)!=1: continue
                    link(db,row,hits[0]['id'],hits[0]['body'],cid)
                db.execute("UPDATE customer_requests SET details=json_set(details,'$.verified_thread',?,'$.verified_comment',?) WHERE id=?",
                           (chat['thread_id'],cid,row['id']))
        except (ValueError,KeyError,TypeError,HTTPException,sqlite3.IntegrityError):
            logging.warning('AREPO cross-channel review %s',row['id'])


def retry(key,reason):
    with jobs.transaction() as db:
        setup(db)
        old=db.execute('SELECT tries FROM flow_retry WHERE request=?',(key,)).fetchone()
        tries=(old[0] if old else 0)+1
        db.execute("INSERT OR REPLACE INTO flow_retry VALUES(?,?,?,?)",
                   (key,tries,time.time()+min(3600,60*2**min(tries-1,6)),str(reason)[:240]))


async def retry_one():
    import arepo_evidence as e
    with jobs.transaction() as db:
        setup(db)
        db.execute('DELETE FROM flow_retry WHERE request NOT IN (SELECT id FROM delivery_ready)')
        for rec in db.execute('''SELECT r.id,c.reason FROM delivery_ready r JOIN reconciliation c ON c.request=r.id
              WHERE r.conversation NOT LIKE 'fb-%' AND NOT EXISTS(SELECT 1 FROM flow_retry WHERE request=r.id)'''):
            if technical(rec['reason']):
                db.execute('INSERT OR IGNORE INTO flow_retry VALUES(?,0,0,?)',(rec['id'],rec['reason']))
        item=db.execute("""SELECT f.request,r.conversation,f.reason FROM flow_retry f JOIN delivery_ready r ON r.id=f.request
            WHERE due<=? ORDER BY due LIMIT 1""",(time.time(),)).fetchone()
        if not item:return
        key=item[0]
        db.execute("UPDATE flow_retry SET due=? WHERE request=?",(time.time()+120,key))
    try:
        if item[2]=='catalog_unavailable':
            await asyncio.to_thread(refresh_catalog,[key])
        if item[1].startswith('fb-'):
            await e.public_reconcile(key)
        else:
            await e.check(key)
    except HTTPException as exc:
        if exc.status_code==503:return
        if technical(exc.detail):
            with jobs.transaction(read=True) as db:
                pending=db.execute('SELECT due FROM flow_retry WHERE request=?',(key,)).fetchone()
            if pending and pending[0]<=time.time()+120 and not item[1].startswith('fb-') and not exc.detail.startswith('Registro pendiente'):
                retry(key,exc.detail)
            return
    with jobs.transaction() as db:
        db.execute('DELETE FROM flow_retry WHERE request=?',(key,))


def technical(reason):
    return str(reason).startswith(('[timeout]','[queue_timeout]','[reader_offline]','[dom_changed]',
        '[reader_error]','[selector_missing]','[thread_incomplete]','Registro pendiente. Actualiza Meta','Actualiza la conversación de Meta'))


def validated(book,doc):
    from promotions import promotional_price
    from arepo_match import words,isbn,authors,edition
    if (not doc or doc.get('availability') is not True or doc.get('supplierAvailability') is False
        or doc.get('priceIncludesShipping') is not True or int(doc.get('stock') or 0)<1
        or doc.get('currency','MXN')!='MXN' or words(book['title'])!=words(doc.get('title'))
        or not authors(book['author'],doc.get('author'))
        or (doc.get('edition') and not edition(book.get('edition',''),doc['edition'],doc.get('editorial'),doc.get('year')))
        or (book.get('isbn') and isbn(book['isbn'])!=isbn(doc.get('isbn')))):
        raise HTTPException(409,'Verifica ejemplar, existencia y envío antes de cotizar.')
    price=promotional_price(doc)
    if not price.is_finite() or price<=0 or price!=int(price):
        raise HTTPException(409,'Verifica el precio final.')
    raw=jobs.normalized(doc.get('delivery') or '')
    interval=re.fullmatch(r'(?:de |entre )?(\d+)(?:\s*(?:a|y|-)\s*(\d+))?\s*(dias?|semanas?|mes(?:es)?)(?:\s+(habiles|hab\.?|naturales))?\.?',raw)
    if not interval:
        raise HTTPException(409,'Confirma el plazo en días antes de cotizar.')
    lo,hi,unit,kind=interval.groups()
    lo,hi=int(lo),int(hi or lo)
    if not 1<=lo<=hi<=365:
        raise HTTPException(409,'Plazo de entrega inválido.')
    if unit.startswith('dia') and not kind:
        if (lo,hi)!=(book['delivery_from'],book['delivery_to']) or not book['delivery_unit'].startswith('días'):
            raise HTTPException(409,'Confirma si el plazo corresponde a días hábiles o naturales.')
        unit=book['delivery_unit']
    elif unit.startswith('dia'):
        unit='días hábiles' if kind.startswith('hab') else 'días naturales'
    else:
        unit='semanas' if unit.startswith('semana') else 'meses'
    description=book.get('description','')
    if re.search(r'\b(?:llega|entrega|env[ií]o|arrives?|delivery)\b',description,re.I):
        description=''
    return dict(book,price=int(price),stock=int(doc['stock']),delivery_from=lo,delivery_to=hi,
                delivery_unit=unit,description=description)


def refresh_catalog(keys,verify_only=False):
    from firestore_catalog import catalog_writer
    with jobs.transaction(read=True) as db:
        rows=[jobs.get(db,key) for key in keys]
    checked=[]
    for row in rows:
        if row['state']=='sent':continue
        try:
            doc=catalog_writer.db.collection(os.getenv('FIREBASE_CATALOG_COLLECTION','books')).document(row['book_id']).get(timeout=8,retry=None).to_dict()
            checked.append((row,validated(json.loads(row['result']),doc)))
        except HTTPException:
            raise
        except Exception as exc:
            retry(row['id'],'catalog_unavailable')
            raise HTTPException(503,'No se pudo actualizar la ficha. No envíes la cotización.') from exc
    with jobs.transaction() as db:
        setup(db)
        for row,book in checked:
            current=jobs.get(db,row['id'])
            if current['state'] not in ('published','notified') or any(current[k]!=row[k] for k in ('result','book_id','conversation','public_url')):
                raise HTTPException(409,'Cambió la solicitud. Vuelve a consultar.')
            if verify_only:
                before=json.loads(current['result'])
                if any(before.get(field)!=book.get(field) for field in ('price','stock','delivery_from','delivery_to','delivery_unit')):
                    raise HTTPException(409,'Cambió precio, stock o plazo. Revalida con el proveedor y actualiza la ficha antes de enviar.')
                continue
            db.execute("""INSERT INTO flow_snapshot VALUES(?,?,?) ON CONFLICT(request) DO UPDATE SET checked=excluded.checked""",
                       (row['id'],row['result'],time.time()))
            db.execute("UPDATE customer_requests SET result=? WHERE id=?",(json.dumps(book,ensure_ascii=False),row['id']))


def followup():
    # The continuity release has its own direct Meta dispatcher. Never run both.
    import sys
    if 'arepo_followups' in sys.modules:
        return
    from arepo_email_trigger import configured,send_trigger
    if not configured():return
    flags=json.loads(Path(__file__).with_name('meta_monitor.json').read_text(encoding='utf8'))
    if not flags.get('enabled') or not flags.get('auto_send_enabled'):return
    stages=getattr(jobs,'stages',None)
    if stages and not (stages.enabled('intake') and stages.enabled('quote')):return
    now=time.time()
    with jobs.transaction() as db:
        setup(db)
        batch=list(db.execute("""SELECT id,conversation,json_extract(details,'$.event') event FROM customer_requests r
          WHERE origin='messenger' AND state IN ('received','searching') AND title!='' AND received BETWEEN ? AND ?
          AND lower(details) NOT LIKE '%no enviar%'
          AND NOT EXISTS(SELECT 1 FROM flow_outcome WHERE request=r.id)
          AND NOT EXISTS(SELECT 1 FROM flow_notice n JOIN customer_requests b ON json_extract(b.details,'$.event')=n.event
              WHERE b.conversation=r.conversation AND n.created>strftime('%s','now')-86400)
          AND NOT EXISTS(SELECT 1 FROM flow_notice n WHERE n.event=json_extract(r.details,'$.event'))
          AND NOT EXISTS(SELECT 1 FROM customer_requests b WHERE b.conversation=r.conversation AND
              (b.received>r.received OR b.state IN ('published','notified','sent','closed','review','cancelled')))
          GROUP BY conversation ORDER BY received LIMIT 5""",(now-86400,now-7200)))
        batch=[r for r in batch if r['conversation'] not in flags.get('excluded_thread_ids',[])]
        if not batch:return
        db.executemany("INSERT INTO flow_notice VALUES(?,?,'uncertain')",[(r['event'],now) for r in batch])
    ok=send_trigger(dict(id='progress:'+','.join(r['id'] for r in batch),progress=[r['id'] for r in batch]))
    with jobs.transaction() as db:
        db.executemany('UPDATE flow_notice SET state=? WHERE event=?',[('notified' if ok else 'failed',r['event']) for r in batch])
