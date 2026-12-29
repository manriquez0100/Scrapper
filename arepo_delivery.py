"""SQLite delivery fence. Expiry is safe only BEFORE the external action."""
import time, uuid
from fastapi import HTTPException


def migrate(db):
    # One reconciliation pass for pre-fence reminders. Never retry uncertain SMTP.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_reminders'").fetchone():
        db.execute("""UPDATE delivery_reminders SET status='legacy_review' WHERE status='notified'
            AND request IN (SELECT id FROM delivery_ready)""")
    db.execute("""CREATE TABLE IF NOT EXISTS delivery_fence(
        conversation TEXT PRIMARY KEY, request TEXT UNIQUE NOT NULL, token TEXT NOT NULL,
        stage TEXT NOT NULL, position INTEGER NOT NULL, expires REAL NOT NULL, started REAL)""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS delivery_photo AFTER INSERT ON photo_receipts
        BEGIN DELETE FROM delivery_fence WHERE request=new.request AND stage='photo'
        AND position=new.position; END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS delivery_done AFTER UPDATE OF state ON customer_requests
        WHEN new.state='sent' BEGIN DELETE FROM delivery_fence WHERE request=new.id; END""")


def reserve(db,row,plan,token=None):
    key,chat=row['id'],row['conversation']
    stage=plan['step']
    if stage=='done':
        return plan
    if stage not in ('photo','quote') or chat.startswith('fb-') or not chat:
        raise HTTPException(409,'Usa la reserva de respuesta pública.')
    now=time.time()
    pos=plan.get('position',-1)
    db.execute('DELETE FROM delivery_fence WHERE started IS NULL AND expires<=?',(now,))
    if token is not None:
        changed=db.execute("""UPDATE delivery_fence SET started=? WHERE token=? AND request=?
            AND conversation=? AND stage=? AND position=? AND started IS NULL""",
            (now,token,key,chat,stage,pos))
        if not changed.rowcount:
            raise HTTPException(409,'Reserva inválida o intento pendiente de comprobante. Concilia sin repetir.')
        return dict(plan,conversation=chat)
    token=uuid.uuid4().hex
    if not db.execute('INSERT OR IGNORE INTO delivery_fence VALUES(?,?,?,?,?,?,NULL)',
                      (chat,key,token,stage,pos,now+180)).rowcount:
        raise HTTPException(409,'Conversación reservada. Comprueba el envío antes de continuar.')
    return dict(token=token,stage=stage,expires=now+180,conversation=chat)


def metrics(db):
    now=time.time()
    stats=dict(db.execute("""SELECT count(*) received,
        sum(state='sent') converted,
        count(*) FILTER (WHERE state='review') review
        FROM customer_requests WHERE origin='messenger' AND received>=?""",(now-3600,)).fetchone())
    stats['conversion_pct']=round(100*stats['converted']/stats['received'],1) if stats['received'] else None
    stats.update(dict(db.execute("""SELECT
        count(*) FILTER (WHERE state='no_match') missing,
        count(*) FILTER (WHERE state='technical_error') errors,
        count(*) FILTER (WHERE state='partial') partial
        FROM local_quotes WHERE checked>=?""",(now-3600,)).fetchone()))
    stats['published']=db.execute("SELECT count(DISTINCT book_id) FROM customer_requests WHERE published>=?",(now-3600,)).fetchone()[0]
    stats.update(dict(db.execute("""SELECT count(DISTINCT conversation) conversations,
        coalesce(round((?-min(published))/60),0) oldest_minutes,
        coalesce(sum(CASE WHEN conversation NOT LIKE 'fb-%' THEN
        max(0,coalesce(json_array_length(result,'$.image_urls'),0)-
        (SELECT count(*) FROM photo_receipts WHERE request=r.id)) ELSE 0 END),0) pending_photos
        FROM delivery_ready r""",(now,)).fetchone()))
    return stats
