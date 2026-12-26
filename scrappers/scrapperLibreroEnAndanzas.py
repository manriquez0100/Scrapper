"""Public Shopify product pages and JSON, with physical/availability checks."""
from __future__ import annotations
import argparse
import asyncio
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import requests
from bs4 import BeautifulSoup
from default_queries import DEFAULT_QUERIES
from catalog_formats import digital_reason
from firestore_catalog import catalog_writer, persist_catalog_books
from product_images import image_urls
from scraper_checkpoint import ScanCheckpoint, pending_book_urls, skip_book_url, acquire_checkpoint_lock
from scrappers.scrapperGandhi import normalize, positive

HOME = 'https://libreroenandanzas.com'
SHIPPING_MXN = Decimal('200.00')
_semaphore = asyncio.Semaphore(1)


def safe_url(value):
    parts = urlsplit(urljoin(HOME, value))
    if parts.scheme != 'https' or parts.hostname not in ('libreroenandanzas.com', 'www.libreroenandanzas.com') or not re.fullmatch(r'/products/[^/]+', parts.path):
        raise ValueError('El enlace no es una ficha de Librero en Andanzas.')
    return urlunsplit(('https', 'libreroenandanzas.com', parts.path, '', ''))


def listing_urls(html, max_results=15):
    soup = BeautifulSoup(html, 'html.parser')
    main = soup.select_one('main')
    if main is None:
        raise ValueError('Librero en Andanzas no devolvió la búsqueda esperada.')
    urls = []
    for link in main.select('.product-card a[href]'):
        try:
            url = safe_url(link.get('href', ''))
        except ValueError:
            continue
        if url not in urls:
            urls.append(url)
            if len(urls) >= max_results:
                break
    if not urls and not re.search(r'0\s+resultados|no\s+(?:se\s+)?(?:encontraron|encontramos)\s+resultados|sin\s+resultados', main.get_text(' ', strip=True), re.I):
        raise ValueError('No se encontró el listado ni una búsqueda vacía verificable.')
    return urls


def parse_product(data, html, url, ganancia_envio=200):
    if not isinstance(data, dict) or 'variants' not in data:
        raise ValueError('La ficha JSON del libro no es válida.')
    if data.get('available') is not True or data.get('requires_selling_plan'):
        return None
    labels = normalize(' '.join([str(data.get('type', '')), *map(str, data.get('tags', []))]))
    if re.search(r'ebook|e-book|audiolibro|digital|preventa|bajo.demanda|sobre.pedido|tarjeta.de.regalo', labels):
        return None
    soup = BeautifulSoup(html, 'html.parser')
    structured = None
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            value = json.loads(node.string or node.get_text())
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict) and value.get('@type') == 'Product':
            structured = value
            break
    if not structured:
        raise ValueError('No se pudo comprobar la ficha bibliográfica del ejemplar.')
    if safe_url(data.get('url', '')) != safe_url(url) or safe_url(structured.get('url', '')) != safe_url(url):
        raise ValueError('La ficha recibida no corresponde al libro solicitado.')
    category = normalize(structured.get('category'))
    if category not in ('libros impresos', 'libro impreso', 'libros fisicos'):
        return None
    offers = structured.get('offers', [])
    offers = offers if isinstance(offers, list) else [offers]
    offers = [offer for offer in offers if isinstance(offer, dict) and str(offer.get('availability', '')).lower().endswith('/instock') and offer.get('priceCurrency') == 'MXN']
    choices = []
    for variant in data['variants']:
        if variant.get('requires_shipping') is not True or variant.get('available') is not True or variant.get('requires_selling_plan'):
            continue
        price = positive(variant.get('price'))
        # Shopify .js prices are integer cents; structured offers use MXN units.
        if not price or price != price.to_integral_value():
            continue
        cost = price / 100
        if any(positive(offer.get('price')) == cost and (str(variant['id']) in str(offer.get('url', '')) or str(variant['id']) in str(offer.get('@id', ''))) for offer in offers):
            choices.append((cost, variant))
    if not choices:
        return None
    cost, variant = min(choices, key=lambda item: item[0])
    margin = Decimal(str(ganancia_envio))
    if not margin.is_finite() or margin < 0:
        raise ValueError('El margen debe ser positivo o cero.')
    facts = {}
    for row in soup.select('.bibliography__row'):
        cells = row.find_all('span', recursive=False)
        if len(cells) >= 2:
            facts[normalize(cells[0].get_text(' ', strip=True))] = cells[1].get_text(' ', strip=True)
    title = str(data.get('title') or '').strip()
    if not title:
        raise ValueError('La ficha no contiene un título.')
    offered_format = facts.get('encuadernacion') or facts.get('formato') or str(data.get('type') or '')
    if digital_reason({'title': title, 'url': url, 'format': offered_format}) or variant.get('requires_shipping') is False:
        return None
    author = facts.get('autor')
    if ' — ' in title:
        title, title_author = title.rsplit(' — ', 1)
        author = author or title_author
    images = image_urls([data.get('featured_image'), data.get('images', [])], HOME)
    description = BeautifulSoup(str(data.get('description') or ''), 'html.parser')
    for node in description(['script', 'style']):
        node.decompose()
    return {
        'title': title, 'author': author or 'No disponible',
        'editorial': facts.get('editorial', 'No disponible'), 'pages': facts.get('paginas', ''),
        'isbn': facts.get('isbn') or str(variant.get('barcode') or ''),
        'format': offered_format or 'Libro impreso',
        'category': 'Libros de viejo', 'description': description.get_text(' ', strip=True)[:1000],
        'source': 'libreroenandanzas', 'url': safe_url(url), 'stock': 1, 'availability': True,
        'price': float((cost + SHIPPING_MXN + margin).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)),
        'currency': 'MXN', 'source_price': float(cost), 'source_currency': 'MXN',
        'total_cost_mxn': float(cost + SHIPPING_MXN), 'shipping_cost_mxn': float(SHIPPING_MXN),
        'markup_mxn': float(margin), 'price_original': f'MXN {cost:.2f}',
        'image_url': images[0] if images else '', 'image_urls': images,
        'seller_name': 'Librero en Andanzas', 'seller_url': HOME, 'origin_country': 'México',
        'seller_rating': None, 'seller_reputation': 'No disponible',
        'price_includes_shipping': True,
        'shipping_notes': 'El precio incluye $200 MXN de envío. La fecha de llegada está por confirmar.',
        'delivery_estimate': 'Fecha de llegada por confirmar', 'delivery_dates': [],
    }


class CatalogClient:
    last_request = 0
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'BuenaMemoriaCatalog/1.0', 'Accept-Language': 'es-MX'})

    def get(self, url, **kwargs):
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.hostname != 'libreroenandanzas.com' or not (parts.path == '/search' or re.fullmatch(r'/products/[^/]+(?:\.js)?', parts.path)):
            raise ValueError('Solo se leen búsquedas y fichas públicas de Librero en Andanzas.')
        delay = max(0, 2 - (time.monotonic() - CatalogClient.last_request))
        if delay:
            time.sleep(delay)
        CatalogClient.last_request = time.monotonic()
        response = self.session.get(url, timeout=(10, 25), **kwargs)
        response.raise_for_status()
        if urlsplit(response.url).hostname not in ('libreroenandanzas.com', 'www.libreroenandanzas.com'):
            raise ValueError('La tienda redirigió fuera de su dominio.')
        response.encoding = 'utf-8'
        return response

    def close(self):
        self.session.close()


def search_libreroenandanzas_sync(query, max_results=15, ganancia_envio=200, on_result=None):
    books, client, lock = [], None, None
    try:
        if not str(query).strip():
            raise ValueError('Escribe un título, autor o tema.')
        lock = acquire_checkpoint_lock(BACKEND_DIR / 'data' / 'andanzas_reader')
        client = CatalogClient()
        html = client.get(HOME + '/search', params={'q': query, 'type': 'product'}).text
        urls = listing_urls(html, max(1, min(int(max_results), 15)))
        for url in pending_book_urls(urls):
            print(f'[FICHA] Librero en Andanzas: {url}', flush=True)
            data = client.get(url + '.js').json()
            detail = client.get(url).text
            book = parse_product(data, detail, url, ganancia_envio)
            if not book:
                skip_book_url(url, 'No es un libro físico disponible con precio verificado.')
                continue
            if on_result:
                on_result(book)
            books.append(book)
        return {'results': books}
    except Exception as error:
        return {'results': books, 'error': f'No se pudo consultar Librero en Andanzas: {error}'}
    finally:
        if client:
            client.close()
        if lock:
            lock.close()


async def search_libreroenandanzas(query, **kwargs):
    async with _semaphore:
        return await asyncio.to_thread(search_libreroenandanzas_sync, query, **kwargs)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace', line_buffering=True)
    parser = argparse.ArgumentParser(description='Librero en Andanzas: libros físicos disponibles, MXN.')
    parser.add_argument('queries', nargs='*')
    parser.add_argument('--limit', type=int, default=20)
    parser.add_argument('--max-results', type=int, default=15)
    parser.add_argument('--ganancia-envio', type=float, default=200)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if not args.dry_run and not catalog_writer.enabled:
        raise SystemExit('Firestore no está disponible.')
    progress = ScanCheckpoint((args.queries or DEFAULT_QUERIES)[:max(1, args.limit)])
    failed = False
    for index, query in progress.pending():
        saved = 0
        def save_book(book):
            nonlocal saved
            if not args.dry_run:
                count = persist_catalog_books([book], query)
                progress.record_book(index, book, count)
                saved += count
                print(f"[OK] Publicado: {book['title']} | MXN {book['price']:.2f}", flush=True)
        print(f'[{index}/{len(progress.queries)}] Librero en Andanzas: {query}', flush=True)
        result = asyncio.run(search_libreroenandanzas(query, max_results=args.max_results, ganancia_envio=args.ganancia_envio, on_result=save_book))
        error = result.get('error')
        progress.finish(index, error=error, saved=saved)
        print(f"[RESUMEN] Libros físicos disponibles: {len(result['results'])}", flush=True)
        if error:
            print(error, flush=True)
            failed = True
            break
    if failed:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
