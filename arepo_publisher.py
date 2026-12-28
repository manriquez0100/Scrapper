"""Publication and mail processing for the backend pilot."""
import json
import logging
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
    if not persist_catalog_books([payload],book['title'],saved_ids=ids,queue_index=True) or ids != [bid]:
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
        price=WebDriverWait(driver,20).until(lambda d:d.find_element(By.CSS_SELECTOR,'.purchase-card .book-price strong').text)
        title=driver.find_element(By.CSS_SELECTOR,'.detail-copy h1').text
        author=driver.find_element(By.CSS_SELECTOR,'.detail-copy h2 a').text.removesuffix('↗')
        fields=driver.find_element(By.CSS_SELECTOR,'.detail-copy dl').text
        return (driver.current_url.rstrip('/')==url.rstrip('/') and normalized(title)==normalized(book['title'])
                and normalized(author)==normalized(book['author'])
                and normalized(book['edition']) in normalized(fields)
                and re.fullmatch(r'\s*\$\s*'+str(book['price'])+r'(?:\.00)?(?:\s*MXN)?\s*',price.replace(',','')) is not None)


def record_sent(db):
    db.execute('CREATE TABLE IF NOT EXISTS pilot_activity(id INTEGER PRIMARY KEY, sent REAL)')
    db.execute('INSERT OR REPLACE INTO pilot_activity VALUES(1,?)', (time.time(),))


def tick(lane=None):
    now = time.time()
    with transaction() as db:
        if lane!='delivery':
            db.execute("""UPDATE publication_outbox SET state='verify',retry=0
            WHERE state='verified' AND EXISTS (SELECT 1 FROM customer_requests r
            WHERE r.book_id=publication_outbox.book_id AND r.state='pending_publication')""")
        row = None if lane=='delivery' else db.execute("""SELECT p.*,max(r.found) checked FROM publication_outbox p
            JOIN customer_requests r ON p.book_id=r.book_id WHERE r.state='pending_publication' AND p.state IN ('pending','verify')
            AND p.retry<=? GROUP BY p.book_id ORDER BY p.retry LIMIT 1""",(now,)).fetchone()
        if row:
            bid = row['book_id']
            db.execute('UPDATE publication_outbox SET retry=?,attempts=attempts+1 WHERE book_id=?',(now+300,bid))
        elif lane=='publication':
            return
        else:
            mail = db.execute("""SELECT id,book_id,public_url,conversation,result FROM delivery_ready
                WHERE state='published' AND error='' ORDER BY published,received LIMIT 1""").fetchone()
            if mail:
                db.execute("UPDATE customer_requests SET error='Verificar entrega de correo' WHERE id=?",(mail['id'],))
    if not row and not mail:
        from arepo_requests import deep_notice, mail_result
        from arepo_email_trigger import configured
        if configured() and (notice:=deep_notice()):
            try:
                ok = send_trigger(dict(id='search:'+notice['id'],deep=notice))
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
        result = json.loads(data.pop('result'))
        data.update(event='BOOK_PUBLISHED',request_id=data['id'],status='verified',
                    book={k:result[k] for k in ('title','author','edition','condition','price','delivery_from',
                                               'delivery_to','delivery_unit','image_urls','actual_photo')})
        try:
            ok = send_trigger(dict(id='published:'+mail['id'],publication=data))
        except DeliveryUncertain:
            return
        except Exception:
            ok = False
        with transaction() as db:
            if ok:
                record_sent(db)
            db.execute("UPDATE customer_requests SET state=?,error=? WHERE id=? AND state='published'",
                       ('notified' if ok else 'published','' if ok else 'Revisar SMTP',mail['id']))
        return
    book = json.loads(row['payload'])
    url = f'{STORE}/libro/{bid}/'
    try:
        if row['state']=='pending' and now-row['checked']>3600:
            raise ValueError('Revalidar precio y stock')
        if row['state']=='pending':
            publish(book,bid)
            with transaction() as db:
                db.execute("UPDATE publication_outbox SET state='verify',writes=writes+1 WHERE book_id=?",(bid,))
        if not verify(url,book):
            raise RuntimeError('Ficha aún no verificable')
        with transaction() as db:
            db.execute("UPDATE publication_outbox SET state='verified',error='' WHERE book_id=?",(bid,))
            db.execute("""UPDATE customer_requests SET state='published',published=?,public_url=?
                WHERE book_id=? AND state='pending_publication'""",(time.time(),url,bid))
    except Exception as exc:
        delay = min(3600,60*2**min(6,row['attempts']))
        with transaction() as db:
            db.execute('UPDATE publication_outbox SET retry=?,error=? WHERE book_id=?',
                       (time.time()+delay,'Revalidar precio y stock' if row['state']=='pending' and now-row['checked']>3600 else 'Revisa los datos de la ficha pública' if isinstance(exc,RuntimeError) else type(exc).__name__,bid))


if __name__=='__main__':
    raise SystemExit('El publicador se administra desde el backend. Usa el panel AREPO.')
