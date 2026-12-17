"""Barnes & Noble: find physical editions and save catalog references pending a quote."""
import argparse
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
import requests
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.edge.options import Options
from selenium.webdriver.support.ui import WebDriverWait

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scraper_checkpoint import ScanCheckpoint

HOME = "https://www.barnesandnoble.com"
FORMATS = {"Paperback": "Tapa blanda", "Hardcover": "Tapa dura"}
MIN_PAUSE = 3.0
MAX_RESULTS = 3


def edition_url(href):
    try:
        u = urlsplit(urljoin(HOME, href or ""))
        ean = parse_qs(u.query).get("ean", [])
        if (u.scheme == "https" and u.netloc in ("www.barnesandnoble.com", "barnesandnoble.com")
                and re.fullmatch(r"/w/[^/]+/\d+/?", u.path)
                and len(ean) == 1 and re.fullmatch(r"97[89]\d{10}", ean[0])):
            return HOME + u.path.rstrip("/") + "?" + urlencode({"ean": ean[0]})
    except ValueError:
        pass
    return None


def _book_from_offer(item, group, target, isbn, fmt):
    offer = item.get("offers")
    if not fmt or not isinstance(offer, dict):
        return None
    if (edition_url(offer.get("url")) != target or offer.get("priceCurrency") != "USD"
            or str(offer.get("availability")).rsplit("/", 1)[-1] != "InStock"):
        return None
    price = str(offer.get("price", ""))
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", price) or float(price) <= 0:
        return None
    title = item.get("name")
    if not isinstance(title, str) or not title.strip():
        return None
    author = group.get("author")
    if isinstance(author, str) and "/contributor/" in author:
        author = urlsplit(author).path.rsplit("/", 1)[-1].replace("-", " ").title()
    if not isinstance(author, str):
        author = ""
    return {"title": title, "author": author, "editorial": group.get("publisher") or "",
            "publicationYear": str(group.get("datePublished") or "")[:4],
            "image_url": item.get("image") if isinstance(item.get("image"), str) else "",
            "condition": "Nuevo" if str(offer.get("itemCondition")).endswith("/NewCondition") else "",
            "isbn": isbn, "format": fmt, "url": target, "source": "barnesandnoble",
            "source_price": float(price), "source_currency": "USD",
            "shipping_status": "Por confirmar para México"}


def product(html, url):
    target = edition_url(url)
    if not target:
        return None
    isbn = parse_qs(urlsplit(target).query)["ean"][0]
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.find("h1")
    if not heading:
        raise ValueError("No se pudo leer el encabezado de la ficha.")
    standalone = []
    for element in soup.select("script[type='application/ld+json']"):
        try:
            data = json.loads(element.get_text())
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for group in data.get("@graph", [data]):
            if not isinstance(group, dict):
                continue
            if group.get("@type") == "Product":
                standalone.append(group)
            if group.get("@type") != "ProductGroup":
                continue
            for item in group.get("hasVariant", []):
                if not isinstance(item, dict) or edition_url(item.get("url")) != target or str(item.get("sku")) != isbn:
                    continue
                fmt = FORMATS.get(str(item.get("bookFormat")).rsplit("/", 1)[-1])
                if fmt:
                    return _book_from_offer(item, group, target, isbn, fmt)

    # Some special editions expose only a Product, not ProductGroup.
    # Require the selected ISBN, the visible binding and the payable price to agree.
    format_label = soup.select_one(".product__prices > div:first-child")
    displayed_price = soup.select_one(".product__prices .product-price")
    label = format_label.get_text(" ", strip=True) if format_label else ""
    binding = re.fullmatch(r"(?:(?:Special|Large Print)\s*\()?\s*(Hardcover|Paperback)\s*\)?", label, re.I)
    price = re.fullmatch(r"\$\s*(\d[\d,]*\.\d\d)", displayed_price.get_text(" ", strip=True)) if displayed_price else None
    if not binding or not price:
        return None
    byline = soup.select_one("main a[href^='/authors/']")
    for item in standalone:
        offer = item.get("offers")
        if (str(item.get("sku")) != isbn or not isinstance(offer, dict)
                or heading.get_text(" ", strip=True) != item.get("name")
                or edition_url(offer.get("url")) != target):
            continue
        try:
            if Decimal(price[1].replace(",", "")) != Decimal(str(offer.get("price"))):
                continue
        except InvalidOperation:
            continue
        brand = item.get("brand")
        facts = {"author": byline.get_text(" ", strip=True) if byline else "",
                 "publisher": brand.get("name") if isinstance(brand, dict) else ""}
        return _book_from_offer(item, facts, target, isbn, FORMATS[binding[1].capitalize()])
    raise ValueError("La ficha no contiene información verificable de esa edición.")


def check_page(driver):
    if re.search(r"^(access denied|just a moment|verify you are human|request blocked)", driver.title.strip(), re.I):
        raise RuntimeError("Barnes & Noble solicitó verificación o bloqueó el acceso. Consulta detenida.")


def search(query, maximum=MAX_RESULTS, pause=MIN_PAUSE):
    query = query.strip()
    if not query:
        raise ValueError("Escribe un título, autor o ISBN.")
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--window-size=1365,900")
    driver = webdriver.Edge(options=opts)
    try:
        driver.set_page_load_timeout(30)
        driver.get(HOME)
        check_page(driver)
        def field(d):
            check_page(d)
            return next((x for x in d.find_elements(By.CSS_SELECTOR, 'input[type="search"],input[role="combobox"]')
                         if x.is_displayed() and x.is_enabled()), False)
        box = WebDriverWait(driver, 20).until(field)
        box.clear()
        box.send_keys(query)
        from selenium.webdriver.common.keys import Keys
        box.send_keys(Keys.ENTER)
        def results(d):
            check_page(d)
            current = edition_url(d.current_url)
            if current:
                return [current]
            if not urlsplit(d.current_url).path.startswith("/search"):
                return False
            urls = list(dict.fromkeys(filter(None, (
                edition_url(a.get_attribute("href")) for a in d.find_elements(By.CSS_SELECTOR, 'main a[href*="/w/"]')
            ))))
            if urls:
                return urls
            if re.search(r"\b(?:no results (?:found|for)|0 results|we couldn.t find any results)\b",
                         d.find_element(By.TAG_NAME, "body").text, re.I):
                return ("empty",)
            return False
        links = WebDriverWait(driver, 22).until(results)
    except TimeoutException as error:
        raise RuntimeError("Barnes & Noble no mostró resultados verificables en el tiempo de espera.") from error
    finally:
        driver.quit()
    if links == ("empty",):
        return []
    pause = max(MIN_PAUSE, float(pause))
    found = []
    with requests.Session() as session:
        for link in links[: max(1, min(int(maximum), MAX_RESULTS))]:
            time.sleep(pause)
            response = session.get(link, timeout=(8, 15), allow_redirects=False)
            if response.status_code in (401, 403, 429) or response.is_redirect:
                raise RuntimeError(f"Barnes & Noble devolvió {response.status_code}. No se reintentará automáticamente.")
            response.raise_for_status()
            try:
                item = product(response.content, link)
            except ValueError as error:
                print(f"[OMITIDA] {link}: {error}", file=sys.stderr, flush=True)
                continue
            query_isbn = re.sub(r"[\s-]", "", query)
            if item and re.fullmatch(r"97[89]\d{10}", query_isbn) and item["isbn"] != query_isbn:
                continue
            if item and "deluxe edition" in query.casefold() and "deluxe edition" not in item["title"].casefold():
                continue
            if item:
                found.append(item)
    return found


def reference_book(row, fx, margin):
    cost = (Decimal(str(row["source_price"])) * fx["rate"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {**row, "price": float(cost + margin), "currency": "MXN",
            "price_original": f'USD {row["source_price"]:.2f}',
            "exchange_rate": float(fx["rate"]), "exchange_rate_date": fx["date"],
            "exchange_rate_source": fx["source"], "markup_mxn": float(margin),
            "supplier_availability": True,
            "availability": False, "stock": 1,
            "price_includes_shipping": False,
            "shipping_notes": "Envío a México y total por confirmar antes de pagar.",
            "delivery_estimate": "Fecha de llegada por confirmar", "delivery_dates": [],
            "seller_name": "Barnes & Noble", "seller_url": HOME, "origin_country": "Estados Unidos"}


def reference_margin():
    path = Path(__file__).resolve().parents[1] / "pricing_config.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8")).get("ganancia_envio", 200)
        margin = Decimal(str(raw))
        return margin if margin.is_finite() and 0 <= margin <= 10000 else Decimal(200)
    except (OSError, ValueError, TypeError, AttributeError, InvalidOperation):
        return Decimal(200)


def persist_references(rows, query, save=None, fx=None):
    if not rows:
        return 0
    if save is None:
        from firestore_catalog import persist_catalog_books
        save = persist_catalog_books
    if fx is None:
        from scrappers.scrapperAbeBooks import exchange_rate
        fx = exchange_rate()
    margin = reference_margin()
    books = [reference_book(row, fx, margin) for row in rows]
    count = save(books, query)
    if count != len(books):
        raise RuntimeError(f"Firebase confirmó {count} de {len(books)} fichas de Barnes & Noble.")
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", nargs="?")
    parser.add_argument("--max-results", type=int, default=MAX_RESULTS)
    parser.add_argument("--pause", type=float, default=MIN_PAUSE)
    parser.add_argument("--dry-run", action="store_true", help="Consulta sin escribir en Firebase.")
    args = parser.parse_args()
    if not args.query or not args.query.strip():
        parser.error("Se requiere una búsqueda concreta; no se recorre el catálogo completo.")
    progress = ScanCheckpoint([args.query])
    for index, query in progress.pending():
        try:
            rows = search(query, args.max_results, args.pause)
            progress.state["seller_candidates"] = rows
            progress.write()
            saved = 0 if args.dry_run else persist_references(rows, query)
            progress.state["firebase_persisted"] = not args.dry_run
            progress.finish(index, saved=saved)
            print(json.dumps(rows, ensure_ascii=True), flush=True)
        except Exception as error:
            progress.finish(index, error=str(error))
            raise SystemExit(str(error))


if __name__ == "__main__":
    main()
