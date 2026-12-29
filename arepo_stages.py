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
    if not text or re.search(r'\b(no gracias|no me interesa|cancelar|ya no|ya lo compre|no quiero|no deseo|no lo quiero|no la quiero|no voy a comprar)\b', text):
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


def route(db, profile):
    meta = profile.get('meta') or {}
    thread = str(meta.get('thread_id') or '')
    quoted = bool(thread and db.execute("SELECT 1 FROM customer_requests WHERE conversation=? AND state='sent'",(thread,)).fetchone())
    stage = classify(profile, quoted)
    flags = transport() if transport else None
    blocked = (not stage or profile.get('automation_closed')
               or (flags is not None and (os.getenv('AREPO_PILOT')!='1' or not flags.get('enabled')
                   or not flags.get('auto_send_enabled') or thread in flags.get('excluded_thread_ids',[])))
               or meta.get('status') in ('paid','closed','sent','sending','delivery_unknown','unknown','uncertain')
               or profile.get('lifecycle',{}).get('stage') in ('Pago confirmado en el chat','Pago reportado por verificar','Envío reportado'))
    return dict(stage=stage, draft=DRAFTS.get(stage,'Revisar manualmente el historial y la evidencia.'),
                manual=bool(blocked or not settings(db).get(stage)), already_quoted=quoted)


def meta_allowed(profile, flags, results=False):
    import arepo_requests as jobs
    meta = profile.get('meta') or {}
    if (os.getenv('AREPO_PILOT')!='1' or not flags.get('enabled') or not flags.get('auto_send_enabled')
            or str(meta.get('thread_id')) in flags.get('excluded_thread_ids',[])):
        return False
    with jobs.transaction(read=True) as db:
        decision = route(db, profile)
        return not decision['manual'] and (not results or (settings(db)['quote'] and not decision['already_quoted']))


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
        if (os.getenv('AREPO_PILOT')!='1' or not flags.get('enabled') or not flags.get('auto_send_enabled')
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
