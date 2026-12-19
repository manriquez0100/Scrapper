"""Publish a compact public search directory so the static shop needs no API.

Bibliographic metadata and public prices support global search and sorting.
Full book details/photos come from the 20 selected documents. Bucket versions are immutable: publishing
the manifest last makes each index generation consistent for readers.
"""
import hashlib
import json
import logging
import math
import os
import re
import unicodedata
from urllib.parse import urlsplit
import time

from catalog_cache import get_catalog_cache, sync_lock, CatalogSyncBusy

logger = logging.getLogger(__name__)


def collection_metadata(document):
    """Public shelf hints. A specialist source alone never proves a first edition."""
    source = str(document.get('source') or document.get('fuente') or document.get('url') or '')
    if source.startswith(('http://', 'https://')):
        source = urlsplit(source).hostname or ''
    source = re.sub(r'[^a-z]', '', source.lower())
    source = next((key for key in ('abebooks', 'amazon', 'buscalibre', 'mercadolibre', 'tobeiradeoza', 'gandhi', 'porrua', 'libreroenandanzas', 'valhalla', 'patricksrarebooks', 'barnesandnoble')
                   if key in source), 'other')
    text = ' '.join(str(document.get(key) or '') for key in ('title', 'titulo', 'edition', 'edicion', 'format'))
    text = ''.join(c for c in unicodedata.normalize('NFD', text.lower()) if not unicodedata.combining(c))
    first = bool(re.search(r'\b(?:primera\s+edicion|first\s+edition|1[.ªaº°\s]*\s*edicion)\b', text))
    reprint = bool(re.search(r'\b(?:facsimil\w*|reprint\w*|reimpresion\w*|reproduccion\w*|not\s+(?:a\s+)?first\s+edition|no\s+(?:es\s+)?(?:una\s+)?primera\s+edicion|first\s+edition\s+library)\b', text))
    return {'source': source, 'firstEdition': first and not reprint}


def seller_key(document):
    """Stable identity for a named seller; unknown sellers are never invented."""
    name = str(document.get('sellerName') or document.get('seller_name') or '').strip()
    normalized = ''.join(c for c in unicodedata.normalize('NFKD', name.casefold())
                         if not unicodedata.combining(c))
    normalized = ' '.join(normalized.split())
    if normalized in ('', 'no disponible', 'por confirmar', 'sin datos', 'desconocido', 'n/a'):
        return ''
    return normalized


def available_title_key(title, document):
    """Only titles with explicitly confirmed stock; do not count quote-only placeholders."""
    if document.get('availability') is False or document.get('quoteOnly'):
        return ''
    stock = document.get('stock')
    if isinstance(stock, bool):
        return ''
    try:
        quantity = float(stock)
    except (ValueError, TypeError):
        return ''
    if not math.isfinite(quantity) or quantity <= 0:
        return ''
    text = unicodedata.normalize('NFKD', title.casefold())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return ' '.join(re.findall(r'\w+', text))


def public_price(document):
    """Match legacy numeric/string prices in the storefront; never publish costs."""
    for field in ('price', 'precio'):
        raw = document.get(field)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            value = float(re.sub(r'[^\d.]', '', str(raw)))
        except (ValueError, TypeError):
            continue
        if math.isfinite(value) and value > 0:
            return value
    return 0


def public_bibliography(document):
    """Only explicit, short bibliographic fields; never infer a language or condition."""
    aliases = {'author': ('author', 'autor'), 'publisher': ('editorial', 'publisher'),
               'edition': ('edition', 'edicion'), 'condition': ('condition', 'estado'),
               'language': ('language', 'idioma'), 'isbn': ('isbn',)}
    result = {}
    for key, names in aliases.items():
        value = next((str(document[name]).strip() for name in names
                      if document.get(name) and str(document[name]).strip()), '')
        if value and value.lower() not in ('no disponible', 'por confirmar', 'n/a'):
            result[key] = value[:160]
    if 'language' not in result:
        evidence = ' '.join(str(document.get(name) or '') for name in ('title', 'format', 'edition'))
        if re.search(r'\b(?:en espa[nñ]ol|edici[oó]n espa[nñ]ola|spanish edition)\b', evidence, re.I):
            result['language'] = 'Español'
        elif re.search(r'\b(?:en ingl[eé]s|english edition|in english)\b', evidence, re.I):
            result['language'] = 'Inglés'
    return result


def refresh_and_publish(client):
    """Writer-side maintenance; visitors never need to contact this Python app."""
    cache = get_catalog_cache()
    if float(cache.state('retry_after', '0')) > time.time():
        return
    try:
        collection = os.getenv('FIREBASE_CATALOG_COLLECTION', 'books')
        full_due = time.time() - float(cache.state('full_sync_at', '0')) >= max(3600, int(os.getenv('CATALOG_FULL_SYNC_SECONDS', '86400')))
        if cache.state('ready') != '1' or cache.state('generation') or full_due:
            cache.bootstrap(client, collection, refresh=full_due)
        elif time.time() - float(cache.state('delta_at', '0')) >= 300:
            cache.sync_changes(client, collection)
        publish_public_index(client, cache)
    except CatalogSyncBusy:
        return
    except Exception:
        cache.set_state('retry_after', time.time() + 3600)
        raise


def publish_public_index(client, cache=None, force=False):
    cache = cache or get_catalog_cache()
    if cache.state('ready') != '1':
        return 0
    deadline = time.monotonic() + 25
    while True:
        try:
            lock = sync_lock(str(cache.path) + '.public-index')
            break
        except CatalogSyncBusy:
            if not force:
                return 0
            if time.monotonic() >= deadline:
                raise RuntimeError('El índice sigue ocupado; la publicación queda pendiente de reanudar.')
            time.sleep(.2)
    try:
        # Background maintenance is throttled; scraper commits force publication
        # so an acknowledged book is searchable without waiting five minutes.
        if not force and time.time() - float(cache.state('public_index_at', '0')) < 300:
            return 0
        with cache.connect() as local:
            rows = local.execute('SELECT id,title,search,category,document FROM books ORDER BY id').fetchall()
        entries = {}
        sellers = set()
        available_titles = set()
        for row in rows:
            document = json.loads(row[4])
            available = available_title_key(row[1], document)
            if available:
                available_titles.add(available)
            seller = seller_key(document)
            if seller:
                sellers.add(seller)
            entries[row[0]] = {'title': row[1], 'text': row[2], 'category': row[3],
                              'price': public_price(document), **collection_metadata(document),
                              **public_bibliography(document),
                              **{k:document[k] for k in ('retailRegularPrice','retailOfferPrice','retailOfferStartedAt','retailOfferExpiresAt') if k in document}}
        groups = {}
        for identifier, entry in entries.items():
            prefix = hashlib.sha256(identifier.encode()).hexdigest()[0]
            groups.setdefault(prefix, {})[identifier] = entry
        # Split large buckets well below Firestore's 1 MiB document limit.
        pending = list(groups.items())
        buckets = []
        while pending:
            prefix, group = pending.pop()
            content = json.dumps(group, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
            if len(content.encode('utf-8')) > 700_000:
                children = {}
                for identifier, entry in group.items():
                    key = hashlib.sha256(identifier.encode()).hexdigest()[:len(prefix) + 1]
                    children.setdefault(key, {})[identifier] = entry
                if len(prefix) >= 64:
                    raise RuntimeError('Una entrada del índice supera el tamaño permitido.')
                pending.extend(children.items())
            else:
                revision = hashlib.sha256(content.encode()).hexdigest()[:24]
                buckets.append((f'{prefix}_{revision}', group))
        buckets.sort(key=lambda item: item[0])
        manifest = {'schemaVersion': 1, 'total': len(entries), 'sellerCount': len(sellers), 'availableTitleCount': len(available_titles), 'buckets': [b[0] for b in buckets],
                    'categories': sorted({row[3] for row in rows})}
        revision = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        collection = client.collection(os.getenv('FIREBASE_PUBLIC_INDEX_COLLECTION', 'catalog_public_index'))
        writes = 0
        if cache.state('public_index_revision') != revision:
            previous = json.loads(cache.state('public_index_buckets', '[]'))
            for identifier, group in buckets:
                if identifier not in previous:
                    collection.document(identifier).set({'entries': group}, retry=None, timeout=20)
                    writes += 1
            collection.document('manifest').set({**manifest, 'revision': revision}, retry=None, timeout=20)
            writes += 1
            # Retain old immutable buckets for cached readers, then collect them.
            garbage = json.loads(cache.state('public_index_gc', '[]'))
            current = set(manifest['buckets'])
            garbage.extend({'id': identifier, 'after': time.time() + 86400}
                           for identifier in previous if identifier not in current)
            cache.set_state('public_index_gc', json.dumps(garbage))
            cache.set_state('public_index_buckets', json.dumps(manifest['buckets']))
            cache.set_state('public_index_revision', revision)
        garbage = json.loads(cache.state('public_index_gc', '[]'))
        remaining = []
        for item in garbage:
            if item['after'] < time.time() and item['id'] not in manifest['buckets']:
                collection.document(item['id']).delete(retry=None, timeout=20)
            else:
                remaining.append(item)
        cache.set_state('public_index_gc', json.dumps(remaining))
        cache.set_state('public_index_at', time.time())
        logger.info('Public catalog index: %d books, %d metadata writes.', len(entries), writes)
        return writes
    finally:
        lock.close()


if __name__ == '__main__':
    from firestore_catalog import catalog_writer
    cache = get_catalog_cache()
    cache.bootstrap(catalog_writer.db, os.getenv('FIREBASE_CATALOG_COLLECTION', 'books'))
    print(f'Escrituras del índice público: {publish_public_index(catalog_writer.db, cache, force=True)}')
