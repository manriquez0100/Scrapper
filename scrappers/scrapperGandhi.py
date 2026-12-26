"""Gandhi public VTEX catalog: physical, in-stock books sold by Gandhi only."""
from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal, ROUND_HALF_UP
from datetime import date
from pathlib import Path
import re
import sys
import time
import unicodedata
from urllib.parse import quote, urlsplit, urlunsplit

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

HOME = 'https://www.gandhi.com.mx'
API = HOME + '/api/catalog_system/pub/products/search'
_semaphore = asyncio.Semaphore(1)


def normalize(value):
    value = unicodedata.normalize('NFD', str(value or '')).lower()
    return ''.join(c for c in value if not unicodedata.combining(c))


def values(value):
    return value if isinstance(value, list) else [value] if value is not None else []


def field(product, name):
    return ' / '.join(str(v) for v in values(product.get(name)) if v is not None)


def safe_url(url):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.hostname not in ('www.gandhi.com.mx', 'gandhi.com.mx') or not re.fullmatch(r'/[^/]+/p', parts.path):
        raise ValueError('El enlace no es una ficha pública de Gandhi.')
    return urlunsplit(('https', 'www.gandhi.com.mx', parts.path, '', ''))


def positive(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and number > 0 else None
    except Exception:
        return None


def physical_offer(product):
    if not isinstance(product, dict):
        raise ValueError('Ficha de Gandhi inválida.')
    # Specification group names such as "Físicos" also occur on ebooks: ignore them.
    labels = normalize(' '.join(field(product, key) for key in ('Etiqueta', 'categories')))
    if re.search(r'ebook|e-book|audiolibro|digital|impresion.bajo.demanda|preventa|sobre.pedido', labels):
        return None
    if not any(normalize(category).startswith('/libros/') for category in values(product.get('categories'))):
        return None
    publication = field(product, 'Fecha de publicación')
    if publication:
        try:
            if date.fromisoformat(publication[:10]) > date.today():
                return None
        except ValueError:
            pass
    offers = []
    for sku in product.get('items', []):
        kind = normalize(field(sku, 'Tipo'))
        if digital_reason({'format': kind, 'url': product.get('link'), 'title': product.get('productName')}):
            continue
        if values(sku.get('PrefijoTipo')) != ['FI'] or re.search(r'ebook|digital|audio|agenda|calendario|juego|regalo|demanda|preventa', kind):
            continue
        if not re.fullmatch(r'97[89]\d{10}', str(sku.get('ean', ''))):
            continue
        for seller in sku.get('sellers', []):
            offer = seller.get('commertialOffer') or {}
            price = positive(offer.get('Price'))
            if str(seller.get('sellerId')) == '1' and offer.get('IsAvailable') is True and positive(offer.get('AvailableQuantity')) and price:
                offers.append((price, sku, seller))
    return min(offers, key=lambda offer: offer[0]) if offers else None


def parse_product(product, ganancia_envio=200):
    chosen = physical_offer(product)
    if not chosen:
        return None
    cost, sku, seller = chosen
    margin = Decimal(str(ganancia_envio))
    if not margin.is_finite() or margin < 0:
        raise ValueError('El margen debe ser un importe positivo o cero.')
    url = safe_url(product.get('link') or HOME + '/' + str(product.get('linkText', '')) + '/p')
    title = str(sku.get('name') or product.get('productName') or '').strip()
    if not title:
        raise ValueError('La ficha no contiene un título.')
    images = image_urls([img.get('imageUrl') for img in sku.get('images', [])], HOME)
    html = BeautifulSoup(str(product.get('description') or field(product, 'Descripcion del producto')), 'html.parser')
    for node in html(['script', 'style']):
        node.decompose()
    description = html.get_text(' ', strip=True)[:1000]
    price = (cost + margin).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
    return {
        'title': title, 'author': field(product, 'Autor') or 'No disponible',
        'editorial': field(product, 'Editorial') or 'No disponible',
        'isbn': str(sku['ean']), 'pages': field(product, 'Número de páginas'),
        'format': field(sku, 'Tipo') or 'Libro físico', 'category': 'Libros',
        'description': description, 'image_url': images[0] if images else '', 'image_urls': images,
        'price': float(price), 'currency': 'MXN', 'source_price': float(cost), 'source_currency': 'MXN',
        'total_cost_mxn': float(cost), 'markup_mxn': float(margin), 'price_original': f'MXN {cost:.2f}',
        'source': 'gandhi', 'url': url, 'availability': True,
        # VTEX reports an inventory range, not the exact stock. Offer one confirmed copy.
        'stock': 1, 'seller_name': seller.get('sellerName') or 'Gandhi',
        'seller_url': HOME, 'seller_rating': None, 'seller_reputation': 'No disponible',
        'price_includes_shipping': False,
        'shipping_notes': 'Envío y precio total por confirmar con la librería antes de pagar.',
        'delivery_estimate': 'Fecha de llegada por confirmar', 'delivery_dates': [],
    }


class CatalogClient:
    last_request = 0
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'BuenaMemoriaCatalog/1.0', 'Accept': 'application/json'})

    def get(self, url, **kwargs):
        if not url.startswith(API + '/'):
            raise ValueError('Solo se consulta el catálogo público de Gandhi.')
        delay = max(0, 2 - (time.monotonic() - CatalogClient.last_request))
        if delay:
            time.sleep(delay)
        CatalogClient.last_request = time.monotonic()
        response = self.session.get(url, timeout=(10, 25), **kwargs)
        response.raise_for_status()
        if urlsplit(response.url).hostname != 'www.gandhi.com.mx':
            raise ValueError('Gandhi redirigió fuera del catálogo.')
        data = response.json()
        if not isinstance(data, list):
            raise ValueError('Gandhi no devolvió el listado esperado.')
        return data

    def close(self):
        self.session.close()


def search_gandhi_sync(query, max_results=15, ganancia_envio=200, on_result=None):
    books, client, lock = [], None, None
    try:
        if not str(query).strip():
            raise ValueError('Escribe un título, autor o tema.')
        limit = max(1, min(int(max_results), 15))
        lock = acquire_checkpoint_lock(BACKEND_DIR / 'data' / 'gandhi_reader')
        client = CatalogClient()
        candidates = {}
        # Bounded search: at most 150 candidates, never an unbounded catalog scan.
        for start in range(0, 150, 50):
            products = client.get(API + '/' + quote(str(query).strip(), safe=''), params={'_from': start, '_to': start + 49})
            for product in products:
                if physical_offer(product):
                    url = safe_url(product.get('link') or HOME + '/' + str(product.get('linkText', '')) + '/p')
                    candidates[url] = product
                    if len(candidates) >= limit:
                        break
            if len(candidates) >= limit or len(products) < 50:
                break
        for url in pending_book_urls(list(candidates)):
            print(f'[FICHA] Gandhi: {url}', flush=True)
            # A fresh VTEX search can already contain full SKU, vendor and stock data.
            # Keep the individual check for a single quote, incomplete records and resumes.
            listing = candidates.get(url)
            book = parse_product(listing, ganancia_envio) if listing and len(candidates) > 1 else None
            if (book and book['image_url'] and book['description'] and book['author'] != 'No disponible'
                    and book['editorial'] != 'No disponible' and book['url'] == url):
                if on_result:
                    on_result(book)
                books.append(book)
                continue
            detail = client.get(API + urlsplit(url).path)
            expected = str(listing['productId']) if listing else None
            product = next((p for p in detail if isinstance(p, dict) and safe_url(p.get('link') or HOME + '/' + str(p.get('linkText', '')) + '/p') == url and (not expected or str(p.get('productId')) == expected)), None)
            if product is None:
                raise ValueError('No se pudo verificar la ficha individual de Gandhi.')
            book = parse_product(product, ganancia_envio)
            if not book:
                skip_book_url(url, 'Ya no es un libro físico en existencia vendido por Gandhi.')
                continue
            if on_result:
                on_result(book)
            books.append(book)
        return {'results': books}
    except Exception as error:
        return {'results': books, 'error': f'No se pudo consultar Gandhi: {error}'}
    finally:
        if client:
            client.close()
        if lock:
            lock.close()


async def search_gandhi(query, **kwargs):
    async with _semaphore:
        return await asyncio.to_thread(search_gandhi_sync, query, **kwargs)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='backslashreplace', line_buffering=True)
    parser = argparse.ArgumentParser(description='Gandhi: solo libros físicos en existencia, precios MXN.')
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
        print(f'[{index}/{len(progress.queries)}] Gandhi: {query}', flush=True)
        result = asyncio.run(search_gandhi(query, max_results=args.max_results, ganancia_envio=args.ganancia_envio, on_result=save_book))
        error = result.get('error')
        progress.finish(index, error=error, saved=saved)
        print(f"[RESUMEN] Libros físicos en existencia: {len(result['results'])}", flush=True)
        if error:
            print(error, flush=True)
            failed = True
            break
    if failed:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
