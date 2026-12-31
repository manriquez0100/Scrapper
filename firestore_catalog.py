"""Persist scraper results in the Firestore catalog without blocking customer replies."""

from __future__ import annotations

from catalog_formats import digital_reason, nonbook_reason

import hashlib
import logging
import os
import re
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional
from product_images import image_urls
from catalog_cache import CatalogSyncBusy, get_catalog_cache
from catalog_pricing import pricing_fields
from buscalibre_prices import offer_fields, register_offer, OFFER_FIELDS
from catalog_campaigns import register_retail_offer, RETAIL_FIELDS, empty_retail_fields

# Nombres de meses en español para formatear la fecha de llegada

logger = logging.getLogger(__name__)
LOG_FILE = Path(__file__).with_name("firebase_catalog.log")


def _configure_catalog_logger() -> None:
    """Write an audit trail that remains available for background Uvicorn runs."""
    if any(
        isinstance(handler, logging.FileHandler)
        and Path(handler.baseFilename) == LOG_FILE
        for handler in logger.handlers
    ):
        return
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    handler.setFormatter(logging.Formatter(
        "%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


_configure_catalog_logger()


def _clean_text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return " ".join(str(value).split()).strip() or default


def _money_value(value: Any) -> float:
    """Turn scraper price strings such as '$ 1,299' into a Firestore number."""
    if isinstance(value, (int, float)):
        return float(value)
    digits = re.sub(r"[^0-9.]", "", _clean_text(value))
    try:
        return float(digits) if digits else 0.0
    except ValueError:
        return 0.0


def _pages_value(value: Any) -> int:
    match = re.search(r"\d+", _clean_text(value))
    return int(match.group()) if match else 0


def _positive_int(value: Any, default: int = 0) -> int:
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return default


def _format_price(value: float) -> str:
    return f"$ {value:,.0f}" if value > 0 else "No disponible"


def _cover_tone(title: str) -> str:
    tones = ("midnight", "terracotta", "ochre", "jungle", "clay", "ocean")
    return tones[int(hashlib.sha256(title.encode("utf-8")).hexdigest(), 16) % len(tones)]


def _transformar_llegada(raw: str) -> str:
    """Persist a reusable lead time, never an absolute date that goes stale."""
    from delivery_normalization import normalize_delivery
    converted=normalize_delivery(raw)
    if converted != raw:return converted
    if raw and ('rápido' in raw.lower() or 'envío rápido' in raw.lower()):
        return '7 días'
    return raw or '15 a 20 días háb.'


def prepare_catalog_book_document(book: Dict[str, Any], search_query: str) -> Dict[str, Any]:
    """Normalize a BuscaLibre/MercadoLibre result into the shared catalog schema."""
    title = _clean_text(book.get("title") or book.get("nombre"), "Libro sin título")
    raw_price = book.get("price") or book.get("precio_con_envio")
    price_value = _money_value(raw_price)
    price_text = _clean_text(book.get("priceText") or raw_price)
    price_original = _clean_text(book.get("price_original") or book.get("precio_original"))
    images = image_urls([book.get('image_url') or book.get('imageUrl') or book.get('url_imagen') or book.get('url_imagen_hq'),
                         book.get('image_urls'), book.get('imageUrls'), book.get('urls_imagenes')])
    document = {
        "id": catalog_document_id(book),
        "title": title,
        "author": _clean_text(book.get("author") or book.get("autor"), "No disponible"),
        # Firestore preserves Python numeric values as number fields.  The
        # storefront can therefore read them directly, instead of receiving
        # stringValue wrappers for values such as "$ 1,299".
        "price": price_value,
        "priceText": price_text if price_value > 0 else "No disponible",
        "priceOriginal": price_original or "No disponible",
        "priceOriginalValue": _money_value(price_original),
        "currency": _clean_text(book.get("currency"), "MXN"),
        "availability": bool(book.get("availability", True)),
        "url": _clean_text(book.get("url") or book.get("url_libro")),
        "imageUrl": images[0] if images else '', 'imageUrls': images,
        "editorial": _clean_text(book.get("editorial"), "No disponible"),
        "pages": _pages_value(book.get("pages") or book.get("num_paginas")),
        "description": _clean_text(book.get("description") or book.get("descripcion"), "Descripción no disponible."),
        "category": _clean_text(book.get("category"), "Catálogo"),
        "format": _clean_text(book.get("format") or book.get("formato"), "No disponible"),
        "isbn": _clean_text(book.get("isbn")),
        **({"language":_clean_text(book["language"])} if book.get("language") else {}),
        "edition": _clean_text(book.get("edition") or book.get("edicion")),
        "publicationYear": _clean_text(book.get("publicationYear") or book.get("year") or book.get("anio")),
        "actualPhotoUrl": images[0] if images and book.get("actual_photo") is True and images[0] == book.get("image_url", "").strip() else "",
        "stock": _positive_int(book.get("stock"), 1),
        "badge": _clean_text(book.get("badge")),
        "pricingStrategy": _clean_text(book.get("pricing_strategy")),
        "isPsychologicalPrice": bool(book.get("is_psychological_price", False)),
        "smartPriceMargin": _money_value(book.get("smart_price_margin")),
        "delivery": _transformar_llegada(_clean_text(book.get("delivery_estimate") or book.get("tiempo_entrega"))),
        "deliveryDates": list(book.get("delivery_dates") or []),
        "condition": _clean_text(book.get("condition"), "No disponible"),
        "sellerName": _clean_text(book.get("seller_name") or book.get("sellerName"), "No disponible"),
        "sellerReputation": _clean_text(book.get("seller_reputation") or book.get("sellerReputation"), "No disponible"),
        "sellerRating": book.get("seller_rating"),
        "sellerSales": _clean_text(book.get("seller_sales") or book.get("sellerSales"), "No disponible"),
        "sellerUrl": _clean_text(book.get("seller_url") or book.get("sellerUrl")),
        "sellerLocation": _clean_text(book.get("seller_location"), "No disponible"),
        "originCountry": _clean_text(book.get("origin_country"), "No disponible"),
        "sourcePrice": _money_value(book.get("source_price")),
        "sourceCurrency": _clean_text(book.get("source_currency")),
        "exchangeRate": _money_value(book.get("exchange_rate")),
        "exchangeRateDate": _clean_text(book.get("exchange_rate_date")),
        "exchangeRateSource": _clean_text(book.get("exchange_rate_source")),
        "priceIncludesShipping": book.get("price_includes_shipping"),
        **({"shippingDestination": "MX" if book.get("confirmed_mx_delivery") is True
           and book.get("supplier_availability") is True else None}
           if book.get("source") in ("mercadolibre","buscalibre") and "confirmed_mx_delivery" in book else {}),
        **({"supplierAvailability": bool(book["supplier_availability"])} if "supplier_availability" in book else {}),
        "shippingNotes": _clean_text(book.get("shipping_notes")),
        "shippingPriceUSD": book.get("shipping_price_usd"),
        **({'shippingCostMXN': _money_value(book['shipping_cost_mxn'])} if book.get('shipping_cost_mxn') is not None else {}),
        "sourceTotalUSD": book.get("source_total_usd"),
        "totalCostMXN": book.get("total_cost_mxn"),
        "markupMXN": book.get("markup_mxn"),
        "source": _clean_text(book.get("source"), "buscalibre"),
        "searchTerms": [_clean_text(search_query)],
        "qualityScore": _positive_int(book.get("qualityScore")),
        "coverTone": _cover_tone(title),
        "updatedAt": datetime.now(timezone.utc),
    }
    if book.get('pricingRuleVersion'):
        document['pricingRuleVersion'] = book['pricingRuleVersion']
        document['priceBeforeMarketing'] = book.get('priceBeforeMarketing')
    document.update(pricing_fields(document))
    document.update(offer_fields(book, document["price"]))
    if book.get('price_manually_set'):
        document['priceManuallySet'] = True
    return document


catalog_writer = None


# Initialize credentials without spending a document read on every worker import.
try:
    from firebase_uploader import FirebaseUploader
    catalog_writer = FirebaseUploader()
except ImportError:
    # FirebaseUploader no disponible - catalog_writer se mantendrá en None
    catalog_writer = type('MockCatalogWriter', (), {'enabled': False})()
except Exception:
    catalog_writer = type('MockCatalogWriter', (), {'enabled': False, 'db': None})()


class ManualBookConflict(ValueError):
    """A different manual listing already owns this edition."""


def catalog_document_id(book: Dict[str, Any]) -> str:
    """Keep BuscaLibre product editions separate while preserving legacy IDs elsewhere."""
    title = _clean_text(book.get("title") or book.get("nombre"), "Libro sin título")
    if book.get('source') == 'manual':
        from catalog_formats import normalize
        # Both raw input and the normalized document pass through this function.
        isbn = re.sub(r'[\s-]', '', str(book.get('isbn') or '')).upper()
        identity = [isbn] if isbn else [
            title, book.get('author') or 'No disponible', book.get('editorial') or 'No disponible',
            book.get('publicationYear') or book.get('year'), book.get('edition'), book.get('format')]
        identity.extend([book.get('condition'), book.get('sellerName') or book.get('seller_name') or 'No disponible'])
        key = json.dumps([normalize(value) for value in identity], ensure_ascii=False)
        return hashlib.sha256(('manual:' + key).encode()).hexdigest()[:24]
    if book.get("source") == "buscalibre":
        url = str(book.get("url") or book.get("url_libro") or "")
        match = re.search(r"/p/(\d+)(?:[/?#]|$)", url)
        if match:
            return hashlib.sha256(f"buscalibre:{match.group(1)}".encode()).hexdigest()[:24]
    if book.get("source") == "barnesandnoble":
        isbn = str(book.get("isbn") or "").strip()
        if re.fullmatch(r"97[89]\d{10}", isbn):
            return hashlib.sha256(f"barnesandnoble:{isbn}".encode()).hexdigest()[:24]
    # Create hash from title only (not source) for price comparison
    return hashlib.sha256(title.encode("utf-8")).hexdigest()[:24]


def _book_id_from_book(book: Dict[str, Any]) -> str:
    """Internal function for persist_catalog_books upsert logic."""
    return catalog_document_id(book)


def listing_id_for_title(existing, incoming):
    """Keep legacy shared links stable when Gandhi and another provider have the same title."""
    root_id = catalog_document_id(incoming)
    if not existing or 'gandhi' not in (existing.get('source'), incoming.get('source')):
        return root_id
    if existing.get('source') == incoming.get('source'):
        if existing.get('url') == incoming.get('url') or (
            existing.get('isbn') and existing.get('isbn') == incoming.get('isbn')
        ):
            return root_id
    identity = (incoming.get('url') or incoming.get('isbn') or root_id).split('#')[0].split('?')[0].rstrip('/')
    return hashlib.sha256(f"listing:{incoming['source']}:{identity}".encode()).hexdigest()[:24]


_recent_saves_lock = threading.RLock()


def _stable(document):
    return {key: value for key, value in document.items()
            if key not in ('updatedAt', 'date', 'exchangeRateDate')}


def flush_public_index():
    """Best effort after a committed write. SQLite keeps the work until published."""
    if os.getenv('CATALOG_BATCH_WORKER') == '1':
        return  # durable SQLite version is drained by the parent API
    try:
        from public_catalog_index import publish_public_index
        publish_public_index(catalog_writer.db, force=True, wait_for_lock=False)
    except CatalogSyncBusy:
        logger.info('Fichas guardadas. Índice ocupado, actualización en cola.')
    except Exception:
        logger.exception('Fichas guardadas. El backend reintentará la publicación del índice.')


def persist_catalog_books(books: Iterable[Dict[str, Any]], search_query: str, *, saved_ids=None, queue_index=False, previous_manual=None) -> int:
    """Save all found books supporting price comparison.
    
    Same title from different sources/prices will be stored in the same 
    document, with prices appended to a list. This enables:
    - Price comparison: same title shows multiple price options
    - Single source updates: price list grows with each scrape
    - Different books: separate records as before
    """
    from firebase_admin import firestore
    
    if not catalog_writer.enabled or catalog_writer.db is None:
        raise RuntimeError("Firestore no está disponible. Revisa las credenciales del backend.")
    db = catalog_writer.db
    collection_name = os.getenv("FIREBASE_CATALOG_COLLECTION", "books")
    saved_count = written_count = unchanged_count = cached_count = 0
    
    from google.api_core.exceptions import Conflict
    cache = get_catalog_cache()
    scope = f"{getattr(db, 'project', id(db))}/{collection_name}"

    @firestore.transactional
    def upsert(transaction, doc_ref, catalog_book, photo_reviewed):
        snapshot = doc_ref.get(transaction=transaction)
        existing = snapshot.to_dict() if snapshot.exists else {}
        resolved_id = listing_id_for_title(existing, catalog_book)
        if resolved_id != catalog_book['id']:
            doc_ref = db.collection(collection_name).document(resolved_id)
            catalog_book = {**catalog_book, 'id': resolved_id}
            snapshot = doc_ref.get(transaction=transaction)
            existing = snapshot.to_dict() if snapshot.exists else {}
        return persist_offer(existing, catalog_book, photo_reviewed,
                             lambda payload: transaction.set(doc_ref, payload, merge=True))

    def persist_offer(existing, catalog_book, photo_reviewed, save):
        if previous_manual is not None:
            if (not existing or existing.get('manualPriceOverride') or catalog_book.get('source')!='manual'
                    or catalog_document_id(previous_manual)!=catalog_book['id']):
                raise ManualBookConflict('Ficha modificada o no disponible')
            previous = prepare_catalog_book_document(previous_manual, search_query)
            if all(existing.get(k)==v for k,v in _stable(catalog_book).items() if k!='searchTerms'):
                return existing, False
            if any(existing.get(k)!=v for k,v in _stable(previous).items() if k!='searchTerms'):
                raise ManualBookConflict('Se modificó la ficha desde la última comprobación')
        elif existing and catalog_book.get('source') == 'manual':
            # Repeating a request after a network/index error must never replace
            # a previously created card, its inventory or an edited price.
            if any(existing.get(k) != v for k, v in _stable(catalog_book).items() if k != 'searchTerms'):
                raise ManualBookConflict('Ya existe una ficha de esta edición. Revisa el catálogo o usa Editar precios.')
            return existing, False
        prices = list(existing.get("priceHistory") or [])
        previous_offer = next((p for p in prices if p.get('url') == catalog_book['url'] and p.get('source') == catalog_book['source']), {})
        if not previous_offer and existing.get('url') == catalog_book['url'] and existing.get('source') == catalog_book['source']:
            previous_offer = existing
        catalog_book = register_offer(catalog_book, previous_offer)
        catalog_book = register_retail_offer(catalog_book, previous_offer)
        same_offer = existing.get('url') == catalog_book['url'] and existing.get('source') == catalog_book['source']
        if previous_manual is None and (previous_offer.get('priceManuallySet') or (same_offer and existing.get('priceManuallySet'))):
            manual_price = _money_value(previous_offer.get('price') if previous_offer.get('priceManuallySet') else existing.get('price'))
            if manual_price > 0:
                cost = _money_value(catalog_book.get('totalCostMXN'))
                catalog_book.update(price=manual_price, priceText=_format_price(manual_price),
                                    priceBeforeMarketing=manual_price, priceManuallySet=True)
                if cost > 0:
                    catalog_book['markupMXN'] = round(manual_price - cost, 2)
        if same_offer:
            for field in ('edition', 'publicationYear', 'isbn'):
                if not catalog_book.get(field) and existing.get(field):
                    catalog_book[field] = existing[field]
            if not photo_reviewed and existing.get('actualPhotoUrl') in catalog_book['imageUrls']:
                catalog_book['actualPhotoUrl'] = existing['actualPhotoUrl']
        images = (catalog_book['imageUrls'] if previous_manual is not None else
                  image_urls([catalog_book['imageUrls'], previous_offer.get('imageUrls', []), previous_offer.get('imageUrl')]))
        catalog_book = {**catalog_book, 'imageUrls': images, 'imageUrl': images[0] if images else ''}
        entry = {
            **{key: catalog_book[key] for key in OFFER_FIELDS},
            **{key:catalog_book[key] for key in RETAIL_FIELDS if key in catalog_book},
            **{key: catalog_book[key] for key in ("edition", "publicationYear", "actualPhotoUrl") if catalog_book.get(key) and catalog_book[key] != "No disponible"},
            "format": catalog_book["format"],
            "price": catalog_book["price"],
            "priceText": catalog_book["priceText"],
            "priceManuallySet": bool(catalog_book.get("priceManuallySet", False)),
            "source": catalog_book["source"],
            "url": catalog_book["url"],
            "date": datetime.now(timezone.utc).isoformat(),
            'imageUrl': catalog_book['imageUrl'], 'imageUrls': images,
            **({'shippingCostMXN': catalog_book['shippingCostMXN']} if 'shippingCostMXN' in catalog_book else {}),
            **{key: catalog_book[key] for key in (
                "sellerName", "sellerReputation", "sellerRating", "sellerUrl", "sellerLocation",
                "originCountry", "sourcePrice", "sourceCurrency", "exchangeRate",
                "exchangeRateDate", "exchangeRateSource", "priceIncludesShipping",
                "shippingNotes", "delivery",
                "shippingPriceUSD",
                "sourceTotalUSD", "totalCostMXN", "markupMXN",
            )},
        }
        previous_terms = existing.get("searchTerms") or []
        if isinstance(previous_terms, str):
            previous_terms = [previous_terms]
        terms = list(dict.fromkeys([*previous_terms, search_query]))
        offer_changed = _stable(previous_offer) != _stable(entry)
        if not offer_changed:
            entry = previous_offer
        prices = [p for p in prices if not (p.get('url') == entry['url'] and p.get('source') == entry['source'])]
        prices.append(entry)
        # An unchanged secondary offer must not flip the public card back and
        # forth between suppliers and cause a write on every repeated scan.
        same_root = existing.get('url') == catalog_book['url'] and existing.get('source') == catalog_book['source']
        comparison = _stable(catalog_book)
        if existing.get('manualPriceOverride'):
            comparison['price'] = existing['price']
            for key in RETAIL_FIELDS:
                if key in existing: comparison[key] = existing[key]
                else: comparison.pop(key, None)
        root_changed = same_root and any(existing.get(k) != v for k, v in comparison.items() if k != 'searchTerms')
        changed = not existing or offer_changed or root_changed or terms != previous_terms
        if not changed:
            return existing, False
        payload = {**(catalog_book if offer_changed or same_root else existing),
                   'updatedAt': catalog_book['updatedAt'], 'priceHistory': prices, 'searchTerms': terms}
        if existing.get('manualPriceOverride'):
            payload['price'] = existing['price']
            payload['manualPriceOverride'] = True
            for key in RETAIL_FIELDS:
                if key in existing: payload[key] = existing[key]
                else: payload.pop(key, None)
        # Clear stale campaign fields only when the public root actually switches.
        # Keep those merge sentinels out of offer history/comparison: otherwise
        # rescanning an unchanged secondary offer would flip the card and write.
        if not payload.get('retailOfferExpiresAt') and any(existing.get(k) for k in RETAIL_FIELDS) and (existing.get('source'),existing.get('url')) != (payload.get('source'),payload.get('url')):
            payload.update(empty_retail_fields())
        save(payload)
        return {**existing, **payload}, True

    # Repeated callback/batch results for one offer are a single transaction.
    unique_books = {}
    for book in books:
        reason = digital_reason(book)
        if reason:
            logger.info('Digital edition excluded: %s (%s)', book.get('title') or book.get('nombre'), reason)
            continue
        reason = nonbook_reason(book)
        if reason:
            logger.info('Nonbook product excluded: %s (%s)', book.get('title') or book.get('nombre'), reason)
            continue
        unique_books[(_book_id_from_book(book), book.get('source', 'buscalibre'), book.get('url', ''))] = book
    for book in unique_books.values():
        # Normalize to our catalog schema
        catalog_book = prepare_catalog_book_document(book, search_query)
        book_id = _book_id_from_book(catalog_book)
        catalog_book["id"] = book_id
        
        fingerprint = json.dumps(_stable(catalog_book), sort_keys=True, default=str)
        photo_reviewed = 'actual_photo' in book
        fingerprint = hashlib.sha256(f'{photo_reviewed}:{fingerprint}'.encode()).hexdigest()
        with _recent_saves_lock:
            confirmed, missing = cache.scraper_lookup(scope, book_id, fingerprint)
            manual = catalog_book['source'] == 'manual'
            if confirmed and not manual:
                if saved_ids is not None: saved_ids.append(confirmed)
                cached_count += 1
                saved_count += 1
                continue
            doc_ref = db.collection(collection_name).document(book_id)
            try:
                if missing and not manual:
                    # Firestore create enforces exists=false atomically. An external
                    # insertion or a racing scraper must use the normal merge path.
                    try:
                        document, written = persist_offer({}, catalog_book, photo_reviewed,
                                                          lambda payload: doc_ref.create(payload, retry=None, timeout=20))
                    except Conflict:
                        document, written = upsert(db.transaction(), doc_ref, catalog_book, photo_reviewed)
                else:
                    document, written = upsert(db.transaction(), doc_ref, catalog_book, photo_reviewed)
            except Exception as exc:
                from quota_recovery import exhausted
                if exhausted(exc):
                    from scraper_checkpoint import mark_firestore_pause
                    mark_firestore_pause()
                raise
            resolved_id = document.get('id') or book_id
            cache.record(resolved_id, document, receipt=None if manual else (scope, book_id, fingerprint))
            if saved_ids is not None: saved_ids.append(resolved_id)
            written_count += int(written)
            unchanged_count += int(not written)
        saved_count += 1
    
    logger.info("Catalog processed=%d; writes=%d; unchanged=%d; recent_cache_hits=%d (search: '%s').",
                saved_count, written_count, unchanged_count, cached_count, search_query)
    if saved_count and not queue_index and cache.publication_status()['pending']:
        from scraper_checkpoint import defer_public_index
        if not defer_public_index():
            flush_public_index()
    # Return confirmed/processed books, including unchanged ones, so durable
    # scraper checkpoints never retry a valid no-op as a persistence failure.
    return saved_count
