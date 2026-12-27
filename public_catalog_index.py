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

from catalog_cache import get_catalog_cache, sync_lock, CatalogSyncBusy, full_import_due, delta_due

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
        full_due = full_import_due(cache)
        if cache.state('ready') != '1' or full_due:
            cache.bootstrap(client, collection, refresh=full_due)
        elif delta_due(cache):
            cache.sync_changes(client, collection)
        if not cache.publication_status()['pending']:
            publish_public_index(client, cache)
    except CatalogSyncBusy:
        return
    except Exception:
        cache.set_state('retry_after', time.time() + 3600)
        raise


def publish_pending(client, cache=None):
    """Drain confirmed writes independently of the full/delta import cooldown."""
    cache = cache or get_catalog_cache()
    if not cache.publication_status()['pending'] or float(cache.state('index_retry_at', '0')) > time.time():
        return
    # Coalesce scraper writes across processes. Manual edits bypass the bulk window.
    delay = max(10, int(os.getenv('CATALOG_PUBLISH_SECONDS', '180')))
    urgent = int(cache.state('manual_index_requested', '0')) > cache.publication_status()['completed']
    if not urgent and time.time() - float(cache.state('public_index_at', '0')) < delay:
        return
    try:
        publish_public_index(client, cache, force=True, wait_for_lock=False)
    except CatalogSyncBusy:
        return
    except Exception:
        cache.set_state('index_retry_at', time.time() + 120)
        raise


def publish_public_index(client, cache=None, force=False, *, wait_for_lock=True):
    cache = cache or get_catalog_cache()
    if cache.state('ready') != '1':
        return 0
    deadline = time.monotonic() + 25
    while True:
        try:
            lock = sync_lock(str(cache.path) + '.public-index')
            break
        except CatalogSyncBusy:
            if not wait_for_lock:
                raise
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
            local.execute('BEGIN')
            # An insertion racing this snapshot must remain pending for the next pass.
            version = cache._state(local, 'public_index_requested', '0')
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
        garbage = json.loads(cache.state('public_index_gc', '[]'))
        active = set(manifest['buckets'])
        if cache.state('public_index_revision') != revision:
            previous = json.loads(cache.state('public_index_buckets', '[]'))
            previous_ids = cache.state('public_index_ids_bucket', '')
            for identifier, group in buckets:
                if identifier not in previous:
                    collection.document(identifier).set({'entries': group}, retry=None, timeout=20)
                    writes += 1
            collection.document('manifest').set({**manifest, 'revision': revision}, retry=None, timeout=20)
            writes += 1
            # Retain old immutable blocks for cached readers, then collect them.
            current = set(manifest['buckets'])
            garbage.extend({'id': identifier, 'after': time.time() + 86400}
                           for identifier in previous if identifier not in current)
            if previous_ids and previous_ids not in active:
                garbage.append({'id': previous_ids, 'after': time.time() + 86400})
        # A reused immutable bucket gets a fresh retention period on its next retirement.
        retired = {}
        for item in garbage:
            if item['id'] not in active:
                retired[item['id']] = max(retired.get(item['id'], 0), item['after'])
        garbage = [{'id': key, 'after': after} for key, after in retired.items()]
        with cache.connect() as local:
            for key, value in {
                'public_index_gc': json.dumps(garbage),
                'public_index_buckets': json.dumps(manifest['buckets']),
                'public_index_ids_bucket': '',
                'public_index_revision': revision,
                'public_index_completed': version,
                'public_index_at': time.time(),
                'index_retry_at': 0,
            }.items():
                cache._set_state(local, key, value)
            local.commit()
        # Only maintenance does cleanup. Thousands of sequential deletes used to
        # monopolize the publication lock and could fail an already published book.
        if time.time() - float(cache.state('index_gc_at', '0')) >= 600:
            # Old buckets can approach 700 KB before index entries. Bound both
            # transaction size and deletes per maintenance window, even on error.
            expired = [item['id'] for item in garbage if item['after'] < time.time()][:20]
            if expired:
                cache.set_state('index_gc_at', time.time())
                try:
                    for offset in range(0, len(expired), 4):
                        chunk = set(expired[offset:offset+4])
                        batch = client.batch()
                        for identifier in chunk:
                            batch.delete(collection.document(identifier))
                        batch.commit(retry=None, timeout=10)
                        garbage = [item for item in garbage if item['id'] not in chunk]
                        cache.set_state('public_index_gc', json.dumps(garbage))
                except Exception:
                    logger.exception('Limpieza del índice pendiente; la publicación ya se confirmó.')
        logger.info('Public catalog index: %d books, %d metadata writes.', len(entries), writes)
        return writes
    finally:
        lock.close()


if __name__ == '__main__':
    from firestore_catalog import catalog_writer
    cache = get_catalog_cache()
    cache.bootstrap(catalog_writer.db, os.getenv('FIREBASE_CATALOG_COLLECTION', 'books'))
    print(f'Escrituras del índice público: {publish_public_index(catalog_writer.db, cache, force=True)}')
