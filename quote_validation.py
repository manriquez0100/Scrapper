"""Shared checks for freshly scraped offers and local, short-lived quote receipts."""
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import time
from urllib.parse import urlsplit

from catalog_cache import get_catalog_cache, normalize
from catalog_formats import digital_reason

IGNORED = set('de del la los las el un una en por y al libro libros autor isbn'.split())
ISBN = re.compile(r'(?<!\d)(?:97[89][ -]?)?(?:\d[ -]?){9}[\dx](?!\d)',re.I)
TTL = 600


def isbn_list(value):
    return {re.sub('[- ]', '', i).upper() for i in ISBN.findall(value)}


def matching_request(query, book):
    """Search tags and the synopsis are insufficient evidence of a match."""
    wanted = isbn_list(query)
    if wanted and not wanted.intersection(isbn_list(str(book.get('isbn') or ''))):
        return False
    title = normalize(book.get('title'))
    author = normalize(book.get('author'))
    parts = normalize(ISBN.sub('', query))
    parts = re.sub(r'\bisbn (10|13)\b','',parts)
    tokens = set(parts.split()) - IGNORED
    if not tokens:
        return bool(wanted)
    details = ' '.join(normalize(book.get(k)) for k in
                       ('title','author','editorial','edition','publicationYear','format','language','condition'))
    for label,number in re.findall(r'\b(volumen|vol|tomo|edicion|parte)\s*(\d+)\b',parts):
        group = '(volumen|vol)' if label in ('vol','volumen') else label
        if not re.search(rf'\b{group}\s*{number}\b',details):
            return False
    if re.search(r'\b(primera|segunda|tercera) edicion\b',parts):
        if not re.search(r'\b'+re.search(r'\b(primera|segunda|tercera) edicion\b',parts)[0]+r'\b',details):
            return False
    return bool((wanted or tokens.intersection((title+' '+author).split())) and tokens.issubset(details.split()))


def listing_url(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme=='https' and parts.netloc in ('www.buscalibre.com.mx','buscalibre.com.mx')
                and parts.path.startswith('/libro-') and '/p/' in parts.path):
            return 'https://www.buscalibre.com.mx'+parts.path.rstrip('/')
    except (ValueError, TypeError):
        pass
    return ''


def valid_buscalibre(query, doc):
    try:
        delivery = normalize(doc.get('delivery'))
        price = float(doc.get('price') or 0)
        return bool(doc.get('source') == 'buscalibre' and listing_url(doc.get('url'))
                    and doc.get('supplierAvailability') is True and doc.get('availability') is True
                    and int(doc.get('stock') or 0)>0 and doc.get('currency')=='MXN'
                    and math.isfinite(price) and price>0 and doc.get('priceIncludesShipping') is True
                    and doc.get('shippingDestination')=='MX'
                    and all(normalize(doc.get(k)) not in ('','no disponible','por confirmar','pendiente')
                            for k in ('format','condition'))
                    and re.search(r'\b(hoy|manana|\d+ (?:a \d+ )?(?:dias?|semanas?|meses|mes))\b',delivery)
                    and not any(x in delivery for x in ('por confirmar','pendiente','no disponible'))
                    and not digital_reason(doc) and matching_request(query,doc))
    except (ValueError,TypeError):
        return False


def _fingerprint(doc):
    return hashlib.sha256(json.dumps(doc,sort_keys=True,default=str).encode()).hexdigest()


def confirm_saved_quote(query, raw_book, saved_ids):
    """Only attest a persisted SKU that still matches the offer just visited."""
    if (not saved_ids or raw_book.get('supplier_availability') is not True
            or raw_book.get('confirmed_mx_delivery') is not True
            or raw_book.get('price_includes_shipping') is not True
            or raw_book.get('availability') is not True or not raw_book.get('delivery_estimate')):
        return False
    cache = get_catalog_cache()
    for identifier in saved_ids:
        doc = cache.book(identifier)
        if (not doc or not valid_buscalibre(query, doc)
                or listing_url(doc.get('url')) != listing_url(raw_book.get('url'))):
            continue
        with cache.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS quote_receipts
                (query TEXT PRIMARY KEY, id TEXT NOT NULL, fingerprint TEXT NOT NULL, checked REAL NOT NULL)''')
            db.execute('DELETE FROM quote_receipts WHERE checked < ?', (time.time()-TTL,))
            db.execute('INSERT OR REPLACE INTO quote_receipts VALUES(?,?,?,?)',
                       (normalize(query), identifier, _fingerprint(doc), time.time()))
            db.commit()
        return True
    return False


def recent_quote(cache, query):
    with cache.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quote_receipts'").fetchone():
            return None
        row = db.execute('SELECT id,fingerprint,checked FROM quote_receipts WHERE query=?',
                         (normalize(query),)).fetchone()
    if not row or not 0 <= time.time()-row[2] < TTL:
        return None
    doc = cache.book(row[0])
    if doc and _fingerprint(doc)==row[1] and valid_buscalibre(query, doc):
        return {**doc, 'checkedAt':datetime.fromtimestamp(row[2],timezone.utc)}


def recheck_urls(cache, row):
    """Pick at most three previous physical candidates without reading Firebase."""
    ids = list(dict.fromkeys(row.get('candidateIds',[])[:20]))
    with cache.connect() as db:
        docs = [json.loads(raw) for raw, in db.execute(
            'SELECT document FROM books WHERE id IN ('+','.join('?' for _ in ids)+')',ids)]
    if cache.state('ready') == '1':
        docs.extend(cache.quote_candidates(row['query'],limit=40))
    docs = [d for d in docs if d.get('source')=='buscalibre' and listing_url(d.get('url'))
            and d.get('availability') is not False and not digital_reason(d)
            and matching_request(row['query'], d)]
    docs.sort(key=lambda d:(normalize(d.get('title'))!=normalize(row['query']),len(str(d.get('title')))))
    return list(dict.fromkeys(listing_url(d['url']) for d in docs))[:3]
