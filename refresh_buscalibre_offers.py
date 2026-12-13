"""Refresh only existing BuscaLibre links. Resumable; no search engines or browsers.

Default: preview one supplier page without writing. Use --apply to save all.
State and original documents stay under ignored data/buscalibre-offers-refresh/.
"""
import argparse
import json
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup
from buscalibre_prices import extract_prices, offer_fields, register_offer, OFFER_FIELDS
from catalog_pricing import amount, marketing_price, pricing_fields, RULE_VERSION
from catalog_formats import digital_reason

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'data' / 'buscalibre-offers-refresh'
# Explicit price set by the owner in this chat, with no legacy override flag.
OWNER_PRICES = {'2c21554e42442109c02f93df': 1499}


class SupplierBlocked(RuntimeError):
    pass


def manual_price(book):
    identifier = book.get('id')
    current = float(amount(book.get('price')))
    if identifier in OWNER_PRICES and current == OWNER_PRICES[identifier]:
        return True
    if any(book.get(k) for k in ('priceManuallySet', 'manualPrice', 'priceOverride', 'priceLocked')):
        return True
    before = amount(book.get('priceBeforeMarketing'))
    return bool(before and book.get('pricingRuleVersion') == RULE_VERSION and
                current != marketing_price(before, book.get('totalCostMXN')))


def price_patch(book, prices, markup, now=None):
    """Preserve all non-price metadata and independent seasonal promotion fields."""
    now = now or datetime.now(timezone.utc)
    cost = float(amount(prices.get('source_price')))
    if book.get('source') != 'buscalibre' or not cost:
        raise ValueError('Ficha o precio de BuscaLibre no verificados.')
    shipping = float(amount(book.get('shippingCostMXN')))
    total_cost = round(cost + shipping, 2)
    patch = pricing_fields({'price': cost + markup + shipping, 'totalCostMXN': total_cost})
    if manual_price(book):
        patch = {'price': book['price'], 'priceText': f"$ {book['price']:,.0f}"}
    if patch['price'] <= total_cost:
        # Do not silently erase an owner price, or advertise a loss.
        raise ValueError('Precio manual sin utilidad con el costo actual; requiere revisión.')
    patch.update(sourcePrice=cost, sourceCurrency='MXN', priceOriginal=f'$ {cost:,.2f}',
                 priceOriginalValue=cost, totalCostMXN=total_cost, markupMXN=markup)
    metadata = offer_fields({**prices, 'source': 'buscalibre'}, patch['price'])
    registered = register_offer({**book, **patch, **metadata}, book, now)
    patch.update({k: registered[k] for k in OFFER_FIELDS})
    changed = any(book.get(k) != v for k, v in patch.items())
    if not changed:
        return {}
    patch['supplierPricesVerifiedAt'] = now.isoformat()
    patch['updatedAt'] = now
    history = list(book.get('priceHistory') or [])
    for i, entry in enumerate(history):
        if entry.get('source') == 'buscalibre' and entry.get('url') == book.get('url'):
            history[i] = {**entry, **{k: v for k, v in patch.items() if k != 'updatedAt'},
                          'date': now.isoformat()}
    if history:
        patch['priceHistory'] = history
    return patch


def read_supplier(url, session=None):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in ('www.buscalibre.com.mx', 'buscalibre.com.mx') or '/libro-' not in parsed.path:
        raise ValueError('Enlace de producto de BuscaLibre inválido.')
    response = (session or requests).get(url, timeout=(10, 25))
    if response.status_code in (403, 429):
        raise SupplierBlocked(f'BuscaLibre respondió HTTP {response.status_code}; lectura detenida para respetar el bloqueo.')
    response.raise_for_status()
    destination = urlsplit(response.url)
    product = re.search(r'/p/(\d+)(?:/|$)', parsed.path)
    target = re.search(r'/p/(\d+)(?:/|$)', destination.path)
    if destination.hostname not in ('www.buscalibre.com.mx', 'buscalibre.com.mx') or not product or not target or product[1] != target[1]:
        raise ValueError('El proveedor redirigió a otra ficha; no se actualiza el libro.')
    soup = BeautifulSoup(response.text, 'html.parser')
    selected = soup.select_one('.opcionPrecio.selected')
    if not selected:
        page = soup.get_text(' ', strip=True).lower()
        if any(t in page for t in ('verify that you', 'captcha', 'robot', 'javascript is disabled')):
            raise SupplierBlocked('El proveedor solicita verificación; no se intenta eludirla.')
        raise ValueError('No hay una edición seleccionada verificable en la ficha.')
    if digital_reason({'format': (selected.select_one('.diferenciador') or selected).get_text(' ', strip=True)}):
        raise ValueError('La edición seleccionada es digital; no se actualiza.')
    prices = extract_prices(response.text)
    if not prices['source_price']:
        raise ValueError('La ficha no tiene un precio verificable.')
    return prices


def connect_state():
    STATE.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(STATE / 'checkpoint.sqlite3')
    db.execute('CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY,value TEXT)')
    db.execute('''CREATE TABLE IF NOT EXISTS books (
      id TEXT PRIMARY KEY, original TEXT NOT NULL, version TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending', result TEXT, error TEXT)''')
    db.commit()
    return db


def state(db, key, default=''):
    row = db.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
    return row[0] if row else default


def set_state(db, key, value):
    db.execute('INSERT OR REPLACE INTO state VALUES (?,?)', (key, str(value)))
    db.commit()


def progress(db, **extra):
    counts = dict(db.execute('SELECT status,count(*) FROM books GROUP BY status'))
    total = sum(counts.values())
    done = total - counts.get('pending', 0)
    value = {'total': total, 'processed': done, 'percent': round(done / total * 100, 1) if total else 0,
             'counts': counts, 'updatedAt': datetime.now(timezone.utc).isoformat(), **extra}
    target = STATE / 'progress.json'
    temp = target.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, target)
    print(json.dumps(value, ensure_ascii=True), flush=True)
    return value


def load_candidates(client, checkpoint):
    from google.cloud.firestore_v1.base_query import FieldFilter
    scope = f'{client.project}/books'
    if state(checkpoint, 'scope', scope) != scope:
        raise RuntimeError('El checkpoint pertenece a otro proyecto de Firebase.')
    set_state(checkpoint, 'scope', scope)
    if state(checkpoint, 'loaded') == '1':
        return
    collection = client.collection('books')
    while True:
        cursor = state(checkpoint, 'cursor')
        query = collection.where(filter=FieldFilter('source', '==', 'buscalibre')).order_by('__name__').limit(100)
        if cursor:
            query = query.start_after({'__name__': collection.document(cursor)})
        documents = list(query.stream(retry=None, timeout=25))
        with checkpoint:
            for doc in documents:
                checkpoint.execute('INSERT OR IGNORE INTO books(id,original,version) VALUES (?,?,?)',
                    (doc.id, json.dumps({**doc.to_dict(), 'id': doc.id}, default=str, ensure_ascii=False), doc.update_time.rfc3339()))
            if documents:
                checkpoint.execute('INSERT OR REPLACE INTO state VALUES (?,?)', ('cursor', documents[-1].id))
        if len(documents) < 100:
            set_state(checkpoint, 'loaded', '1')
            break
    progress(checkpoint, phase='prepared')


def save_book(client, cache, identifier, original, version, prices, markup):
    from google.api_core.datetime_helpers import DatetimeWithNanoseconds
    from google.api_core.exceptions import FailedPrecondition, Aborted, NotFound
    ref = client.collection('books').document(identifier)
    for attempt in range(3):
        patch = price_patch(original, prices, markup)
        if not patch:
            # A previous process may have committed Firebase just before it
            # stopped, without updating the local search-price mirror.
            cache.record(identifier, original)
            return original, False
        try:
            ref.update(patch, option=client.write_option(last_update_time=DatetimeWithNanoseconds.from_rfc3339(version)), retry=None, timeout=20)
            # Ref.update returns its server version, but our timestamp is already
            # newer than the local snapshot; no verification read per book.
            merged = {**original, **patch}
            cache.record(identifier, merged)
            return merged, True
        except (FailedPrecondition, Aborted):
            snapshot = ref.get(retry=None, timeout=20)
            original = {**(snapshot.to_dict() or {}), 'id': identifier}
            if original.get('source') != 'buscalibre' or original.get('url') != prices['verified_url']:
                raise ValueError('La ficha cambió de proveedor o enlace durante la revisión.')
            version = snapshot.update_time.rfc3339()
        except NotFound:
            raise ValueError('La ficha ya no existe; no se vuelve a crear.')
    raise RuntimeError('La ficha sigue cambiando; requiere reintentar más tarde.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--limit', type=int, default=0, help='Máximo por ejecución; 0 = todos.')
    parser.add_argument('--retry-errors', action='store_true')
    parser.add_argument('--interval', type=float, default=.5, help='Separación mínima entre solicitudes al proveedor.')
    parser.add_argument('--status', action='store_true')
    args = parser.parse_args()
    checkpoint = connect_state()
    if args.status:
        progress(checkpoint)
        return
    from catalog_cache import get_catalog_cache, sync_lock
    lock = sync_lock(STATE / 'runner')
    try:
        from firestore_catalog import catalog_writer
        from public_catalog_index import publish_public_index
        client, cache = catalog_writer.db, get_catalog_cache()
        load_candidates(client, checkpoint)
        with (ROOT / 'pricing_config.json').open(encoding='utf-8') as file:
            markup = float(json.load(file)['ganancia_envio'])
        if not 0 <= markup <= 10000:
            raise ValueError('La ganancia configurada no es válida.')
        if args.retry_errors:
            checkpoint.execute("UPDATE books SET status='pending',error=NULL WHERE status='error'")
            checkpoint.commit()
        rows = checkpoint.execute("SELECT id,original,version FROM books WHERE status='pending' ORDER BY id").fetchall()
        limit = args.limit or (len(rows) if args.apply else 1)
        rows = rows[:limit]
        if not args.apply:
            for identifier, raw, _ in rows:
                book = json.loads(raw)
                prices = read_supplier(book['url'])
                patch = price_patch(book, prices, markup)
                print(json.dumps({'id':identifier,'title':book['title'],'oldPrice':book.get('price'),
                    'nextPrice':patch.get('price',book.get('price')),'supplier':prices,'manual':manual_price(book)}, ensure_ascii=True))
            return
        # Two HTTP reads at most. Fixed pacing, no captcha bypass or proxies.
        pace, local, stopped = threading.Lock(), threading.local(), threading.Event()
        next_request = [0.0]
        def fetch(row):
            identifier, raw, version = row
            book = json.loads(raw)
            if stopped.is_set():
                return row, None, None
            with pace:
                time.sleep(max(0, next_request[0] - time.monotonic()))
                next_request[0] = time.monotonic() + max(.25, args.interval)
            if stopped.is_set():
                return row, None, None
            if not hasattr(local, 'session'):
                local.session = requests.Session()
            try:
                prices = read_supplier(book['url'], local.session)
                return row, {**prices, 'verified_url': book['url']}, None
            except SupplierBlocked as error:
                stopped.set()
                return row, None, error
            except Exception as error:
                return row, None, error
        publish_due = state(checkpoint, 'index_dirty') == '1'
        applied = 0
        last_report = time.monotonic()
        with ThreadPoolExecutor(max_workers=2) as executor:
            # Bound prefetch to 10 records; a stop never floods the supplier.
            for start in range(0, len(rows), 10):
                for row, prices, error in executor.map(fetch, rows[start:start+10]):
                    identifier, raw, version = row
                    if isinstance(error, SupplierBlocked):
                        progress(checkpoint, phase='paused', reason=str(error))
                        break
                    if prices is None and error is None:
                        continue
                    try:
                        if error:
                            raise error
                        book = json.loads(raw)
                        saved, written = save_book(client, cache, identifier, book, version, prices, markup)
                        status = 'updated' if written else 'unchanged'
                        visible = bool(saved.get('supplierListPrice', 0) > saved.get('price', 0) and saved.get('supplierOfferPrice'))
                        result = {'title':book.get('title'), 'oldPrice':book.get('price'), 'price':saved['price'],
                                  'sourcePrice':prices['source_price'], 'reference':prices['supplier_list_price'],
                                  'offerVisible':visible, 'manual':manual_price(book), 'expiresAt':saved.get('supplierOfferExpiresAt')}
                        checkpoint.execute('UPDATE books SET status=?,result=?,error=NULL WHERE id=?', (status, json.dumps(result, ensure_ascii=False), identifier))
                        set_state(checkpoint, 'index_dirty', '1')
                        publish_due = True
                        applied += int(written)
                    except Exception as error:
                        # Quotas/service failures stop the run, preserving its position.
                        if type(error).__name__ in ('ResourceExhausted', 'ServiceUnavailable', 'DeadlineExceeded'):
                            progress(checkpoint, phase='paused', reason=type(error).__name__)
                            stopped.set()
                            break
                        checkpoint.execute("UPDATE books SET status='error',error=? WHERE id=?", (str(error)[:500], identifier))
                    checkpoint.commit()
                    if applied and applied % 100 == 0 and publish_due:
                        publish_public_index(client, cache, force=True)
                        set_state(checkpoint, 'index_dirty', '0')
                        publish_due = False
                    if time.monotonic()-last_report >= 15:
                        progress(checkpoint, phase='running', markup=markup)
                        last_report = time.monotonic()
                if stopped.is_set():
                    break
        if publish_due:
            publish_public_index(client, cache, force=True)
            set_state(checkpoint, 'index_dirty', '0')
        pending = checkpoint.execute("SELECT count(*) FROM books WHERE status='pending'").fetchone()[0]
        progress(checkpoint, phase='paused' if stopped.is_set() else 'partial' if pending else 'finished', markup=markup)
    finally:
        lock.close()
        checkpoint.close()


if __name__ == '__main__':
    main()
