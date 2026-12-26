"""Turn supplier calendar dates into reusable delivery lead times."""
import calendar
import re
import unicodedata
from datetime import date, datetime
from zoneinfo import ZoneInfo

MONTHS={'ene':1,'enero':1,'feb':2,'febrero':2,'mar':3,'marzo':3,'abr':4,'abril':4,
        'may':5,'mayo':5,'jun':6,'junio':6,'jul':7,'julio':7,'ago':8,'agosto':8,
        'sep':9,'sept':9,'septiembre':9,'oct':10,'octubre':10,'nov':11,'noviembre':11,
        'dic':12,'diciembre':12}
MONTH='|'.join(sorted(MONTHS,key=len,reverse=True))
RANGE=re.compile(rf'\b(?:entre|del?)\s+(?:el\s+)?(\d{{1,2}})\s*(?:de\s+({MONTH})\s*)?(?:y|al|a|hasta|[-–])\s*(?:el\s+)?(\d{{1,2}})\s*(?:/|de\s+)?\s*({MONTH})\b',re.I)
SINGLE=re.compile(rf'\b(?:el|para el|llega(?:\s+gratis)?(?:\s+el)?)\s+(\d{{1,2}})\s*(?:/|de\s+)?\s*({MONTH})\b',re.I)

def _plain(value):
    return ''.join(c for c in unicodedata.normalize('NFD',value.lower()) if not unicodedata.combining(c))

def _future(day,month,today):
    for year in (today.year,today.year+1):
        if day>calendar.monthrange(year,month)[1]:continue
        candidate=date(year,month,day)
        if candidate>=today and (candidate-today).days<=180:return candidate
    return None

def normalize_delivery(value,today=None):
    """An absolute provider date becomes a rolling day range; unknown dates remain unchanged."""
    raw=str(value or '').strip()
    if not raw:return raw
    if _plain(raw).strip(' .:-') in ('no disponible','n/d','sin informacion','sin datos'):
        return 'Fecha de llegada por confirmar'
    today=today or datetime.now(ZoneInfo('America/Mexico_City')).date()
    text=_plain(raw)
    match=RANGE.search(text)
    if match:
        first,first_month,last,last_month=match.groups()
        end_month=MONTHS[last_month]
        end=_future(int(last),end_month,today)
        if not end:return 'Fecha de llegada por confirmar'
        start_month=MONTHS[first_month] if first_month else end_month
        start_year=end.year-(1 if start_month>end_month else 0)
        try:start=date(start_year,start_month,int(first))
        except ValueError:return 'Fecha de llegada por confirmar'
        if start>end:return 'Fecha de llegada por confirmar'
        low=max(0,(start-today).days)
        high=(end-today).days
        return f'{low} a {high} días' if low!=high else f'{high} días'
    match=SINGLE.search(text)
    if match:
        target=_future(int(match[1]),MONTHS[match[2]],today)
        return f'{(target-today).days} días' if target else 'Fecha de llegada por confirmar'
    return raw
