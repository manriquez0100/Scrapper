"""BuscaLibre quotes from the selected Mexican edition, without visiting recommendations."""
import re
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

from buscalibre_prices import extract_prices
from catalog_formats import digital_reason, normalize, product_format
from catalog_pricing import marketing_price
from delivery_normalization import normalize_delivery


HOME = 'https://www.buscalibre.com.mx/'
ISBN = re.compile(r'(?<!\d)(?:97[89][ -]?)?(?:\d[ -]?){9}[\dx](?!\d)', re.I)
DELIVERY = ('.tiempoEnvio, [class*="tiempoEnvio"], [id*="tiempoEnvio"], .tiempo-envio, '
            '.shipping-time, .delivery-time, .envio-tiempo, [data-testid="delivery"]')


class Blocked(RuntimeError):
    """Stop the entire run rather than retrying with another client."""


class Excluded(ValueError):
    """The current edition is explicitly unavailable or digital."""


def listing_id(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return ''
    if parts.scheme != 'https' or parts.netloc not in ('www.buscalibre.com.mx', 'buscalibre.com.mx'):
        return ''
    match = re.fullmatch(r'/libro-[^/]+/(?:[^/]+/)?p/(\d+)/?', parts.path)
    return match[1] if match else ''


def _words(text):
    return set(re.findall(r'[a-z0-9]+', normalize(text))) - {
        'libro','libros','autor','de','del','la','las','los','el','a','un','una','en','por','y','isbn'}


def _isbn(text):
    return {re.sub(r'[- ]', '', code).upper() for code in ISBN.findall(text)}


def rank_cards(query, cards, maximum):
    """Rank the whole results page before imposing the detail limit."""
    wanted = _isbn(query)
    words = _words(ISBN.sub('', query))
    scores, urls = {}, {}
    for card in cards:
        url = urljoin(HOME, card.get('url') or '').split('#')[0]
        identifier = listing_id(url)
        if not identifier:
            continue
        title = card.get('title') or ''
        author = card.get('author') or ''
        path = urlsplit(url).path.split('/p/')[0]
        known = _isbn(path)
        if wanted and known and wanted.isdisjoint(known):
            continue
        if digital_reason({'title': title, 'url': url, 'format':card.get('format','')}):
            continue
        title_words = _words(title or path)
        hits = words & (title_words | _words(author) | _words(card.get('text','')))
        score = (bool(wanted & known), words <= hits, len(hits), words == title_words, len(title_words & words))
        if identifier not in scores or score > scores[identifier]:
            scores[identifier], urls[identifier] = score, url
    return [urls[k] for k in sorted(scores, key=scores.get, reverse=True)[:maximum]]


def _value(node):
    if node is None:
        return ''
    return node.get('content') or node.get('href') or node.get_text(' ', strip=True)


def _facts(page):
    fields = {'autor':'autor', 'editorial':'editorial', 'paginas':'num_paginas',
              'numero de paginas':'num_paginas', 'idioma':'language', 'edicion':'edition',
              'ano':'publicationYear', 'ano de publicacion':'publicationYear', 'isbn13':'isbn',
              'isbn':'isbn', 'isbn10':'isbn'}
    result = {}
    for row in page.select('.ficha .row,.ficha tr,.ficha-libro .row,.ficha-libro tr,.datos-ficha .row,'
                           '.metadata .row,.book-details .row,.product-details .row'):
        cells = row.find_all(['td','th','div'], recursive=False)
        if len(cells) < 2:
            continue
        label = normalize(cells[0].get_text(' ',strip=True)).rstrip(':').replace('isbn-', 'isbn')
        value = cells[-1].get_text(' ',strip=True)
        if label in fields and value and (label!='isbn10' or not result.get('isbn')):
            result[fields[label]] = value
    return result


def _belongs_to_selection(node, selected):
    option = node.find_parent(class_='opcionPrecio')
    return (option is None or option is selected) and not node.find_parent(class_='box-producto')


def _delivery(page, selected):
    for node in page.select(DELIVERY):
        text = node.get_text(' ', strip=True)
        if not text or len(text)>220 or not _belongs_to_selection(node, selected):
            continue
        raw = normalize(text)
        if re.search(r'no disponible|sin envio|no se (?:puede|envia)|retiro en tienda|por confirmar',raw):
            continue
        normalized = normalize(normalize_delivery(text))
        if re.search(r'\b(?:hoy|manana|[0-9]+\s*(?:dias?|semanas?|horas?))\b',normalized):
            return text
    return ''


def check_challenge(html):
    if re.search(r'<title[^>]*>[^<]*(?:captcha|verify|demasiadas solicitudes|429|access denied|just a moment)'
                 r'|verify that you are (?:not a robot|human)|verifica que eres humano|id=["\']challenge-form',html,re.I):
        raise Blocked('BuscaLibre requiere verificación manual o respondió 429. Búsqueda en pausa.')


def parse_detail(html, url, margin):
    """Read the current buy box and bibliography from one HTML snapshot."""
    check_challenge(html)
    page = BeautifulSoup(html,'html.parser')
    box = page.select_one('#detallePrecio')
    selected = (box or page).select_one('.opcionPrecio.selected')
    if selected is None and box is not None and not box.select_one('.opcionPrecio'):
        selected = box
    if selected is None:
        return None
    availability = selected.select_one('[itemprop="availability"]') or page.select_one(
        '#detallePrecio > [itemprop="availability"], head [itemprop="availability"], [itemtype$="/Product"] > [itemprop="availability"]')
    status = normalize(_value(availability)).split('/')[-1]
    label = normalize((selected.select_one('.diferenciador') or selected).get_text(' ',strip=True))
    if (status in ('outofstock','discontinued','soldout') or selected.select_one('.agotado')
            or re.search(r'\b(?:agotado|sin stock|no disponible)\b',label)):
        raise Excluded('Ejemplar agotado en BuscaLibre.')
    title = page.select_one('.tituloProducto,h1.titulo-libro,.nombre-producto h1,h1.product-title') or page.select_one('h1')
    if not title:
        return None
    name = title.get_text(' ',strip=True)
    fmt = product_format(html,'buscalibre')
    if digital_reason(dict(title=name, url=url, format=fmt)) or digital_reason(dict(format=label)):
        raise Excluded('Edición digital excluida.')
    currency = _value(selected.select_one('[itemprop="priceCurrency"]'))
    if currency and currency.upper() != 'MXN':
        return None
    # Keep the price parser scoped to this edition. A related product's price is not evidence.
    prices = extract_prices(str(selected))
    cost = prices['source_price']
    if not name or not cost:
        return None
    condition = 'Usado' if re.search(r'\busad[oa]\b',label) else 'Nuevo' if re.search(r'\bnuev[oa]\b',label) else ''
    if not condition:
        condition = {'newcondition':'Nuevo','usedcondition':'Usado'}.get(
            normalize(_value(selected.select_one('[itemprop="itemCondition"]'))).split('/')[-1], '')
    stocked = status in ('instock','limitedavailability') or (not status and bool(re.search(
        r'\b(?:en stock|stock disponible|disponible para comprar)\b',label)))
    if not status and not stocked:
        controls = (box or selected).select('button,a.btn')
        stocked = any(_belongs_to_selection(button, selected)
                      and not button.has_attr('disabled') and button.get('aria-disabled') != 'true'
                      and 'disabled' not in button.get('class', [])
                      and re.search(r'\b(?:(?:agregar|anadir)\s+(?:al?\s+)?(?:la\s+)?(?:carro|carrito|bolsa)|comprar(?:\s+ahora)?)\b',
                                    normalize(button.get_text(' ',strip=True)))
                      for button in controls)
    dates = _delivery(page, selected)
    facts = _facts(page)
    if not facts.get('isbn'):
        codes = _isbn(urlsplit(url).path.split('/p/')[0])
        if len(codes)==1:
            facts['isbn'] = codes.pop()
    image = page.select_one('meta[property="og:image"],.imagen-producto img,.portada img,.libro-imagen img')
    description = page.select_one('.descripcion,.description,.product-description,meta[name="description"]')
    return {**prices, **facts, 'nombre': name, 'url_libro': url, 'formato': fmt or 'No disponible',
            'precio_original':f'$ {cost:,.2f}', 'precio_con_envio':marketing_price(cost+margin,cost),
            'condition':condition or 'No disponible', 'supplier_availability':stocked,
            'confirmed_mx_delivery':bool(dates) and bool(listing_id(url)) and stocked,
            'delivery_estimate':dates or 'Fecha de entrega por confirmar',
            'url_imagen_hq':(image.get('src') or image.get('data-src') or _value(image)) if image else '',
            'descripcion':_value(description)[:500]}


def fetch_detail(session, url, margin):
    """Only accept a known México URL and a verified page for this exact listing."""
    if not listing_id(url):
        raise ValueError('URL de BuscaLibre inválida.')
    response = session.get(url, allow_redirects=False, timeout=(3,7))
    if response.status_code in (403,429):
        raise Blocked(f'BuscaLibre respondió HTTP {response.status_code}. Requiere verificación manual.')
    if response.status_code in (404,410):
        raise Excluded('La ficha ya no existe.')
    if 300 <= response.status_code < 400:
        raise ValueError('El proveedor redirigió la ficha. Requiere revisión.')
    response.raise_for_status()
    if listing_id(response.url) != listing_id(url):
        raise ValueError('La ficha devuelta no es la solicitada.')
    return parse_detail(response.text, url, margin)


def _browser_cards(driver, query):
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    driver.get(HOME)
    check_challenge(driver.page_source)
    wait = WebDriverWait(driver,12)
    box = wait.until(lambda d: next((el for el in d.find_elements(By.CSS_SELECTOR,
        '#inputSearch,input[name="q"],input[type="search"],input[placeholder*="Buscar"],input[class*="search"]')
        if el.is_displayed() and el.is_enabled()),False))
    box.clear()
    box.send_keys(query)
    buttons = driver.find_elements(By.ID, 'botonBuscarHeader')
    if buttons and buttons[0].is_displayed() and buttons[0].is_enabled():
        buttons[0].click()
    else:
        box.submit()
    def cards(d):
        check_challenge(d.title and f'<title>{d.title}</title>' or '')
        return d.execute_script("""
          return Array.from(document.querySelectorAll('.box-producto')).map(c => ({
            url:c.querySelector('a[href*="/libro-"]')?.href,
            title:c.querySelector('h3.nombre,.nombre,.titulo')?.innerText,
            author:c.querySelector('.autor')?.innerText,
            format:c.querySelector('.formato')?.innerText,
            text:c.innerText
          })).filter(c => c.url);
        """)
    return wait.until(cards)


def _browser_detail(driver, url, margin):
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.common.exceptions import TimeoutException
    # All URLs were captured before reading any detail, so no second tab is needed.
    driver.get(url)
    check_challenge(driver.page_source)
    if listing_id(driver.current_url) != listing_id(url):
        raise ValueError('La ficha devuelta no coincide con la solicitada.')
    try:
        WebDriverWait(driver,3,poll_frequency=.4).until(lambda d: d.execute_script("""
            const box=document.querySelector('.opcionPrecio.selected,#detallePrecio');
            return !!(box && (box.querySelector('.agotado,[itemprop=availability][href$="/OutOfStock"]') ||
                (box.querySelector('.ped,.precio-final,strong.precio,[itemprop="price"]') &&
                 document.querySelector('.tiempoEnvio,[class*="tiempoEnvio"],[id*="tiempoEnvio"],.tiempo-envio,.shipping-time,.delivery-time,.envio-tiempo'))));
        """))
    except TimeoutException:
        pass  # Partial evidence may still be useful for manual review.
    return parse_detail(driver.page_source,url,margin)


def _as_book(detail):
    return {**{k:detail[k] for k in ('condition','supplier_availability','confirmed_mx_delivery',
            'isbn','edition','publicationYear','language','source_price','supplier_list_price') if k in detail},
            'title':detail['nombre'],'author':detail.get('autor','No disponible'),
            'format':detail['formato'],'price':detail['precio_con_envio'],'price_original':detail['precio_original'],
            'currency':'MXN','source':'buscalibre','url':detail['url_libro'],'editorial':detail.get('editorial',''),
            'description':detail['descripcion'],'pages':detail.get('num_paginas',''),'image_url':detail['url_imagen_hq'],
            'availability':detail['supplier_availability'],'price_includes_shipping':True,
            'delivery_estimate':detail['delivery_estimate'],'delivery_dates':[]}


def search_quote(query, maximum, margin, on_result, setup_driver, http_only=False):
    from scraper_checkpoint import saved_plan, pending_book_urls, complete_quote_plan, skip_book_url
    from scraper_session import acquire, release
    results = []
    driver = None
    try:
        urls = saved_plan()
        if http_only and (not urls or len(urls)>3):
            return {'results': [], 'error': 'La revisión HTTP de BuscaLibre requiere de 1 a 3 enlaces conocidos.'}
        if not http_only:
            driver = acquire(setup_driver)
            driver.set_page_load_timeout(25)
            if not urls:
                urls = rank_cards(query, _browser_cards(driver,query), maximum)
                if not urls:
                    return {'results': [], 'error': 'No se pudieron validar las tarjetas de BuscaLibre.'}
        incomplete = False
        with requests.Session() as session:
            for url in pending_book_urls(urls):
                if not listing_id(url):
                    incomplete = True
                    continue
                try:
                    detail = (fetch_detail(session,url,margin) if http_only
                              else _browser_detail(driver,url,margin))
                except Excluded as exc:
                    skip_book_url(url,str(exc))
                    continue
                except (ValueError, requests.RequestException):
                    incomplete = True
                    continue
                if not detail or not detail['supplier_availability']:
                    incomplete = True
                    continue
                book = _as_book(detail)
                if not detail['confirmed_mx_delivery'] or 'No disponible' in (book['format'],book['condition']):
                    incomplete = True
                    if http_only:
                        # No downgrade of a known catalog record from a partially loaded HTTP page.
                        continue
                results.append(book)
                if on_result and on_result(book) is True:
                    complete_quote_plan()
                    return {'results':results,'verified_quote':True}
        if incomplete:
            return {'results':results,'error':'Faltan datos de la ficha de BuscaLibre. Requiere revisión.'}
        return {'results':results}
    except Blocked as exc:
        return {'results':results,'error':str(exc),'verification_required':True,'stop_batch':True}
    except Exception as exc:
        return {'results':results,'error':str(exc) or 'No se pudo verificar la ficha de BuscaLibre.'}
    finally:
        if driver is not None:
            release(driver)
