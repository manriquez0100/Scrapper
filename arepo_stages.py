"""Seller routing. A stage can veto work, never authorize a payment or a send."""
import re
import os
import json
from fastapi import HTTPException
from pydantic import BaseModel, StrictBool
from arepo_match import words

DRAFTS = {
    'welcome': '¡Hola! ¿Qué libro buscas?',
    'intake': '¿Me confirmas el título, autor o ISBN y la edición que buscas?',
    'quote': 'Revisar disponibilidad, total, fotos y plazo antes de cotizar.',
    'intent': '¿Me confirmas qué ejemplar deseas comprar?',
    'paid': 'Revisar el seguimiento del pedido con pago verificado.',
}


def local_search_enabled():
    return os.getenv('AREPO_LOCAL_SEARCH',os.getenv('AREPO_PILOT','0'))=='1'


def authorized(flags):
    # A Dot session is scoped to one live reader. It never enables old mailers
    # or the external /delivery-start transport by changing AREPO_PILOT.
    return bool(flags and (os.getenv('AREPO_PILOT')=='1' or flags.get('dot_session'))
                and flags.get('enabled') and flags.get('auto_send_enabled'))


class Switch(BaseModel):
    enabled: StrictBool


def settings(db):
    values = dict.fromkeys(DRAFTS, True)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='arepo_stages'").fetchone():
        for key, value in db.execute('SELECT stage,enabled FROM arepo_stages'):
            if key in values:
                values[key] = value == 1
    return values


def set_stage(db, stage, enabled):
    if stage not in DRAFTS:
        raise HTTPException(404, 'Etapa desconocida')
    db.execute('CREATE TABLE IF NOT EXISTS arepo_stages(stage TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)))')
    db.execute('INSERT INTO arepo_stages VALUES(?,?) ON CONFLICT(stage) DO UPDATE SET enabled=excluded.enabled',
               (stage, int(enabled)))
    return settings(db)


def require(db, stage):
    if not settings(db).get(stage):
        raise HTTPException(409, 'Etapa manual. Conserva el borrador y no envíes.')


def classify(profile, quoted=False):
    meta = profile.get('meta') or {}
    history = meta.get('messages') or []
    if not history or history[-1].get('role') != 'user':
        return None
    recent = []
    for message in reversed(history):
        if message.get('role') != 'user':
            break
        recent.append(message.get('content') or '')
    text = ' '.join(words(' '.join(reversed(recent))))
    if not text or re.search(r'\b(no gracias|no me interesa|cancelar|ya no|ya lo compre|no quiero|no deseo|no lo quiero|no la quiero|no voy a comprar|dejalo|demasiado caro|precio de oro)\b', text):
        return None
    if re.search(r'\b(comprobante|pague|deposit[eoa]|transferi|transferencia|pago realizado|ya pagado|ya mande|recibo|pagado)\b',text):
        return None
    if re.search(r'\b(si lo quiero|lo quiero|la quiero|me lo llevo|me la llevo|quiero comprar|deseo comprar|como (te |le )?pago|como (lo |la )?compro|apartamelo|quiero hacer el pedido)\b', text):
        return 'intent'
    if re.fullmatch(r'(hola|buen(os|as)? (dia|dias|tardes|noches)|saludos|hola buenas|buenas)',text):
        return 'welcome'
    if re.fullmatch(r'(ok|gracias|muchas gracias|perfecto|listo|si|no)',text):
        return None
    if quoted and re.fullmatch(r'(y |el )?(precio|costo|cuanto cuesta|cuanto tarda|envio|disponible|cuanto es)',text):
        return 'quote'
    return 'intake'


def quote_continuation(db, profile):
    """A verified album is part of an active quote, not a new intake.
    This is routing only; private_action still checks the actual receipt/fence.
    """
    import arepo_requests as jobs
    from arepo_album import album, context
    from arepo_evidence import PAGE_ID
    chat=profile.get('meta') or {}
    thread=str(chat.get('thread_id') or '')
    if not thread.isdigit() or str(chat.get('page_id'))!=PAGE_ID:
        return False
    rows=list(db.execute("""SELECT * FROM customer_requests WHERE conversation=?
        AND origin='messenger' AND state IN ('published','notified') AND public_url IS NOT NULL
        AND EXISTS(SELECT 1 FROM photo_receipts WHERE request=customer_requests.id)""",(thread,)))
    if len(rows)!=1:
        return False
    row=dict(rows[0])
    if jobs.normalized(chat.get('name',''))!=jobs.normalized(row['customer']) or not row['customer']:
        return False
    if jobs.is_comment(row) or db.execute("SELECT 1 FROM delivery_fence WHERE conversation=? AND started IS NOT NULL",(thread,)).fetchone():
        return False
    if any(x.get('status') in ('sending','unknown','delivery_unknown') for x in profile.get('outbound',{}).values()):
        return False
    try:
        book=json.loads(row['result'])
        messages=chat.get('messages') or []
        event=json.loads(row['details'])['event'].split(':',2)
        if event[:2]!=[PAGE_ID,thread] or len(event)!=3:
            return False
        anchors=[i for i,m in enumerate(messages) if m.get('id')==event[2] and m.get('role')=='user']
        if len(anchors)!=1:
            return False
        tail=messages[anchors[0]+1:]
        while tail and jobs.acknowledgement(row,tail[0]):
            tail=tail[1:]
        receipts=list(db.execute("SELECT position,conversation,message FROM photo_receipts WHERE request=? ORDER BY position",(row['id'],)))
        count=len(receipts)
        total=len(album(book))
        if not count or count>total or len(tail)<count:
            return False
        if len({m.get('id') for m in tail})!=len(tail):
            return False
        # Only actual registered photo IDs, in precisely the registered order.
        for i,r in enumerate(receipts):
            m=tail[i]
            if (r['position']!=i or r['conversation']!=thread or r['message']!=m.get('id')
                    or not re.fullmatch(r'mid\.\S+',r['message'])
                    or m.get('role') not in ('assistant','attachment') or not m.get('image_attachment')):
                return False
        if len(tail)==count:
            return True
        if count!=total:
            return False
        remaining,question=context(tail,count,book)
        return question and len(remaining)==count
    except (HTTPException,KeyError,TypeError,ValueError):
        return False


def route(db, profile):
    meta = profile.get('meta') or {}
    thread = str(meta.get('thread_id') or '')
    quoted = bool(thread and db.execute("SELECT 1 FROM customer_requests WHERE conversation=? AND state='sent'",(thread,)).fetchone())
    from arepo_followups import status_continuation
    continuing = quote_continuation(db, profile) or status_continuation(db, profile)
    stage = 'quote' if continuing else classify(profile, quoted)
    flags = transport() if transport else None
    blocked = (not stage or profile.get('automation_closed')
               or (flags is not None and (not authorized(flags) or thread in flags.get('excluded_thread_ids',[])))
               or meta.get('status') in ('paid','closed','sent','sending','delivery_unknown','unknown','uncertain')
               or profile.get('lifecycle',{}).get('stage') in ('Pago confirmado en el chat','Pago reportado por verificar','Envío reportado'))
    return dict(stage=stage, draft=DRAFTS.get(stage,'Revisar manualmente el historial y la evidencia.'),
                manual=bool(blocked or not settings(db).get(stage)), already_quoted=quoted, continuation=continuing)


def meta_allowed(profile, flags, results=False):
    import arepo_requests as jobs
    meta = profile.get('meta') or {}
    if (os.getenv('AREPO_PILOT')!='1' or not flags.get('enabled') or not flags.get('auto_send_enabled')
            or str(meta.get('thread_id')) in flags.get('excluded_thread_ids',[])):
        return False
    with jobs.transaction(read=True) as db:
        decision = route(db, profile)
        return not decision['manual'] and not decision['continuation'] and (not results or (settings(db)['quote'] and not decision['already_quoted']))


def enabled(stage):
    import arepo_requests as jobs
    with jobs.transaction(read=True) as db:
        return settings(db)[stage]

def require_enabled(stage):
    if not enabled(stage):
        raise HTTPException(409,'Etapa manual. No automatizar.')

transport = None


def check_transport(thread):
    # Standalone offline routers do not install a Meta reader.
    if transport is not None:
        flags = transport()
        if (not authorized(flags)
                or thread in flags.get('excluded_thread_ids',[])):
            raise HTTPException(409,'Automatización pausada o conversación excluida.')


def followup(order, active):
    if (order.get('mode')!='live' or order.get('paymentStatus')!='approved'
            or order.get('paymentReview') or not order.get('paidAt')
            or not order.get('paymentId') or not order.get('id')
            or order.get('fulfillmentStatus')!='new'):
        return None
    return dict(reference=str(order['id'])[:8], stage='paid', manual=not active,
                draft='Hemos recibido el pago de tu pedido. Te avisaremos cuando esté listo para envío.' if active else '',
                send_authorized=False)
