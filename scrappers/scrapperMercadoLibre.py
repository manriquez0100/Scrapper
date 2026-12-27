"""Scraper de libros para Mercado Libre México mediante navegación visible.

Para cotizaciones usa el listado público y abre solo candidatas pertinentes.
Las importaciones manuales conservan la búsqueda desde la portada.
No utiliza API privada ni requiere una cuenta de Mercado Libre.
"""

from __future__ import annotations

import asyncio
import argparse
import json
import os
import random
import re
import sys
import time
from urllib.parse import quote as encode_path
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

# Los módulos compartidos permanecen en la raíz del backend.
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from bs4 import BeautifulSoup
from mercadolibre import SEARCH_URL, _detectar_captcha_o_login, extraer_desde_html, setup_chrome_driver
from default_queries import DEFAULT_QUERIES
from scraper_checkpoint import saved_plan
from catalog_cache import get_catalog_cache
from meli_quotes import evidence, hint, matches, ranked, safe_url, selected_binding, listing_id
from scraper_checkpoint import ScanCheckpoint, pending_book_urls, skip_book_url
from catalog_formats import digital_reason, product_format, mercadolibre_book_evidence
from firestore_catalog import catalog_writer, persist_catalog_books
from mercadolibre_pacing import MercadoLibrePacing, MercadoLibreVerificationRequired
from mercadolibre_shipping import delivery_from_product, shipping_allowance


MERCADOLIBRE_HOME = "https://www.mercadolibre.com.mx/"
_search_semaphore = asyncio.Semaphore(1)


def _pause(minimum: float, maximum: float) -> None:
    """Aplica una pausa variable para reducir la cadencia de consultas."""
    time.sleep(random.uniform(minimum, maximum))


def _enter_search_query(search_box, query: str) -> None:
    """Introduce una búsqueda despacio y con descansos breves entre palabras."""
    for character in query.strip():
        search_box.send_keys(character)
        if character.isspace():
            _pause(0.18, 0.55)
        elif random.random() < 0.09:
            _pause(0.35, 0.95)
        else:
            _pause(0.07, 0.24)
    _pause(0.6, 1.8)
    search_box.send_keys(Keys.ENTER)


def _setup_driver(
    debugger_address: Optional[str],
    user_data_dir: Optional[Path],
    chrome_profile: str,
    use_chrome_profile: bool,
    browser: str,
):
    """Abre un perfil autenticado sólo cuando se solicita explícitamente."""
    if browser == "edge":
        options = EdgeOptions()
        options.add_argument("--start-maximized")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_experimental_option("excludeSwitches", ["enable-automation", "enable-logging"])
        if use_chrome_profile:
            if not user_data_dir or not user_data_dir.is_dir():
                raise RuntimeError("No se encontró el directorio de datos de Edge indicado.")
            options.add_argument(f"--user-data-dir={user_data_dir}")
            options.add_argument(f"--profile-directory={chrome_profile}")
        try:
            return webdriver.Edge(options=options)
        except WebDriverException as error:
            detail = str(error).splitlines()[0]
            raise RuntimeError(f"No se pudo abrir Microsoft Edge para el scraper: {detail}") from error
    if debugger_address:
        return setup_chrome_driver(debugger_address)
    if not use_chrome_profile:
        return setup_chrome_driver()
    if not user_data_dir or not user_data_dir.is_dir():
        raise RuntimeError("No se encontró el directorio de datos de Chrome indicado.")

    options = Options()
    options.add_argument("--start-maximized")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation", "enable-logging"])
    options.add_experimental_option("useAutomationExtension", False)
    options.add_argument(f"--user-data-dir={user_data_dir}")
    options.add_argument(f"--profile-directory={chrome_profile}")
    try:
        driver = webdriver.Chrome(options=options)
    except WebDriverException as error:
        raise RuntimeError(
            "No se pudo abrir el perfil de Chrome. Cierra todas las ventanas de Chrome "
            "o usa una instancia iniciada con --remote-debugging-port=9222."
        ) from error
    driver.execute_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
    return driver


def _parse_price(value: Any) -> float:
    """Convierte los formatos de precio usuales de Mercado Libre a MXN."""
    raw = re.sub(r"[^0-9,.-]", "", str(value or ""))
    if not raw:
        return 0.0
    if "," in raw and "." in raw:
        decimal = "," if raw.rfind(",") > raw.rfind(".") else "."
        raw = raw.replace("." if decimal == "," else ",", "").replace(decimal, ".")
    else:
        raw = raw.replace(",", "")
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _sale_price(cost: float, margin: float) -> float:
    """Keep the gross price; Firestore normalization applies the ending once."""
    return float(cost + max(margin, 0))


def _find_search_box(driver, wait: WebDriverWait):
    selectors = (
        "input.nav-search-input",
        "input[name='as_word']",
        "input[placeholder*='Buscar']",
        "input[type='search']",
    )
    for selector in selectors:
        try:
            return wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, selector)))
        except TimeoutException:
            continue
    return None


def _blocked(driver):
    if _detectar_captcha_o_login(driver):
        return True
    head = driver.execute_script("return (document.body?.innerText || '').trim().slice(0, 130)")
    return any(re.search(r'^(?:(?:error |http )?429\b|too many requests|demasiadas solicitudes)', str(text), re.I)
               for text in (driver.title or '',head))


def _listing_url(query):
    # Preserve accents, ISBN separators and punctuation as path data.
    slug = '-'.join(query.split())
    if not slug or slug in ('.','..'):
        raise ValueError('Falta el título, autor o ISBN.')
    return SEARCH_URL.format(slug=encode_path(slug,safe='-'))


def _quote_urls(driver, query, maximum):
    driver.get(_listing_url(query))
    if _blocked(driver):
        raise MercadoLibreVerificationRequired('Mercado Libre solicitó verificación en el listado.')
    try:
        WebDriverWait(driver, 12).until(lambda d: bool(d.find_elements(By.CSS_SELECTOR,
            '.poly-card, .ui-search-layout__item, .ui-search-rescue, a.poly-component__title')))
    except TimeoutException:
        if _blocked(driver):
            raise MercadoLibreVerificationRequired('Mercado Libre solicitó verificación en el listado.')
        raise RuntimeError('Mercado Libre no mostró la lista de resultados.')
    cards = driver.execute_script("""
        return Array.from(document.querySelectorAll('.poly-card, .ui-search-layout__item')).map(card=>{
            const a=card.querySelector('a.poly-component__title') || card.querySelector('a.ui-search-link, a[href*="/MLM"], a[href*="/up/"]');
            return a && {url:a.href, title:a.innerText || a.title, text:card.innerText};
        }).filter(Boolean)
    """)
    if not any(safe_url(c['url']) for c in cards):
        if _blocked(driver):
            raise MercadoLibreVerificationRequired('Mercado Libre solicitó verificación en el listado.')
        cards = [dict(url=u) for u in _result_urls(driver, 60)]
    urls = ranked(query,cards,maximum)
    print(f'[COTIZACION] Tarjetas={len(cards)} seleccionadas={len(urls)}',flush=True)
    return urls


def _result_urls(driver, max_results: int) -> List[str]:
    """Extrae URLs únicas de las tarjetas que Mercado Libre acaba de mostrar."""
    urls: List[str] = []
    selectors = (
        "a.poly-component__title",
        ".poly-card a[href*='/MLM-']",
        ".ui-search-layout__item a[href*='/MLM-']",
        "a[href*='/MLM-']",
        "a[href*='/up/']",
    )
    for selector in selectors:
        try:
            anchors = driver.find_elements(By.CSS_SELECTOR, selector)
            for anchor in anchors:
                href = (anchor.get_attribute("href") or "").split("?")[0]
                if not href or href in urls or "mercadolibre.com.mx" not in href:
                    continue
                urls.append(href)
                if len(urls) >= max_results:
                    return urls
        except Exception:
            continue
    return urls


def _pages_from_text(text: str) -> str:
    patterns = (
        r"(?:N[uú]mero de p[aá]ginas|P[aá]ginas)\s*[:\-]?\s*(\d{1,5})",
        r"(\d{1,5})\s+p[aá]ginas",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)
    return "No disponible"


def _delivery_from_page(html: str, fallback: str) -> tuple[str, bool]:
    """Read only this product's delivery block; unrelated offers cannot imply free shipping."""
    return delivery_from_product(html, fallback)


def _seller_from_page(driver) -> Dict[str, str]:
    """Extract seller identity and reputation published on the product page."""
    sections = (
        ".ui-pdp-seller__header",
        ".ui-pdp-seller",
        ".ui-seller-data-header",
        ".ui-pdp-seller__info",
    )
    name_selectors = (
        "a.ui-pdp-seller__link-trigger",
        "a.ui-seller-data-header__title",
        "a[href*='/perfil/']",
        "a[href*='/perfil/']",
    )
    for selector in sections:
        try:
            for section in driver.find_elements(By.CSS_SELECTOR, selector):
                section_text = " ".join(section.text.split())
                if not section_text:
                    continue
                seller_name = ""
                seller_url = ""
                for name_selector in name_selectors:
                    try:
                        link = section.find_element(By.CSS_SELECTOR, name_selector)
                        seller_name = " ".join(link.text.split())
                        seller_url = link.get_attribute("href") or ""
                        if seller_name:
                            break
                    except Exception:
                        continue
                lines = [" ".join(line.split()) for line in section.text.splitlines()]
                reputation_lines = [
                    line for line in lines
                    if any(marker in line.lower() for marker in (
                        "reputación", "reputacion", "mercado líder", "mercado lider", "ventas", "vende",
                    ))
                ]
                sales_match = re.search(r"(\d[\d.,]*\+?\s*(?:ventas|vendidos))", section_text, re.IGNORECASE)
                return {
                    "seller_name": seller_name or "No disponible",
                    "seller_reputation": " | ".join(reputation_lines)[:400] or "No disponible",
                    "seller_sales": sales_match.group(1) if sales_match else "No disponible",
                    "seller_url": seller_url,
                }
        except Exception:
            continue
    return {
        "seller_name": "No disponible",
        "seller_reputation": "No disponible",
        "seller_sales": "No disponible",
        "seller_url": "",
    }


def _read_product_page(driver, url: str, margin: float) -> Optional[Dict[str, Any]]:
    """Abre una ficha en una pestaña temporal y la normaliza para el catálogo."""
    original_window = driver.current_window_handle
    opened = False
    try:
        driver.switch_to.new_window('tab')
        opened = True
        driver.get(url)
        try:
            WebDriverWait(driver, 20).until(
                lambda browser: browser.execute_script("return document.readyState") == "complete"
            )
        except TimeoutException:
            pass

        # La ficha de envío puede renderizarse después de document.readyState.
        _pause(1.5, 3.5)

        if _blocked(driver):
            raise MercadoLibreVerificationRequired('Mercado Libre solicitó CAPTCHA al abrir una publicación.')

        page_html = driver.page_source
        soup = BeautifulSoup(page_html,'html.parser')
        extra, sold, stocked, ships = evidence(soup)
        if sold:
            skip_book_url(url, 'Sin existencias.')
            return None
        data = extraer_desde_html(page_html, driver.current_url)
        title = " ".join(data.get("nombre", "").split())
        if not title:
            return None
        offered_format = selected_binding(extra, data, product_format(page_html, "mercadolibre"), title)
        if digital_reason({"url": driver.current_url, "title": title, "format": offered_format}):
            skip_book_url(url, "Libro digital excluido del catálogo.")
            return None
        if not mercadolibre_book_evidence(page_html,{**data,**extra,'format':offered_format}):
            skip_book_url(url, 'La publicación no acredita ser un libro físico.')
            return None
        cost = _parse_price(data.get("precio"))
        delivery, free_shipping = _delivery_from_page(soup, data.get("envio", ""))
        shipping = shipping_allowance(free_shipping)
        total_cost = cost + shipping if cost else 0.0
        final_price = _sale_price(total_cost, margin) if cost else 0.0
        body_text = driver.find_element(By.TAG_NAME, "body").text
        pages = _pages_from_text(body_text)
        if pages == "No disponible":
            pages = _pages_from_text(data.get("descripcion", ""))
        seller = _seller_from_page(driver)
        return {
            "title": title, "format": offered_format or "No disponible",
            "author": data.get("autor", "No disponible"),
            "price": final_price if final_price else "No disponible",
            "source_price": cost, "source_currency": "MXN",
            "total_cost_mxn": total_cost, "shipping_cost_mxn": shipping,
            "price_includes_shipping": True, "markup_mxn": max(margin, 0),
            "shipping_notes": "Envío a domicilio incluido en el precio publicado.",
            "price_original": f"$ {cost:,.0f}" if cost else "No disponible",
            "currency": data.get("moneda", "MXN") or "MXN",
            "availability": bool(cost),
            "url": driver.current_url,
            "image_url": data.get("url_imagen", ""),
            "image_urls": data.get('image_urls', []),
            "editorial": data.get("editorial", "No disponible"),
            "pages": pages,
            "description": data.get("descripcion", "No disponible"),
            "delivery_estimate": delivery,
            "delivery_dates": [],
            "condition": "No disponible",
            **seller,
            **extra,
            "supplier_availability": stocked and cost > 0,
            "confirmed_mx_delivery": ships and safe_url(driver.current_url),
            "source": "mercadolibre",
        }
    except MercadoLibreVerificationRequired:
        raise
    except Exception as error:
        print(f"No se pudo leer la publicación de Mercado Libre: {error}")
        return None
    finally:
        if opened:
            try:
                driver.close()
            except Exception:
                pass
            finally:
                driver.switch_to.window(original_window)


def search_mercadolibre_sync(
    query: str,
    max_results: int=15,
    ganancia_envio: float = 200,
    on_result: Optional[Callable[[Dict[str, Any]], None]] = None,
    debugger_address: Optional[str] = None,
    user_data_dir: Optional[Path] = None,
    chrome_profile: str = "Default",
    use_chrome_profile: bool = False,
    browser: str = "edge",
    quote: bool = False,
) -> Dict[str, Any]:
    """Busca libros escribiendo la consulta en Mercado Libre y lee cada ficha."""
    try:
        with MercadoLibrePacing() as pacing:
            return _search_with_pacing(query, max_results, ganancia_envio, on_result,
                                       debugger_address, user_data_dir, chrome_profile,
                                       use_chrome_profile, browser, pacing, quote)
    except Exception as error:
        return {'results': [], 'error': str(error), 'stop_batch': True,
                'verification_required': isinstance(error, MercadoLibreVerificationRequired)}


def _search_with_pacing(query, max_results, ganancia_envio, on_result, debugger_address,
                        user_data_dir, chrome_profile, use_chrome_profile, browser, pacing, quote=False):
    driver = None
    results: List[Dict[str, Any]] = []
    try:
        pacing.wait(search=True)
        from scraper_session import acquire, release
        def factory():
            return _setup_driver(debugger_address, user_data_dir, chrome_profile, use_chrome_profile, browser)
        driver = factory() if debugger_address or use_chrome_profile else acquire(factory)
        driver.set_page_load_timeout(40)
        # The initial pacing.wait(search=True) pays for the first actual page:
        # product on resume/cache hit, public listing on a cold quote.
        resumed = bool(quote and saved_plan())
        if resumed:
            urls = saved_plan()
        elif quote:
            hit = hint(get_catalog_cache(),query)
            if hit:
                book = _read_product_page(driver,hit[0],ganancia_envio)
                if book and matches(query,book):
                    results.append(book)
                    if on_result and on_result(book):
                        from scraper_checkpoint import complete_quote_plan
                        complete_quote_plan()
                        return {"results":results,"revalidated":True}
                if max_results <= 1:
                    return {"results":results}
                pacing.wait()
            urls = _quote_urls(driver,query,max_results)
            if hit:
                urls = [u for u in urls if listing_id(u) != listing_id(hit[0])][:max_results-1]
        else:
            driver.get(MERCADOLIBRE_HOME)
            if _blocked(driver):
                raise MercadoLibreVerificationRequired('Mercado Libre solicitó CAPTCHA o verificación al entrar.')
            wait = WebDriverWait(driver, 20)
            search_box = _find_search_box(driver, wait)
            if not search_box:
                return {"results": [], "error": "Search box not found"}
            search_box.click()
            _pause(0.35, 1.1)
            pacing.wait()
            _enter_search_query(search_box, query)
            try:
                wait.until(lambda browser: _blocked(browser) or bool(_result_urls(browser, 1)))
            except TimeoutException:
                if _blocked(driver):
                    raise MercadoLibreVerificationRequired('Mercado Libre solicitó CAPTCHA durante la búsqueda.')
                return {"results": [], "error": "Search results not found"}
            if _blocked(driver):
                raise MercadoLibreVerificationRequired('Mercado Libre solicitó CAPTCHA o inicio de sesión.')
            urls = _result_urls(driver, max(max_results, 1))
        pending = pending_book_urls(urls)
        if quote and not pending and not results and not saved_plan():
            return {"results":[],"error":"Sin candidatos verificables en Mercado Libre."}
        for position,url in enumerate(pending):
            if quote and not safe_url(url):
                skip_book_url(url,'Enlace de producto inválido.')
                continue
            if quote and position % 3 == 0:
                print(f'[COTIZACION] Revisando candidatos {position+1} a {min(position+3,len(pending))}',flush=True)
            if not resumed or position:
                pacing.wait()
            book = _read_product_page(driver, url, ganancia_envio)
            if not book:
                continue
            if quote and not matches(query,book):
                skip_book_url(url,'No coincide con la solicitud.')
                continue
            results.append(book)
            if on_result:
                try:
                    confirmed = on_result(book)
                except Exception as callback_error:
                    if quote:
                        raise
                    print(f"No se pudo publicar el libro recién leído: {callback_error}")
                    continue
                if quote and confirmed:
                    from scraper_checkpoint import complete_quote_plan
                    complete_quote_plan()
                    break
        return {"results": results}
    except MercadoLibreVerificationRequired as error:
        pacing.block()
        return {'results': results,
                'error': f'{error} Se conservó el avance. Requiere verificación manual y un descanso antes de reanudar.',
                'stop_batch': True, 'verification_required': True}
    except Exception as error:
        return {"results": results, "error": str(error)}
    finally:
        if driver is not None and not getattr(driver, "_mercadolibre_attached_browser", False):
            release(driver)


async def search_mercadolibre(
    query: str,
    max_results: int=15,
    ganancia_envio: float = 200,
    on_result: Optional[Callable[[Dict[str, Any]], None]] = None,
    debugger_address: Optional[str] = None,
    user_data_dir: Optional[Path] = None,
    chrome_profile: str = "Default",
    use_chrome_profile: bool = False,
    browser: str = "edge",
    quote: bool = False,
) -> Dict[str, Any]:
    """Versión asíncrona protegida para consumir desde FastAPI."""
    async with _search_semaphore:
        try:
            # Request pacing can legitimately take several minutes. An outer
            # timeout left the Selenium thread running after the caller failed.
            return await asyncio.to_thread(
                    search_mercadolibre_sync,
                    query,
                    max_results,
                    ganancia_envio,
                    on_result,
                    debugger_address,
                    user_data_dir,
                    chrome_profile,
                    use_chrome_profile,
                    browser, quote,
            )
        except Exception as error:
            return {"results": [], "error": f"Search error: {error}"}


def main() -> None:
    """Ejecuta una búsqueda manual desde la terminal para verificar el scraper."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Busca libros en Mercado Libre México con navegación visible.")
    parser.add_argument("queries", nargs="*", help="Libros, autores o temas a buscar.")
    parser.add_argument("--quote", action="store_true")
    parser.add_argument("--limit", type=int, default=20, help="Máximo de consultas predeterminadas a procesar.")
    parser.add_argument("--max-results", type=int, default=15, help="Máximo de publicaciones a leer por consulta.")
    parser.add_argument("--ganancia-envio", type=float, default=200.0, help="Margen agregado al precio en MXN.")
    parser.add_argument("--browser", choices=("chrome", "edge"), default="edge", help="Navegador a usar (por defecto: edge).")
    parser.add_argument("--chrome-debugger-address", help="Chrome remoto, por ejemplo 127.0.0.1:9222.")
    parser.add_argument("--usar-perfil-navegador", "--usar-perfil-chrome", dest="use_browser_profile", action="store_true", help="Usa el perfil autenticado del navegador; ciérralo antes de ejecutarlo.")
    parser.add_argument(
        "--chrome-user-data-dir",
        type=Path,
        help="Directorio User Data del navegador; se infiere según --browser si se omite.",
    )
    parser.add_argument("--chrome-profile", default="Default", help="Perfil del navegador a usar (por defecto: Default).")
    args = parser.parse_args()
    default_user_data = "Microsoft/Edge/User Data" if args.browser == "edge" else "Google/Chrome/User Data"
    user_data_dir = args.chrome_user_data_dir or (Path(os.getenv("LOCALAPPDATA", "")) / default_user_data)
    queries = args.queries or DEFAULT_QUERIES
    queries = queries[:max(args.limit, 1)]
    progress = ScanCheckpoint(queries)
    queries = progress.queries
    searches = []
    for index, query in progress.pending():
        print(f"[{index}/{len(queries)}] Buscando: {query}")

        saved_count = 0

        def save_book(book: Dict[str, Any]) -> None:
            """Publica cada ficha al catálogo sin esperar al resto de resultados."""
            nonlocal saved_count
            if not getattr(catalog_writer, "enabled", False):
                print("[AVISO] Firebase no está disponible; no se guardó la ficha.")
                return
            ids = []
            saved = persist_catalog_books([{**book, "source": "mercadolibre"}], query, saved_ids=ids)
            progress.record_book(index,book,saved)
            saved_count += saved
            if args.quote and saved and ids:
                from meli_quotes import confirm
                if confirm(get_catalog_cache(), query, book, ids[0]):
                    print('[COTIZACION] Ejemplar verificado.',flush=True)
                    return True
            print(f"[OK] Publicado en Firebase: {book.get('title', 'Libro sin título')}")

        result = asyncio.run(
            search_mercadolibre(
                query,
                max_results=max(args.max_results, 1),
                ganancia_envio=max(args.ganancia_envio, 0),
                on_result=save_book,
                debugger_address=args.chrome_debugger_address,
                user_data_dir=user_data_dir,
                chrome_profile=args.chrome_profile,
                use_chrome_profile=args.use_browser_profile,
                browser=args.browser, quote=args.quote,
            )
        )
        searches.append({"query": query, "saved_to_firebase": saved_count, **result})
        error = result.get('error') or ('Se encontraron libros, pero no se guardaron en Firebase.' if result.get('results') and not saved_count else None)
        progress.finish(index, error=error, saved=saved_count)
        if result.get('stop_batch') or "captcha" in str(result.get("error", "")).lower():
            print("[AVISO] Mercado Libre solicitó verificación; se detiene el lote para no insistir.")
            break
        # The shared limiter enforces the interval across CLI/API processes and
        # restarts, including the first query after resuming a checkpoint.
    print(json.dumps({"searches": searches}, ensure_ascii=False, indent=2))
    if any(search.get('error') for search in searches) or not any(search.get("results") for search in searches):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
