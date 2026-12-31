"""Read-only seller analytics. No customer identifiers, sends or payment writes."""
from collections import Counter
from datetime import datetime, time as midnight, timedelta
from decimal import Decimal, InvalidOperation
import json
import math
import re
import statistics
import unicodedata
from zoneinfo import ZoneInfo


TZ = ZoneInfo('America/Mexico_City')
PHASES = (('received', 'started'), ('started', 'found'), ('found', 'published'),
          ('published', 'responded'), ('received', 'responded'))


def money_cents(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        amount = Decimal(str(value)) * 100
        if not amount.is_finite() or amount < 0 or amount != amount.to_integral_value():
            return None
        return int(amount)
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None


def valid_time(value, now):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 < value <= now


def words(value):
    return ' '.join(re.findall(r'[a-z0-9]+', unicodedata.normalize('NFKD', str(value or '').lower()).encode('ascii', 'ignore').decode()))


def reason(row):
    # Classify only recorded reasons, with no verbatim customer text in analytics.
    # Technical/source limitations are operational blockers, not lost sales.
    text = words(' '.join(str(row[k] or '') for k in ('error','reconcile_reason','public_reason','publication_error')))
    if re.search(r'\b(?:cliente.*rechazo.*(?:precio|caro)|demasiado caro|precio de oro|cliente.*precio.*rechaz)\b', text):
        return 'precio_rechazado', True
    if re.search(r'\b(?:cliente.*(?:ya lo compro|ya lo consiguio|ya lo encontro)|ya no lo necesita)\b', text):
        return 'resuelto_por_cliente', True
    if re.search(r'\b(?:cliente.*(?:cancelo|rechazo|desistio|no quiere|no desea|no le interesa)|solicitud cancelada)\b', text):
        return 'desistimiento', True
    if row['state']=='closed' and row['origin']=='deep':
        return 'sin_coincidencia_confirmada', True
    if row['state'] in ('cancelled','closed'):
        return 'cierre_sin_motivo', True
    if re.search(r'\b(?:envio incierto|comprobante|reservad|duplicad|concili|verifica el envio)\w*\b',text):
        return 'entrega_por_conciliar', False
    if re.search(r'\b(?:error tecnico|timeout|captcha|conexi|fallo tecnico|no se pudo|bloqueo|429)\w*\b',text) or row['local_status']=='technical_error':
        return 'bloqueo_tecnico', False
    if re.search(r'\b(?:vigencia|disponibilidad|existencia|plazo|costo|precio|proveedor|edicion)\b',text) or row['local_status'] in ('no_match','partial','candidate'):
        return 'oferta_por_verificar', False
    if re.search(r'\b(?:aprobacion|revisa el contexto|identidad|destinatario|no enviar|restriccion|escribio de nuevo|etapa manual)\b',text) or row['state']=='review':
        return 'revision_manual', False
    if row['state']=='superseded':
        return 'oferta_sustituida', False
    if text:
        return 'otro_bloqueo_registrado', False
    return None, False


def stats(values):
    values = sorted(values)
    if not values:
        return dict(n=0, median_seconds=None, p95_seconds=None)
    return dict(n=len(values),median_seconds=round(statistics.median(values)),
                p95_seconds=round(values[math.ceil(.95*len(values))-1]))


def conversion(db, days=30, clock=None):
    clock=clock or datetime.now(TZ)
    now=clock.timestamp()
    today=clock.astimezone(TZ).date()
    first=today-timedelta(days=days-1)
    start=datetime.combine(first,midnight.min,TZ).timestamp()
    data=db.execute("""SELECT r.state,r.origin,r.received,r.started,r.found,r.published,r.responded,r.result,r.error,
        (length(trim(coalesce(r.proof,'')))>0 OR EXISTS(SELECT 1 FROM delivery_links l
            WHERE l.request=r.id AND length(trim(coalesce(l.message,'')))>0)) AS confirmed,
        (SELECT reason FROM reconciliation WHERE request=r.id) AS reconcile_reason,
        (SELECT reason FROM public_tracking WHERE request=r.id) AS public_reason,
        (SELECT error FROM publication_outbox WHERE book_id=r.book_id) AS publication_error,
        (SELECT state FROM local_quotes WHERE request=r.id) AS local_status
        FROM customer_requests r WHERE r.state NOT IN ('merged','superseded')
        AND ((r.received>=? AND r.received<=?) OR (r.responded>=? AND r.responded<=?))""",
        (start,now,start,now)).fetchall()
    cohort=[r for r in data if valid_time(r['received'],now) and r['received']>=start]
    # Deep requests are site searches, not necessarily a delivered customer quote.
    customer_cohort=[r for r in cohort if r['origin']=='messenger']
    delivered=lambda r:r['origin']=='messenger' and r['state']=='sent' and r['confirmed'] and valid_time(r['responded'],now)
    sent=[r for r in data if delivered(r) and r['responded']>=start]
    completed=sum(1 for r in customer_cohort if delivered(r))
    stages={}
    for a,b in PHASES:
        stages[a+'_'+b]=stats([r[b]-r[a] for r in sent if valid_time(r[a],now) and valid_time(r[b],now) and r[b]>=r[a]])
    quoted=expected=margin_base=0
    prices=costs=0
    for r in sent:
        try:
            item=json.loads(r['result'] or '{}')
            price=money_cents(item.get('price'))
            cost=money_cents(item.get('cost'))
            shipping=money_cents(item.get('shipping'))
        except (ValueError,AttributeError,TypeError):
            continue
        if price is None or price<=0:
            continue
        prices+=1; quoted+=price
        if cost is not None and shipping is not None:
            costs+=1; margin_base+=price; expected+=price-cost-shipping
    lost=Counter()
    blockers=Counter()
    for r in cohort:
        if delivered(r):
            continue
        key,terminal=reason(r)
        if key:
            (lost if terminal else blockers)[key]+=1
    return dict(period=dict(days=days,from_date=first.isoformat(),to_date=today.isoformat(),from_epoch=start,to_epoch=now,
                            timezone='America/Mexico_City'),
                intake=dict(requests=len(cohort), customer_requests=len(customer_cohort), deep_requests=len(cohort)-len(customer_cohort),
                            states=dict(Counter(r['state'] for r in cohort)), confirmed_quotes_in_cohort=completed,
                            quoted_pct=round(100*completed/len(customer_cohort),1) if customer_cohort else None),
                quotes=dict(confirmed=len(sent),quoted_cents=quoted,with_price=prices,unknown_price=len(sent)-prices,
                            with_supplier_cost=costs,unknown_supplier_cost=len(sent)-costs,expected_margin_cents=expected if costs else None,
                            expected_margin_pct=round(100*expected/margin_base,1) if margin_base else None),
                elapsed_seconds=stages, recorded_endings=dict(lost), open_blockers=dict(blockers))
