"""Verified supplier prices, kept separate from our markup and Christmas offers."""
import json
from datetime import datetime, timedelta, timezone
from bs4 import BeautifulSoup
from catalog_pricing import amount

OFFER_FIELDS = ('supplierListPrice', 'supplierOfferPrice', 'supplierOfferStartedAt', 'supplierOfferExpiresAt')


def extract_prices(html):
    soup = BeautifulSoup(html, 'html.parser')
    # The selected physical edition, not recommendations or other sellers.
    scope = soup.select_one('.opcionPrecio.selected') or soup.select_one('#detallePrecio')
    current = reference = 0.0
    if scope:
        def price(selectors):
            for node in scope.select(selectors):
                value = float(amount(node.get('content') or node.get_text(' ', strip=True)))
                if value > 0:
                    return value
            return 0.0
        current = price('.ped, .precio-final, .precio-actual, [itemprop="price"]')
        reference = price('.pvp, del, s, .precio-original, .price-original, .price--before')
    # Product JSON-LD supplies the current price when the UI has no discount.
    # Never use a percentage badge to invent a previous price.
    def nodes(value):
        if isinstance(value, list):
            for child in value:
                yield from nodes(child)
        elif isinstance(value, dict):
            yield value
            yield from nodes(value.get('@graph', []))
    if not current:
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(script.string or script.get_text())
            except (ValueError, TypeError):
                continue
            for product in nodes(data):
                if not set(product.get('@type', []) if isinstance(product.get('@type'), list) else [product.get('@type')]) & {'Product', 'Book'}:
                    continue
                offers = product.get('offers', [])
                offers = offers if isinstance(offers, list) else [offers]
                for offer in offers:
                    if isinstance(offer, dict) and offer.get('priceCurrency', 'MXN') == 'MXN':
                        current = float(amount(offer.get('price')))
                        if current:
                            break
                if current:
                    break
            if current:
                break
    if not current:
        node = (scope or soup).select_one('strong.precio, .box-precio-v2 strong, [itemprop="price"]')
        if node:
            current = float(amount(node.get('content') or node.get_text(' ', strip=True)))
    # No crossed reference (or reference <= current) means no supplier offer.
    return {'source_price': current, 'supplier_list_price': reference if reference > current > 0 else 0}


def offer_fields(book, sale_price):
    """Dates are assigned only inside persistence, when registration succeeds."""
    cost = float(amount(book.get('source_price')))
    reference = float(amount(book.get('supplier_list_price')))
    valid = str(book.get('source', 'buscalibre')).lower() == 'buscalibre' and reference > cost > 0
    return {'supplierListPrice': reference if valid else 0,
            'supplierOfferPrice': float(sale_price) if valid else 0,
            'supplierOfferStartedAt': '', 'supplierOfferExpiresAt': ''}


def register_offer(document, previous, now=None):
    """Same verified price pair retains its deadline, including after expiry."""
    now = now or datetime.now(timezone.utc)
    result = dict(document)
    if not result.get('supplierOfferPrice'):
        return result
    same = all(result.get(k) == previous.get(k) for k in
               ('source', 'url', 'sourcePrice', 'supplierListPrice', 'supplierOfferPrice'))
    if same and previous.get('supplierOfferStartedAt') and previous.get('supplierOfferExpiresAt'):
        for key in ('supplierOfferStartedAt', 'supplierOfferExpiresAt'):
            result[key] = previous[key]
    else:
        result['supplierOfferStartedAt'] = now.isoformat()
        from catalog_campaigns import campaign_config
        result['supplierOfferExpiresAt'] = (now + timedelta(days=campaign_config()['days'])).isoformat()
    return result
