"""Persistent single-reader scheduler. No Selenium or network calls here."""
import hashlib
import json
import random
import re
import time
import uuid
from fastapi import HTTPException
from pydantic import BaseModel, Field, StrictBool, model_validator
import arepo_requests as jobs
from scrappers.meta_inbox import PAGE_ID


class Schedule(BaseModel):
    min_minutes: int | None = Field(None, strict=True, ge=3, le=1440)
    max_minutes: int | None = Field(None, strict=True, ge=3, le=1440)
    min_seconds: int | None = Field(None, strict=True, ge=180, le=86400)
    max_seconds: int | None = Field(None, strict=True, ge=180, le=86400)
    rest_minutes: int = Field(strict=True, ge=1, le=1440)

    @model_validator(mode='after')
    def interval(self):
        minutes=(self.min_minutes,self.max_minutes)
        seconds=(self.min_seconds,self.max_seconds)
        if seconds==(None,None) and None not in minutes:
            self.min_seconds,self.max_seconds=(v*60 for v in minutes)
        elif None in seconds or minutes!=(None,None):
            raise ValueError('Indica un solo rango completo en segundos o minutos.')
        if self.max_seconds < self.min_seconds:
            raise ValueError('El máximo debe ser mayor o igual al mínimo.')
        return self


def save_schedule(db,body):
    # Existing panels still read whole minutes. Never shorten a live cooldown.
    lo,hi=body.min_seconds,body.max_seconds
    db.execute("""UPDATE meta_reader SET min_seconds=?,max_seconds=?,min_minutes=?,
        max_minutes=?,rest_minutes=? WHERE page_id=?""",
        (lo,hi,(lo+59)//60,(hi+59)//60,body.rest_minutes,PAGE_ID))
    return view(db)


class Consent(BaseModel):
    authorized: StrictBool
    access_allowed: StrictBool


class Check(Consent):
    url: str = Field(min_length=1, max_length=2048)


class Manual(BaseModel):
    customer: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=180)
    preferences: str = Field(default='', max_length=500)


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS meta_reader(
        page_id TEXT PRIMARY KEY, cycle_id INTEGER DEFAULT 1, conversation_cursor TEXT,
        batch_count INTEGER DEFAULT 0, cycle_count INTEGER DEFAULT 0, status TEXT DEFAULT 'stopped',
        last_success_at REAL, next_allowed_read_at REAL DEFAULT 0, pause_reason TEXT DEFAULT '',
        restriction_active INTEGER DEFAULT 0, owner TEXT, lease REAL DEFAULT 0,
        min_minutes INTEGER DEFAULT 3, max_minutes INTEGER DEFAULT 5, rest_minutes INTEGER DEFAULT 5,
        processed INTEGER DEFAULT 0, detected INTEGER DEFAULT 0, duplicates INTEGER DEFAULT 0,
        streak INTEGER DEFAULT 0, dispatch INTEGER DEFAULT 0, turn TEXT, last_kind TEXT DEFAULT '',
        scan_due REAL DEFAULT 0, comments_due REAL DEFAULT 0)""")
    db.execute('INSERT OR IGNORE INTO meta_reader(page_id) VALUES(?)',(PAGE_ID,))
    existing={c[1] for c in db.execute('PRAGMA table_info(meta_reader)')}
    for name in ('min_seconds','max_seconds','turn_delay','pilot_until'):
        if name not in existing:
            db.execute(f'ALTER TABLE meta_reader ADD COLUMN {name} INTEGER')
    db.execute("""CREATE TABLE IF NOT EXISTS meta_conversations(
        page_id TEXT, channel TEXT, conversation_id TEXT, customer_name TEXT, last_seen_message_id TEXT,
        last_processed_message_id TEXT, last_activity_at TEXT, last_checked_at REAL,
        status TEXT, priority INTEGER, updated_at REAL, signature TEXT, queued_at REAL, due REAL DEFAULT 0,
        read_signature TEXT,
        PRIMARY KEY(page_id,channel,conversation_id))""")
    if not any(c[1]=='read_signature' for c in db.execute('PRAGMA table_info(meta_conversations)')):
        db.execute('ALTER TABLE meta_conversations ADD COLUMN read_signature TEXT')
    db.execute("""CREATE TABLE IF NOT EXISTS meta_processed(
        page_id TEXT,channel TEXT,conversation_id TEXT,message_id TEXT,direction TEXT,
        received_at REAL,processed_at REAL,request_id TEXT,processing_status TEXT,
        PRIMARY KEY(page_id,channel,conversation_id,message_id))""")


def state(db):
    s=dict(db.execute('SELECT * FROM meta_reader WHERE page_id=?',(PAGE_ID,)).fetchone())
    for bound in ('min','max'):
        key=bound+'_seconds'
        if s.get(key) is None:
            s[key]=60*s[bound+'_minutes']
    return s


def view(db):
    s=state(db)
    if s['status'] in ('reading','waiting') and s['lease']<=time.time():
        s.update(status='error',dispatch=0,pause_reason='Venció la reserva del lector. Verifica el acceso antes de reanudar.')
    for k in ('owner','lease','turn','turn_delay'):
        s.pop(k,None)
    for priority,name in enumerate(('normal','priority')):
        s[name]=db.execute("""SELECT count(*) FROM meta_conversations
            WHERE page_id=? AND status='queued' AND priority=?""",(PAGE_ID,priority)).fetchone()[0]
    s['restriction_active']=bool(s['restriction_active'])
    return s


def acquire(db,now,*,pilot_until=None):
    """Only called by an explicit, authorized start. Never auto-resume a restriction."""
    if pilot_until is not None and pilot_until<=now:
        raise HTTPException(409,'El horario de la prueba terminó.')
    owner=uuid.uuid4().hex
    if not db.execute("""UPDATE meta_reader SET owner=?,lease=?,pilot_until=?,status='waiting',restriction_active=0,
            pause_reason='',turn=NULL,dispatch=0 WHERE page_id=? AND (owner IS NULL OR lease<=?)""",
            (owner,now+180,pilot_until,PAGE_ID,now)).rowcount:
        raise HTTPException(409,'Ya hay un lector de Meta activo.')
    return owner


def active(db,owner,now=None):
    s=state(db)
    clock=time.time() if now is None else now
    return bool(owner and s['owner']==owner and s['lease']>clock
                and (s.get('pilot_until') is None or clock<s['pilot_until'])
                and not s['restriction_active'] and s['status'] in ('reading','waiting'))


def halt(db,status,reason='',owner=None):
    if owner and state(db)['owner']!=owner:
        return
    db.execute("""UPDATE meta_reader SET status=?,pause_reason=?,owner=NULL,lease=0,pilot_until=NULL,turn_delay=NULL,
        restriction_active=?,turn=NULL,dispatch=0 WHERE page_id=? AND (restriction_active=0 OR ?='restricted')""",
        (status,reason,int(status=='restricted'),PAGE_ID,status))


def _signature(row,unread):
    parts=[row.get('activity'),unread,row.get('preview'),row.get('mid')]
    return hashlib.sha256(json.dumps(parts,ensure_ascii=False).encode()).hexdigest()


def _already_read(db,old,row,signature,unread):
    # A cleared badge is only a read acknowledgement when the exact inbound MID
    # was committed, its metadata is otherwise unchanged and no work is queued.
    mid=row.get('mid')
    if (not old or old['status']!='checked' or unread is not False or row.get('force')
            or not mid or mid!=old['last_processed_message_id']
            or row.get('name')!=old['customer_name']):
        return False
    if old['read_signature']==signature:
        return True
    # An outgoing MID can change the preview after we successfully delivered.
    # Never trust a preview, a name or the existence of a draft as proof.
    return bool(db.execute("""SELECT 1 FROM meta_processed p WHERE p.page_id=?
        AND p.channel='messenger' AND p.conversation_id=? AND p.message_id=? AND p.direction='assistant'""",
        (PAGE_ID,old['conversation_id'],mid)).fetchone())


def discover(db,rows,now):
    """A preview is only a change signal. No private previews in SQLite."""
    for r in rows:
        cid=str(r.get('id',''))
        if not cid.isdigit():
            continue
        unread=r.get('unread')
        if unread in ('0',0,False):
            unread=False
        signature=_signature(r,unread)
        old=db.execute("""SELECT * FROM meta_conversations WHERE page_id=? AND channel='messenger'
            AND conversation_id=?""",(PAGE_ID,cid)).fetchone()
        if old and old['signature']==signature and not r.get('force'):
            continue
        if _already_read(db,old,r,signature,unread):
            db.execute("""UPDATE meta_conversations SET signature=?,read_signature=NULL,
                last_seen_message_id=?,last_activity_at=?,updated_at=?
                WHERE page_id=? AND conversation_id=? AND channel='messenger'""",
                (signature,r['mid'],r.get('activity'),now,PAGE_ID,cid))
            continue
        changed_mid=bool(old and r.get('mid') and old['last_seen_message_id']!=r['mid'])
        high=int(bool(r.get('unread') not in (None,'','0',0,False) or r.get('force')
                      or changed_mid or old and old['last_checked_at']))
        db.execute("""INSERT INTO meta_conversations(page_id,channel,conversation_id,customer_name,
            last_seen_message_id,last_activity_at,status,priority,updated_at,signature,queued_at,read_signature)
            VALUES(?,'messenger',?,?,?,?,'queued',?,?,?,?,?)
            ON CONFLICT(page_id,channel,conversation_id) DO UPDATE SET
            customer_name=coalesce(nullif(excluded.customer_name,''),customer_name),
            last_seen_message_id=excluded.last_seen_message_id,last_activity_at=excluded.last_activity_at,
            status='queued',priority=max(priority,excluded.priority),updated_at=excluded.updated_at,
            signature=excluded.signature,read_signature=excluded.read_signature,
            queued_at=ifnull(queued_at,excluded.queued_at),due=0""",
            (PAGE_ID,cid,r.get('name',''),r.get('mid'),r.get('activity'),high,now,signature,now,
             _signature(r,False) if unread else None))
        if high and (not old or old['status']!='queued'):
            db.execute('UPDATE meta_reader SET detected=detected+1 WHERE page_id=?',(PAGE_ID,))


def next_chat(db,now):
    preferred=0 if state(db)['streak']>=2 else 1
    row=db.execute("""SELECT * FROM meta_conversations WHERE page_id=? AND status='queued' AND due<=?
        ORDER BY (priority=?) DESC,queued_at,rowid LIMIT 1""",(PAGE_ID,now,preferred)).fetchone()
    return dict(row) if row else None


def begin(db,owner,kind,now):
    s=state(db)
    if not active(db,owner,now) or s['turn'] or now<s['next_allowed_read_at']:
        return None
    batch,cycle=s['batch_count'],s['cycle_count']
    if cycle>=100:
        db.execute("UPDATE meta_reader SET cycle_id=cycle_id+1 WHERE page_id=?",(PAGE_ID,))
        cycle=batch=0
    if batch>=10:
        batch=0
    delay=random.randint(s['min_seconds'],s['max_seconds'])
    if batch==9 or cycle==99:
        delay=max(delay,60*s['rest_minutes'])
    token=uuid.uuid4().hex
    db.execute("""UPDATE meta_reader SET batch_count=?,cycle_count=?,status='reading',turn=?,last_kind=?,
        next_allowed_read_at=?,lease=?,turn_delay=?,scan_due=CASE WHEN ?=10 OR ?=100 THEN 0 ELSE scan_due END
        WHERE page_id=?""",(batch+1,cycle+1,token,kind,now+delay,now+600,delay,batch+1,cycle+1,PAGE_ID))
    return token


def finish(db,owner,token,now,chat=None,ok=True):
    s=state(db)
    if not token or not active(db,owner,now) or s['turn']!=token:
        return
    db.execute("""UPDATE meta_reader SET status='waiting',turn=NULL,lease=?,last_success_at=?,
        next_allowed_read_at=max(next_allowed_read_at,?,?+coalesce(turn_delay,0)),turn_delay=NULL,
        pause_reason=? WHERE page_id=?""",(now+180,now if ok else s['last_success_at'],
        now+60*s['rest_minutes'] if s['batch_count']==10 or s['cycle_count']==100 else 0,
        now,'' if ok else 'No se pudo comprobar el hilo. Se conserva la solicitud.',PAGE_ID))
    if chat:
        cid=chat['conversation_id']
        if ok:
            db.execute("""UPDATE meta_conversations SET status='checked',priority=0,last_checked_at=?,
                queued_at=NULL,updated_at=? WHERE conversation_id=? AND page_id=? AND channel='messenger'
                AND signature=?""",(now,now,cid,PAGE_ID,chat['signature']))
            if not chat['priority']:
                db.execute("UPDATE meta_reader SET conversation_cursor=?,streak=0 WHERE page_id=?",(cid,PAGE_ID))
        else:
            db.execute("""UPDATE meta_conversations SET due=?,queued_at=? WHERE page_id=?
                AND channel='messenger' AND conversation_id=?""",(now+900,now,PAGE_ID,cid))
    if (chat or s['last_kind']=='lookup') and s['streak']>=2:
        db.execute('UPDATE meta_reader SET streak=0 WHERE page_id=?',(PAGE_ID,))
    elif not chat or chat['priority'] or not ok:
        db.execute('UPDATE meta_reader SET streak=streak+1 WHERE page_id=?',(PAGE_ID,))


def record(db,snapshot,now,closed=False):
    """A request and its inbound IDs commit together. Never infer direction from an attachment."""
    import meta_intake
    cid=snapshot['thread_id']
    if snapshot.get('page_id')!=PAGE_ID or not cid.isdigit() or not snapshot.get('name'):
        raise ValueError('Identidad de Messenger sin comprobar')
    meta_intake.setup(db)
    messages=snapshot['messages']
    incoming=[]
    for m in reversed(messages):
        if m.get('role')!='user' or not re.fullmatch(r'mid\.\S+',m.get('id') or ''):
            break
        incoming.insert(0,m)
    valid=[m for m in messages if re.fullmatch(r'mid\.\S+',m.get('id') or '')]
    if not valid or len({m['id'] for m in valid})!=len(valid):
        raise ValueError('No se pudo identificar el último mensaje')
    new=set()
    for m in valid:
        if db.execute("""INSERT OR IGNORE INTO meta_processed VALUES(?,'messenger',?,?,?,?,?,NULL,?)""",
              (PAGE_ID,cid,m['id'],m['role'],now,now,'historical' if m['role']=='user' else 'observed')).rowcount:
            new.add(m['id'])
    key=None
    if incoming and incoming[-1]['id'] in new and not closed:
        event=f"{PAGE_ID}:{cid}:{incoming[-1]['id']}"
        raw='\n'.join(m.get('content','') for m in incoming if m['id'] in new)
        if not jobs.arepo_album.clarification(raw):
            meta_intake.capture(db,event,cid,snapshot['name'],raw,'messenger')
        linked=db.execute("SELECT request FROM events WHERE event=? AND origin='messenger'",(event,)).fetchone()
        key=linked[0] if linked else None
        for m in incoming:
            if m['id'] in new:
                db.execute("""UPDATE meta_processed SET request_id=?,processing_status=? WHERE page_id=?
                    AND channel='messenger' AND conversation_id=? AND message_id=?""",
                    (key,'registered' if key else 'context',PAGE_ID,cid,m['id']))
    db.execute("""UPDATE meta_conversations SET last_processed_message_id=?,last_checked_at=?
        WHERE page_id=? AND channel='messenger' AND conversation_id=?""",(valid[-1]['id'],now,PAGE_ID,cid))
    db.execute("""UPDATE meta_reader SET processed=processed+?,duplicates=duplicates+? WHERE page_id=?""",
               (len(new),int(bool(incoming and incoming[-1]['id'] not in new)),PAGE_ID))
    return key
