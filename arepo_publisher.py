"""Publication and mail processing for the backend pilot."""
import json
import logging
import arepo_stages as stages
import re
import time
from arepo_requests import transaction
from arepo_email_trigger import send_trigger, DeliveryUncertain

STORE = 'https://los-libros-de-la-buena-memoria-edks.onrender.com'


def publish(book, bid):
    from firestore_catalog import persist_catalog_books
    ids = []
    payload = {**book, 'url': f'{STORE}/libro/{bid}/', 'seller_name': 'Los libros de la buena memoria'}
    # Provider is private. ID must be generated with the same public seller identity.
    previous=payload.pop('_previous',None)
    if previous:
        previous={**previous,'url':payload['url'],'seller_name':payload['seller_name']}
    if not persist_catalog_books([payload],book['title'],saved_ids=ids,queue_index=True,previous_manual=previous) or ids != [bid]:
        raise ValueError('Identidad de publicación inesperada')


def verify(url, book):
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    options = webdriver.EdgeOptions()
    options.add_argument('--headless=new')
    with webdriver.Edge(options=options) as driver:
        driver.set_page_load_timeout(35)
        driver.get(url)
        from arepo_requests import normalized
        import arepo_match as match
        from selenium.common.exceptions import StaleElementReferenceException, TimeoutException

        def matches(driver):
            # Price may be rendered by the preview before the live catalog arrives.
            card=driver.find_element(By.CSS_SELECTOR,'.detail-copy[data-ready="true"]')
            price=driver.find_element(By.CSS_SELECTOR,'.purchase-card .book-price strong').text
            title=driver.find_element(By.CSS_SELECTOR,'.detail-copy h1').text
            author=driver.find_element(By.CSS_SELECTOR,'.detail-copy h2 a').text.removesuffix('↗')
            fields={node.find_element(By.TAG_NAME,'dt').text.strip().casefold():node.find_element(By.TAG_NAME,'dd').text
                    for node in card.find_elements(By.CSS_SELECTOR,'dl div')}
            if any(value and normalized(fields.get(label.casefold(),''))!=normalized(value) for label,value in
                   [('Formato',book['format']),('Condición',book['condition']),('ISBN',book['isbn']),('Edición',book['edition'])]):
                return False
            if 'description' in book:
                from arepo_offers import description_consistent
                description=card.find_element(By.CSS_SELECTOR,'.description').text
                previous=book.get('_previous') or {}
                if previous and previous.get('description')!=book['description']:
                    expected=book['description'] or 'Descripcion no disponible.'
                    if normalized(description)!=normalized(expected):
                        return False
                # Actual public content, not just the requested payload.
                from arepo_offers import _CLAUSE, _UNCERTAIN
                if _CLAUSE.search(description) or _UNCERTAIN.search(description):
                    match_period=re.fullmatch(r'(\d+)(?: a (\d+))? (.+)',book['delivery_estimate'])
                    if not match_period:
                        return False
                    lo,hi,unit=match_period.groups()
                    if not description_consistent(description,dict(delivery_from=int(lo),delivery_to=int(hi or lo),delivery_unit=unit)):
                        return False
            return (driver.current_url.rstrip('/')==url.rstrip('/') and match.words(title)==match.words(book['title'])
                    and match.authors(author,book['author'])
                    and card.get_attribute('data-delivery')==book['delivery_estimate']
                    and card.get_attribute('data-stock')==str(book['stock'])
                    and json.loads(card.get_attribute('data-images') or 'null')==book['image_urls']
                    and re.fullmatch(r'\s*\$\s*'+str(book['price'])+r'(?:\.00)?(?:\s*MXN)?\s*',price.replace(',','')) is not None)

        try:
            return WebDriverWait(driver,20,ignored_exceptions=(StaleElementReferenceException,)).until(matches)
        except TimeoutException:
            return False


def record_sent(db):
    db.execute('CREATE TABLE IF NOT EXISTS pilot_activity(id INTEGER PRIMARY KEY, sent REAL)')
    db.execute('INSERT OR REPLACE INTO pilot_activity VALUES(1,?)', (time.time(),))


def remind_pending():
    """One catch-up per undelivered quote. Never resubmit an ambiguous SMTP delivery."""
    from pathlib import Path
    from arepo_email_trigger import configured
    if not configured():
        return
    flags=json.loads(Path(__file__).with_name('meta_monitor.json').read_text(encoding='utf8'))
    if not (flags.get('enabled') and flags.get('auto_send_enabled')):
        return
    now=time.time()
    if not stages.enabled('quote'):
        return
    with transaction() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS delivery_reminders(
            request TEXT PRIMARY KEY, reserved REAL, status TEXT)""")
        if db.execute("SELECT 1 FROM delivery_reminders WHERE reserved>?",(now-120,)).fetchone():
            return
        pending=db.execute("""SELECT r.id,r.conversation FROM delivery_ready r
            JOIN publication_outbox p ON p.book_id=r.book_id AND p.state='verified'
            WHERE r.state='notified' AND r.published<? AND r.proof IS NULL AND r.error=''
            AND lower(r.details) NOT LIKE '%no enviar%'
            AND (r.conversation NOT LIKE 'fb-%' OR EXISTS(
              SELECT 1 FROM public_tracking t WHERE t.request=r.id AND t.phase='ready' AND t.checked>strftime('%s','now')-300))
            AND NOT EXISTS(SELECT 1 FROM delivery_links WHERE request=r.id)
            AND NOT EXISTS(SELECT 1 FROM public_claims WHERE request=r.id)
            AND NOT EXISTS(SELECT 1 FROM delivery_fence f WHERE f.conversation=r.conversation
                AND (f.started IS NOT NULL OR f.expires>strftime('%s','now')))
            AND NOT EXISTS(SELECT 1 FROM delivery_reminders d JOIN customer_requests b ON b.id=d.request
                WHERE b.conversation=r.conversation AND (d.status='uncertain'
                    OR d.reserved>strftime('%s','now')-3600
                    OR (d.status='notified' AND b.id=r.id AND r.conversation NOT LIKE 'fb-%')))
            AND NOT EXISTS(SELECT 1 FROM public_claims pc JOIN customer_requests cr ON pc.request=cr.id WHERE cr.state!='sent' AND pc.cid=substr(r.conversation,4) AND r.conversation LIKE 'fb-%')
            AND NOT EXISTS(SELECT 1 FROM reconciliation WHERE request=r.id)
            GROUP BY r.conversation HAVING min(r.published) IS NOT NULL
            ORDER BY r.published LIMIT 5""",(now-1800,)).fetchall()
        if not pending:
            return
        batch=[dict(request=r['id'],channel='facebook' if r['conversation'].startswith('fb-') else 'messenger') for r in pending]
        db.executemany("INSERT INTO delivery_reminders VALUES(?,?,'uncertain') ON CONFLICT(request) DO UPDATE SET status='uncertain',reserved=excluded.reserved",[(r['id'],now) for r in pending])
    try:
        ok=stages.enabled('quote') and send_trigger(dict(id=f'delivery-review-v3:{int(now//3600)}:'+','.join(r['id'] for r in pending),delivery_batch=batch))
    except DeliveryUncertain:
        return
    except Exception:
        ok=False
    with transaction() as db:
        db.executemany("UPDATE delivery_reminders SET status=? WHERE request=?",
                       [('notified' if ok else 'failed',r['id']) for r in pending])
    return True


def tick(lane=None):
    now = time.time()
    with transaction() as db:
        quote_on=stages.settings(db)['quote']
        if quote_on and lane!='delivery':
            db.execute("""UPDATE publication_outbox SET state='verify',retry=0
            WHERE state='verified' AND EXISTS (SELECT 1 FROM customer_requests r
            WHERE r.book_id=publication_outbox.book_id AND r.state='pending_publication')""")
        row = None if not quote_on or lane=='delivery' else db.execute("""SELECT p.*,max(r.found) checked FROM publication_outbox p
            JOIN customer_requests r ON p.book_id=r.book_id WHERE r.state='pending_publication' AND p.state IN ('pending','verify')
            AND p.retry<=? GROUP BY p.book_id ORDER BY p.retry LIMIT 1""",(now,)).fetchone()
        if row:
            bid = row['book_id']
            db.execute('UPDATE publication_outbox SET retry=?,attempts=attempts+1 WHERE book_id=?',(now+300,bid))
        elif lane=='publication':
            return
        else:
            local_delivery=db.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_tasks'").fetchone()
            if not local_delivery:
                # Legacy notifier only. An ambiguous SMTP outcome reserves the
                # notice, never the customer's quote or the conversation.
                db.execute("""CREATE TABLE IF NOT EXISTS publication_notices(
                    request TEXT,book_id TEXT,published REAL,status TEXT,updated REAL,
                    PRIMARY KEY(request,book_id,published))""")
            mail = None if not quote_on or local_delivery else db.execute("""SELECT id,book_id,public_url,conversation,result,published FROM delivery_ready
                WHERE state='published' AND error='' AND found>0 AND found<=?
                AND NOT EXISTS(SELECT 1 FROM publication_notices n WHERE n.request=delivery_ready.id
                    AND n.book_id=delivery_ready.book_id AND n.published=coalesce(delivery_ready.published,0))
                AND NOT EXISTS(SELECT 1 FROM delivery_fence a WHERE a.conversation=delivery_ready.conversation)
                AND NOT EXISTS(SELECT 1 FROM reconciliation WHERE request=delivery_ready.id)
                ORDER BY published,received LIMIT 1""",(now,)).fetchone()
            if mail:
                notice_key=(mail['id'],mail['book_id'],mail['published'] or 0)
                db.execute("INSERT INTO publication_notices VALUES(?,?,?,'reserved',?)",(*notice_key,now))
    if not row and not mail:
        if lane=='delivery':
            import arepo_leases
            if arepo_leases.notify(): return
        from arepo_requests import deep_notice, mail_result
        from arepo_email_trigger import configured
        if configured() and (notice:=deep_notice()):
            try:
                ok = stages.enabled('intake') and send_trigger(dict(id='search:'+notice['id'],deep=notice))
            except DeliveryUncertain:
                return
            except Exception as exc:
                logging.error('AREPO search notice failed: %s', type(exc).__name__)
                ok = False
            mail_result(notice['id'],'sent' if ok else 'failed')
            if ok:
                with transaction() as db:
                    record_sent(db)
        return
    if not row:
        data = dict(mail)
        data.pop('published')
        result = json.loads(data.pop('result'))
        data.update(event='BOOK_PUBLISHED',request_id=data['id'],status='verified',
                    book={k:result[k] for k in ('title','author','edition','condition','price','delivery_from',
                                               'delivery_to','delivery_unit','image_urls','actual_photo')})
        try:
            ok = stages.enabled('quote') and send_trigger(dict(id='published:'+mail['id'],publication=data))
            outcome='accepted' if ok else 'failed'
        except DeliveryUncertain:
            ok,outcome=False,'uncertain'
        except Exception as exc:
            logging.warning('Aviso de publicación pendiente (%s)',type(exc).__name__)
            ok,outcome=False,'failed'
        with transaction() as db:
            db.execute("""UPDATE publication_notices SET status=?,updated=?
                WHERE request=? AND book_id=? AND published=?""",(outcome,time.time(),*notice_key))
            if ok:
                record_sent(db)
                db.execute("""UPDATE customer_requests SET state='notified'
                    WHERE id=? AND book_id=? AND coalesce(published,0)=? AND state='published'""",notice_key)
        return
    book = json.loads(row['payload'])
    url = f'{STORE}/libro/{bid}/'
    try:
        if row['state']=='pending' and now-row['checked']>3600:
            raise ValueError('Revalidar precio y stock')
        if row['state']=='pending':
            stages.require_enabled('quote')
            publish(book,bid)
            with transaction() as db:
                if not db.execute("UPDATE publication_outbox SET state='verify',writes=writes+1 WHERE book_id=? AND payload=? AND state='pending'",
                                  (bid,row['payload'])).rowcount:
                    return
        if not verify(url,book):
            raise RuntimeError('Ficha aún no verificable')
        with transaction() as db:
            if not db.execute("SELECT 1 FROM publication_outbox WHERE book_id=? AND payload=? AND state='verify'",
                              (bid,row['payload'])).fetchone():
                return
            book.pop('_previous',None)
            db.execute("UPDATE publication_outbox SET state='verified',error='',payload=? WHERE book_id=?",
                       (json.dumps(book,sort_keys=True),bid))
            db.execute("""CREATE TABLE IF NOT EXISTS publication_events(
                request TEXT, book_id TEXT, event TEXT, public_url TEXT, created REAL,
                PRIMARY KEY(request,book_id,event))""")
            db.execute("""INSERT OR IGNORE INTO publication_events
                SELECT id,book_id,'BOOK_PUBLISHED',?,? FROM customer_requests
                WHERE book_id=? AND state='pending_publication'""",(url,time.time(),bid))
            db.execute("""UPDATE customer_requests SET state='published',published=?,public_url=?
                WHERE book_id=? AND state='pending_publication'""",(time.time(),url,bid))
    except Exception as exc:
        delay = min(3600,60*2**min(6,row['attempts']))
        with transaction() as db:
            db.execute('UPDATE publication_outbox SET retry=?,error=? WHERE book_id=?',
                       (time.time()+delay,'Revalidar precio y stock' if row['state']=='pending' and now-row['checked']>3600 else 'Revisa los datos de la ficha pública' if isinstance(exc,RuntimeError) else type(exc).__name__,bid))


if __name__=='__main__':
    raise SystemExit('El publicador se administra desde el backend. Usa el panel AREPO.')
