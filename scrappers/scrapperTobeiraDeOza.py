"""Public HTML catalog for A Tobeira de Oza, with EUR/MXN pricing.

Reads the ordinary search form and product pages only (no account/cart).
International shipping is never inferred from the domestic free-shipping banner.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import os
from pathlib import Path
import re
import sys
import time
import unicodedata
from urllib.parse import urljoin, urlsplit, urlunsplit

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import requests
from bs4 import BeautifulSoup
from international_shipping import apply_shipping
from default_queries import DEFAULT_QUERIES
from catalog_formats import digital_reason, product_format
from firestore_catalog import catalog_writer, persist_catalog_books
from product_images import image_urls
from scraper_checkpoint import ScanCheckpoint, pending_book_urls, acquire_checkpoint_lock

HOME = 'https://tobeiradeoza.gal'
_semaphore = asyncio.Semaphore(1)
_rate_cache = None


def normalize(value):
    value = unicodedata.normalize('NFD', str(value or '')).lower()
    return ''.join(c for c in value if not unicodedata.combining(c)).strip().rstrip(':')


def exchange_rate(override=None):
    global _rate_cache
    manual = override or os.getenv('TOBEIRA_EUR_MXN')
    if manual:
        result = {'rate': Decimal(str(manual)), 'date': date.today().isoformat(), 'source': 'manual'}
    elif _rate_cache and time.monotonic() - _rate_cache[0] < 3600:
        return _rate_cache[1]
    else:
        response = requests.get('https://api.frankfurter.dev/v1/latest',
                                params={'base': 'EUR', 'symbols': 'MXN'}, timeout=15)
        response.raise_for_status()
        data = response.json()
        if data.get('base') != 'EUR':
            raise ValueError('La fuente cambiaria no devolvió EUR.')
        result = {'rate': Decimal(str(data['rates']['MXN'])), 'date': data['date'], 'source': 'Frankfurter'}
    if not result['rate'].is_finite() or result['rate'] <= 0:
        raise ValueError('El tipo de cambio EUR/MXN debe ser positivo.')
    if not manual:
        _rate_cache = time.monotonic(), result
    return result


def safe_url(value, base=HOME):
    parts = urlsplit(urljoin(base, value))
    if parts.scheme != 'https' or parts.hostname not in ('tobeiradeoza.gal', 'www.tobeiradeoza.gal'):
        raise ValueError('El enlace no pertenece al catálogo de Tobeira de Oza.')
    return urlunsplit((parts.scheme, parts.netloc, parts.path, '', ''))


def listing_urls(html, max_results=15):
    soup = BeautifulSoup(html, 'html.parser')
    urls = []
    for link in soup.select('.column-product-box a.product-image-link, a.product-list-title, a.product-list-detail-button'):
        try:
            url = safe_url(link.get('href', ''))
        except ValueError:
            continue
        if '/es/libro/' in url and url not in urls:
            urls.append(url)
            if len(urls) >= max_results:
                break
    return urls


def parse_book(html, url, fx, margin=200):
    soup = BeautifulSoup(html, 'html.parser')
    title = soup.select_one('h1.product-detail-title')
    if not title:
        raise ValueError('Tobeira de Oza no mostró una ficha de libro válida.')
    meta = {node.get('property') or node.get('name'): node.get('content', '')
            for node in soup.select('meta[property],meta[name]')}
    availability = meta.get('product:availability', '').strip().lower()
    if not availability:
        node = soup.select_one('[itemprop="availability"]')
        availability = (node.get('href') or node.get_text(' ', strip=True)).lower() if node else ''
    if availability not in ('in stock', 'instock', 'disponible', 'https://schema.org/instock', 'http://schema.org/instock'):
        return None
    currency = meta.get('product:price:currency')
    if currency != 'EUR':
        raise ValueError('La ficha no identifica un precio en euros.')
    raw = meta.get('product:price:amount', '')
    # Metadata uses decimals; tolerate the visible Spanish thousands format too.
    if ',' in raw:
        raw = raw.replace('.', '').replace(',', '.')
    cost = Decimal(raw)
    rate, profit = Decimal(str(fx['rate'])), Decimal(str(margin))
    if any(not value.is_finite() for value in (cost, rate, profit)) or cost <= 0 or rate <= 0 or profit < 0:
        raise ValueError('Precio, tipo de cambio o margen inválidos.')
    landed = (cost * rate).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    price = (landed + profit).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    info = {}
    for row in soup.select('.product-detail-info-table tr'):
        cells = row.find_all('td')
        if len(cells) >= 2:
            info[normalize(cells[0].get_text(' ', strip=True))] = cells[1].get_text(' ', strip=True)
    author = soup.select_one('.product-detail-autor')
    images = image_urls([node.get('content') for node in soup.select('meta[property="og:image"]')], HOME)
    title = title.get_text(' ', strip=True)
    offered_format = info.get('encuadernacion') or info.get('formato') or product_format(html, 'tobeiradeoza')
    if digital_reason({'title': title, 'url': url, 'format': offered_format}):
        return None
    editorial = info.get('editorial', 'No disponible')
    description = f"Ejemplar de {title}, procedente de España."
    if editorial != 'No disponible':
        description += f' Editorial: {editorial}.'
    return {
        'title': title, 'author': author.get_text(' ', strip=True) if author else 'No disponible',
        'price': float(price), 'price_original': f'EUR {cost:.2f}', 'currency': 'MXN',
        'source_price': float(cost), 'source_currency': 'EUR', 'exchange_rate': float(rate),
        'exchange_rate_date': fx['date'], 'exchange_rate_source': fx['source'],
        'total_cost_mxn': float(landed), 'markup_mxn': float(profit),
        'availability': True, 'stock': 1, 'source': 'tobeiradeoza', 'url': safe_url(url),
        'image_url': images[0] if images else '', 'image_urls': images,
        'editorial': editorial, 'isbn': info.get('isbn', ''), 'pages': info.get('paginas', ''),
        'format': offered_format or 'No disponible', 'category': 'Libro usado y antiguo',
        'description': description, 'condition': info.get('estado', 'Usado'),
        'seller_name': 'A Tobeira de Oza', 'seller_url': HOME + '/es/',
        'seller_location': 'A Coruña, España', 'origin_country': 'España',
        'seller_reputation': 'No disponible', 'seller_rating': None,
        'price_includes_shipping': False,
        'shipping_notes': 'Precio estimado convertido de EUR a MXN. No incluye envío a México; disponibilidad de envío y costo por confirmar con la librería.',
        'delivery_estimate': 'Envío a México y llegada por confirmar', 'delivery_dates': [],
    }


class CatalogClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'BuenaMemoriaCatalog/1.0', 'Accept-Language': 'es'})
        self.last_request = 0

    def get(self, url, **kwargs):
        safe_url(url)
        delay = max(0, 2 - (time.monotonic() - self.last_request))
        if delay:
            time.sleep(delay)
        self.last_request = time.monotonic()
        response = self.session.get(url, timeout=(10, 25), **kwargs)
        response.raise_for_status()
        safe_url(response.url)
        # The public pages declare UTF-8; explicit decoding keeps accents intact.
        response.encoding = 'utf-8'
        visible = BeautifulSoup(response.text, 'html.parser').get_text(' ', strip=True)
        if re.search(r'verify you are human|confirma que eres humano|resuelve el captcha', visible, re.I):
            raise RuntimeError('Tobeira de Oza solicita una pausa o verificación manual.')
        return response.text

    def close(self):
        self.session.close()


def search_tobeiradeoza_sync(query, max_results=15, ganancia_envio=200, on_result=None, fx=None):
    books, lock, client = [], None, None
    try:
        lock = acquire_checkpoint_lock(BACKEND_DIR / 'data' / 'tobeira_reader')
        client = CatalogClient()
        html = client.get(HOME + '/es/libreria', params={'search': query})
        urls = listing_urls(html, max(1, min(max_results, 15)))
        if not urls:
            visible = BeautifulSoup(html, 'html.parser').get_text(' ', strip=True)
            if not re.search(r'0\s+Resultados|no\s+(?:se\s+)?(?:encontraron|hay).*resultados', visible, re.I):
                return {'results': [], 'error': 'Tobeira de Oza no mostró el listado esperado.'}
            return {'results': []}
        fx = fx or exchange_rate()
        for url in pending_book_urls(urls):
            print(f'[FICHA] Tobeira de Oza: {url}', flush=True)
            book = parse_book(client.get(url), url, fx, ganancia_envio)
            if not book:
                continue
            book = apply_shipping(book)
            if on_result:
                on_result(book)
            books.append(book)
        return {'results': books}
    except Exception as error:
        return {'results': books, 'error': f'No se pudo consultar Tobeira de Oza: {error}'}
    finally:
        if client:
            client.close()
        if lock:
            lock.close()


async def search_tobeiradeoza(query, **kwargs):
    async with _semaphore:
        return await asyncio.to_thread(search_tobeiradeoza_sync, query, **kwargs)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace', line_buffering=True)
    parser = argparse.ArgumentParser(description='Catálogo Tobeira de Oza, EUR a MXN (envío internacional pendiente).')
    parser.add_argument('queries', nargs='*')
    parser.add_argument('--limit', type=int, default=20)
    parser.add_argument('--max-results', type=int, default=15)
    parser.add_argument('--ganancia-envio', type=float, default=200)
    parser.add_argument('--eur-mxn')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if not args.dry_run and not catalog_writer.enabled:
        raise SystemExit('Firestore no está disponible.')
    progress = ScanCheckpoint((args.queries or DEFAULT_QUERIES)[:max(1, args.limit)])
    fx = exchange_rate(args.eur_mxn)
    found, failed = 0, False
    for index, query in progress.pending():
        print(f'[{index}/{len(progress.queries)}] Tobeira de Oza: {query}', flush=True)
        saved = 0

        def save_book(book):
            nonlocal saved
            if not args.dry_run:
                count = persist_catalog_books([book], query)
                progress.record_book(index, book, count)
                saved += count
                print(f"[OK] Publicado: {book['title']} | MXN {book['price']:.2f}", flush=True)

        result = asyncio.run(search_tobeiradeoza(query, max_results=args.max_results,
                            ganancia_envio=args.ganancia_envio, on_result=save_book, fx=fx))
        found += len(result['results'])
        error = result.get('error')
        progress.finish(index, error=error, saved=saved)
        if error:
            print(error, flush=True)
            failed = True
            break
        time.sleep(2)
    print(f'Publicaciones encontradas: {found}', flush=True)
    if failed or not found:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
