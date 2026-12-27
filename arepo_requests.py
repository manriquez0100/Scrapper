"""Local pilot. Keep supplier terms and conversation identifiers off the public catalog."""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from fastapi import APIRouter, HTTPException, Request, Depends
from pydantic import BaseModel, Field
from manual_catalog import ManualBook
from product_images import image_urls

DB = Path(__file__).parent / 'logs' / 'customer_requests.sqlite3'


@contextmanager
def transaction():
    DB.parent.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(DB, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        with db:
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


def register(body: Intake):
    with transaction() as db:
        existing = db.execute('SELECT request FROM events WHERE origin=? AND event=?',
                              (body.origin, body.event)).fetchone()
        if existing:
            return get(db, existing[0])
        if body.origin=='messenger' and body.conversation and not body.parent:
            previous = db.execute("""SELECT id FROM customer_requests WHERE conversation=? AND origin='messenger'
                AND state!='sent' AND title=? ORDER BY received DESC LIMIT 1""",(body.conversation,body.title)).fetchone()
            if previous:
                body.parent = previous[0]
        key = body.parent or uuid.uuid4().hex
        if body.parent:
            row = get(db, key)
            if (row['origin'],row['conversation']) != (body.origin,body.conversation):
                raise HTTPException(409, 'El seguimiento corresponde a otra conversación')
        else:
            db.execute("""INSERT INTO customer_requests(id,origin,conversation,customer,title,details,received)
                          VALUES(?,?,?,?,?,?,?)""", (key,body.origin,body.conversation,body.customer,
                                                    body.title,body.model_dump_json(),time.time()))
        db.execute('INSERT INTO events VALUES(?,?,?)',(body.origin,body.event,key))
        return get(db, key)


def local(request: Request):
    if request.client.host not in ('127.0.0.1','::1','testclient') or request.headers.get('origin','') not in (
        '', 'http://localhost:5173','http://127.0.0.1:5173'):
        raise HTTPException(403, 'Solo vendedor local')


router = APIRouter(prefix='/arepo/requests', dependencies=[Depends(local)])
router.post('')(register)


@router.get('')
def board():
    with transaction() as db:
        return [dict(r) for r in db.execute("""SELECT r.id,customer,title,origin,r.state,received,started,
            found,published,responded,public_url,
            json_array_length(result,'$.image_urls') AS photo_count,
            (SELECT count(*) FROM photo_receipts WHERE request=r.id) AS photos_sent,r.attempts+coalesce(p.attempts,0) AS retries,
            coalesce(nullif(r.error,''),p.error) AS error,json_extract(result,'$.price') AS price,
            json_extract(result,'$.title') AS book FROM customer_requests r
            LEFT JOIN publication_outbox p ON r.book_id=p.book_id ORDER BY received DESC""")]


@router.get('/{key}')
def detail(key: str):
    with transaction() as db:
        row = get(db,key)
        return {**row,'details':json.loads(row['details']), 'result':json.loads(row['result'] or 'null')}


@router.post('/{key}/claim')
def claim(key: str):
    with transaction() as db:
        if get(db,key)['state'] not in ('received','clarification'):
            raise HTTPException(409,'Ya está en atención')
        db.execute("UPDATE customer_requests SET state='searching',started=?,attempts=attempts+1 WHERE id=?",
                   (time.time(),key))
        return get(db,key)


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
    with transaction() as db:
        row = get(db,key)
    if row['origin']!='messenger' or row['state'] not in ('published','notified','sent') or not row['public_url']:
        raise HTTPException(409,'La ficha todavía no está verificada para Messenger')
    profiles = await load_profiles()
    event = json.loads(row['details'])['event'].split(':',2)
    profile = profiles['clients'].get(f"meta:{event[0]}:{row['conversation']}",{})
    if profile.get('automation_closed') or profile.get('lifecycle',{}).get('stage') in (
            'Pago confirmado en el chat','Pago reportado por verificar','Envío reportado'):
        raise HTTPException(409,'El cliente ya cerró su solicitud o reportó un pago')
    chat = profile.get('meta',{})
    messages = chat.get('messages',[])
    start = next((i for i,m in enumerate(messages) if len(event)==3 and m.get('id')==event[2] and m.get('role')=='user'),None)
    if start is None:
        raise HTTPException(409,'Actualiza la conversación de Meta antes de continuar')
    after = messages[start+1:]
    # An earlier acknowledgement is allowed before the first image, never an earlier quote.
    while after and after[0].get('role')=='assistant':
        content = after[0].get('content','').casefold()
        if (after[0].get('image_attachment') or any(word in content for word in ('http','$','mxn'))
                or not any(word in content for word in ('comenzaremos','iniciaremos','comenzará','iniciaremos','estamos buscando'))):
            break
        after = after[1:]
    return after,chat.get('status')


def next_step(db,row,messages,status):
    if row['state']=='sent':
        return {'step':'done'}
    if row['state'] not in ('published','notified') or status in ('closed','paid','sending','delivery_unknown'):
        raise HTTPException(409,'Revisa la conversación antes de continuar')
    book = json.loads(row['result'])
    photos = image_urls(book.get('image_urls',[]))
    receipts = [r[0] for r in db.execute('SELECT message FROM photo_receipts WHERE request=? ORDER BY position',(row['id'],))]
    if any(m.get('role')=='user' for m in messages):
        raise HTTPException(409,'El cliente escribió de nuevo. Revisa el contexto antes de continuar')
    ids = [m.get('id') for m in messages]
    if ids[:len(receipts)]!=receipts:
        raise HTTPException(409,'Comprueba los adjuntos anteriores en Meta')
    if len(receipts)<len(photos):
        index = len(receipts)
        return dict(step='photo',position=index,image_url=photos[index],total=len(photos),
                    actual_photo=index==0 and book.get('actual_photo',False))
    return dict(step='quote',public_url=row['public_url'],text=quote_text(book,row['public_url'],row['published']))


@router.get('/{key}/reply')
async def reply(key: str):
    messages,status = await thread(key)
    with transaction() as db:
        row = get(db,key)
        plan = next_step(db,row,messages,status)
        count = db.execute('SELECT count(*) FROM photo_receipts WHERE request=?',(key,)).fetchone()[0]
        if plan['step']!='done' and len(messages)>count:
            raise HTTPException(409,'Hay mensajes sin conciliar. Verifica el envío antes de repetirlo')
        return plan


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
        if receipt.conversation!=row['conversation'] or receipt.public_url!=row['public_url']:
            raise HTTPException(409,'Comprueba la ficha y la conversación')
        if row['state']=='sent' and row['proof']==receipt.message_id:
            return row
        plan = next_step(db,row,messages,status)
        pos = db.execute('SELECT count(*) FROM photo_receipts WHERE request=?',(key,)).fetchone()[0]
        item = messages[pos] if len(messages)>pos else {}
        if (plan['step']!='quote' or item.get('id')!=receipt.message_id or item.get('role')!='assistant'
                or ' '.join(item.get('content','').split())!=' '.join(plan['text'].split())):
            raise HTTPException(409,'Verifica el orden de las fotos y la cotización enviada en Meta')
        db.execute("UPDATE customer_requests SET state='sent',responded=?,proof=? WHERE id=?",
                   (time.time(),receipt.message_id,key))
        return get(db,key)


def deep_results():
    with transaction() as db:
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
