"""Local pilot. Keep supplier terms and conversation identifiers off the public catalog."""
import json
import re
import sqlite3
import time
import uuid
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from fastapi import APIRouter, HTTPException, Request, Depends
from pydantic import BaseModel, Field
from manual_catalog import ManualBook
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
            if db.execute('PRAGMA user_version').fetchone()[0]>=3:
                if read:
                    db.execute('PRAGMA query_only=ON')
                db.execute('BEGIN' if read else 'BEGIN IMMEDIATE')
                yield db
                return
            db.execute('BEGIN IMMEDIATE')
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
            db.execute('PRAGMA user_version=3')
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
    return dict(row)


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


def register_one(db, body):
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
        for r in db.execute("SELECT * FROM customer_requests WHERE origin='messenger' AND conversation=? AND title!='' ORDER BY received DESC",(body.conversation,)):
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
            json_array_length(result,'$.image_urls') AS photo_count,
            (SELECT count(*) FROM photo_receipts WHERE request=r.id) AS photos_sent,r.attempts+coalesce(p.attempts,0) AS retries,
            coalesce(nullif(r.error,''),(SELECT reason FROM reconciliation WHERE request=r.id),p.error) AS error,json_extract(result,'$.price') AS price,
            json_extract(result,'$.title') AS book FROM customer_requests r
            LEFT JOIN publication_outbox p ON r.book_id=p.book_id WHERE r.state!='merged' ORDER BY received DESC""")]


@router.get('/{key}')
def detail(key: str):
    with transaction(read=True) as db:
        row = get(db,key)
        return {**row,'search_plan':plan(),'details':json.loads(row['details']), 'result':json.loads(row['result'] or 'null')}


@router.post('/{key}/claim')
def claim(key: str):
    with transaction() as db:
        if get(db,key)['state'] not in ('received','clarification'):
            raise HTTPException(409,'Ya está en atención')
        db.execute("UPDATE customer_requests SET state='searching',started=?,attempts=attempts+1 WHERE id=?",
                   (time.time(),key))
        return {**get(db,key), 'search_plan':plan()}


@router.post('/{key}/results')
def save(key: str, body: ManualBook):
    from firestore_catalog import catalog_document_id
    body = body.model_copy(update={'image_urls':image_urls(body.image_urls)})
    payload = body.catalog_payload()
    if not all((body.url, body.seller_name, body.author, body.cost)):
        raise HTTPException(422,'Completa proveedor, enlace, costo y autor')
    bid = catalog_document_id({**payload,'seller_name':'Los libros de la buena memoria'})
    with transaction() as db:
        row = get(db,key)
        if row['result'] == body.model_dump_json():
            if row['state']=='pending_publication' and time.time()-row['found']>3600:
                db.execute('UPDATE customer_requests SET found=? WHERE id=?',(time.time(),key))
                db.execute('UPDATE publication_outbox SET retry=0 WHERE book_id=?',(bid,))
            return row
        if row['state'] not in ('received','searching','clarification'):
            raise HTTPException(409,'Solicitud con resultado previo')
        details = json.loads(row['details'])
        for field in ('isbn','edition'):
            norm = lambda v: ''.join(c for c in v.casefold() if c.isalnum())
            if details[field] and norm(details[field]) != norm(getattr(body,field)):
                raise HTTPException(422,'Comprueba ISBN y edición')
        value = json.dumps(payload,sort_keys=True)
        db.execute('INSERT OR IGNORE INTO publication_outbox(book_id,payload) VALUES(?,?)',(bid,value))
        if db.execute('SELECT payload FROM publication_outbox WHERE book_id=?',(bid,)).fetchone()[0]!=value:
            raise HTTPException(409,'Revisa la oferta existente antes de sustituirla')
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


def quote_text(book, url, published=None):
    from datetime import datetime, timezone
    from delivery import delivery_estimate, mexico_date
    base = mexico_date(datetime.fromtimestamp(published,timezone.utc)) if published else mexico_date()
    period = f"{book['delivery_from']} a {book['delivery_to']} {book['delivery_unit']}"
    dates = delivery_estimate(period,base)
    title = ' · '.join(str(book[k]) for k in ('title','author','edition') if book.get(k))
    lines = [f"Le comparto la cotización de {title}.", "",
             f"📖 {book['condition']}, {book['format'].lower()}.",
             f"💰 ${book['price']:,} MXN, con envío a domicilio incluido.",
             f"🚚 Llegada estimada {dates[0].lower()+dates[1:]}."]
    if book.get('image_urls'):
        lines.extend(['','El libro que le mostramos es el que usted recibirá en su domicilio.'])
    lines.extend(['','Puede consultar la ficha y la cotización aquí.',url])
    return '\n'.join(lines)


async def thread(key):
    if not load_profiles:
        raise HTTPException(409,'Sin conexión a Meta')
    with transaction(read=True) as db:
        row = get(db,key)
    if row['origin']!='messenger' or row['state'] not in ('published','notified','sent') or not row['public_url']:
        raise HTTPException(409,'La ficha todavía no está verificada para Messenger')
    return conversation(row, await load_profiles())


def conversation(row, profiles):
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
    start = next((i for i,m in enumerate(messages) if m.get('id')==event[2] and m.get('role') in ('user','attachment')),None)
    if start is None and messages:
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
    after = messages[start+1:]
    # Only remove confirmed sibling receipts for this exact incoming message.
    with transaction(read=True) as db:
        known={m[0] for m in db.execute("""SELECT proof FROM customer_requests WHERE conversation=? AND id!=?
            AND json_extract(details,'$.event')=? AND state='sent'
            UNION SELECT message FROM photo_receipts JOIN customer_requests ON request=id
            WHERE customer_requests.conversation=? AND id!=? AND json_extract(details,'$.event')=? AND state='sent'""",
            (row['conversation'],row['id'],':'.join(event))*2) if m[0]}
    after=[m for m in after if m.get('id') not in known or m.get('role')=='user']
    # An earlier acknowledgement is allowed before the first image, never an earlier quote.
    while after and after[0].get('role')=='assistant':
        content = after[0].get('content','').casefold()
        if (after[0].get('image_attachment') or any(word in content for word in ('http','$','mxn'))
                or not any(word in content for word in ('comenzaremos','iniciaremos','comenzará','buscaremos','estamos buscando'))):
            break
        after = after[1:]
    return after,chat.get('status')


def next_step(db,row,messages,status):
    if row['state']=='sent':
        return {'step':'done'}
    if row['state'] not in ('published','notified') or status in ('closed','paid','sending','delivery_unknown','uncertain','unknown'):
        raise HTTPException(409,'Revisa la conversación antes de continuar')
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
    plan=next_step(db,row,messages,status)
    count=db.execute('SELECT count(*) FROM photo_receipts WHERE request=?',(key,)).fetchone()[0]
    if not receipt and len(messages)==count:
        db.execute('DELETE FROM reconciliation WHERE request=?',(key,))
        return plan
    item=messages[count] if len(messages)>count else {}
    mid=item.get('id')
    if (plan['step']!='quote' or len(messages)!=count+1 or item.get('role')!='assistant'
            or not isinstance(mid,str) or not mid.strip() or (receipt and mid!=receipt.message_id)
            or any(m.get('id')==mid for m in messages[:count])
            or normalize_quote_text(item.get('content') or '')!=normalize_quote_text(plan['text'])):
        raise HTTPException(409,'Verifica el orden de las fotos y la cotización enviada en Meta' if receipt
                            else 'Hay mensajes sin conciliar. Verifica el envío antes de repetirlo')
    try:
        db.execute("UPDATE customer_requests SET state='sent',responded=?,proof=?,error='' WHERE id=?",
                   (time.time(),mid,key))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409,'Comprobante utilizado por otra solicitud') from exc
    db.execute('DELETE FROM reconciliation WHERE request=?',(key,))
    return {'step':'done'}


def reconcile_messages(key,messages,status):
    with transaction() as db:
        return record_quote(db,get(db,key),messages,status)


def pending_threads():
    with transaction(read=True) as db:
        return [r[0] for r in db.execute("""SELECT DISTINCT conversation FROM customer_requests
          WHERE origin='messenger' AND state IN ('published','notified','pending_publication')""")]


def reconcile_profiles(profiles):
    with transaction(read=True) as db:
        rows=[dict(r) for r in db.execute("""SELECT * FROM customer_requests WHERE origin='messenger'
              AND state IN ('published','notified') AND public_url IS NOT NULL ORDER BY received""")]
    for row in rows:
        try:
            reconcile_messages(row['id'],*conversation(row,profiles))
        except HTTPException as error:
            with transaction() as db:
                db.execute("""INSERT INTO reconciliation VALUES(?,?) ON CONFLICT(request)
                  DO UPDATE SET reason=excluded.reason WHERE reason!=excluded.reason""",(row['id'],error.detail))


@router.get('/{key}/reply')
async def reply(key: str):
    return reconcile_messages(key,*(await thread(key)))


@router.post('/{key}/photo-sent')
async def confirm_photo(key:str,receipt:PhotoReceipt):
    messages,status = await thread(key)
    with transaction() as db:
        row = get(db,key)
        if receipt.conversation!=row['conversation']:
            raise HTTPException(409,'Conversación diferente')
        previous = db.execute('SELECT message FROM photo_receipts WHERE request=? AND position=?',
                              (key,receipt.position)).fetchone()
        if previous and previous[0]==receipt.message_id:
            return {'ok':True}
        plan = next_step(db,row,messages,status)
        item = messages[receipt.position] if len(messages)>receipt.position else {}
        if (plan.get('position')!=receipt.position or item.get('id')!=receipt.message_id
                or item.get('role') not in ('assistant','attachment') or not item.get('image_attachment')):
            raise HTTPException(409,'Falta comprobar la imagen en la conversación de Meta')
        saved = db.execute('INSERT OR IGNORE INTO photo_receipts VALUES(?,?,?,?,?)',
            (key,receipt.position,receipt.conversation,receipt.message_id,time.time()))
        if not saved.rowcount:
            raise HTTPException(409,'Esta foto ya se registró en otro envío')
        return {'ok':True}


@router.post('/{key}/response-sent')
async def confirm(key: str, receipt: Receipt):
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
