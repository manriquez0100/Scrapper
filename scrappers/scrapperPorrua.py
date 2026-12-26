"""Porrúa: consulta GraphQL pública y verifica cada ficha antes de publicarla."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

import requests
from bs4 import BeautifulSoup
from catalog_formats import digital_reason
from default_queries import DEFAULT_QUERIES
from firestore_catalog import catalog_writer, persist_catalog_books
from product_images import image_urls
from scraper_checkpoint import ScanCheckpoint, pending_book_urls, skip_book_url

HOME = 'https://porrua.mx'
SHIPPING_MXN = Decimal('100')
_semaphore = asyncio.Semaphore(1)


def safe_url(url):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.hostname != 'porrua.mx' or not re.fullmatch(r'/[^/]+\.html', parts.path):
        raise ValueError('La ficha no pertenece a Porrúa.')
    return urlunsplit(('https', 'porrua.mx', parts.path, '', ''))


def query_document(term, limit):
    # JSON encoding also escapes quotes in user input for the GraphQL string.
    search = json.dumps(term.strip(), ensure_ascii=False)
    return ('query CategoryProducts { categoryProducts(category_id:"0" page_num:"1" '
            f'page_size:"{limit}" applied_filters:{{filters:{{}}}} search_term:{search} '
            'order_by:"position" order_direction:"ASC") { total_count items '
            '{ name url minPrice type isInStock isbn author } } }')


def listing_urls(data, limit=15):
    listing = (data.get('data') or {}).get('categoryProducts') if isinstance(data, dict) else None
    if not isinstance(listing, dict) or not isinstance(listing.get('items'), list):
        raise ValueError('Porrúa no devolvió el catálogo esperado.')
    urls = []
    for item in listing['items']:
        if item.get('type') != 'simple' or str(item.get('isInStock')).lower() != 'true':
            continue
        try:
            url = safe_url(item['url'])
        except (KeyError, ValueError):
            continue
        if not digital_reason({'title': item.get('name'), 'url': url}) and url not in urls:
            urls.append(url)
        if len(urls) >= limit:
            break
    return urls


def parse_product(html, url, margin=200, author=None, listing_title=None):
    soup = BeautifulSoup(html, 'html.parser')
    product = None
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(node.string or node.get_text())
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict) and data.get('@type') == 'Product':
            product = data
            break
    if not product:
        raise ValueError('La ficha de Porrúa no trae datos verificables.')
    offer = product.get('offers') or {}
    stock = soup.select_one('.stock.available')
    if (product.get('category') != 'Libros' or offer.get('priceCurrency') != 'MXN'
            or not str(offer.get('availability', '')).endswith('/InStock') or not stock):
        return None
    if safe_url(product.get('url', '')) != safe_url(url) or safe_url(offer.get('url', '')) != safe_url(url):
        raise ValueError('La oferta no corresponde a la ficha solicitada.')
    title = str(product.get('name') or '').strip()
    if title.endswith('...') and listing_title and str(listing_title).startswith(title[:-3]):
        title = str(listing_title).strip()
    if not title:
        raise ValueError('La ficha no contiene título.')
    if digital_reason({'title': title, 'url': url, 'format': product.get('category')}):
        return None
    source_price = Decimal(str(offer.get('price', 0)))
    profit = Decimal(str(margin))
    if not source_price.is_finite() or source_price <= 0 or not profit.is_finite() or profit < 0:
        raise ValueError('El precio o margen de Porrúa no es válido.')
    images = image_urls([product.get('image')], HOME)
    cost = source_price + SHIPPING_MXN
    return {'title': title, 'author': author or 'No disponible', 'editorial': (product.get('brand') or {}).get('name', 'No disponible'),
            'isbn': str(product.get('sku') or ''), 'category': 'Libros', 'format': 'Libro físico',
            'description': str(product.get('description') or '')[:2500],
            'source': 'porrua', 'url': safe_url(url), 'availability': True, 'stock': 1,
            'source_price': float(source_price), 'source_currency': 'MXN', 'price_original': f'MXN {source_price:.2f}',
            'shipping_cost_mxn': float(SHIPPING_MXN), 'total_cost_mxn': float(cost), 'markup_mxn': float(profit),
            'price': float(cost + profit), 'currency': 'MXN', 'price_includes_shipping': True,
            'shipping_notes': 'Incluye $100 MXN de envío.', 'delivery_estimate': 'Fecha de llegada por confirmar',
            'delivery_dates': [], 'image_url': images[0] if images else '', 'image_urls': images,
            'seller_name': 'Porrúa', 'seller_url': HOME, 'origin_country': 'México'}


def read_details(urls):
    """Overlap downloads with parsing and storage. Keep writes ordered on the caller."""
    from concurrent.futures import ThreadPoolExecutor
    from collections import deque
    from threading import Lock
    gate = Lock()
    last = time.monotonic()

    def download(url):
        nonlocal last
        with gate:
            time.sleep(max(0, 1 - (time.monotonic() - last)))
            last = time.monotonic()
        detail = requests.get(url, timeout=(10, 30))
        detail.raise_for_status()
        return detail.text

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = deque()
        for url in urls:
            pending.append((url, pool.submit(download, url)))
            if len(pending) == 2:
                first, future = pending.popleft()
                yield first, future.result()
        for url, future in pending:
            yield url, future.result()


def search_porrua_sync(query, max_results=15, ganancia_envio=200, on_result=None):
    books = []
    try:
        if not str(query).strip():
            raise ValueError('Escribe un título o autor.')
        maximum = max(1, min(int(max_results), 15))
        with requests.Session() as client:
            response = client.get(HOME + '/graphql', params={'operationName': 'CategoryProducts',
                'query': query_document(query, maximum)}, timeout=(10, 30))
            response.raise_for_status()
            listing = response.json()
            authors = {}
            titles = {}
            for item in (listing.get('data') or {}).get('categoryProducts', {}).get('items', []):
                try:
                    item_url = safe_url(item['url'])
                    authors[item_url] = str(item.get('author') or '').strip()
                    titles[item_url] = str(item.get('name') or '').strip()
                except (KeyError, ValueError):
                    continue
            for url, html in read_details(pending_book_urls(listing_urls(listing, maximum))):
                book = parse_product(html, url, ganancia_envio, authors.get(url), titles.get(url))
                if not book:
                    skip_book_url(url, 'No es un libro físico disponible con precio verificable.')
                    continue
                if on_result:
                    on_result(book)
                books.append(book)
        return {'results': books}
    except Exception as error:
        return {'results': books, 'error': f'No se pudo consultar Porrúa: {error}'}


async def search_porrua(query, **kwargs):
    async with _semaphore:
        return await asyncio.to_thread(search_porrua_sync, query, **kwargs)


def main():
    parser = argparse.ArgumentParser(description='Porrúa: libros físicos disponibles; incluye $100 de envío.')
    parser.add_argument('queries', nargs='*')
    parser.add_argument('--limit', type=int, default=20)
    parser.add_argument('--max-results', type=int, default=15)
    parser.add_argument('--ganancia-envio', type=float, default=200)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if not args.dry_run and not catalog_writer.enabled:
        raise SystemExit('Firestore no está disponible.')
    progress = ScanCheckpoint((args.queries or DEFAULT_QUERIES)[:max(1, args.limit)])
    for index, query in progress.pending():
        saved = 0
        def save(book):
            nonlocal saved
            if not args.dry_run:
                count = persist_catalog_books([book], query)
                progress.record_book(index, book, count)
                saved += count
                print(f"[OK] Publicado: {book['title']} | MXN {book['price']:.2f}", flush=True)
        print(f'[{index}/{len(progress.queries)}] Porrúa: {query}', flush=True)
        result = asyncio.run(search_porrua(query, max_results=args.max_results,
                                           ganancia_envio=args.ganancia_envio, on_result=save))
        progress.finish(index, error=result.get('error'), saved=saved)
        print(f"[RESUMEN] Libros físicos disponibles: {len(result['results'])}", flush=True)
        if result.get('error'):
            raise SystemExit(result['error'])


if __name__ == '__main__':
    main()
