"""Only visible purchase DOM. No payment fields, hidden APIs or anti-CAPTCHA tricks."""
import re
import unicodedata
from datetime import date, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from .base import NeedsSignIn, Shipment, StructureChanged

MONTHS = {name: n for n, name in enumerate(('enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
    'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre'), 1)}


def normalized(text):
    return ''.join(c for c in unicodedata.normalize('NFD', text.lower()) if not unicodedata.combining(c))


def arrival_dates(text, today=None):
    """Parse arrival promises only; never use the purchase/payment date as an ETA."""
    today = today or date.today()
    value = normalized(text)
    if 'pasado manana' in value:
        day = (today + timedelta(days=2)).isoformat(); return day, day
    if 'manana' in value:
        day = (today + timedelta(days=1)).isoformat(); return day, day
    if re.search(r'\bhoy\b', value):
        return today.isoformat(), today.isoformat()
    match = re.search(r'(\d{1,2})(?:\s+de\s+([a-z]+))?\s+(?:y|al|a)\s+(?:el\s+)?(\d{1,2})\s+de\s+([a-z]+)(?:\s+de\s+(\d{4}))?', value)
    if match:
        first, first_month, last, last_month, year = match.groups()
    else:
        match = re.search(r'(\d{1,2})\s+de\s+([a-z]+)(?:\s+de\s+(\d{4}))?', value)
        if not match:
            return '', ''
        first, first_month, year = match.groups(); last, last_month = first, first_month
    if last_month not in MONTHS or first_month and first_month not in MONTHS:
        return '', ''
    try:
        end = date(int(year or today.year), MONTHS[last_month], int(last))
        # A December purchase may arrive in January; don't roll old late promises
        # a full year forward. Only roll across the year close to December.
        if not year and today.month >= 11 and end.month <= 2:
            end = end.replace(year=today.year + 1)
        month = MONTHS[first_month or last_month]
        start = date(end.year - (month > end.month), month, int(first))
        if start > end or (end - start).days > 90:
            return '', ''
        return start.isoformat(), end.isoformat()
    except ValueError:
        return '', ''


class MercadoLibreShipments:
    store = 'mercadolibre'
    label = 'Mercado Libre'
    list_url = 'https://myaccount.mercadolibre.com.mx/my_purchases/list'

    def validate_url(self, url):
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.hostname != 'myaccount.mercadolibre.com.mx' or parts.port not in (None, 443) or parts.username or parts.password:
            raise ValueError('Usa el enlace HTTPS del detalle de una compra de Mercado Libre México.')
        match = re.fullmatch(r'/post-purchase/my-purchases/(\d+)/status/?', parts.path)
        if not match:
            raise ValueError('Abre una compra y copia su enlace de detalle de envío.')
        query = parse_qs(parts.query)
        allowed = {key: values[0] for key, values in query.items() if key in ('packId', 'orderId') and len(values) == 1 and re.fullmatch(r'\d+', values[0])}
        return urlunsplit(('https', parts.hostname, parts.path.rstrip('/'), urlencode(sorted(allowed.items())), ''))

    def reference(self, url):
        parts = urlsplit(self.validate_url(url)); params = parse_qs(parts.query)
        # A multi-product purchase may have several packs/orders.
        return ':'.join([parts.path.split('/')[3], params.get('packId', [''])[0], params.get('orderId', [''])[0]])

    def discover(self, html):
        soup = BeautifulSoup(html, 'html.parser')
        upcoming = soup.select_one('#in-preparation-list')
        if not upcoming:
            if not soup.select_one('#past-list'):
                raise NeedsSignIn('Inicia sesión en la ventana del lector o completa la verificación de Mercado Libre.')
            return []
        result = []
        for link in upcoming.select('a[href]'):
            try:
                url = self.validate_url(link['href'])
            except ValueError:
                continue
            if url not in result:
                result.append(url)
        return result

    def parse(self, html, url, today=None):
        url = self.validate_url(url)
        soup = BeautifulSoup(html, 'html.parser')
        # aria-current is authoritative: future steps ALSO contain "Entregado".
        active = soup.select_one('[id^="tracking-steps-"] [aria-current="step"]')
        title_node = soup.select_one('[id^="product-item-detail-info-item"]')
        product = soup.select_one('#product-item img, [id^="thumbnail-overlay_"] img')
        title = (product.get('alt', '') if product else '').strip()
        if not title and title_node:
            # Keep only the first line, not the quantity or another purchase.
            title = next(title_node.stripped_strings, '')
        headline = soup.select_one('h1[id^="typography-"]')
        if headline and 'operaci' in normalized(headline.get_text(' ', strip=True)):
            headline = None
        if not active or not title or not headline:
            if soup.select_one('input[type="password"], input[name="user_id"], [id*="captcha"]'):
                raise NeedsSignIn('Mercado Libre solicita iniciar sesión o completar una verificación en su ventana.')
            raise StructureChanged('No se pudo identificar con seguridad el estado actual y el título. Revisa la compra manualmente.')
        active_text = active.get_text(' ', strip=True)
        heading_text = headline.get_text(' ', strip=True)
        state = normalized(active_text)
        warning = normalized(heading_text)
        if any(word in warning for word in ('cancelad', 'reembols', 'devolucion', 'no pudimos', 'no se pudo', 'demor', 'retras', 'problema', 'no fue entregad')):
            status = 'review'
        elif state == 'entregado':
            status = 'delivered'
        elif state in ('en camino', 'en envio'):
            status = 'in_transit'
        elif state in ('compra confirmada', 'en preparacion'):
            status = 'preparing'
        else:
            status = 'review'
        # ETA is in the shipment heading area, never the order/payment ticket.
        area = headline.parent
        arrival = next((node.get_text(' ', strip=True) for node in area.select('p')
            if re.search(r'\b(llega|llegara|recib)', normalized(node.get_text(' ', strip=True)))), '')
        start, end = arrival_dates(arrival, today)
        address = soup.select_one('[id^="address-item-detail-info-item"]')
        address_text = address.get_text('\n', strip=True)[:2000] if address else ''
        return Shipment(self.store, self.reference(url), url, title[:300], status,
            heading_text[:400], arrival[:300], start, end, address_text,
            product.get('src', '') if product else '')
