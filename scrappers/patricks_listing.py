"""Identify available products in Patrick's public catalogue."""
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup


def available_products(html):
    soup = html if isinstance(html, BeautifulSoup) else BeautifulSoup(html, 'html.parser')
    products = []
    for card in soup.select('[data-hook="product-item-root"]'):
        link = card.select_one('[data-hook="product-item-container"]')
        if not link:
            continue
        url = link.get('href', '')
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.hostname != 'www.patricksrarebooks.com' or not parts.path.startswith('/product-page/'):
            continue
        text = card.get_text(' ', strip=True)
        if card.select_one('[data-hook="product-item-out-of-stock"]') or re.search(r'\b(?:sold|sale pending|out of stock)\b', text, re.I):
            continue
        products.append(url)
    return list(dict.fromkeys(products))
