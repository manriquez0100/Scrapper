"""Galerías de la publicación: no incluye imágenes de recomendaciones o anuncios."""
import json
import re
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        yield from _strings(value.get('contentUrl') or value.get('url') or value.get('image'))


def image_key(url):
    parts = urlsplit(url)
    path = parts.path
    if parts.hostname and parts.hostname.endswith('mlstatic.com'):
        match = re.search(r'(\d+-[A-Z]{2,}\d+_\d+)(?=-|\.|$)', path)
        if match:
            return parts.hostname, match[1]
    if parts.hostname == 'pictures.abebooks.com':
        path = re.sub(r'/inventory/(?:md|s|l)/((?:md)?)(\d+)', r'/inventory/\2', path)
        path = re.sub(r'\._[A-Za-z0-9_,]+_(?=\.[A-Za-z0-9]+$)', '', path)
    return (parts.hostname, path, parts.query)


def image_urls(values, base_url=''):
    result, seen = [], set()
    for raw in _strings(values):
        raw = raw.strip()
        if not raw or raw.startswith(('#', 'data:', 'javascript:', '{', '[')):
            continue
        try:
            url = urljoin(base_url, raw)
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            continue
        if re.search(r'(?:no[-_]?image|not[-_]?available|placeholder|transparent\.(?:gif|png))', parts.path, re.I):
            continue
        key = image_key(url)
        if key not in seen:
            result.append(url)
            seen.add(key)
    return result


def marketplace_images(values, base_url=''):
    """Exclude payment/brand icons even when ML nests them in its gallery."""
    return [url for url in image_urls(values, base_url)
            if not ((urlsplit(url).hostname or '').endswith('mlstatic.com') and
                    ('/storage/' in urlsplit(url).path or urlsplit(url).path.lower().endswith('.svg')))]


def _image_from_node(node, base_url):
    values = [node.get(key) for key in ('data-zoom', 'data-zoom-image', 'data-large-image', 'data-original')]
    srcset = node.get('data-srcset') or node.get('srcset') or ''
    sizes = []
    for item in srcset.split(','):
        parts = item.strip().split()
        if parts:
            weight = re.sub(r'[^\d.]', '', parts[-1]) if len(parts)>1 else '0'
            sizes.append((float(weight or 0), parts[0]))
    values.extend(url for _,url in sorted(sizes, reverse=True))
    values.extend([node.get('data-src'), node.get('data-lazy-src')])
    values.append(node.get('src'))
    return next(iter(image_urls(values, base_url)), '')


def structured_product_images(soup):
    def products(value):
        if isinstance(value, dict):
            types = value.get('@type', [])
            if types == 'Product' or isinstance(types, list) and 'Product' in types:
                yield value.get('image', [])
            elif '@graph' in value:
                yield from products(value['@graph'])
        elif isinstance(value, list):
            for child in value:
                yield from products(child)
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            for images in products(json.loads(script.string or script.get_text())):
                if images:
                    yield images
                    return
        except (ValueError, TypeError):
            continue


def gallery_from_html(html, url, source, structured=(), primary=''):
    soup = BeautifulSoup(html, 'html.parser')
    return gallery_from_node(soup, url, source, structured, primary)


def gallery_from_node(node, url, source, structured=(), primary=''):
    selector = {
        'mercadolibre': '.ui-pdp-gallery__figure img, .ui-pdp-gallery__thumbnail img, .ui-pdp-image img, img.ui-pdp-image, .ui-pdp-gallery img',
        'abebooks': '[data-test-id="listing-image"] img, img[data-test-id="listing-image"], [data-test-id*="image-gallery"] img, [data-test-id*="image-thumbnail"] img, [data-test-id*="thumbnail-image"] img, [data-cy="image-gallery"] img, .book-cover img, #imgBookCover, #thumbnail-images img, .image-gallery img',
    }[source]
    # Las fotos ampliadas preceden a sus miniaturas del mismo archivo.
    enlarged = node.select('#ldp-lightbox-dialog [data-test-id^="lightbox-image-"] img') if source == 'abebooks' else []
    images = [_image_from_node(img, url) for img in [*enlarged, *node.select(selector)]]
    for link in node.select('[data-test-id*="image-gallery"] a[href], .ui-pdp-gallery a[href], .image-gallery a[href]'):
        href = link.get('href', '')
        if re.search(r'\.(?:jpe?g|png|webp|avif)(?:\?|$)', href, re.I):
            images.append(href)
    normalize = marketplace_images if source == 'mercadolibre' else image_urls
    fallback = list(structured_product_images(node)) if not normalize(images, url) and not structured else []
    return normalize([images, structured, fallback, primary], url)
