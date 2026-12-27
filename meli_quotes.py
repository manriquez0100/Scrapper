"""Conservative ranking and short-lived Mercado Libre listing hints."""
import re
import time
import unicodedata
from urllib.parse import urlsplit
from bs4 import BeautifulSoup
from mercadolibre_shipping import product_shipping

TTL = 3600
ISBN = re.compile(r'(?<!\d)(?:97[89][ -]?)?(?:\d[ -]?){9}[\dx](?!\d)', re.I)
STOP = set('el la los las un una de del y en por libro libros autor isbn'.split())


def norm(value):
    plain = unicodedata.normalize('NFKD',str(value or '')).casefold()
    return ' '.join(re.findall(r'[a-z0-9]+', ''.join(c for c in plain if not unicodedata.combining(c))))


def isbns(value):
    return {re.sub('[ -]', '', x).upper() for x in ISBN.findall(value)}


def terms(value):
    return set(norm(ISBN.sub('', value)).split()) - STOP


def matches(query, book):
    detail = ' '.join(str(book.get(k) or '') for k in
                      ('title','author','edition','isbn','publicationYear','editorial','format','condition'))
    wanted = isbns(query)
    if wanted and not wanted.intersection(isbns(detail)):
        return False
    query_terms = terms(query)
    if not (wanted or query_terms) or not query_terms.issubset(terms(detail)):
        return False
    if query_terms and not wanted and not (query_terms & terms(str(book.get('title') or '') + ' ' + str(book.get('author') or ''))):
        return False
    for label, number in re.findall(r'\b(tomo|volumen|vol|edicion)\s*(\d+)\b',norm(query)):
        label = '(?:vol|volumen)' if label.startswith('vol') else label
        if not re.search(rf'\b{label}\s*{number}\b',norm(detail)):
            return False
    return True


def safe_url(url):
    try:
        parsed = urlsplit(url)
        return parsed.scheme == 'https' and parsed.netloc in (
            'articulo.mercadolibre.com.mx','www.mercadolibre.com.mx','mercadolibre.com.mx'
        ) and bool(re.search(r'/MLM(?:U)?-?\d+',parsed.path,re.I))
    except ValueError:
        return False


def ranked(query, cards, maximum):
    wanted, words = isbns(query), terms(query)
    scores = {}
    for card in cards:
        url = card['url'].split('?')[0].split('#')[0]
        if not safe_url(url):
            continue
        title = card.get('title') or ''
        text = (title + ' ' + (card.get('text') or '')).strip() or urlsplit(url).path
        if re.search(r'\b(ebook|kindle|audiolibro|agotado|sin stock|publicacion pausada)\b',norm(text)):
            continue
        ids = isbns(title+' '+(card.get('text') or ''))
        if wanted and ids and not wanted & ids:
            continue
        hits = words & terms(text)
        if words and not hits and not wanted and text:
            continue
        score = (bool(wanted & ids), words <= hits, norm(query)==norm(title),
                 len(hits),len(words & terms(title)))
        scores[url] = max(scores.get(url,score), score)
    ordered = sorted(scores,key=scores.get,reverse=True)[:maximum]
    # Explore partial matches in the first three. After that, require strong
    # evidence (all title words, a matching ISBN or an incomplete author card).
    return [url for i,url in enumerate(ordered)
            if i < 3 or scores[url][0] or (words and scores[url][1])
            or scores[url][3] >= max(2,len(words)-1) or (wanted and not words)]


def evidence(html):
    soup = BeautifulSoup(html,'html.parser')
    values = {}
    for row in soup.select('.ui-pdp-specs__table__row, .andes-table__row'):
        cells = row.select('th,td')
        if len(cells)<2:
            continue
        label, value = norm(cells[0].get_text(' ',strip=True)), cells[-1].get_text(' ',strip=True)
        if 'isbn' in label:
            values['isbn'] = value
        elif label in ('edicion','edicion del libro'):
            values['edition'] = value
        elif label == 'ano de publicacion':
            values['publicationYear'] = value
        elif label == 'autor':
            values['author'] = value
    stock = ' '.join(el.get_text(' ',strip=True) for el in soup.select(
        '.ui-pdp-buybox__quantity, .ui-pdp-stock-information, .ui-pdp-stock-information__title, .ui-pdp-unavailable, .ui-pdp-buybox__title'))
    sold = bool(re.search(r'sin stock|agotado|publicacion (?:pausada|finalizada)|no disponible|sin disponibilidad',norm(stock)))
    positive = bool(re.search(r'stock disponible|ultima disponible|ultima unidad|\b[1-9]\d* disponibles?',norm(stock))
                    or soup.select_one('.ui-pdp-buybox button[data-testid="action:buy-now"]:not([disabled]):not([aria-disabled="true"]), .ui-pdp-buybox [itemprop="availability"][href$="/InStock"]'))
    delivery = norm(product_shipping(html)[0])
    shipping = bool(re.search(r'\b(hoy|manana|lunes|martes|miercoles|jueves|viernes|sabado|domingo|\d+ (?:dias?|semanas?|meses|de|ene|feb|mar|abr|may|jun|jul|ago|sep|oct|nov|dic)|(?:el|entre) \d{1,2})\b',delivery)
                    and not re.search(r'no llega|no disponible|no se puede|no hay envios|por confirmar|codigo postal|sin envio',delivery))
    return values, sold, positive and not sold, shipping


def hint(cache, query, record=None):
    """Keep only a URL, book ID and verification time, never reuse an old price."""
    with cache.connect() as db:
        if not record and not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meli_hints'").fetchone():
            return None
        db.execute('CREATE TABLE IF NOT EXISTS meli_hints (q TEXT PRIMARY KEY, url TEXT, id TEXT, checked REAL)')
        if record:
            db.execute('DELETE FROM meli_hints WHERE checked<=?',(time.time()-TTL,))
            db.execute('INSERT OR REPLACE INTO meli_hints VALUES (?,?,?,?)',(norm(query),*record))
            db.commit()
        row = db.execute('SELECT url,id,checked FROM meli_hints WHERE q=?',(norm(query),)).fetchone()
        if row and safe_url(row[0]) and 0 <= time.time()-row[2] < TTL:
            return row


def valid_listing(query, book):
    return (book.get('source') == 'mercadolibre' and safe_url(book.get('url',''))
            and matches(query, book) and book.get('availability') is True
            and book.get('supplierAvailability') is True and book.get('currency') == 'MXN'
            and book.get('shippingDestination') == 'MX' and book.get('priceIncludesShipping') is True
            and float(book.get('price') or 0)>0 and int(book.get('stock') or 0)>0
            and all(norm(book.get(k)) not in ('','no disponible','por confirmar','pendiente')
                    for k in ('condition','format','delivery')))


def confirm(cache, query, raw, identifier):
    if not isinstance(raw.get('price'), (int,float)) or raw['price'] <= 0 or not raw.get('supplier_availability') or not raw.get('confirmed_mx_delivery'):
        return False
    doc = cache.book(identifier)
    if not doc or doc.get('url') != raw['url'] or not valid_listing(query,doc):
        return False
    hint(cache,query,(raw['url'],identifier,time.time()))
    return True


def recent_candidate(cache, query):
    item = hint(cache,query)
    if item:
        url, identifier, checked = item
        doc = cache.book(identifier)
        if doc and doc.get('url') == url and valid_listing(query,doc):
            from datetime import datetime, timezone
            return {**doc,'id':identifier,'checkedAt':datetime.fromtimestamp(checked,timezone.utc)}
