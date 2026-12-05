"""Conservative digital-edition detection, independent of Firebase or browsers.

Only the offered format, explicit digital URLs and edition labels are evidence.
Descriptions/search terms can discuss ebooks while describing a printed book.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from urllib.parse import unquote, urlsplit


def normalize(value):
    if isinstance(value, (list, tuple)):
        value = ' '.join(map(str, value))
    return ' '.join(''.join(c for c in unicodedata.normalize('NFKD', str(value or ''))
                           if not unicodedata.combining(c)).lower().split())


_DIGITAL = re.compile(
    r'\b(?:e[\s-]?books?|kindle(?:\s+edition)?|audiobooks?|audiolibros?|'
    r'e[\s-]?pub|pdf|mobipocket|mobi|azw3?|libros?\s+(?:digital(?:es)?|electronicos?)|'
    r'(?:formato|edicion|version)\s+(?:digital|electronica)|digital\s+(?:edition|download)|'
    r'electronic\s+book)\b')
_PHYSICAL = re.compile(r'\b(?:tapa\s+(?:dura|blanda)|paperback|hardback|hardcover|'
                       r'rustica|cartone|encuadernado|libro\s+(?:fisico|impreso)|'
                       r'printed\s+book|softcover|leather\s+bound)\b')


def digital_reason(book):
    """Return a short reason only when this offer has explicit digital evidence."""
    if not isinstance(book, Mapping):
        return ''
    for key in ('isDigital', 'is_digital', 'isEbook', 'is_ebook', 'isKindle', 'is_kindle'):
        if normalize(book.get(key)) in ('true', '1', 'yes', 'si'):
            return 'digital flag: ' + key
    for key in ('url', 'url_libro', 'link', 'product_url', 'productUrl'):
        path = normalize(unquote(urlsplit(str(book.get(key) or '')).path))
        if re.search(r'(?:/ebooks?(?:/|$)|/kindle(?:/|-dbs/)|-ebook/(?:dp|product)/|'
                     r'/digital-downloads?/|/audiobooks?/|\.(?:epub|mobi|azw3?|pdf)$)', path):
            return 'digital product URL'
    formats = [normalize(book.get(key)) for key in (
        'format', 'formato', 'binding', 'bookFormat', 'book_format', 'edition_format',
        'selectedFormat', 'selected_format', 'product_type', 'productType', 'tipo_libro',
        'Tipo', 'formato_libro') if book.get(key)]
    for value in formats:
        if _DIGITAL.search(value) or value in ('digital', 'electronico', 'electronica', 'descargable'):
            return 'digital book format: ' + value[:100]
    if normalize(book.get('category') or book.get('categoria')) in (
        'ebook', 'ebooks', 'e-book', 'e-books', 'kindle', 'libros digitales', 'libros electronicos'):
        return 'digital book category'
    # A printed book about Kindle/ebooks is not itself an ebook.
    if any(_PHYSICAL.search(value) for value in formats):
        return ''
    title = normalize(book.get('title') or book.get('nombre') or book.get('titulo'))
    if (re.search(r'\b(?:edicion|version|formato|archivo)\s+(?:kindle|e[ -]?book|digital|electronica|pdf|epub)\b', title)
        or re.search(r'[\[(]\s*(?:kindle|e[ -]?book|libro\s+(?:digital|electronico)|epub|pdf|audiolibro)[^\])]*[\])]', title)
        or re.search(r'\s[-–:]\s*(?:kindle|e[ -]?book|epub|pdf|audiolibro)\s*$', title)):
        return 'digital edition label in title'
    return ''


def product_format(html, source=''):
    """Read the selected edition and bibliographic rows, never global page copy."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, 'html.parser')
    selected = []
    if source == 'amazon':
        for node in soup.select('#tmmSwatches .selected, #tmmSwatches .a-button-selected, '
                                '#tmmSwatches [aria-checked="true"], '
                                '#tmm-grid-swatch-container [aria-checked="true"], '
                                '#tmm-grid-swatch-container .a-button-selected'):
            label = node.select_one('.a-button-text, .slot-title')
            selected.append((label or node).get_text(' ', strip=True))
    for node in soup.select('meta[itemprop="bookFormat"], #bookFormat, [data-book-format]'):
        selected.append(node.get('content') or node.get('href') or node.get_text(' ', strip=True))
    # Restrict to product facts; menus, recommendations, and descriptions are excluded.
    selectors = {
        'amazon': '#detailBullets_feature_div li, #prodDetails tr, #rich_product_information tr, #rpi-attribute-book_details-binding, #rpi-attribute-book_details-format',
        'mercadolibre': '.ui-pdp-specs__table__row, .andes-table__row',
        'buscalibre': '.ficha tr, .ficha li, .ficha-libro tr, .ficha-libro li, .ficha .row, .ficha-libro .row, .datos-ficha .row',
        'tobeiradeoza': '.product-detail-info-table tr',
        'abebooks': '[data-test-id="bibliographic-details-binding"]',
    }
    for row in soup.select(selectors.get(source, '[data-book-format]')):
        text = row.get_text(' ', strip=True)
        if source == 'abebooks':
            selected.append(text)
        elif re.match(r'^(?:formato(?: del libro)?|encuadernacion|binding|book format|tipo de libro)\b', normalize(text)):
            cells = row.select('th, td')
            if len(cells) >= 2:
                text = cells[-1].get_text(' ', strip=True)
            else:
                text = re.sub(r'^(?:formato(?: del libro)?|encuadernaci[oó]n|binding|book format|tipo de libro)\s*[:：-]?\s*', '', text, flags=re.I)
            selected.append(text)
    return ' | '.join(dict.fromkeys(value.strip() for value in selected if value.strip()))
