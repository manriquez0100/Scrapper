"""Customer-facing delivery durations and immutable historical evidence."""
import json
import re
from arepo_match import words


def period(book):
    lo,hi,unit=book['delivery_from'],book['delivery_to'],book['delivery_unit']
    if unit=='semanas':
        lo,hi,unit=lo*7,hi*7,'días naturales'
    elif unit=='meses':
        # Calendar months have different lengths. Do not promise an exact 30-day month.
        lo,hi,unit=lo*28,hi*31,'días naturales'
    return f'{lo} a {hi} {unit}' if lo!=hi else f'{lo} {unit}'


def pending(db,row,group):
    event=json.loads(row['details']).get('event')
    if not event or row['origin']!='messenger':
        return ''
    current={r['id'] for r in group}
    titles=[]
    for other in db.execute("""SELECT id,title FROM customer_requests WHERE conversation=?
        AND origin='messenger' AND customer=? AND json_extract(details,'$.event')=?
        AND state IN ('received','searching','pending_publication','published','notified')
        ORDER BY received,id""",(row['conversation'],row['customer'],event)):
        title=' '.join((other['title'] or '').split())
        if (other['id'] in current or not title or title in titles or len(title)>180
                or re.search(r'https?://|@|\$|\d{7,}',title,re.I)):
            continue
        if row['conversation'].startswith('fb-'):
            from arepo_public import includes,plain
            source=db.execute('SELECT body FROM ad_comments WHERE id=? AND own=0',(row['conversation'][3:],)).fetchone()
            if not source or not includes(plain(source[0]),title):
                continue
        titles.append(title)
    if not titles:
        return ''
    return '\n\nSeguimos buscando: '+', '.join('«'+t+'»' for t in titles)+'.'


def essential(text,row,book):
    from arepo_requests import normalized
    url=row['public_url']
    if re.findall(r'https?://\S+',text)!=[url] or not url:
        return False
    body=normalized(text.replace(url,' '))
    prices=re.findall(r'\$\s*([0-9]+(?:,\d{3})*(?:\.\d+)?)\b',body)
    if len(prices)!=1 or body.count('$')!=1 or prices[0].replace(',','') not in (str(book['price']),str(book['price'])+'.00'):
        return False
    if re.search(r'\b(?:agotado|no disponible|cancelado|sin existencia|manana|hoy|sin envio|no incluye|no confirmado|no tenemos|no hay|no es|mas envio)\b',body):
        return False
    periods=re.findall(r'\b(?:\d+\s+(?:a|al|y|-)\s+)?\d+\s+dias?\s+(?:habiles|naturales)\b',body)
    if len(periods)!=1 or re.sub(r' (al|y|-) ',' a ',periods[0])!=normalized(period(book)):
        return False
    return (bool(re.search(r'\b(?:envio (?:a (?:su )?domicilio )?incluido|incluye (?:el )?envio)\b',body))
            and all(' '+' '.join(words(book[k]))+' ' in ' '+' '.join(words(body))+' '
                    for k in ('title','edition') if book.get(k)))
