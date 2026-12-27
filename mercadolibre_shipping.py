"""Delivery evidence from the current product buy box, never related listings."""
import re

from bs4 import BeautifulSoup

SHIPPING_ALLOWANCE_MXN = 100.0
_DELIVERY = re.compile(r'\b(?:env[ií]o|entrega|llega|recibir)\b', re.I)
_FREE = re.compile(r'\b(?:env[ií]o|entrega|llega)\b.{0,80}\bgratis\b|\bgratis\b.{0,40}\b(?:env[ií]o|entrega)\b', re.I)
_PICKUP = re.compile(r'^(?:retira|recoge|recogida|punto de entrega)\b', re.I)


def product_shipping(html: str | BeautifulSoup) -> tuple[str, bool]:
    """Return (delivery text, free home delivery), ignoring recommendations."""
    soup = html if isinstance(html,BeautifulSoup) else BeautifulSoup(html, 'html.parser')
    selectors = (
        '.xprod-lib-shipping-promises__promise',
        '.ui-pdp-shipping__container',
        '.ui-pdp-shipping',
        '[data-testid="shipping-info"]',
    )
    descriptions = []
    for selector in selectors:
        for element in soup.select(selector):
            text = ' '.join(element.get_text(' ', strip=True).split())
            if not text or _PICKUP.search(text) or not _DELIVERY.search(text):
                continue
            if text not in descriptions:
                descriptions.append(text)
        if descriptions:
            break
    delivery = descriptions[0][:180] if descriptions else ''
    # A first-purchase perk cannot be assumed on a seller's repeat orders.
    conditional = re.search(r'primera compra|si (?:compras|agregas|sumas)|con (?:meli\+|nivel)|en compras de',delivery,re.I)
    return delivery, bool(_FREE.search(delivery) and not conditional)


def shipping_allowance(is_free: bool) -> float:
    return 0.0 if is_free else SHIPPING_ALLOWANCE_MXN


def delivery_from_product(html: str, fallback: str) -> tuple[str, bool]:
    delivery, free_shipping = product_shipping(html)
    if delivery:
        return delivery, free_shipping
    # The generic parser sees recommendations as well as the purchased item.
    fallback = ' '.join(fallback.split())
    if len(fallback) > 180 or fallback.count('$') > 1 or re.search(r'\bgratis\b', fallback, re.I):
        return 'Fecha de entrega por confirmar', False
    return fallback or 'Fecha de entrega por confirmar', False
