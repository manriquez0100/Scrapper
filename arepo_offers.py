"""Seller-confirmed exact offers and durable delivery reservations."""
import json
import math
import re
import statistics
import time
import uuid

from decimal import Decimal, InvalidOperation
from fastapi import HTTPException
from pydantic import BaseModel, Field
from manual_catalog import ManualBook


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS replacements(
        original TEXT PRIMARY KEY, alternative TEXT UNIQUE)""")


class Observation(BaseModel):
    variant: str = Field(min_length=1, max_length=300)
    checked: float
    url: str
    condition: str
    isbn: str
    format: str
    image_urls: list[str]
    stock: int
    # Optional for legacy observations; mandatory when acquisition terms change.
    cost: Decimal | None = Field(default=None, ge=0, decimal_places=2)
    shipping: Decimal | None = Field(default=None, ge=0, decimal_places=2)
    price: int
    delivery_from: int
    delivery_to: int
    delivery_unit: str


def is_amazon(url,seller):
    return bool(re.search(r'amazon|amzn\.|a\.co/',url+' '+seller,re.I))


class Offer(ManualBook):
    observation: Observation | None = Field(default=None,exclude=True)

    def validated(self):
        from product_images import image_urls
        book = self.model_copy(update={'observation':None})
        photos = image_urls(book.image_urls)
        if photos != list(dict.fromkeys(book.image_urls)):
            raise HTTPException(422, 'Revisa las fotos de la variante exacta')
        evidence = self.observation
        if not evidence and is_amazon(self.url,self.seller_name):
            raise HTTPException(422, 'Falta la variante y condición exacta de Amazon')
        if evidence:
            if not evidence.variant.strip() or not 0 <= time.time()-evidence.checked <= 900:
                raise HTTPException(422, 'Comprueba la variante en el proveedor de nuevo')
            if any(getattr(book,k)!=v for k,v in evidence.model_dump(exclude={'variant','checked'},exclude_none=True).items()):
                raise HTTPException(422, 'La oferta no coincide con el ejemplar comprobado')
        return book.model_copy(update={'image_urls': photos,'description':clean_description(book.description)})



# Bibliographic years and narrative durations are not delivery information.
# Only extract explicitly labelled, bounded logistics clauses; reject uncertain
# timing prose instead of rewriting a potentially different edition description.
_LABEL = (r'(?:plazo\s+estimad[oa]\s+de\s+entrega|plazo\s+(?:de\s+entrega|estimad[oa])|plazo|'
          r'tiempo\s+(?:estimado\s+)?de\s+entrega|(?:entrega|llegada|env[ií]o|despacho)\s+estimad[oa]|'
          r'entrega|llegada|env[ií]o|despacho|llega|se\s+entrega)')
_DURATION = (r'(?P<lo>\d{1,3})(?:\s*(?:a|al|y|[-–—])\s*(?P<hi>\d{1,3}))?\s*'
             r'(?P<unit>d[ií]as?(?:\s+(?:h[aá]bil(?:es)?|naturales?))?|semanas?|mes(?:es)?)')
_MONTH = (r'(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|'
          r'septiembre|setiembre|octubre|noviembre|diciembre)')
_DATE_PART = rf'(?:\d{{1,2}}(?:\s+de\s+{_MONTH}(?:\s+de\s+\d{{4}})?)|\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?)'
_DATE = rf'(?P<date>{_DATE_PART}(?:\s*(?:al?|y|[-–—])\s*{_DATE_PART})?|\d{{1,2}}\s*(?:al?|y|[-–—])\s*\d{{1,2}}\s+de\s+{_MONTH}(?:\s+de\s+\d{{4}})?)'
_CLAUSE = re.compile(
    rf'(^|(?<=[\n;.,!?])\s*){_LABEL}\s*:?\s*(?:(?:de|en|entre|del?|el|para|dentro\s+de)\s+)?(?:aproximadamente\s+)?'
    rf'(?:{_DURATION}|{_DATE})(?:\s+desde\s+(?:el\s+)?registro\s+d(?:e|el)\s+(?:su\s+|el\s+)?pedido)?'
    r'(?:\s*\(\s*referencia\s*:?\s*(?:ciudad\s+de\s+m[eé]xico|cdmx|m[eé]xico)\s*\))?'
    r'\s*(?=$|[\n;.,!?])', re.I | re.M)
_NUMBER_WORDS = ('cero','un','dos','tres','cuatro','cinco','seis','siete','ocho','nueve','diez',
                 'once','doce','trece','catorce','quince','dieciseis','diecisiete','dieciocho','diecinueve','veinte')
_STOCK_COUNT = r'(?:\d{1,6}|cero|un(?:o|a)?|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce|trece|catorce|quince|diecis[eé]is|diecisiete|dieciocho|diecinueve|veinte)'
_STOCK_CLAUSE = re.compile(
    rf'(^|(?<=[\n;.,!?])\s*)(?P<stock>{_STOCK_COUNT})\s+(?:ejemplares?|unidades?|copias?)\s+disponibles?\s*(?=$|[\n;.,!?])',
    re.I | re.M)
_SHIPPING_CLAUSE = re.compile(
    r'(^|(?<=[\n;.,!?])\s*)costos\s+de\s+importaci[oó]n\s+y\s+env[ií]o\s+(?:gratis\s+)?a\s+m[eé]xico\s+incluidos?\s*(?=$|[\n;.,!?])',
    re.I | re.M)
_UNCERTAIN = re.compile(
    rf'(?:\b(?:plazo\s+(?:estimad[oa]|de\s+entrega)|tiempo\s+(?:estimado\s+)?de\s+entrega|(?:entrega|llegada|env[ií]o|despacho)\s+estimad[oa]|env[ií]o\s+a\s+domicilio)\b[^\n;.!?]*?|'
    r'\bplazo\s*:\s*|'
    r'(?:^|(?<=[\n;.,!?])\s*)(?:entrega|llegada|env[ií]o|despacho|llega|se\s+entrega)\s*:?\s*(?:(?:de|en|entre|del?|el|para|dentro\s+de)\s+)?(?:aproximadamente\s+)?|'
    r'(?:^|(?<=[\n;.,!?])\s*)plazo\s+(?:de\s+)?(?=[\d\s–—-]+(?:a|al|y)?[\d\s–—-]*d[ií]as?\s+(?:h[aá]bil(?:es)?|naturales?)))'
    rf'(?:\d{{1,3}}(?:\s*(?:[-–—]|a|al|y)\s*\d{{1,3}})?\s*(?:d[ií]as?|semanas?|mes(?:es)?)\b|'
    rf'\d{{1,2}}\s+de\s+{_MONTH}|\b{_MONTH}\s+\d{{4}}\b|\d{{1,2}}/\d{{1,2}}|\d{{4}}-\d{{2}}-\d{{2}}|'
    r'\b(?:hoy|ma[nñ]ana|pasado\s+ma[nñ]ana|pr[oó]xima\s+semana)\b)', re.I | re.M)


def _strip_clauses(text):
    spans=[]
    for pattern in (_CLAUSE,_STOCK_CLAUSE,_SHIPPING_CLAUSE):
        for match in pattern.finditer(text):
            end=match.end()
            # Remove only the punctuation immediately after the recognized clause.
            # The preceding separator belongs to the preceding bibliographic text.
            if end<len(text) and text[end] in '\n;.,!?':
                end+=1
            spans.append((match.start(),end))
    if not spans:
        return text
    merged=[]
    for start,end in sorted(spans):
        if merged and start<=merged[-1][1]:
            merged[-1]=(merged[-1][0],max(merged[-1][1],end))
        else:
            merged.append((start,end))
    value=text
    for start,end in reversed(merged):
        value=value[:start]+value[end:]
    return value.strip().rstrip(',; \r\n')


def _stock_count(text):
    from arepo_requests import normalized
    label=normalized(text)
    if label.isdecimal():
        return int(label)
    if label in ('uno','una'):
        label='un'
    return _NUMBER_WORDS.index(label)


def clean_description(text):
    cleaned = _strip_clauses(text)
    if _UNCERTAIN.search(cleaned):
        raise HTTPException(422,'Separa el plazo de entrega de la descripcion bibliografica; no podemos verificar esa frase')
    return cleaned


def _unit(unit):
    from arepo_requests import normalized
    text = normalized(unit)
    if text.startswith('dia'):
        if 'habil' in text:
            return 'habiles'
        if 'natural' in text:
            return 'naturales'
        return None
    if text.startswith('semana'):
        return 'semanas'
    if text.startswith('mes'):
        return 'meses'
    return None


def _period(book):
    lo,hi,unit=book['delivery_from'],book['delivery_to'],_unit(book['delivery_unit'])
    # Same conversion as arepo_terms.period; a month is not always 30 days.
    if unit=='semanas':
        return 7*lo,7*hi,'naturales'
    if unit=='meses':
        return 28*lo,31*hi,'naturales'
    return lo,hi,unit


def description_consistent(text, book):
    """No fixed calendar dates or conflicting delivery duration in public prose."""
    if not isinstance(text,str):
        return False
    expected = _period(book)
    for match in _STOCK_CLAUSE.finditer(text):
        if _stock_count(match['stock'])!=book.get('stock'):
            return False
    for match in _CLAUSE.finditer(text):
        if match['date'] or not match['lo']:
            return False
        actual = _period(dict(delivery_from=int(match['lo']), delivery_to=int(match['hi'] or match['lo']),
                              delivery_unit=match['unit']))
        if actual != expected or not actual[2]:
            return False
    return not _UNCERTAIN.search(_strip_clauses(text))


def valid_terms(book):
    try:
        cost,shipping,price=(Decimal(str(book[k])) for k in ('cost','shipping','price'))
        return (all(v.is_finite() for v in (cost,shipping,price)) and cost>0 and shipping>=0 and
                price>cost+shipping and isinstance(book['stock'],int) and not isinstance(book['stock'],bool)
                and book['stock']>0 and 1<=book['delivery_from']<=book['delivery_to']<=365
                and _unit(book['delivery_unit']) is not None and book.get('confirmed') is True)
    except (KeyError,TypeError,ValueError,InvalidOperation):
        return False


def verified_payload_matches(book, payload):
    try:
        if not isinstance(payload,dict):
            return False
        estimate = str(book['delivery_from'])
        if book['delivery_to']!=book['delivery_from']:
            estimate += ' a '+str(book['delivery_to'])
        estimate += ' '+book['delivery_unit']
        fields=('title','author','isbn','edition','format','condition','stock','image_urls','price','actual_photo')
        return (all(payload[k]==book[k] for k in fields)
                and payload['delivery_estimate']==estimate
                and payload.get('availability') is True and payload.get('price_includes_shipping') is True
                and Decimal(str(payload['source_price']))==Decimal(str(book['cost']))
                and Decimal(str(payload['shipping_cost_mxn']))==Decimal(str(book['shipping']))
                and description_consistent(payload['description'],book))
    except (KeyError,TypeError,ValueError,InvalidOperation):
        return False

def has_offer_timestamp(found, now=None):
    # La antiguedad por si sola no invalida una oferta ya publicada.
    # El operador verifica vigencia real y mantiene todas las guardas de entrega.
    return bool(found and 0 < found <= (time.time() if now is None else now))


def result_issue(result,payload):
    try:
        book=json.loads(result or '{}')
        published=json.loads(payload or '{}')
        if not valid_terms(book):
            return 'Revalida precio, costo, existencia y plazo antes de enviar'
        if not description_consistent(book.get('description',''),book):
            return 'La descripcion contiene fechas o plazos incompatibles. Revalida y verifica de nuevo la ficha'
        if not verified_payload_matches(book,published):
            return 'La ficha verificada no coincide con precio, stock, plazo o ejemplar. Revalida antes de enviar'
    except (ValueError,TypeError,KeyError,AttributeError):
        return 'Falta comprobacion de terminos en ficha y solicitud'
    return ''


def available(db,row):
    from arepo_dispatch import price_guard
    price_guard(db,row)
    if not has_offer_timestamp(row['found']):
        raise HTTPException(409,'Falta una verificacion de oferta valida antes de enviar')
    published=db.execute("SELECT payload FROM publication_outbox WHERE book_id=? AND state='verified'",
                         (row['book_id'],)).fetchone()
    if not published:
        raise HTTPException(409,'Ficha pendiente de verificaci\u00f3n')
    issue=result_issue(row['result'],published[0])
    if issue:
        raise HTTPException(409,issue)
    book=json.loads(row['result'])
    if is_amazon(book.get('url',''),book.get('seller_name','')) and not json.loads(row['details']).get('variant'):
        raise HTTPException(409,'Comprueba la condici\u00f3n de la variante exacta')



def weekly(db):
    now=time.time()
    rows=db.execute("""SELECT * FROM customer_requests WHERE state='sent'
        AND responded BETWEEN ? AND ? AND (proof IS NOT NULL OR EXISTS
        (SELECT 1 FROM delivery_links WHERE request=id))""",(now-7*86400,now)).fetchall()
    phases={}
    for left,right in [('received','started'),('started','found'),('found','published'),
                       ('published','responded'),('received','responded')]:
        times=sorted(r[right]-r[left] for r in rows if r[left] and r[right] and r[right]>=r[left])
        if times:
            phases[left+'_'+right]=dict(n=len(times),median=statistics.median(times),
                                         p95=times[math.ceil(.95*len(times))-1])
    counts=db.execute('''SELECT count(*) AS requests,
        count(*) FILTER (WHERE error!='' OR EXISTS(SELECT 1 FROM reconciliation WHERE request=id)) AS errors,
        count(*) FILTER (WHERE state='superseded') AS rejected
        FROM customer_requests WHERE received BETWEEN ? AND ?''',(now-7*86400,now)).fetchone()
    return dict(delivered=len(rows),per_calendar_hour=len(rows)/168,seconds=phases,**dict(counts))
