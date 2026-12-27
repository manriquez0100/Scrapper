"""Conservative ranking and short-lived Mercado Libre listing hints."""
import re
import time
import unicodedata
from urllib.parse import urlsplit
from bs4 import BeautifulSoup
from mercadolibre_shipping import product_shipping
from catalog_formats import digital_reason

TTL = 3600
ISBN = re.compile(r'(?<!\d)(?:97[89][ -]?)?(?:\d[ -]?){9}[\dx](?!\d)', re.I)
STOP = set('el la los las un una de del y en por libro libros autor isbn'.split())
PHYSICAL = re.compile(r'\b(?:tapa (?:dura|blanda|flexible|rigida)|pasta (?:dura|blanda)|'
                      r'rustica|cartone|empastado|paperback|hardcover|softcover|hardback|'
                      r'libro (?:fisico|impreso)|fisico|impreso|encuadernado)\b')
BOOK = re.compile(r'\b(?:libros?|books?|editorial|novela|isbn|edicion|ediciones|'
                  r'coleccion|volumen|tomo|autor|autora|comic|manga)\b')
MERCH = re.compile(r'\b(?:playeras?|t shirt|sudadera|camiseta|funda|stickers?|calcomanias|'
                   r'cuadro decorativo|disco cd|disco vinilo|poster|peluche|llavero|'
                   r'muneco|funko|taza|juguete|rascador|difusor|camisa|disco lp)\b')
LANGUAGES = {'frances','ingles','espanol','portugues','italiano','aleman'}


def listing_id(url):
    return re.search(r'/((?:MLMU?)-?\d+)', urlsplit(url).path, re.I)[1].replace('-','').upper()


def norm(value):
    plain = unicodedata.normalize('NFKD',str(value or '')).casefold()
    return ' '.join(re.findall(r'[a-z0-9]+', ''.join(c for c in plain if not unicodedata.combining(c))))


def isbns(value):
    return {re.sub('[ -]', '', x).upper() for x in ISBN.findall(value)}


def terms(value):
    return set(norm(ISBN.sub('', value)).split()) - STOP


def matches(query, book):
    detail = ' '.join(str(book.get(k) or '') for k in
                      ('title','author','edition','isbn','publicationYear','editorial','format','condition','language'))
    wanted = isbns(query)
    if wanted and not wanted.intersection(isbns(detail)):
        return False
    query_terms = terms(query)
    if (query_terms & LANGUAGES) and (terms(str(book.get('language') or '')) & LANGUAGES) - query_terms:
        return False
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
        url = (card.get('url') or '').split('?')[0].split('#')[0]
        if not safe_url(url):
            continue
        title = card.get('title') or ''
        text = (title + ' ' + (card.get('text') or '')).strip() or urlsplit(url).path
        normalized = norm(text)
        if re.search(r'\b(ebook|e book|kindle|audiolibro|agotado|sin stock|publicacion pausada|libro digital)\b',normalized):
            continue
        book_signal = bool(PHYSICAL.search(normalized) or BOOK.search(normalized))
        if MERCH.search(norm(title or text)) and not book_signal:
            continue
        ids = isbns(title+' '+(card.get('text') or ''))
        if wanted and ids and not wanted & ids:
            continue
        if wanted and not ids and not book_signal and not words:
            continue
        hits = words & terms(text)
        if words and not hits and not wanted and text:
            continue
        title_hits = words & terms(title or urlsplit(url).path)
        if words and not title_hits and not wanted and not book_signal:
            continue
        score = (bool(wanted & ids), bool(words and words <= hits), len(title_hits),
                 len(hits),book_signal,norm(query)==norm(title))
        key = listing_id(url)
        if key not in scores or score > scores[key][0]:
            scores[key] = (score,url)
    # A fourth visit is worthwhile only with an exact ISBN or a full match
    # on the card itself. Never scan 15 arbitrary pages for a bare ISBN.
    ordered = sorted(scores.values(),key=lambda item:item[0],reverse=True)
    return [url for i,(score,url) in enumerate(ordered)
            if i < 3 or score[0] or (score[1] and score[2]==len(words) and not wanted)][:min(maximum,4)]


def evidence(html):
    soup = html if isinstance(html,BeautifulSoup) else BeautifulSoup(html,'html.parser')
    values = {}
    for row in soup.select('.ui-pdp-specs__table__row, .andes-table__row, .ui-pdp-specs tr, '
                           '[data-testid="product-specifications"] tr, .ui-pdp-specs__table__row--highlight'):
        cells = row.select('th,td,dt,dd')
        if len(cells)<2:
            continue
        label, value = norm(cells[0].get_text(' ',strip=True)), cells[-1].get_text(' ',strip=True)
        if 'isbn' in label:
            values['isbn'] = value
        elif label in ('edicion','edicion del libro'):
            values['edition'] = value
        elif label == 'ano de publicacion':
            values['publicationYear'] = value
        elif label in ('autor','autor del libro','autores'):
            values['author'] = value
        elif label in ('idioma','idioma del libro'):
            values['language'] = value
        elif label in ('editorial','editorial del libro'):
            values['editorial'] = value
        elif label in ('tipo de tapa','tipo de tapa del libro','tapa del libro','tapa','encuadernacion'):
            values['binding'] = value
        elif label in ('formato','formato del libro','formato de venta del libro'):
            values['presentation'] = value
    subtitle = soup.select_one('.ui-pdp-subtitle, [data-testid="product-subtitle"]')
    if subtitle:
        condition = re.match(r'^(Nuevo|Usado|Reacondicionado)\b',subtitle.get_text(' ',strip=True),re.I)
        if condition:
            values['condition'] = condition[1].capitalize()
    if not values.get('condition'):
        condition = soup.select_one('head [itemprop="itemCondition"], meta[property="product:condition"]')
        if condition:
            code = str(condition.get('content') or condition.get('href')).split('/')[-1].lower().removesuffix('condition')
            if code in ('new','used','refurbished'):
                values['condition'] = {'new':'Nuevo','used':'Usado','refurbished':'Reacondicionado'}[code]
    stock = ' '.join(el.get_text(' ',strip=True) for el in soup.select(
        '.ui-pdp-buybox__quantity, .ui-pdp-stock-information, .ui-pdp-stock-information__title, '
        '.ui-pdp-unavailable, .ui-pdp-buybox__title, .ui-pdp-buybox__quantity__available, '
        '.ui-pdp-buybox__quantity__title, [data-testid="stock-availability"]'))
    availability = ' '.join(str(node.get('content') or node.get('href') or '') for node in soup.select(
        'head [itemprop="availability"], .ui-pdp-buybox [itemprop="availability"], meta[property="product:availability"]'))
    sold = bool(re.search(r'sin stock|agotad[oa]|publicacion (?:pausada|finalizada)|no disponible|sin disponibilidad|'
                          r'no (?:hay|tiene|tenemos) stock|\b0 unidades disponibles\b',norm(stock))
                or re.search(r'out\s*of\s*stock|sold\s*out|discontinued|preorder|backorder',availability,re.I))
    positive = bool(re.search(r'stock disponible|ultima disponible|ultima unidad|\b[1-9]\d* (?:unidades )?disponibles?',norm(stock))
                    or re.search(r'\bin\s*stock\b',availability,re.I)
                    or soup.select_one('.ui-pdp-buybox button[data-testid="action:buy-now"]:not([disabled]):not([aria-disabled="true"]):not([hidden])'))
    delivery = norm(product_shipping(soup)[0])
    shipping = bool(re.search(r'\b(hoy|manana|lunes|martes|miercoles|jueves|viernes|sabado|domingo|\d+ (?:dias?|semanas?|meses|de|ene|feb|mar|abr|may|jun|jul|ago|sep|oct|nov|dic)|(?:el|entre) \d{1,2})\b',delivery)
                    and not re.search(r'no llega|no disponible|no se puede|no hay envios|por confirmar|codigo postal|sin envio|'
                                      r'no (?:hacemos|realizamos|enviamos)|no (?:es posible|podemos)|punto de entrega|retira en',delivery))
    return values, sold, positive and not sold, shipping


def selected_binding(extra, data, selected, title):
    """Check the selected format first. A physical cover never overrides a digital format."""
    presentation = extra.pop('presentation','')
    binding = extra.pop('binding','') or data.get('tipo_tapa','')
    for value in (presentation,selected,binding):
        if digital_reason({'format':value}):
            return value
    if norm(binding) in ('blanda','dura','flexible','rigida'):
        return 'Tapa '+binding.lower()
    for value in (binding,selected,presentation,title):
        if hit := PHYSICAL.search(norm(value)):
            return hit[0].capitalize()
    return ''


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
    try:
        if not (float(book.get('price') or 0)>0 and int(book.get('stock') or 0)>0):
            return False
    except (ValueError,TypeError,OverflowError):
        return False
    return (book.get('source') == 'mercadolibre' and safe_url(book.get('url',''))
            and matches(query, book) and book.get('availability') is True
            and bool(PHYSICAL.search(norm(book.get('format')))) and not digital_reason(book)
            and book.get('supplierAvailability') is True and book.get('currency') == 'MXN'
            and book.get('shippingDestination') == 'MX' and book.get('priceIncludesShipping') is True
            and all(norm(book.get(k)) and not re.search(r'\b(?:no disponible|por confirmar|pendiente)\b',norm(book[k]))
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
