"""Local pilot. Keep supplier terms and conversation identifiers off the public catalog."""
import json
import re
import sqlite3
import time
import uuid
import unicodedata
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Literal
from fastapi import APIRouter, HTTPException, Request, Depends
from pydantic import BaseModel, Field
import arepo_offers as offers
from arepo_routing import plan
from product_images import image_urls

DB = Path(__file__).parent / 'logs' / 'customer_requests.sqlite3'


@contextmanager
def transaction(*, read=False):
    DB.parent.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(DB, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        if db.execute('PRAGMA journal_mode').fetchone()[0]!='wal':
            db.execute('PRAGMA journal_mode=WAL')
        with db:
            if db.execute('PRAGMA user_version').fetchone()[0]>=9:
                if read:
                    db.execute('PRAGMA query_only=ON')
                db.execute('BEGIN' if read else 'BEGIN IMMEDIATE')
                yield db
                return
            db.execute('BEGIN IMMEDIATE')
            if db.execute('PRAGMA user_version').fetchone()[0]>=8:
                offers.migrate(db)
                db.execute('PRAGMA user_version=9')
                yield db
                return
            if not db.execute('PRAGMA user_version').fetchone()[0]:
                db.execute("""CREATE TABLE customer_requests(
                    id TEXT PRIMARY KEY, origin TEXT, conversation TEXT, customer TEXT,
                    title TEXT, details TEXT, state TEXT DEFAULT 'received',
                    received REAL, started REAL, found REAL, published REAL, responded REAL,
                    result TEXT, book_id TEXT, public_url TEXT, proof TEXT UNIQUE,
                    attempts INTEGER DEFAULT 0, error TEXT DEFAULT '')""")
                db.execute('CREATE TABLE events(origin TEXT, event TEXT, request TEXT, PRIMARY KEY(origin,event))')
                db.execute("""CREATE TABLE publication_outbox(book_id TEXT PRIMARY KEY, payload TEXT,
                    state TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0, retry REAL DEFAULT 0,
                    error TEXT DEFAULT '', writes INTEGER DEFAULT 0)""")
                db.execute('PRAGMA user_version=1')
            if db.execute('PRAGMA user_version').fetchone()[0] == 1:
                db.execute('''CREATE TABLE photo_receipts(request TEXT, position INTEGER,
                    conversation TEXT, message TEXT, confirmed REAL,
                    PRIMARY KEY(request,position), UNIQUE(conversation,message))''')
                db.execute('PRAGMA user_version=2')
            db.execute("""CREATE TABLE IF NOT EXISTS event_books(event TEXT,signature TEXT,request TEXT,
                         PRIMARY KEY(event,signature))""")
            db.execute("CREATE TABLE IF NOT EXISTS merged_events(id TEXT PRIMARY KEY, event TEXT, target TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS reconciliation(request TEXT PRIMARY KEY, reason TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS delivery_links(request TEXT PRIMARY KEY,
                message TEXT NOT NULL, parent TEXT, channel TEXT NOT NULL, evidence TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS ad_comments(id TEXT PRIMARY KEY,parent TEXT,
                author TEXT,body TEXT,own INTEGER,observed REAL)""")
            db.execute('CREATE INDEX IF NOT EXISTS requests_queue ON customer_requests(state,received)')
            db.execute('CREATE INDEX IF NOT EXISTS comment_thread ON ad_comments(parent,own)')
            db.execute('CREATE TABLE IF NOT EXISTS comment_routes(cid TEXT PRIMARY KEY,url TEXT,checked REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS public_claims(request TEXT PRIMARY KEY,cid TEXT,created REAL)')
            # Live queues share the transaction that changes request state.
            db.execute("CREATE VIEW IF NOT EXISTS search_ready AS SELECT * FROM customer_requests WHERE state='received'")
            db.execute("CREATE VIEW IF NOT EXISTS delivery_ready AS SELECT * FROM customer_requests WHERE state IN ('published','notified') AND origin='messenger' AND public_url IS NOT NULL")
            db.execute("""CREATE TABLE IF NOT EXISTS local_quotes(request TEXT PRIMARY KEY,
                criteria TEXT,created REAL,state TEXT DEFAULT 'queued',result TEXT DEFAULT '{}',checked REAL)""")
            import arepo_leases
            arepo_leases.migrate(db)
            repair_public(db)
            offers.migrate(db)
            db.execute('PRAGMA user_version=9')
            yield db
    finally:
        db.close()


class Intake(BaseModel):
    origin: Literal['messenger','deep']
    event: str = Field(min_length=1, max_length=250)
    conversation: str = ''
    customer: str = ''
    title: str = ''
    author: str = ''
    isbn: str = ''
    language: str = ''
    edition: str = ''
    preferences: str = ''
    parent: str = ''


def get(db, key):
    row = db.execute('SELECT * FROM customer_requests WHERE id=?', (key,)).fetchone()
    if not row:
        raise HTTPException(404, 'Solicitud desconocida')
    result=dict(row)
    if result['state']=='sent' and not result['proof']:
        link=db.execute('SELECT message FROM delivery_links WHERE request=?',(key,)).fetchone()
        if link: result['proof']=link[0]
    return result


def normalized(text):
    return ' '.join(''.join(c for c in unicodedata.normalize('NFD',text.casefold())
                            if not unicodedata.combining(c)).split())


def identity(body):
    return json.dumps([normalized(v) for v in (body.title,body.author,body.isbn,body.edition,body.language)])


class BookIntent(BaseModel):
    title: str = Field(min_length=1,max_length=500,pattern=r'\S')
    author: str = ''
    isbn: str = ''
    edition: str = ''
    language: str = ''


def public_origin(body):
    from scrappers.meta_inbox import PAGE_ID
    if body.origin!='messenger':
        return body
    parts=body.event.split(':')
    if len(parts)!=3 or parts[0]!=PAGE_ID or not parts[2].isdigit():
        return body
    cid=parts[2]
    if parts[1]!=body.conversation or body.conversation not in (cid,'fb-'+cid):
        return body
    ids=re.findall(r'\bcomment_id\b[\s:=#]*(\d+)\b',body.preferences)
    if ids and ids!=[cid]:
        raise HTTPException(409,'Identificadores públicos contradictorios.')
    if not ids and body.conversation==cid:
        return body
    return body.model_copy(update=dict(event=f'{PAGE_ID}:fb-{cid}:{cid}',conversation='fb-'+cid,
        preferences=body.preferences if ids else f'comment_id {cid}; '+body.preferences))


def repair_public(db):
    # A legacy import used the same numeric ID as both the conversation and the event.
    rows=db.execute("""SELECT r.* FROM customer_requests r JOIN ad_comments a ON a.id=r.conversation
        WHERE r.origin='messenger' AND a.own=0 AND r.state IN ('received','searching','pending_publication','published','notified')
        AND r.proof IS NULL AND json_extract(r.details,'$.messenger_mid') IS NULL
        AND NOT EXISTS(SELECT 1 FROM photo_receipts WHERE request=r.id)
        AND NOT EXISTS(SELECT 1 FROM delivery_links WHERE request=r.id)
        AND NOT EXISTS(SELECT 1 FROM public_claims WHERE request=r.id)""").fetchall()
    for row in rows:
        d=json.loads(row['details'])
        old=Intake(**d)
        new=public_origin(old)
        if old.event==new.event or old.conversation!=row['conversation']: continue
        source=db.execute('SELECT author FROM ad_comments WHERE id=?',(old.conversation,)).fetchone()
        if not row['customer'] or normalized(source[0])!=normalized(row['customer']): continue
        if db.execute("""SELECT 1 FROM event_books a JOIN event_books b ON a.signature=b.signature
            WHERE a.request=? AND b.event=? AND b.request!=a.request""",(row['id'],new.event)).fetchone():
            continue
        existing=db.execute("SELECT r.conversation FROM events e JOIN customer_requests r ON e.request=r.id WHERE e.event=? AND e.origin='messenger'",(new.event,)).fetchone()
        if existing and existing[0]!=new.conversation: continue
        db.execute("INSERT OR IGNORE INTO events VALUES('messenger',?,?)",(new.event,row['id']))
        db.execute("""INSERT OR IGNORE INTO event_books SELECT ?,signature,request FROM event_books
            WHERE event=? AND request=?""",(new.event,old.event,row['id']))
        d.update(event=new.event,conversation=new.conversation,legacy_event=old.event)
        db.execute("UPDATE customer_requests SET conversation=?,details=? WHERE id=?",
                   (new.conversation,json.dumps(d),row['id']))


def register_one(db, body):
    body=public_origin(body)
    # A public comment can initially lack the Messenger profile ID.
    if body.origin=='messenger' and 'comment_id' in body.preferences:
        cid=body.event.split(':')[-1]
        if cid.isdigit():
            alias=db.execute("SELECT event,request FROM events WHERE origin='messenger' AND event=?",
                (body.event.split(':')[0]+':fb-'+cid+':'+cid,)).fetchone()
            if alias:
                linked=get(db,alias['request'])
                canonical=json.loads(linked['details'])['event']
                if body.conversation not in ('fb-'+cid,linked['conversation']) and linked['conversation']!='fb-'+cid:
                    raise HTTPException(409,'Comentario vinculado a otro destinatario')
                body=body.model_copy(update={'conversation':linked['conversation'],'event':canonical})
    existing = db.execute('SELECT request FROM events WHERE origin=? AND event=?',
                          (body.origin,body.event)).fetchone()
    if existing:
        original = get(db,existing[0])
        if original['conversation']!=body.conversation:
            raise HTTPException(409,'Evento de otra conversación')
        if body.origin!='messenger' or not body.title.strip():
            return original
    key=None
    signature = identity(body)
    if body.origin=='messenger' and body.title.strip():
        prior=db.execute('SELECT request FROM event_books WHERE event=? AND signature=?',
                         (body.event,signature)).fetchone()
        if prior:
            return get(db,prior[0])
        key=None
        for r in db.execute("SELECT * FROM customer_requests WHERE origin='messenger' AND conversation=? AND state!='superseded' AND title!='' ORDER BY received DESC",(body.conversation,)):
            old=Intake(**json.loads(r['details']))
            if identity(old.model_copy(update={'title':r['title']}))==signature and (
                old.event==body.event or r['state'] not in ('sent','cancelled','closed','review')):
                key=r['id']
                break
        if existing and not original['title'] and original['state'] in ('received','searching','clarification'):
            if key and original['state']=='received':
                db.execute('INSERT INTO merged_events VALUES(?,?,?)',(original['id'],body.event,key))
                db.execute('UPDATE events SET request=? WHERE request=?',(key,original['id']))
                db.execute("UPDATE customer_requests SET state='merged' WHERE id=?",(original['id'],))
            else:
                db.execute('UPDATE customer_requests SET title=?,details=? WHERE id=?',
                           (body.title,body.model_dump_json(),original['id']))
                key=original['id']
    if body.parent and not key:
        row=get(db,body.parent)
        if (row['origin'],row['conversation'])!=(body.origin,body.conversation):
            raise HTTPException(409,'El seguimiento corresponde a otra conversación')
        if not body.title or identity(Intake(**json.loads(row['details'])))==signature:
            key=body.parent
    if not key:
        key=uuid.uuid4().hex
        db.execute("""INSERT INTO customer_requests(id,origin,conversation,customer,title,details,received)
                      VALUES(?,?,?,?,?,?,?)""",(key,body.origin,body.conversation,body.customer,
                                              body.title,body.model_dump_json(),time.time()))
    db.execute('INSERT OR IGNORE INTO events VALUES(?,?,?)',(body.origin,body.event,key))
    if body.origin=='messenger' and body.title.strip():
        db.execute('INSERT INTO event_books VALUES(?,?,?)',(body.event,signature,key))
    return get(db,key)


def register(body: Intake):
    with transaction() as db:
        return register_one(db,body)


def local(request: Request):
    if request.client.host not in ('127.0.0.1','::1','testclient') or request.headers.get('origin','') not in (
        '', 'http://localhost:5173','http://127.0.0.1:5173'):
        raise HTTPException(403, 'Solo vendedor local')


router = APIRouter(prefix='/arepo/requests', dependencies=[Depends(local)])
router.post('')(register)


@router.post('/{key}/books')
def split_books(key:str, books:list[BookIntent]):
    if not 1<=len(books)<=100:
        raise HTTPException(422,'Indica entre 1 y 100 libros')
    with transaction() as db:
        row=get(db,key)
        if row['origin']!='messenger' or row['state'] in ('cancelled','closed'):
            raise HTTPException(409,'Solicitud no apta para separar libros')
        base=Intake(**json.loads(row['details']))
        alias=db.execute('SELECT event FROM merged_events WHERE id=?',(key,)).fetchone()
        if alias:
            base.event=alias[0]
        result={}
        for book in books:
            item=register_one(db,base.model_copy(update={**book.model_dump(),'parent':''}))
            result[item['id']]={k:item[k] for k in ('id','title','state')}
        return list(result.values())


@router.get('')
def board():
    with transaction(read=True) as db:
        return [dict(r) for r in db.execute("""SELECT r.id,customer,title,origin,r.state,received,started,
            found,published,responded,public_url,
            json_extract(details,'$.preferences') AS inquiry,
            json_extract(details,'$.event') AS source_event,
            (SELECT url FROM comment_routes WHERE cid=substr(r.conversation,4) AND r.conversation LIKE 'fb-%') AS comment_url,
            (SELECT state FROM local_quotes WHERE request=r.id) AS local_status,
            (SELECT a.id FROM ad_comments a WHERE a.own=1 AND a.parent!=''
                AND json_extract(r.details,'$.event') LIKE '%:'||a.parent
                AND instr(a.body,r.public_url)>0 LIMIT 1) AS public_reply,
            json_array_length(result,'$.image_urls') AS photo_count,
            (SELECT count(*) FROM photo_receipts WHERE request=r.id) AS photos_sent,r.attempts+coalesce(p.attempts,0) AS retries,
            coalesce(nullif(r.error,''),(SELECT reason FROM reconciliation WHERE request=r.id),p.error) AS error,json_extract(result,'$.price') AS price,
            json_extract(result,'$.title') AS book FROM customer_requests r
            LEFT JOIN publication_outbox p ON r.book_id=p.book_id WHERE r.state!='merged' ORDER BY received DESC""")]


@router.get('/metrics/weekly')
def weekly():
    with transaction(read=True) as db:
        return offers.weekly(db)


@router.get('/{key}')
def detail(key: str):
    with transaction(read=True) as db:
        row = get(db,key)
        job=db.execute('SELECT * FROM local_quotes WHERE request=?',(key,)).fetchone()
        local=dict(state=job['state'],checked=job['checked'],result=json.loads(job['result'])) if job else None
        if local:
            local['sources']=[dict(p,books=json.loads(p['books'])) for p in db.execute(
                'SELECT provider,state,books,error,updated FROM source_progress WHERE request=?',(key,))]
        if row['conversation'].startswith('fb-'):
            cid=row['conversation'][3:]
            route=db.execute('SELECT url FROM comment_routes WHERE cid=?',(cid,)).fetchone()
            row.update(channel='facebook',comment_id=cid,comment_url=route[0] if route else None)
        return {**row,'local_quote':local,'search_plan':plan(),'details':json.loads(row['details']), 'result':json.loads(row['result'] or 'null')}


@router.post('/{key}/resume-intake')
def resume_intake(key:str):
    import meta_intake
    with transaction() as db:
        meta_intake.setup(db)
        row=get(db,key)
        if row['state']!='review' or row['origin']!='messenger' or row['public_url'] or row['result']:
            raise HTTPException(409,'Revisa el estado de la solicitud.')
        if not db.execute("UPDATE meta_intake SET status='pending',retry=0 WHERE request=? AND status='review'",(key,)).rowcount:
            raise HTTPException(409,'No se puede repetir este aviso.')
        db.execute("UPDATE customer_requests SET state='received',error='' WHERE id=?",(key,))
    return {'ok':True}


@router.post('/{key}/triage')
def triage(key:str,body:dict):
    reason=str(body.get('reason') or '').strip()[:300]
    if not reason: raise HTTPException(422,'Falta el motivo')
    with transaction() as db:
        if get(db,key)['state']!='received':
            raise HTTPException(409,'Ya está en atención')
        db.execute("UPDATE customer_requests SET state='review',error=? WHERE id=?",(reason,key))
        return get(db,key)


# Claiming a search does not publish a book. AREPO verifies the candidate first.
local_router=None


@router.post('/{key}/local-quote')
def local_quote(key:str):
    with transaction() as db:
        row=get(db,key)
        if row['state']!='searching' or not local_router:
            raise HTTPException(409,'Revisa el estado de atención y el buscador local.')
        import arepo_leases
        data=arepo_leases.criteria(row)
        if not data:
            raise HTTPException(422,'Primero identifica título, autor o ISBN.')
        db.execute("DELETE FROM quote_leases WHERE request=? AND owner='arepo'",(key,))
        db.execute("DELETE FROM quote_notices WHERE request=? AND state!='uncertain' AND NOT EXISTS(SELECT 1 FROM local_quotes WHERE request=?)",(key,key))
        db.execute("INSERT OR IGNORE INTO local_quotes(request,criteria,created) VALUES(?,?,?)",
                   (key,json.dumps(data),time.time()))
        queued=db.execute('SELECT * FROM local_quotes WHERE request=?',(key,)).fetchone()
        sources=[dict(s) for s in db.execute('SELECT provider,state,error,updated FROM source_progress WHERE request=?',(key,))]
        return dict(state=queued['state'],result=json.loads(queued['result']),checked=queued['checked'],sources=sources)


async def quote_worker(stop):
    import arepo_leases
    await arepo_leases.worker(stop)


@router.post('/{key}/claim')
def claim(key: str):
    import arepo_leases as leases
    with transaction() as db:
        if get(db,key)['state'] not in ('received','clarification') or db.execute(
                "SELECT 1 FROM local_quotes WHERE request=?",(key,)).fetchone():
            raise HTTPException(409,'Ya está en atención')
        now=time.time()
        token=leases.grant(db,key,'arepo',now)
        db.execute("UPDATE customer_requests SET state='searching',started=?,attempts=attempts+1 WHERE id=?",
                   (now,key))
        return {**get(db,key), 'search_plan':plan(),'lease_token':token,'expires':now+leases.TTL}


@router.post('/{key}/heartbeat')
def heartbeat(key:str,body:dict):
    import arepo_leases as leases
    with transaction() as db:
        now=time.time()
        if not leases.pulse(db,key,str(body.get('lease_token','')),now):
            raise HTTPException(409,'Reserva vencida. Revisa el avance antes de retomar.')
        return dict(expires=now+leases.TTL)


@router.post('/{key}/results')
def save(key: str, body: offers.Offer):
    from firestore_catalog import catalog_document_id
    observation = body.observation
    body = body.validated()
    payload = body.catalog_payload()
    if not all((body.url, body.seller_name, body.author, body.cost)):
        raise HTTPException(422,'Completa proveedor, enlace, costo y autor')
    bid = catalog_document_id({**payload,'seller_name':'Los libros de la buena memoria'})
    with transaction() as db:
        row = get(db,key)
        if row['state']=='superseded':
            raise HTTPException(409,'Oferta descartada')
        if row['result'] == body.model_dump_json():
            if row['state']=='pending_publication' and time.time()-row['found']>3600:
                db.execute('UPDATE customer_requests SET found=? WHERE id=?',(time.time(),key))
                db.execute('UPDATE publication_outbox SET retry=0 WHERE book_id=?',(bid,))
            return row
        if row['state'] not in ('received','searching','clarification'):
            raise HTTPException(409,'Solicitud con resultado previo')
        details = json.loads(row['details'])
        for field in ('isbn','edition'):
            norm = lambda v: ''.join(c for c in normalized(v) if c.isalnum())
            expected = norm(details.get(field,''))
            formats = ('tapadura','tapablanda','rustica','pastaespanola','librofisico')
            actual = body.format if field=='edition' and expected in formats else getattr(body,field)
            if expected and expected != norm(actual):
                raise HTTPException(422,'Comprueba ISBN y edición')
        if observation:
            db.execute("UPDATE customer_requests SET details=json_set(details,'$.variant',?) WHERE id=?",
                       (observation.variant,key))
        for old in db.execute("""WITH RECURSIVE prior(id) AS (
            SELECT original FROM replacements WHERE alternative=?
            UNION SELECT original FROM replacements JOIN prior ON alternative=prior.id)
            SELECT result,position FROM prior JOIN customer_requests USING(id)
            LEFT JOIN photo_receipts ON request=id""",(key,)):
            if old['result']==body.model_dump_json():
                raise HTTPException(409,'Registra una alternativa a la oferta descartada')
            if old['position'] is not None and json.loads(old['result'])['image_urls'][old['position']] in body.image_urls:
                raise HTTPException(409,'Esta foto ya se envió para la oferta anterior')
        value = json.dumps(payload,sort_keys=True)
        db.execute('INSERT OR IGNORE INTO publication_outbox(book_id,payload) VALUES(?,?)',(bid,value))
        existing=db.execute('SELECT payload,state FROM publication_outbox WHERE book_id=?',(bid,)).fetchone()
        if existing['payload']!=value:
            replaces=db.execute('''SELECT 1 FROM replacements JOIN customer_requests ON original=id
                WHERE alternative=? AND book_id=? AND state='superseded' ''',(key,bid)).fetchone()
            if (not replaces or existing['state']!='verified' or not observation
                or db.execute('''SELECT 1 FROM customer_requests WHERE book_id=?
                    AND state IN ('published','notified','pending_publication','sent')''',(bid,)).fetchone()):
                raise HTTPException(409,'Revisa la oferta existente antes de sustituirla')
            payload['_previous']=json.loads(existing['payload'])
            db.execute('''UPDATE publication_outbox SET payload=?,state='pending',retry=0,attempts=0,error=''
                WHERE book_id=?''',(json.dumps(payload,sort_keys=True),bid))
        db.execute("UPDATE publication_outbox SET state='verify',retry=0 WHERE book_id=? AND state='verified'",(bid,))
        now = time.time()
        db.execute("""UPDATE customer_requests SET state='pending_publication',result=?,book_id=?,
                     started=coalesce(started,?),found=? WHERE id=?""",(body.model_dump_json(),bid,now,now,key))
        return get(db,key)


class Receipt(BaseModel):
    message_id: str = Field(min_length=1)
    public_url: str
    conversation: str


class PhotoReceipt(BaseModel):
    position: int = Field(ge=0,lt=20)
    conversation: str
    message_id: str = Field(min_length=1,max_length=512)
    verified_outgoing: Literal[True]


load_profiles = None


def normalize_quote_text(text: str) -> str:
    """Meta may omit the three decorative icons rendered as inline images."""
    text = unicodedata.normalize('NFC', text)
    text = re.sub(r'(?<=\.)\s+(?:📖|💰|🚚)[\ufe0e\ufe0f]?(?=\s)', ' ', text)
    return ' '.join(text.split())


def quote_text(book, url, published=None, *, legacy=False):
    from datetime import datetime, timezone
    from delivery import delivery_estimate, mexico_date
    period = f"{book['delivery_from']} a {book['delivery_to']} {book['delivery_unit']}"
    arrival=f"en {period} desde el registro del pedido"
    if legacy:
        base=mexico_date(datetime.fromtimestamp(published,timezone.utc)) if published else mexico_date()
        dates=delivery_estimate(period,base)
        arrival=dates[0].lower()+dates[1:]
    title = ' · '.join(str(book[k]) for k in ('title','author','edition') if book.get(k))
    lines = [f"Le comparto la cotización de {title}.", "",
             f"📖 {book['condition']}, {book['format'].lower()}.",
             f"💰 ${book['price']:,} MXN, con envío a domicilio incluido.",
             f"🚚 Llegada estimada {arrival}."]
    if book.get('image_urls'):
        lines.extend(['','El libro que le mostramos es el que usted recibirá en su domicilio.'])
    lines.extend(['','Puede consultar la ficha y la cotización aquí.',url])
    return '\n'.join(lines)


def is_comment(row):
    return 'comment_id' in json.loads(row['details']).get('preferences','')


def check_comment(db,row):
    from scrappers.meta_inbox import PAGE_ID
    data=json.loads(row['details'])
    event=data['event'].split(':',2)
    ids=re.findall(r'\bcomment_id\b[\s:=#]*(\d+)\b',data['preferences'])
    thread=row['conversation']
    if (len(ids)!=1 or not thread.isdigit() or thread==ids[0]
            or event!=[PAGE_ID,thread,ids[0]]):
        raise HTTPException(409,'Falta vincular el comentario con un destinatario de Messenger.')
    comment=db.execute('SELECT * FROM ad_comments WHERE id=? AND own=0',(ids[0],)).fetchone()
    name=normalized(row['customer'])
    if not comment or not name or normalized(comment['author'])!=name:
        raise HTTPException(409,'No coincide el autor del comentario con el destinatario.')
    if not db.execute("SELECT 1 FROM publication_outbox WHERE book_id=? AND state='verified'",
                      (row['book_id'],)).fetchone() or not row['public_url'].endswith('/libro/'+row['book_id']+'/'):
        raise HTTPException(409,'Comprueba la publicación de la ficha.')
    for reply in db.execute('SELECT body,own FROM ad_comments WHERE parent=?',(ids[0],)):
        if not reply['own'] or re.search(r'https?://|\$|\b(?:mxn|pesos|pago|deposito|transferencia)\b',normalized(reply['body'])):
            raise HTTPException(409,'Revisa la respuesta pública y el importe antes de continuar.')
    if db.execute("""SELECT 1 FROM customer_requests WHERE id!=? AND state='sent'
                    AND (conversation=? OR json_extract(details,'$.event') LIKE ?)
                    AND book_id=?""",(row['id'],thread,'%:'+ids[0],row['book_id'])).fetchone():
        raise HTTPException(409,'Ya existe un envío confirmado de esta ficha.')
    return comment


def bind_inbound(row,chat,connection=None):
    from scrappers.meta_inbox import PAGE_ID,validate_url
    thread=row['conversation']
    try:
        matches_url=validate_url(chat.get('url',''))==thread
    except ValueError:
        matches_url=False
    if (not matches_url or chat.get('thread_id')!=thread or chat.get('page_id')!=PAGE_ID
            or normalized(chat.get('name',''))!=normalized(row['customer'])
            or chat.get('status') in ('closed','paid','sending','delivery_unknown','unknown','uncertain')):
        raise HTTPException(409,'Comprueba la identidad y el estado de Messenger.')
    with (nullcontext(connection) if connection is not None else transaction()) as db:
        current=get(db,row['id'])
        comment=check_comment(db,current)
        data=json.loads(current['details'])
        title=normalized(current['title'])
        def refers(text):
            return bool(title and re.search(r'(?<!\w)'+re.escape(title)+r'(?!\w)',normalized(text)))
        public=normalized(comment['body'])
        hits=[m for m in chat['messages'] if m.get('role')=='user' and refers(m.get('content',''))
              and normalized(m['content']).strip(' .!?¡¿') in public]
        if any(m.get('role')=='assistant' and current['public_url'] in m.get('content','')
               for m in chat['messages'][:chat['messages'].index(hits[0]) if hits else 0]):
            raise HTTPException(409,'Ya se compartió la ficha en Messenger.')
        if len(hits)!=1 or not re.fullmatch(r'mid\.\S+',hits[0].get('id','')):
            raise HTTPException(409,'Falta un mensaje entrante inequívoco del mismo libro.')
        mid=hits[0]['id']
        incoming=normalized(hits[0]['content']).strip(' .!?¡¿')
        if (not refers(public)
                or re.search(r'\b(?:pague|pago|compre|cancelar|transferencia|deposito|no quiero|ya no)\b',incoming)
                or data.get('messenger_mid',mid)!=mid):
            raise HTTPException(409,'Verifica el título y la vigencia de la solicitud en ambos canales.')
        if 'messenger_mid' not in data:
            db.execute("UPDATE customer_requests SET details=json_set(details,'$.messenger_mid',?) WHERE id=?",
                       (mid,row['id']))
        return mid


async def thread(key):
    if not load_profiles:
        raise HTTPException(409,'Sin conexión a Meta')
    with transaction(read=True) as db:
        row = get(db,key)
    if row['origin']!='messenger' or row['state'] not in ('published','notified','sent') or not row['public_url']:
        raise HTTPException(409,'La ficha todavía no está verificada para Messenger')
    if row['state']=='sent':
        return [],'sent'
    return conversation(row, await load_profiles())


def acknowledgement(row,message):
    if message.get('role')!='assistant':
        return False
    content = message.get('content','').casefold()
    if is_comment(row) and re.search(r'\d|\b(pesos|pago|transferencia|deposito|disponible|precio|importe|total)\b',normalized(content)):
        return False
    if (is_comment(row) and 'comenzando una busqueda' in normalized(content)
            and 'le damos respuesta' in normalized(content)
            and not message.get('image_attachment') and not any(w in content for w in ('http','$','mxn'))):
        return True
    if (message.get('image_attachment') or any(word in content for word in ('http','$','mxn'))
            or not (any(word in content for word in ('comenzaremos','iniciaremos','comenzará','buscaremos','estamos buscando'))
                or (is_comment(row) and 'le ayudaremos a localizar' in content
                    and normalized(row['title']) in normalized(content)))):
        return False
    return True


def recover_comment(row,profiles):
    """Match the original comment with one known Messenger profile. Never send."""
    from scrappers.meta_inbox import PAGE_ID
    page,synthetic,cid=json.loads(row['details'])['event'].split(':',2)
    if page!=PAGE_ID or synthetic!='fb-'+cid or synthetic!=row['conversation'] or not cid.isdigit():
        raise HTTPException(409,'La referencia de Facebook no corresponde al comentario.')
    with transaction(read=True) as db:
        source=db.execute('SELECT author FROM ad_comments WHERE id=? AND own=0',(cid,)).fetchone()
    if not source or normalized(source[0])!=normalized(row['customer']):
        raise HTTPException(409,'Falta verificar el autor del comentario.')
    matches=[]
    for k,profile in profiles['clients'].items():
        chat=profile.get('meta') or {}
        thread=chat.get('thread_id','')
        if (isinstance(thread,str) and thread.isdigit() and k==f'meta:{page}:{thread}'
                and cid in chat.get('comment_ids',[])
                and normalized(chat.get('name',''))==normalized(source[0])):
            matches.append((thread,profile))
    if len(matches)!=1:
        raise HTTPException(409,'Sin vínculo único entre el comentario y Messenger. Revisa el chat en Meta.')
    thread,profile=matches[0]
    chat=profile['meta']
    if profile.get('automation_closed') or profile.get('lifecycle',{}).get('stage') in (
            'Pago confirmado en el chat','Pago reportado por verificar','Envío reportado'):
        raise HTTPException(409,'El cliente ya cerró su solicitud o reportó un pago')
    if any(r.get('status') in ('sending','unknown') for r in profile.get('outbound',{}).values()):
        raise HTTPException(409,'Hay un envío pendiente de confirmación.')
    with transaction() as db:
        current=get(db,row['id'])
        if db.execute('SELECT 1 FROM public_claims WHERE request=?',(row['id'],)).fetchone():
            raise HTTPException(409,'Envío público pendiente de comprobar.')
        if current['conversation']!=synthetic or current['state'] not in ('published','notified'):
            raise HTTPException(409,'La solicitud cambió. Vuelve a consultar.')
        if db.execute('SELECT 1 FROM photo_receipts WHERE request=?',(row['id'],)).fetchone():
            raise HTTPException(409,'Hay comprobantes previos. Revisa la conversación.')
        event=f'{page}:{thread}:{cid}'
        if db.execute("SELECT 1 FROM events WHERE origin='messenger' AND event=? AND request!=?",(event,row['id'])).fetchone():
            raise HTTPException(409,'El comentario ya está asignado a otra solicitud.')
        db.execute("""UPDATE customer_requests SET conversation=?,
            details=json_set(details,'$.original_event',json_extract(details,'$.event'),
            '$.conversation',?,'$.event',?) WHERE id=?""",(thread,thread,event,row['id']))
        current=get(db,row['id'])
        mid=bind_inbound(current,chat,db)
        messages=chat['messages']
        after=messages[next(i for i,m in enumerate(messages) if m['id']==mid)+1:]
        if any(not acknowledgement(current,m) for m in after):
            raise HTTPException(409,'Hay actividad posterior a la petición. Verifica Meta antes de responder.')
        original=json.loads(row['details'])['event']
        # The same private message must not become a second search on the next scan.
        private=f'{page}:{thread}:{mid}'
        other=db.execute("SELECT request FROM events WHERE origin='messenger' AND event=?",(private,)).fetchone()
        if other and other[0]!=row['id']:
            prior=get(db,other[0])
            if json.loads(prior['details']).get('original_event')!=original:
                raise HTTPException(409,'Existe otra solicitud para este mensaje. Verifica el historial.')
        db.execute("INSERT OR IGNORE INTO events VALUES('messenger',?,?)",(private,row['id']))
        db.execute("INSERT OR IGNORE INTO events VALUES('messenger',?,?)",(event,row['id']))
        db.execute("INSERT OR IGNORE INTO event_books SELECT ?,signature,request FROM event_books WHERE event=? AND request=?",
                   (event,original,row['id']))
        db.execute("INSERT OR IGNORE INTO event_books SELECT ?,signature,request FROM event_books WHERE event=? AND request=?",
                   (private,original,row['id']))
        return get(db,row['id'])


def conversation(row, profiles):
    if row['conversation'].startswith('fb-') and is_comment(row):
        row=recover_comment(row,profiles)
    event = json.loads(row['details'])['event'].split(':',2)
    profile = profiles['clients'].get(f"meta:{event[0]}:{row['conversation']}",{})
    if profile.get('automation_closed') or profile.get('lifecycle',{}).get('stage') in (
            'Pago confirmado en el chat','Pago reportado por verificar','Envío reportado'):
        raise HTTPException(409,'El cliente ya cerró su solicitud o reportó un pago')
    chat = profile.get('meta',{})
    if str(chat.get('thread_id',row['conversation']))!=row['conversation'] or str(chat.get('page_id',event[0]))!=event[0]:
        raise HTTPException(409,'La conversación de Meta no corresponde al destinatario')
    messages = chat.get('messages',[])
    if len(event)!=3 or event[1]!=row['conversation']:
        raise HTTPException(409,'Verifica la identidad del chat')
    inbound=bind_inbound(row,chat) if is_comment(row) else event[2]
    start = next((i for i,m in enumerate(messages) if m.get('id')==inbound and m.get('role') in ('user','attachment')),None)
    if start is None and messages and not is_comment(row):
        # Legacy imports used a fingerprint instead of a Meta message ID.
        text=normalized(json.loads(row['details']).get('preferences',''))
        hits=[i for i,m in enumerate(messages) if text and m.get('role')=='user' and normalized(m.get('content',''))==text]
        legacy=bool(re.fullmatch('[0-9a-fA-F]{16}',event[2]))
        if legacy and not hits and row['customer'] and normalized(chat.get('name',''))==normalized(row['customer']):
            title=normalized(row['title'])
            if len(title)>=10 and len(title.split())>=2:
                hits=[i for i,m in enumerate(messages) if m.get('role')=='user' and
                      re.search(r'(?<!\w)'+re.escape(title)+r'(?!\w)',normalized(m.get('content','')))]
        if len(hits)==1 and legacy:
            start=hits[0]
    if start is None:
        raise HTTPException(409,'Actualiza la conversación de Meta antes de continuar')
    anchor=json.loads(row['details']).get('reviewed_anchor')
    if anchor:
        start=next((i for i,m in enumerate(messages) if i>start and m.get('role')=='user' and m.get('id')==anchor),None)
        if start is None: raise HTTPException(409,'Actualiza el contexto autorizado')
    after = messages[start+1:]
    # Only remove confirmed sibling receipts for this exact incoming message.
    with transaction(read=True) as db:
        known={m[0] for m in db.execute("""SELECT coalesce(proof,(SELECT message FROM delivery_links WHERE request=id)) FROM customer_requests WHERE conversation=? AND id!=?
            AND json_extract(details,'$.event')=? AND state='sent'
            UNION SELECT message FROM photo_receipts JOIN customer_requests ON request=id
            WHERE customer_requests.conversation=? AND id!=? AND json_extract(details,'$.event')=? AND state IN ('sent','superseded')""",
            (row['conversation'],row['id'],':'.join(event))*2) if m[0]}
    after=[m for m in after if m.get('id') not in known or m.get('role')=='user']
    # An earlier acknowledgement is allowed before the first image, never an earlier quote.
    while after and acknowledgement(row,after[0]):
        after = after[1:]
    return after,chat.get('status')


def next_step(db,row,messages,status):
    if row['state']=='sent':
        return {'step':'done'}
    if row['state'] not in ('published','notified') or status in ('closed','paid','sending','delivery_unknown','uncertain','unknown'):
        raise HTTPException(409,'Revisa la conversación antes de continuar')
    if is_comment(row):
        check_comment(db,row)
        if not json.loads(row['details']).get('messenger_mid'):
            raise HTTPException(409,'Falta comprobar el mensaje entrante.')
    book = json.loads(row['result'])
    photos = image_urls(book.get('image_urls',[]))
    receipts=db.execute('SELECT position,conversation,message FROM photo_receipts WHERE request=? ORDER BY position',
                        (row['id'],)).fetchall()
    if any(m.get('role')=='user' for m in messages):
        raise HTTPException(409,'El cliente escribió de nuevo. Revisa el contexto antes de continuar')
    if len(receipts)>len(photos) or len(receipts)>len(messages):
        raise HTTPException(409,'Comprueba los adjuntos anteriores en Meta')
    for pos,receipt in enumerate(receipts):
        item=messages[pos]
        if (receipt['position']!=pos or receipt['conversation']!=row['conversation']
                or not receipt['message'].strip() or item.get('id')!=receipt['message']
                or item.get('role') not in ('assistant','attachment') or not item.get('image_attachment')):
            raise HTTPException(409,'Comprueba el orden y el destinatario de las fotos en Meta')
    if len(receipts)<len(photos):
        index = len(receipts)
        return dict(step='photo',position=index,image_url=photos[index],total=len(photos),
                    actual_photo=index==0 and book.get('actual_photo',False))
    return dict(step='quote',public_url=row['public_url'],text=quote_text(book,row['public_url'],row['published']))


def record_quote(db,row,messages,status,receipt=None):
    """Shared gate for explicit receipts, /reply and background reconciliation."""
    key=row['id']
    if receipt and (receipt.conversation!=row['conversation'] or receipt.public_url!=row['public_url']):
        raise HTTPException(409,'Comprueba la ficha y la conversación')
    if row['state']=='sent':
        if receipt and row['proof']!=receipt.message_id:
            raise HTTPException(409,'El comprobante no coincide con el envío registrado')
        return {'step':'done'}
    count=db.execute('SELECT count(*) FROM photo_receipts WHERE request=?',(key,)).fetchone()[0]
    attempt=db.execute('SELECT * FROM delivery_attempts WHERE request=?',(key,)).fetchone()
    historical=len(messages)>count and messages[count].get('role')=='assistant'
    plan=next_step(db,row,messages[:count+1] if historical else messages,status)
    if plan['step']=='quote':
        if attempt and attempt['step']=='quote':
            plan=json.loads(attempt['snapshot'])
        elif not historical:
            plan['text']=offers.partial(db,row,plan['text'])
    if not receipt and len(messages)==count:
        db.execute('DELETE FROM reconciliation WHERE request=?',(key,))
        return plan
    item=messages[count] if len(messages)>count else {}
    mid=item.get('id')
    if (plan['step']!='quote' or item.get('role')!='assistant'
            or not isinstance(mid,str) or not re.fullmatch(r'mid\.\S+',mid) or (receipt and mid!=receipt.message_id)
            or sum(m.get('id')==mid for m in messages)!=1
            or (normalize_quote_text(item.get('content') or '')!=normalize_quote_text(plan['text'])
                and (attempt or normalize_quote_text(item.get('content') or '')!=normalize_quote_text(
                    quote_text(json.loads(row['result']),row['public_url'],row['published'],legacy=True))))):
        raise HTTPException(409,'Verifica el orden de las fotos y la cotización enviada en Meta' if receipt
                            else 'Hay mensajes sin conciliar. Verifica el envío antes de repetirlo')
    try:
        db.execute("UPDATE customer_requests SET state='sent',responded=?,proof=?,error='' WHERE id=?",
                   (time.time(),mid,key))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409,'Comprobante utilizado por otra solicitud') from exc
    db.execute('DELETE FROM reconciliation WHERE request=?',(key,))
    db.execute('DELETE FROM delivery_attempts WHERE request=?',(key,))
    return {'step':'done'}


def reconcile_messages(key,messages,status):
    with transaction() as db:
        return record_quote(db,get(db,key),messages,status)


def pending_threads():
    with transaction(read=True) as db:
        return [r[0] for r in db.execute("""SELECT DISTINCT conversation FROM customer_requests
          WHERE origin='messenger' AND state IN ('published','notified','pending_publication')""")]


def reconcile_profiles(profiles):
    from arepo_evidence import reconcile_bundles
    reconcile_bundles(profiles)
    with transaction(read=True) as db:
        rows=[dict(r) for r in db.execute("""SELECT * FROM customer_requests WHERE origin='messenger'
              AND state IN ('published','notified') AND public_url IS NOT NULL ORDER BY received""")]
    for row in rows:
        try:
            reconcile_messages(row['id'],*conversation(row,profiles))
        except HTTPException as error:
            with transaction() as db:
                current=get(db,row['id'])
                if current['state']=='sent': continue
                if current['conversation'].startswith('fb-') and db.execute(
                    "SELECT 1 FROM comment_routes WHERE cid=?",(current['conversation'][3:],)).fetchone():
                    # A missing private thread is not a public delivery failure.
                    db.execute("DELETE FROM reconciliation WHERE request=? AND reason LIKE 'Sin vínculo único%'",(row['id'],))
                    continue
                db.execute("""INSERT INTO reconciliation VALUES(?,?) ON CONFLICT(request)
                  DO UPDATE SET reason=excluded.reason WHERE reason!=excluded.reason""",(row['id'],error.detail))


@router.get('/{key}/reply')
async def reply(key: str):
    with transaction(read=True) as db:
        row=get(db,key)
        public=(row['state'] in ('published','notified') and row['conversation'].startswith('fb-')
                and db.execute('SELECT checked FROM comment_routes WHERE cid=?',(row['conversation'][3:],)).fetchone())
    if public:
        if public['checked']<time.time()-300:
            return dict(channel='facebook',step='public_reconcile',comment_id=row['conversation'][3:],
                        instruction='Actualiza el comentario con POST /public-reconcile antes de reservar.')
        from arepo_evidence import public_step
        profiles=await load_profiles()
        with transaction(read=True) as db:
            return public_step(db,key,profiles,reserve=False)
    messages,status=await thread(key)
    with transaction() as db:
        row=get(db,key)
        plan=record_quote(db,row,messages,status)
        return plan if plan['step']=='done' else offers.reserve(db,row,plan)


@router.post('/{key}/photo-sent')
async def confirm_photo(key:str,receipt:PhotoReceipt):
    from arepo_evidence import refresh
    await refresh(key,receipt)
    messages,status = await thread(key)
    with transaction() as db:
        row = get(db,key)
        if receipt.conversation!=row['conversation']:
            raise HTTPException(409,'Conversación diferente')
        previous = db.execute('SELECT message FROM photo_receipts WHERE request=? AND position=?',
                              (key,receipt.position)).fetchone()
        if previous and previous[0]==receipt.message_id:
            return {'ok':True}
        plan = next_step(db,row,messages[:receipt.position+1],status)
        item = messages[receipt.position] if len(messages)>receipt.position else {}
        if (not re.fullmatch(r'mid\.\S+',receipt.message_id) or plan.get('position')!=receipt.position or item.get('id')!=receipt.message_id
                or item.get('role') not in ('assistant','attachment') or not item.get('image_attachment')):
            raise HTTPException(409,'Falta comprobar la imagen en la conversación de Meta')
        saved = db.execute('INSERT OR IGNORE INTO photo_receipts VALUES(?,?,?,?,?)',
            (key,receipt.position,receipt.conversation,receipt.message_id,time.time()))
        if not saved.rowcount:
            raise HTTPException(409,'Esta foto ya se registró en otro envío')
        db.execute("DELETE FROM delivery_attempts WHERE request=? AND step='photo'",(key,))
        return {'ok':True}


@router.post('/{key}/response-sent')
async def confirm(key: str, receipt: Receipt):
    from arepo_evidence import refresh
    await refresh(key,receipt)
    messages,status = await thread(key)
    with transaction() as db:
        row = get(db,key)
        record_quote(db,row,messages,status,receipt)
        return get(db,key)


def deep_results():
    with transaction(read=True) as db:
        return dict(db.execute('''SELECT e.event,r.book_id FROM events e JOIN customer_requests r
            ON e.request=r.id WHERE r.origin='deep' AND r.state='published' AND r.public_url IS NOT NULL'''))


@router.post('/{key}/no-results')
def no_results(key: str, body:dict):
    from local_search_queue import setup, update
    with transaction() as db:
        setup(db)
        row = get(db,key)
        if row['origin']!='deep' or row['state']!='searching':
            raise HTTPException(409,'Solo solicitudes mundiales en curso')
        request = json.loads(row['details'])['event']
        verified = body.get('confirmed') is True
        update(db,request,dict(status='terminado' if verified else 'revision',progress=100,
            resultIds=[],reviewRequired=not verified,outcome='not_found' if verified else 'review',
            message='No encontramos coincidencias.' if verified else 'La librería revisará el resultado.'))
        db.execute('UPDATE customer_requests SET state=? WHERE id=?',('closed' if verified else 'review',key))
    return {'ok':True}


def deep_notice():
    with transaction() as db:
        db.execute('CREATE TABLE IF NOT EXISTS deep_mail(id TEXT PRIMARY KEY, state TEXT)')
        row = db.execute('''SELECT id,title FROM customer_requests WHERE origin='deep' AND state='received'
            AND id NOT IN (SELECT id FROM deep_mail) ORDER BY received,id LIMIT 1''').fetchone()
        if row:
            db.execute("INSERT INTO deep_mail VALUES(?,'uncertain')",(row['id'],))
            return dict(row)


def mail_result(key, state):
    with transaction() as db:
        db.execute('UPDATE deep_mail SET state=? WHERE id=?',(state,key))


def editable(db,key):
    row=get(db,key)
    if (row['state'] not in ('published','notified') or row['proof']
        or db.execute('SELECT 1 FROM public_claims WHERE request=?',(key,)).fetchone()
        or db.execute('SELECT 1 FROM delivery_attempts WHERE conversation=?',(row['conversation'],)).fetchone()
        or row['error']=='Verificar entrega de correo'
        or db.execute('SELECT 1 FROM delivery_links WHERE request=?',(key,)).fetchone()):
        raise HTTPException(409,'Revisa el envío o la reserva pendiente')
    return row


@router.post('/{key}/reject-offer')
def reject(key:str):
    with transaction() as db:
        prior=db.execute('SELECT alternative FROM replacements WHERE original=?',(key,)).fetchone()
        if prior:
            return get(db,prior[0])
        row=editable(db,key)
        new=uuid.uuid4().hex
        db.execute("UPDATE customer_requests SET state='superseded' WHERE id=?",(key,))
        db.execute("""INSERT INTO customer_requests(id,origin,conversation,customer,title,details,received)
            SELECT ?,origin,conversation,customer,title,json_remove(details,'$.variant'),?
            FROM customer_requests WHERE id=?""",(new,time.time(),key))
        db.execute('INSERT INTO replacements VALUES(?,?)',(key,new))
        for table in ('events','event_books'):
            db.execute(f'UPDATE {table} SET request=? WHERE request=?',(new,key))
        return get(db,new)


@router.post('/{key}/revalidate')
def revalidate(key:str,body:offers.Offer):
    with transaction() as db:
        row=editable(db,key)
        # Persist the block even when the new observation cannot be accepted.
        db.execute("UPDATE customer_requests SET found=NULL,error='Revalida la oferta antes de enviar' WHERE id=?",(key,))
    book=body.validated()
    if not body.observation:
        raise HTTPException(422,'Adjunta la comprobación actual del proveedor')
    payload=book.catalog_payload()
    with transaction() as db:
        current=editable(db,key)
        old=json.loads(row['result'])
        mutable={'price','cost','shipping','stock','delivery_from','delivery_to','delivery_unit'}
        if (current['found'] is not None or current['result']!=row['result']
                or any(v!=old.get(k) for k,v in book.model_dump(mode='json').items() if k not in mutable)
                or json.loads(row['details']).get('variant',body.observation.variant)!=body.observation.variant):
            raise HTTPException(409,'Cambió el ejemplar. Descarta la oferta y registra otra')
        bid=row['book_id']
        if db.execute("""SELECT 1 FROM customer_requests WHERE book_id=? AND id!=?
                AND state IN ('published','notified','pending_publication')""",(bid,key)).fetchone():
            raise HTTPException(409,'Hay otras solicitudes activas con esta ficha')
        previous=db.execute("SELECT payload FROM publication_outbox WHERE book_id=? AND state='verified'",(bid,)).fetchone()
        if not previous:
            raise HTTPException(409,'Espera la verificación anterior')
        payload['_previous']=json.loads(previous[0])
        payload['_previous'].pop('_previous',None)
        db.execute("""UPDATE publication_outbox SET payload=?,state='pending',attempts=0,retry=0,error=''
                      WHERE book_id=?""",(json.dumps(payload,sort_keys=True),bid))
        db.execute("""UPDATE customer_requests SET state='pending_publication',result=?,found=?,public_url=NULL,
            published=NULL,error='',details=json_set(details,'$.variant',?) WHERE id=?""",
            (book.model_dump_json(),time.time(),body.observation.variant,key))
        return get(db,key)


class Failure(BaseModel):
    model_config={'extra':'forbid'}
    attempt_id: str
    reason: Literal['composer_missing','attachment_not_loaded','button_disabled']
    clicked: Literal[False]


@router.post('/{key}/delivery-failed')
def delivery_failed(key:str,body:Failure):
    with transaction() as db:
        row=get(db,key)
        attempt=db.execute('SELECT * FROM delivery_attempts WHERE request=? AND token=?',
                           (key,body.attempt_id)).fetchone()
        if not attempt or row['state'] not in ('published','notified'):
            raise HTTPException(409,'Reserva desconocida o ya confirmada')
        if db.execute("SELECT 1 FROM reconciliation WHERE request=? AND reason NOT LIKE 'Respuesta pública reservada.%'",(key,)).fetchone():
            raise HTTPException(409,'Hay mensajes pendientes de conciliar')
        if row['conversation'].startswith('fb-'):
            cid=row['conversation'][3:]
            if db.execute("""SELECT 1 FROM ad_comments WHERE parent=? AND observed>=?
                UNION SELECT 1 FROM public_claims JOIN customer_requests ON request=id
                WHERE cid=? AND state='sent'""",(cid,attempt['created'],cid)).fetchone():
                raise HTTPException(409,'Actualiza el hilo antes de continuar')
            db.execute('DELETE FROM reconciliation WHERE request IN (SELECT request FROM public_claims WHERE cid=?)',(cid,))
            db.execute('DELETE FROM public_claims WHERE cid=?',(cid,))
        db.execute('DELETE FROM delivery_attempts WHERE request=?',(key,))
        return {'released':True}


@router.get('/queues/ready')
def queues():
    """Read-only hints. The delivery endpoints repeat validation under a write lock."""
    with transaction(read=True) as db:
        rows=db.execute("""SELECT r.id,r.conversation,r.found,r.error,p.state AS publication,
            c.reason,a.request AS active,pc.request AS reserved
            FROM delivery_ready r LEFT JOIN publication_outbox p ON p.book_id=r.book_id
            LEFT JOIN reconciliation c ON c.request=r.id
            LEFT JOIN delivery_attempts a ON a.conversation=r.conversation
            LEFT JOIN public_claims pc ON pc.request=r.id
            ORDER BY r.published,r.received,r.id""")
        result={'delivery':[], 'verification':[], 'reserved':[]}
        seen=set()
        now=time.time()
        for row in rows:
            if row['active'] or row['reserved']:
                result['reserved'].append(row['id'])
            elif (row['reason'] or row['error'] or row['publication']!='verified'
                  or not row['found'] or not 0 <= now-row['found'] <= 3600):
                result['verification'].append(row['id'])
            elif row['conversation'] not in seen:
                result['delivery'].append(row['id'])
                seen.add(row['conversation'])
        result['verification'].extend(r[0] for r in db.execute("""SELECT id FROM customer_requests
            WHERE state='pending_publication' ORDER BY found"""))
        return result
