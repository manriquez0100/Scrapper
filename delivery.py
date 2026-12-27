"""Fixed-date arrival estimates. Business days are Monday through Friday."""
import calendar
from datetime import date, datetime, timedelta
import re
import unicodedata
from zoneinfo import ZoneInfo

MONTHS=('enero','febrero','marzo','abril','mayo','junio','julio','agosto','septiembre','octubre','noviembre','diciembre')
def mexico_date(clock=None):
    return (clock or datetime.now(ZoneInfo('America/Mexico_City'))).astimezone(ZoneInfo('America/Mexico_City')).date().isoformat()

# Apply only when quoting, never when storing supplier lead times.
EARLIEST_EXTRA_DAYS, LATEST_EXTRA_DAYS = 2, 3

def delivery_estimate(value, base_day=None):
    raw=str(value or '').strip()
    if not raw or raw.lower() in ('no disponible','por confirmar'):return 'Por confirmar con la librería'
    if re.search(r'\bde \d{4}\b',raw):return raw
    try:base=date.fromisoformat(base_day or mexico_date())
    except ValueError:return 'Fecha base por confirmar con la librería'
    from delivery_normalization import normalize_delivery
    raw=normalize_delivery(raw,base)
    normalized=''.join(c for c in unicodedata.normalize('NFD',raw.lower()) if not unicodedata.combining(c))
    match=re.search(r'(\d{1,3})(?:\s*(?:to|a|al|y|hasta|[-–])\s*(\d{1,3}))?\s*(business\s+days?|working\s+days?|dias?\s+hab(?:iles|\.)?|dias?|weeks?|semanas?|months?|mes(?:es)?)',normalized)
    if not match:return raw
    low,high,unit=int(match[1]),int(match[2] or match[1]),match[3]
    if low>high or high>730:return 'Plazo de llegada por confirmar con la librería'
    def add(amount,extra):
        result=base
        if re.search('business|working|hab',unit):
            for _ in range(amount+extra):
                result+=timedelta(days=1)
                while result.weekday()>4:result+=timedelta(days=1)
        elif re.search('month|mes',unit):
            months=base.year*12+base.month-1+amount
            year,month=divmod(months,12);month+=1
            result=date(year,month,min(base.day,calendar.monthrange(year,month)[1]))
        else:result+=timedelta(days=amount*(7 if re.search('week|semana',unit) else 1))
        if not re.search('business|working|hab',unit):
            result+=timedelta(days=extra)
        return f'{result.day} de {MONTHS[result.month-1]} de {result.year}'
    return f'Del {add(low,EARLIEST_EXTRA_DAYS)} al {add(high,LATEST_EXTRA_DAYS)}'
