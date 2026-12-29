"""Album provenance and narrowly scoped Meta transcript parsing."""
import re
import unicodedata
from urllib.parse import urlsplit, parse_qs
from fastapi import HTTPException
from product_images import image_urls


def album(book):
    urls=image_urls(book.get('image_urls',[]))
    verified=book.get('verified_photo_urls')
    if verified is None:
        # Legacy actual_photo certified only the cover; never infer the rest from a seller.
        verified=urls[:1] if book.get('actual_photo') is True else []
    return [dict(image_url=url,actual_photo=url in verified,source_url=book.get('url','')) for url in urls]


def disclaimer(book):
    pictures=album(book)
    real=[str(i+1) for i,p in enumerate(pictures) if p['actual_photo']]
    if not real:
        return 'Las imágenes son de referencia de la edición.'
    if len(real)==len(pictures):
        return 'El libro que le mostramos es el que usted recibirá en su domicilio.'
    return 'Fotos del ejemplar que recibirá: '+', '.join(real)+'. Las demás imágenes son de referencia de la edición.'


def unwrap(match):
    raw=match.group()
    try:
        link=urlsplit(raw)
        if (link.scheme=='https' and link.netloc in ('l.facebook.com','lm.facebook.com','www.facebook.com')
                and link.path=='/l.php'):
            targets=parse_qs(link.query).get('u',[])
            if len(targets)==1 and targets[0].startswith('https://'):
                return targets[0]
    except ValueError:
        pass
    return raw


def clean(text):
    text=unicodedata.normalize('NFC',text).replace('\u200b','')
    text=re.sub(r'https://[^\s]+',unwrap,text)
    text=re.sub(r'(?:📖|💰|🚚)[\ufe0e\ufe0f]?', ' ', text)
    return ' '.join(text.split())


def clarification(text):
    """Accept only an isolated price or delivery question, not a new request."""
    from arepo_requests import normalized
    text=normalized(text).strip(' ¿?¡!.')
    # Customers often preface an exact price question with "exactamente".
    text=re.sub(r'^exactamente\s*,?\s+', '', text)
    text=text.strip(' ¿?¡!.')
    return text in {
        'precio','que precio tiene','cuanto cuesta','precio por favor','cual es el precio',
        'plazo','cuando llega','cuanto tarda en llegar','fecha de entrega','tiempo de entrega'}


def context(messages,count,book):
    """Do not discard any photo, unknown reply, or ambiguous customer request."""
    from arepo_requests import normalized
    tail=messages[count:]
    question=False
    remaining=[]
    seen={m.get('id') for m in messages[:count]}
    for m in tail:
        mid=m.get('id') or ''
        content=normalized(clean(m.get('content') or '')).strip(' ¿?¡!.')
        if not re.fullmatch(r'mid\.\S+',mid) or mid in seen or m.get('image_attachment'):
            remaining.append(m)
            continue
        seen.add(mid)
        if m.get('role')=='user' and clarification(content):
            question=True
            continue
        if (not remaining and count and m.get('role')=='assistant'
                and not any(p['actual_photo'] for p in album(book))
                and content in ('imagen de referencia de la edicion de '+normalized(book['title']).strip('.'),
                                'las imagenes son de referencia de la edicion')):
            continue
        remaining.append(m)
    if any(m.get('role')=='user' for m in remaining):
        raise HTTPException(409,'El cliente escribió de nuevo. Revisa el contexto antes de continuar')
    return messages[:count]+remaining,question


def dated_receipt(text,expected,row,book):
    """Accept a historical, dated answer only with the exact authorized interval."""
    from arepo_requests import normalized
    url=row['public_url']
    if re.findall(r'https?://\S+',text)!=[url] or not url or not book.get('edition'):
        return False
    part=normalized(text.split(url)[0])
    dates=re.search(r'llegada estimada (del (\d+) de (\w+) de (\d{4}) al (\d+) de (\w+) de (\d{4}))\.',normalized(expected))
    if not dates:
        return False
    full,a,month,year,b,end,last=dates.groups()
    choices=[full]
    if month==end and year==last:
        choices.append(f'del {a} al {b} de {month}')
    amounts=re.findall(r'\$\s*([0-9,]+(?:\.\d+)?)\s*mxn\b',part)
    return (len(re.findall(r'\bentrega\b',part))==1 and len(amounts)==1 and text.count('$')==1 and amounts[0].replace(',','') in
            (str(book['price']),str(book['price'])+'.00')
            and normalized(book['title']) in part and normalized(book.get('edition','')) in part
            and 'envio a su domicilio incluido' in part
            and any('entrega '+datestr+'.' in part for datestr in choices)
            and not re.search(r'\b(no disponible|agotado|cancelado|cambio|sin existencia|sin envio)\b',normalized(text)))
