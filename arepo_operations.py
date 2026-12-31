"""Read-only snapshot of the local Meta workload and confirmed deliveries."""
import json
import time
from statistics import mean

from arepo_conversion import money_cents, valid_time

HOUR = 3600
DAY = 24 * HOUR
STATES = {
    'received': 'Recibida', 'searching': 'En búsqueda', 'pending_publication': 'Por publicar',
    'notified': 'Ficha publicada', 'published': 'Ficha publicada', 'review': 'Por revisar',
    'uncertain': 'Envío incierto', 'clarification': 'Aclaración pendiente', 'sent': 'Por conciliar',
}
SEARCH = {
    'candidate': 'Validar el ejemplar', 'partial': 'Revisar resultados parciales',
    'technical_error': 'Reintentar fuentes con error', 'no_match': 'Ampliar la búsqueda',
    'queued': 'Esperar turno de búsqueda', 'running': 'Consultar librerías',
}
DISPATCH = {
    'waiting_route': 'Esperando enlace del comentario',
    'queued': 'Verificar antes de enviar', 'active': 'Entrega en curso', 'retry': 'Revisar el envío',
    'uncertain': 'Conciliar sin reenviar', 'review': 'Revisar la entrega',
    'sent': 'Comprobar el registro del envío', 'cancelled': 'Revisar la cancelación',
}


def _terms(raw):
    try:
        book = json.loads(raw or '{}')
        price, cost, shipping = (money_cents(book.get(k)) for k in ('price', 'cost', 'shipping'))
    except (ValueError, TypeError, AttributeError):
        return None, None, None
    total = None if cost is None or shipping is None else cost + shipping
    return (price / 100 if price else None, total / 100 if total is not None else None,
            (price - total) / 100 if price and total is not None else None)


def _requests(db, tables, since):
    # Staged deployments can be read before the workers have created their own tables.
    optional = {
        'search_recovery': ('s', 's.action search_action,s.due search_due,s.reason search_reason'),
        'delivery_tasks': ('d', 'd.state task,d.due task_due,d.reason task_reason'),
        'delivery_exceptions': ('x', 'x.price exception_price,x.book_id exception_book,x.authorized authorized'),
        'flow_outcome': ('o', 'o.request outcome'),
        'reconcile_retries': ('z', 'z.due reconcile_due,z.attempts reconcile_attempts'),
        'flow_retry': ('f', 'f.due flow_due'),
    }
    fields, joins = [], []
    for table, (alias, columns) in optional.items():
        if table in tables:
            fields.append(columns)
            joins.append(f'LEFT JOIN {table} {alias} ON {alias}.request=r.id')
    extra = ', ' + ', '.join(fields) if fields else ''
    query = f"""
        SELECT r.id, r.customer, r.conversation, r.title, r.state, r.received, r.found,
            r.published, r.responded, r.public_url, r.book_id, r.error,
            CASE WHEN r.state IN ('published','notified','pending_publication','review','sent') THEN r.result END result,
            (length(trim(coalesce(r.proof,'')))>0 OR length(trim(coalesce(l.message,'')))>0) confirmed,
            q.state local_state, q.created local_due, c.reason reconcile_reason,
            p.phase phase, p.reason public_reason, b.error publication_error, b.retry publication_due
            {extra}
        FROM customer_requests r
        LEFT JOIN local_quotes q ON q.request=r.id
        LEFT JOIN reconciliation c ON c.request=r.id
        LEFT JOIN public_tracking p ON p.request=r.id
        LEFT JOIN delivery_links l ON l.request=r.id
        LEFT JOIN publication_outbox b ON b.book_id=r.book_id
        {' '.join(joins)}
        WHERE r.origin='messenger' AND trim(r.title)!='' AND r.state NOT IN ('superseded','merged')
        AND (r.received>=? OR r.responded>=? OR r.found>=?
             OR r.state NOT IN ('sent','cancelled','closed')
             OR (r.state='sent' AND coalesce(r.proof,l.message,'')=''))
        """
    for row in db.execute(query, (since, since, since)):
        yield dict(row)


def _pending(row, now):
    state, local = row['state'], row['local_state']
    task = row.get('task')
    ready = state in ('published', 'notified') and bool(row['public_url'])
    price, cost, margin = _terms(row['result'])
    exception = bool(ready and price and price > 1500 and not (
        row['book_id'] and row.get('exception_book') == row['book_id']
        and row.get('exception_price') == price and valid_time(row.get('authorized'), now)))
    review = state in ('review', 'uncertain', 'clarification', 'sent')
    due = None
    reason = row['error'] or ''
    action = 'Revisar la solicitud' if review else 'Identificar el libro'
    if state == 'searching':
        action = SEARCH.get(local, 'Comprobar la búsqueda')
        reason = row.get('search_reason') or reason
        review = row.get('search_action') == 'review'
        if review:
            action = 'Revisar la búsqueda'
        elif local == 'queued':
            due = row['local_due']
        elif local != 'running':
            due = row.get('search_due')
    elif state == 'pending_publication':
        action = 'Comprobar la publicación'
        reason = row['publication_error'] or reason
        due = row['publication_due']
    elif ready:
        reason = row.get('task_reason') or row['reconcile_reason'] or row['public_reason'] or reason
        action = DISPATCH.get(task, 'Verificar la cotización')
        review = task in ('uncertain','review','sent','cancelled') or (
            not task and (row['phase'] in ('reserved','review') or bool(reason)))
        due = row.get('task_due') if task in ('retry', 'queued', 'uncertain') else None
        if task not in ('active','waiting_route'):
            retry_due = row.get('flow_due') or (row.get('reconcile_due') if (row.get('reconcile_attempts') or 0) < 8 else None)
            if retry_due and (not due or retry_due < due):
                action, due = 'Volver a comprobar el envío', retry_due
            elif review and not task:
                action = 'Revisar el hilo y el comprobante'
        if exception:
            review = True
            if task not in ('uncertain','sent','cancelled'):
                action, due = 'Autorizar el importe', None
    if row['confirmed'] or state == 'sent':
        review, exception, due = True, False, None
        action = 'Conciliar sin reenviar'
        reason = reason or 'El registro y el comprobante de entrega no coinciden.'
    if row['conversation'] and row['conversation'].startswith('fb-'):
        channel = 'Facebook'
    elif str(row['conversation'] or '').isdigit():
        channel = 'Messenger'
    else:
        channel = 'Manual'
    return dict(id=row['id'], customer=row['customer'], title=row['title'], channel=channel,
                state=STATES[state], action=action, reason=reason, review=review,
        due=due or None, received=row['received'], published=row['published'], book_id=row['book_id'],
                cost=cost, price=price, margin=margin, exception=exception, ready=ready)


def overview(db):
    """All timestamps are Unix seconds. A sent quote needs a real receipt per request."""
    now = time.time()
    since = now - DAY
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    current = int(now // HOUR) * HOUR
    hourly = {h: dict(hour=h, received=0, found=0, delivered=0, followups=0, sales=0)
              for h in range(current-23*HOUR, current+1, HOUR)}

    def count(event, at):
        if not valid_time(at, now) or at < since:
            return False
        bucket = hourly.get(int(at // HOUR) * HOUR)
        if bucket:
            bucket[event] += 1
        return True

    totals = dict.fromkeys(('ready','public','private','over_hour','searching','candidates','partial',
        'technical','running','scheduled','delivered_hour','delivered_day','followups_day',
        'review','blocked','conflicts','avoided'), 0)
    waiting, quotes, deliveries, confirmed = [], [], [], []
    for row in _requests(db, tables, since):
        count('received', row['received'])
        if count('found', row['found']) and valid_time(row['received'], row['found']):
            quotes.append(row['found'] - row['received'])
        state = row['state']
        if state == 'sent' and row['confirmed']:
            if count('delivered', row['responded']):
                price,cost,margin=_terms(row['result'])
                confirmed.append(dict(id=row['id'],title=row['title'],customer=row['customer'],
                    at=row['responded'],price=price,cost=cost,margin=margin))
                totals['delivered_day'] += 1
                totals['delivered_hour'] += int(row['responded'] >= now - HOUR)
                if valid_time(row['published'], row['responded']):
                    deliveries.append(row['responded'] - row['published'])
            continue
        if state not in STATES or row.get('outcome'):
            continue
        item = _pending(row,now)
        waiting.append(item)
        totals['review'] += int(item['review'])
        totals['blocked'] += int(item['review'] or row.get('task') == 'retry'
                                 or (state == 'searching' and row['local_state'] == 'technical_error'))
        if item['ready']:
            totals['ready'] += 1
            totals['public' if item['channel'] == 'Facebook' else 'private'] += 1
            totals['over_hour'] += int(valid_time(row['published'], now - HOUR))
        if state == 'searching':
            totals['searching'] += 1
            totals['scheduled'] += int(bool(item['due']))
            for status, key in (('candidate','candidates'), ('partial','partial'), ('technical_error','technical'), ('running','running')):
                if row['local_state'] == status:
                    totals[key] += 1
    if 'delivery_tasks' in tables:
        totals['avoided'], totals['conflicts'] = db.execute(
            'SELECT coalesce(sum(avoided),0),coalesce(sum(conflicts),0) FROM delivery_tasks').fetchone()
    if 'search_followups' in tables and any(r[1]=='sent_at' for r in db.execute('PRAGMA table_info(search_followups)')):
        for at, in db.execute("""SELECT min(sent_at) FROM search_followups WHERE state='sent'
                AND length(trim(message))>0 AND sent_at>=? GROUP BY message""", (since,)):
            if count('followups', at):
                totals['followups_day'] += 1
    if 'flow_outcome' in tables:
        for at, in db.execute("SELECT recorded FROM flow_outcome WHERE length(trim(sale))>0 AND recorded>=?", (since,)):
            count('sales', at)
    totals['wait_to_quote'] = round(mean(quotes)) if quotes else None
    totals['wait_to_delivery'] = round(mean(deliveries)) if deliveries else None
    waiting.sort(key=lambda r: (not r['ready'], not r['review'], r['due'] or 0, r['received'] or 0, r['id']))
    confirmed.sort(key=lambda item:item['at'], reverse=True)
    return dict(timestamp=now, totals=totals, hourly=list(hourly.values()), items=waiting, confirmed=confirmed)
