"""Catálogo público de AbeBooks con conversión trazable de USD a MXN."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import requests
from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.common.keys import Keys

from default_queries import DEFAULT_QUERIES
from scraper_checkpoint import ScanCheckpoint, pending_book_urls
from product_images import gallery_from_node, gallery_from_html, image_urls
from catalog_formats import digital_reason, product_format
from scraper_checkpoint import skip_book_url
from firestore_catalog import catalog_writer, persist_catalog_books

HOME = "https://www.abebooks.com"
_semaphore = asyncio.Semaphore(1)


def exchange_rate(override=None):
    manual = override or os.getenv("ABEBOOKS_USD_MXN")
    if manual:
        rate = Decimal(str(manual))
        source, rate_date = "manual", date.today().isoformat()
    else:
        response = requests.get(
            "https://api.frankfurter.dev/v1/latest",
            params={"base": "USD", "symbols": "MXN"}, timeout=15,
        )
        response.raise_for_status()
        data = response.json()
        if data.get("base") != "USD":
            raise ValueError("La fuente cambiaria no devolvió USD como moneda base.")
        rate = Decimal(str(data["rates"]["MXN"]))
        source, rate_date = "Frankfurter", data["date"]
    if not rate.is_finite() or rate <= 0:
        raise ValueError("El tipo de cambio USD/MXN debe ser positivo.")
    return {"rate": rate, "date": rate_date, "source": source}


def text(node, selectors, default="No disponible"):
    for selector in selectors:
        found = node.select_one(selector)
        if found:
            value = found.get("content") or found.get("aria-label") or found.get("title") or found.get("alt") or found.get_text(" ", strip=True)
            if value:
                return " ".join(value.split())
    return default


def usd_price(value):
    match = re.search(r"(?:US\s*\$|USD\s*\$?)\s*([\d,]+(?:\.\d{1,2})?)", value, re.I)
    if not match:
        raise ValueError("La oferta no identifica su precio en USD.")
    amount = Decimal(match[1].replace(",", ""))
    if amount <= 0:
        raise ValueError("La oferta tiene un precio inválido.")
    return amount


def sale_price(book_usd, shipping_usd, rate, margin):
    """Calcula costo puesto en México y margen positivo con precisión decimal."""
    amounts = [Decimal(str(value)) for value in (book_usd, shipping_usd, rate, margin)]
    book, shipping, exchange, profit = amounts
    if any(not amount.is_finite() for amount in amounts):
        raise ValueError("Los importes deben ser números finitos.")
    if book <= 0 or shipping < 0 or exchange <= 0 or profit <= 0:
        raise ValueError("Se requieren costo, tipo de cambio y margen positivos, y envío no negativo.")
    total_usd = book + shipping
    total_mxn = (total_usd * exchange).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    price = (total_mxn + profit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if price <= total_mxn:
        raise ValueError("El margen debe representar al menos un centavo en el precio final.")
    return total_usd, total_mxn, price


def seller_rating(node):
    """Lee únicamente la calificación del vendedor, independiente de Goodreads."""
    reputation = text(node, (
        "[data-test-id='vendor-summary'] [data-test-id='star-rating']",
        "[data-test-id='star-rating']",
        "[data-cy='seller-rating']",
        ".seller-rating", ".seller-rating-stars img",
    ))
    match = re.search(r"([0-5](?:[.,]\d+)?)\s*(?:-star|stars?|estrellas?)", reputation, re.I)
    stars = float(match[1].replace(",", ".")) if match else None
    return reputation, stars if stars is not None and 0 <= stars <= 5 else None


def parse_listings(html, fx, margin=200, max_results=15, detail_url=None):
    soup = BeautifulSoup(html, "html.parser")
    cards = [soup] if detail_url else soup.select("[data-srp-item-role='listing'], [data-cy='listing-item'], .result-item, .srp-item, [itemtype$='/Product']")
    books, seen = [], set()
    for card in cards:
        link = card.select_one("a[data-test-id='listing-title-link'], a[itemprop='url'], [data-cy='listing-title'] a, a[data-cy='listing-title'], h2 a, .title a")
        if not link and not detail_url:
            continue
        absolute = urlsplit(detail_url or urljoin(HOME, link.get("href", "")))
        listing_id = parse_qs(absolute.query).get("bi", [])
        query = urlencode({"bi": listing_id[0]}) if listing_id else ""
        url = urlunsplit((absolute.scheme, absolute.netloc, absolute.path, query, ""))
        if urlsplit(url).hostname not in ("www.abebooks.com", "abebooks.com") or url in seen:
            continue
        title = text(card, ("[data-test-id='listing-title']", "[itemprop='name']", "[data-cy='listing-title']", "h2", ".title"), link.get_text(" ", strip=True) if link else "")
        price_text = text(card, ("[data-test-id='listing-price']", "[data-cy='listing-price']", ".item-price", ".price"), "")
        try:
            cost = usd_price(price_text)
        except ValueError:
            continue
        seller = card.select_one("[data-test-id='listing-seller-link'], [data-cy='seller-name'] a, a[data-cy='seller-name'], .seller a, .bookseller a")
        location = text(card, ("[data-test-id='seller-info'] > span", "[data-cy='seller-location']", ".seller-location", ".bookseller-location"))
        country = text(card, ("[itemprop='addressCountry']", "[data-cy='seller-country']", ".seller-country"))
        # Una ubicación sin país explícito se conserva sin adivinar su origen.
        if country == "No disponible":
            published_country = re.search(
                r"(United States|U\.S\.A\.|United Kingdom|Canada|Germany|France|Spain|Australia|India|Italy|Mexico|México)\s*$",
                location, re.I,
            )
            if published_country:
                country = published_country[1]
        shipping_block = card.select_one("[data-test-id='shipping-rates-popover'], [data-cy='shipping'], .shipping, .shipping-info")
        shipping_text = shipping_block.get_text(" ", strip=True) if shipping_block else ""
        destination_node = card.select_one("[data-test-id='buybox-shopping-preferences-modal-trigger'], [data-test-id^='snippet-shopping-preferences-modal-trigger-']")
        destination = destination_node.get_text(" ", strip=True) if destination_node else ""
        shipping_text = " ".join((shipping_text + " " + destination).split())
        route = re.search(r"Ships from (.+?) to (Mexico|México)\b", destination, re.I)
        if route:
            country = route[1]
        mexico_shipping = bool(re.search(r"\b(Mexico|México)\b", shipping_text, re.I))
        delivery = "No disponible"
        if mexico_shipping:
            timing = re.search(r"(?:\d+\s*(?:-|–|to)\s*)?\d+\s*(?:business\s+|working\s+)?(?:days|weeks|días|semanas)\b", shipping_text, re.I)
            if timing:
                delivery = timing[0]
        shipping_price = text(card, ("[data-test-id='buybox-item-shipping-price']", "[data-test-id^='item-shipping-price-']"), "")
        shipping_usd = None
        if mexico_shipping and shipping_price:
            try:
                shipping_usd = usd_price(shipping_price)
            except ValueError:
                if re.search(r"\bfree shipping\b", shipping_price, re.I):
                    shipping_usd = Decimal("0")
        if shipping_usd is None:
            print(f"[OMITIDO] {title}: falta confirmar el costo de envío a México.", flush=True)
            continue
        total_usd, converted, sale = sale_price(cost, shipping_usd, fx["rate"], margin)
        image = card.select_one("[data-test-id='listing-image'] img, img[itemprop='image'], .book-cover img")
        if not image and not detail_url:
            image = card.select_one("img")
        primary_image = (image.get('data-src') or image.get('src') or '') if image else ''
        images = gallery_from_node(card, url, 'abebooks', primary=primary_image)
        reputation, stars = seller_rating(card)
        seen.add(url)
        books.append({
            "title": title,
            "author": text(card, ("[data-test-id='bibliographic-details-author']", "[data-test-id='listing-author']", "[itemprop='author']", "[data-cy='listing-author']", ".author")),
            "price": float(sale), "price_original": float(converted), "currency": "MXN",
            "source_price": float(cost), "source_currency": "USD",
            "exchange_rate": float(fx["rate"]), "exchange_rate_date": fx["date"],
            "exchange_rate_source": fx["source"],
            "price_includes_shipping": True,
            "source_total_usd": float(total_usd),
            "total_cost_mxn": float(converted),
            "markup_mxn": float(Decimal(str(margin))),
            "shipping_notes": " | ".join(part for part in (destination, shipping_price, delivery if delivery != "No disponible" else "") if part) if mexico_shipping else "Envío a México pendiente de cotizar con el vendedor.",
            "shipping_price_usd": float(shipping_usd),
            "availability": True, "url": url,
            "image_url": images[0] if images else '', 'image_urls': images,
            "editorial": text(card, ("[data-test-id='bibliographic-details-publisher']", "[data-test-id='listing-publisher']", "[data-test-id^='publisher-']", "[itemprop='publisher']", "[data-cy='listing-publisher']", ".publisher")),
            "isbn": text(card, ("[data-test-id='bibliographic-details-isbn13']", "[itemprop='isbn']", "[data-cy='listing-isbn-13']"), ""),
            "format": text(card, ("[data-test-id='bibliographic-details-binding']",)),
            "pages": text(card, ("[data-test-id='bibliographic-details-pages']",), ""),
            "condition": text(card, ("[data-test-id='listing-condition']", "[data-cy='listing-condition']", ".condition")),
            "description": text(card, ("[data-test-id='description-text']", "[data-test-id^='description-']", "[itemprop='description']", "[data-cy='listing-description']", ".description")),
            "delivery_estimate": delivery,
            "seller_name": seller.get_text(" ", strip=True) if seller else "No disponible",
            "seller_url": urljoin(HOME, seller.get("href", "")) if seller else "",
            "seller_location": location, "origin_country": country,
            "seller_reputation": reputation,
            "seller_rating": stars,
            "source": "abebooks",
        })
        if len(books) >= max_results:
            break
    return [book for book in books if not digital_reason(book)]


def listing_urls(html, limit):
    soup = BeautifulSoup(html, "html.parser")
    links = soup.select("a[data-test-id='listing-title-link'], .result-item h2 a, .srp-item h2 a")
    urls = []
    for link in links:
        url = urljoin(HOME, link.get("href", ""))
        parts = urlsplit(url)
        if parts.hostname in ("www.abebooks.com", "abebooks.com") and (
            parts.path.endswith("/bd") or parts.path == "/servlet/BookDetailsPL"
        ) and url not in urls:
            urls.append(url)
        if len(urls) >= limit:
            break
    return urls


def collect_detail_images(driver):
    """Carga el visor solo cuando hay varias fotos; conserva las ya disponibles."""
    photos = gallery_from_html(driver.page_source, driver.current_url, 'abebooks')
    thumbs = driver.find_elements('css selector', '[data-test-id^="listing-image-thumbnail-image-"]')
    slides = driver.find_elements('css selector', '#ldp-lightbox-dialog [data-test-id^="lightbox-image-"]')
    count = max(len(thumbs), len(slides))
    if count <= 1:
        return photos
    identifiers = [t.get_attribute('data-test-id') for t in thumbs]
    try:
        for index in range(count):
            if index < len(identifiers):
                thumb = driver.find_element('css selector', f'[data-test-id="{identifiers[index]}"]')
                driver.execute_script('arguments[0].click()', thumb)
            else:
                buttons = driver.find_elements('css selector', '#ldp-lightbox-dialog button[aria-label*="Next"], #ldp-lightbox-dialog button[data-test-id*="next"]')
                if not buttons or buttons[0].get_attribute('disabled'):
                    break
                buttons[0].click()
            WebDriverWait(driver, 6).until(lambda d: d.find_element('id', 'ldp-lightbox-dialog').is_displayed())
            WebDriverWait(driver, 6).until(lambda d: any((img.get_attribute('src') or '').startswith('http') for img in d.find_elements('css selector', f'#ldp-lightbox-dialog [data-test-id="lightbox-image-{index}"] img')))
            photos = image_urls([gallery_from_html(driver.page_source, driver.current_url, 'abebooks'), photos])
            if index < len(identifiers) - 1:
                driver.find_element('tag name', 'body').send_keys(Keys.ESCAPE)
                WebDriverWait(driver, 4).until(lambda d: not d.find_element('id', 'ldp-lightbox-dialog').is_displayed())
    except Exception as error:
        # Un visor distinto no debe descartar las fotos ni la ficha verificadas.
        print(f'[GALERÍA] Se conservan {len(photos)} fotos; el visor no pudo completar la lectura ({type(error).__name__}).', flush=True)
    finally:
        try:
            if driver.find_element('id', 'ldp-lightbox-dialog').is_displayed():
                driver.find_element('tag name', 'body').send_keys(Keys.ESCAPE)
        except Exception:
            pass
    return photos


def read_book(driver, url, fx, margin):
    original = driver.current_window_handle
    driver.switch_to.new_window("tab")
    try:
        print(f"[FICHA] Abriendo {url}", flush=True)
        driver.get(url)
        WebDriverWait(driver, 30).until(EC.presence_of_element_located(
            ("css selector", "h1[data-test-id='listing-title'], h1[itemprop='name']")
        ))
        offered_format = product_format(driver.page_source, 'abebooks')
        title = text(BeautifulSoup(driver.page_source, 'html.parser'), ("h1[data-test-id='listing-title']", "h1[itemprop='name']"), '')
        if digital_reason({'url': driver.current_url, 'title': title, 'format': offered_format}):
            skip_book_url(url, 'Libro digital excluido del catálogo.')
            return None
        photos = collect_detail_images(driver)
        trigger = driver.find_elements("css selector", "[data-test-id='shipping-rates-trigger']")
        if trigger:
            try:
                trigger[0].click()
                WebDriverWait(driver, 12).until(EC.visibility_of_element_located(
                    ("css selector", "[data-test-id='shipping-rates-popover']")
                ))
            except TimeoutException:
                print("[AVISO] La ficha cargó, pero el plazo de envío no se pudo confirmar.", flush=True)
        books = parse_listings(driver.page_source, fx, margin, 1, detail_url=driver.current_url)
        if not books:
            raise ValueError("La ficha no permite verificar precio en USD y envío a México.")
        books[0]['image_urls'] = image_urls([photos, books[0].get('image_urls', [])])
        books[0]['image_url'] = books[0]['image_urls'][0] if books[0]['image_urls'] else ''
        return books[0]
    finally:
        driver.close()
        driver.switch_to.window(original)


def search_abebooks_sync(query, max_results=15, ganancia_envio=200, on_result=None, fx=None, title_query=None, author=None):
    fx = fx or exchange_rate()
    options = webdriver.EdgeOptions()
    options.add_argument("--start-maximized")
    from scraper_session import acquire, release
    driver = acquire(lambda: webdriver.Edge(options=options))
    driver.set_page_load_timeout(40)
    books = []
    try:
        if title_query:
            # Los campos tn/an pertenecen al formulario oficial Advanced Search.
            # Evita que una búsqueda general mezcle libros con palabras sueltas.
            params = {"tn": title_query, "an": author or "", "rollup": "off", "sortby": "17"}
            driver.get(HOME + "/servlet/SearchResults?" + urlencode(params))
        else:
            driver.get(HOME)
            search_input = WebDriverWait(driver, 30).until(EC.element_to_be_clickable(
                ("css selector", "[data-test-id='header-searchbox-input-input']")
            ))
            search_input.send_keys(query)
            driver.find_element("id", "header-searchbox-button").click()
        WebDriverWait(driver, 35).until(
            lambda d: bool(listing_urls(d.page_source, 1)) or re.search(
                r"captcha|verify you are human|robot check", d.title + " " + d.current_url, re.I)
        )
        if re.search(r"captcha|verify you are human|robot check", driver.title + " " + driver.current_url, re.I):
            return {"results": [], "error": "AbeBooks solicita verificación manual."}
        urls = listing_urls(driver.page_source, max_results)
        print(f"[RESULTADOS] {len(urls)} publicaciones para revisar.", flush=True)
        for url in pending_book_urls(urls):
            book = read_book(driver, url, fx, ganancia_envio)
            if not book:
                continue
            if on_result:
                on_result(book)
            books.append(book)
            print(f"[LEÍDO] {book['title']} | {book['seller_name']} | MXN {book['price']}", flush=True)
            time.sleep(2)
        return {"results": books}
    except TimeoutException:
        return {"results": books, "error": f"AbeBooks no cargó los campos esperados. URL: {driver.current_url}. Título: {driver.title or '(página vacía)'}. Se guardaron {len(books)} fichas antes del fallo."}
    except Exception as error:
        return {"results": books, "error": f"No se pudo consultar AbeBooks ({type(error).__name__}): {error}"}
    finally:
        release(driver)


async def search_abebooks(query, **kwargs):
    async with _semaphore:
        return await asyncio.to_thread(search_abebooks_sync, query, **kwargs)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True)
    parser = argparse.ArgumentParser(description="Puebla el catálogo desde AbeBooks en MXN.")
    parser.add_argument("queries", nargs="*")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--max-results", type=int, default=15)
    parser.add_argument("--ganancia-envio", type=float, default=200, help="Margen en MXN sobre el costo del libro más envío a México.")
    parser.add_argument("--usd-mxn", type=str, help="Tipo de cambio manual, pesos por dólar.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.dry_run and not catalog_writer.enabled:
        raise SystemExit("Firestore no está disponible.")
    try:
        fx = exchange_rate(args.usd_mxn)
    except (requests.RequestException, ValueError, KeyError, InvalidOperation) as error:
        raise SystemExit(f"No se pudo obtener el tipo de cambio: {error}")
    print(f"USD/MXN {fx['rate']} ({fx['date']}, {fx['source']})")
    queries = (args.queries or DEFAULT_QUERIES)[:max(args.limit, 1)]
    progress = ScanCheckpoint(queries)
    queries = progress.queries
    saved = 0
    found = 0
    failed = False
    for index, query in progress.pending():
        saved_before_query = saved
        print(f"[{index}/{len(queries)}] AbeBooks: {query}")

        def save_book(book):
            nonlocal saved
            if not args.dry_run:
                count_saved=persist_catalog_books([book], query)
                progress.record_book(index,book,count_saved)
                saved += count_saved
                print(f"[OK] Guardado: {book['title']} | MXN {book['price']}")

        result = asyncio.run(search_abebooks(
            query, max_results=max(args.max_results, 1),
            ganancia_envio=args.ganancia_envio, on_result=save_book, fx=fx,
        ))
        found += len(result["results"])
        saved_this_query = saved - saved_before_query
        error = result.get('error') or ('Se encontraron libros, pero no se guardaron en Firebase.' if not args.dry_run and result.get('results') and not saved_this_query else None)
        progress.finish(index, error=error, saved=saved_this_query)
        if result.get("error"):
            print(result["error"])
            failed = True
            break
        if index < len(queries):
            time.sleep(20)
    print(json.dumps({"found": found, "saved_to_firebase": saved}, ensure_ascii=False))
    if failed or not found or (not args.dry_run and not saved):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
