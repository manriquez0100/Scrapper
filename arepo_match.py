"""Conservative bibliographic comparison for existing and new listings."""
import re
import unicodedata
from collections import Counter


def words(value):
    text=unicodedata.normalize('NFKD',str(value or '').casefold())
    return re.findall(r'[a-z0-9]+',''.join(c for c in text if not unicodedata.combining(c)))


def isbn(value):
    text=re.sub(r'^isbn(?:[ -]?(?:10|13))?\s*:?\s*','',str(value or '').strip(),flags=re.I)
    code=re.sub(r'[\s-]','',text.upper())
    if re.fullmatch(r'\d{9}[\dX]',code):
        if sum((10-i)*(10 if c=='X' else int(c)) for i,c in enumerate(code))%11==0:
            stem='978'+code[:9]
            return stem+str(-sum(int(c)*(1 if i%2==0 else 3) for i,c in enumerate(stem))%10)
    return code


def authors(a,b):
    def names(s):
        return Counter(w for w in words(s) if w not in ('y','and'))
    return names(a)==names(b)


def edition(requested,*fields):
    def tokens(v):
        return set(words(v))-{'editorial','ediciones','edicion'}
    want=tokens(requested)
    return not requested or (bool(want) and want<=tokens(' '.join(str(v or '') for v in fields))) or words(requested)==words(fields[0])


def followup(text):
    s=' '.join(words(text))
    if re.search(r'\b(busco|buscando|cotiza|cotizar|consiguen|tienen|otro libro|isbn)\b',s):
        return False
    return bool(re.fullmatch(r'(?:(?:muy|muchas|mil|muchisimas|ok|bien|perfecto|gracias|excelente|entendido|saludos|de acuerdo|por la informacion|por su atencion) *)+',s)
                or re.search(r'\b(ya pague|hice el pago|comprobante de pago|mi pedido|numero de guia|cuando (?:llega|me llega|envian)|rastrear mi|costo de envio|como pago|ya deposite)\b',s))


def requested_edition(requested,binding,*fields):
    label=' '.join(words(requested))
    if label in ('tapa dura','tapa blanda','rustica','pasta espanola','libro fisico'):
        return words(binding)==words(requested)
    return edition(requested,*fields)
