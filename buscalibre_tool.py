from catalog_formats import digital_reason, product_format
from scraper_checkpoint import skip_book_url
"""Buscalibre search tool - thin wrapper around buscalibreUpdating_11.py"""

import sys
import os
import asyncio
import re
from typing import Callable, List, Dict, Any, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Concurrency control: only 1 Selenium search at a time
_search_semaphore = asyncio.Semaphore(1)

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException
from webdriver_manager.chrome import ChromeDriverManager


def setup_chrome_driver():
    chrome_options = Options()
    chrome_options.add_argument('--disable-blink-features=AutomationControlled')
    chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
    chrome_options.add_experimental_option('useAutomationExtension', False)
    chrome_options.add_argument('--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')
    chrome_options.add_argument('--start-maximized')
    service = Service(ChromeDriverManager().install())
    driver = webdriver.Chrome(service=service, options=chrome_options)
    driver.execute_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
    return driver


def extraer_url_libro(producto):
    try:
        selectores = [
            "a[href*='/libro-']",
            "h3.nombre a",
            ".imagen a",
            "a[href*='/product']",
            ".box-producto a"
        ]
        for selector in selectores:
            try:
                enlace = producto.find_element(By.CSS_SELECTOR, selector)
                url = enlace.get_attribute('href')
                if url and ('libro-' in url or 'product' in url):
                    return url
            except:
                continue
        return None
    except:
        return None


def extraer_entrega_buscalibre(driver: webdriver.Chrome) -> Dict[str, Any]:
    """Extract the delivery estimate published on the Buscalibre product page."""
    selectors = [
        ".tiempoEnvio",
        "[class*='tiempoEnvio']",
        "[id*='tiempoEnvio']",
        ".tiempo-envio",
        ".shipping-time",
        ".delivery-time",
        ".envio-tiempo",
        "[class*='shipping']",
        "[class*='delivery']",
        "[data-testid*='delivery']",
        "[data-testid*='shipping']",
    ]
    delivery_keywords = ("entrega", "envío", "envio", "recibe", "llega", "despacho")

    for selector in selectors:
        try:
            for element in driver.find_elements(By.CSS_SELECTOR, selector):
                delivery_text = " ".join(element.text.split())
                if len(delivery_text) < 4 or not any(
                    keyword in delivery_text.lower() for keyword in delivery_keywords
                ):
                    continue

                dates = re.findall(
                    r"\b\d{1,2}\s+de\s+"
                    r"(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|"
                    r"septiembre|octubre|noviembre|diciembre)(?:\s+de\s+\d{4})?\b",
                    delivery_text,
                    flags=re.IGNORECASE,
                )
                return {
                    "delivery_estimate": delivery_text,
                    "delivery_dates": dates,
                }
        except Exception:
            continue

    return {"delivery_estimate": "No disponible", "delivery_dates": []}


def extraer_detalle_libro(driver, url_libro, numero_producto, ganancia_envio: float = 200):
    if not url_libro:
        return None
    try:
        ventana_original = driver.current_window_handle
        driver.switch_to.new_window('tab')
        driver.get(url_libro)
        WebDriverWait(driver, 10).until(EC.presence_of_element_located(
            (By.CSS_SELECTOR, "h1, [class*='tituloProducto'], .product-title")))
        
        info_completa = {}
        
        selectores_nombre = [
            "p.tituloProducto", ".tituloProducto", "p[class*='tituloProducto']",
            "[class*='tituloProducto']", "h1.titulo-libro", "h1[class*='titulo']",
            ".nombre-producto h1", ".product-title h1",
            "h1:not([class*='opinion']):not([class*='review']):not([class*='comentario'])",
            ".libro-info h1", ".producto-titulo", "h1",
            ".titulo:not([class*='opinion']):not([class*='review'])", 
            ".title:not([class*='opinion']):not([class*='review'])",
            ".product-title", ".libro-titulo",
            "[class*='titulo']:not([class*='opinion']):not([class*='review'])",
            "[class*='title']:not([class*='opinion']):not([class*='review'])",
            ".nombre-libro"
        ]
        for selector in selectores_nombre:
            try:
                nombre_element = driver.find_element(By.CSS_SELECTOR, selector)
                nombre = nombre_element.text.strip()
                if (nombre and len(nombre) > 3 and 
                    not any(palabra in nombre.lower() for palabra in [
                        'opinion', 'review', 'comentario', 'reseña', 'crítica', 
                        'valoración', 'calificación', 'rating', 'puntuación'
                    ]) and
                    not nombre.lower().startswith('opiniones') and
                    not nombre.lower().startswith('reseña') and
                    len(nombre) < 200):
                    info_completa['nombre'] = nombre
                    break
            except:
                continue
        if 'nombre' not in info_completa:
            info_completa['nombre'] = f"Libro #{numero_producto}"
        
        from buscalibre_prices import extract_prices
        from catalog_pricing import marketing_price
        prices = extract_prices(driver.page_source)
        if not prices['source_price']:
            # Some pages populate the selected edition after the title appears.
            try:
                WebDriverWait(driver, 3, poll_frequency=.45).until(lambda d: d.execute_script("""
                    const el = document.querySelector('.opcionPrecio.selected .ped, #detallePrecio [itemprop="price"], #detallePrecio .precio-final');
                    return el && /[1-9]/.test(el.content || el.textContent);
                """))
            except TimeoutException:
                pass
            prices = extract_prices(driver.page_source)
            if not prices['source_price'] and driver.find_elements(
                    By.CSS_SELECTOR, 'link[itemprop="availability"][href$="/OutOfStock"], #detallePrecio .agotado'):
                skip_book_url(url_libro, 'Ejemplar agotado en BuscaLibre.')
                driver.close()
                driver.switch_to.window(ventana_original)
                return None
        cost = prices['source_price']
        info_completa.update(prices)
        # price_original remains the supplier cost, never the crossed list price.
        info_completa['precio_original'] = f"$ {cost:,.2f}" if cost else "Precio no disponible"
        info_completa['precio_actual'] = info_completa['precio_original']
        info_completa['precio_con_envio'] = (
            marketing_price(cost + ganancia_envio, cost) if cost else 'No disponible'
        )

        selectores_imagen = [
            ".imagen-producto img", ".product-image img", ".libro-imagen img",
            ".cover img", ".portada img", "img[src*='cover']", "img[src*='libro']",
            ".imagen-grande img", "img[alt*='portada']"
        ]
        url_imagen_hq = None
        for selector in selectores_imagen:
            try:
                img_element = driver.find_element(By.CSS_SELECTOR, selector)
                url_imagen_hq = img_element.get_attribute('src') or img_element.get_attribute('data-src')
                if url_imagen_hq and ('jpg' in url_imagen_hq.lower() or 'png' in url_imagen_hq.lower() or 'jpeg' in url_imagen_hq.lower()):
                    if any(size in url_imagen_hq for size in ['large', 'big', 'full', 'original', '_l', '_xl']):
                        info_completa['url_imagen_hq'] = url_imagen_hq
                        break
                    elif not info_completa.get('url_imagen_hq'):
                        info_completa['url_imagen_hq'] = url_imagen_hq
            except:
                continue
        
        selectores_ficha = [
            ".ficha .row", ".metadata .row", ".book-details .row",
            ".product-details .row", "[class*='ficha'] .row", "[class*='metadata'] .row"
        ]
        autor = "No disponible"
        editorial = "No disponible"
        num_paginas = "No disponible"
        for selector_ficha in selectores_ficha:
            try:
                filas = driver.find_elements(By.CSS_SELECTOR, selector_ficha)
                for fila in filas:
                    try:
                        texto_fila = fila.text.lower()
                        if any(palabra in texto_fila for palabra in ['autor', 'author', 'writer', 'escritor']):
                            try:
                                valor_elementos = fila.find_elements(By.CSS_SELECTOR, ".col-xs-7 .box, .col-md-7 .box, .value, .data")
                                if valor_elementos:
                                    valor_autor_element = valor_elementos[0]
                                    link_autor = valor_autor_element.find_elements(By.CSS_SELECTOR, "a.color-primary, a[href*='autor'], a[href*='author']")
                                    if link_autor:
                                        valor_autor = link_autor[0].text.strip()
                                    else:
                                        valor_autor = valor_autor_element.text.strip()
                                    if valor_autor and len(valor_autor) > 1 and valor_autor.lower() != "autor":
                                        autor = valor_autor
                            except:
                                pass
                        if any(palabra in texto_fila for palabra in ['editorial', 'editor', 'publisher']):
                            try:
                                valor_elementos = fila.find_elements(By.CSS_SELECTOR, ".col-xs-7 .box, .col-md-7 .box, .value, .data")
                                if valor_elementos:
                                    valor_editorial = valor_elementos[0].text.strip()
                                    if valor_editorial and len(valor_editorial) > 1 and valor_editorial != "Editorial":
                                        editorial = valor_editorial
                            except:
                                pass
                        if any(palabra in texto_fila for palabra in ['páginas', 'paginas', 'pages', 'número de páginas', 'num páginas']):
                            try:
                                valor_elementos = fila.find_elements(By.CSS_SELECTOR, ".col-xs-7 .box, .col-md-7 .box, .value, .data")
                                if valor_elementos:
                                    valor_paginas = valor_elementos[0].text.strip()
                                    if valor_paginas and any(c.isdigit() for c in valor_paginas):
                                        num_paginas = valor_paginas
                            except:
                                pass
                    except:
                        continue
                if autor != "No disponible" and editorial != "No disponible" and num_paginas != "No disponible":
                    break
            except:
                continue
        info_completa['autor'] = autor
        info_completa['editorial'] = editorial
        info_completa['num_paginas'] = num_paginas
        
        try:
            selectores_desc = [".descripcion", ".description", ".product-description", "[class*='descripcion']", "[class*='description']"]
            for sel in selectores_desc:
                try:
                    elem = driver.find_element(By.CSS_SELECTOR, sel)
                    desc = elem.text.strip()
                    if desc and len(desc) > 10:
                        info_completa['descripcion'] = desc[:500]
                        break
                except:
                    continue
        except:
            pass
        if 'descripcion' not in info_completa:
            info_completa['descripcion'] = "No disponible"

        info_completa.update(extraer_entrega_buscalibre(driver))
        
        info_completa['url_libro'] = driver.current_url or url_libro
        info_completa['formato'] = product_format(driver.page_source, 'buscalibre') or 'No disponible'
        
        driver.close()
        driver.switch_to.window(ventana_original)
        if digital_reason(info_completa):
            skip_book_url(url_libro, 'Libro digital excluido del catálogo.')
            return None
        return info_completa
    except Exception as e:
        print(f"Error extrayendo detalle: {e}")
        try:
            if driver.current_window_handle != ventana_original:
                driver.close()
            driver.switch_to.window(ventana_original)
        except:
            pass
        return None


from scraper_checkpoint import pending_book_urls


def search_buscalibre_sync(
    query: str,
    max_results: int=15,
    ganancia_envio: float = 200,
    on_result: Optional[Callable[[Dict[str, Any]], None]] = None,
    first_valid: bool = False,
) -> Dict[str, Any]:
    """Search BuscaLibre and optionally publish each completed product immediately."""
    http_only = os.getenv('SCRAPER_HTTP_ONLY') == '1'
    if http_only or os.getenv('SCRAPER_QUOTE_MODE') == '1':
        from buscalibre_quotes import search_quote
        return search_quote(query, max_results, ganancia_envio, on_result, setup_chrome_driver, http_only)
    from scraper_session import acquire, release
    driver = acquire(setup_chrome_driver)
    results = []
    try:
        from scraper_checkpoint import saved_plan
        urls = saved_plan()
        if not urls:
            driver.get("https://www.buscalibre.com.mx/")
            wait = WebDriverWait(driver, 15)
            selectors = "#inputSearch, input[name='q'], input[type='search'], input[placeholder*='Buscar'], input[class*='search']"
            search_box = wait.until(lambda d: next((el for el in d.find_elements(By.CSS_SELECTOR, selectors)
                                                    if el.is_displayed() and el.is_enabled()), False))
            search_box.clear()
            search_box.send_keys(query)
            buttons = driver.find_elements(By.ID, 'botonBuscarHeader')
            if buttons and buttons[0].is_displayed() and buttons[0].is_enabled():
                buttons[0].click()
            else:
                search_box.submit()
            products = wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, ".box-producto")))[:max_results]
            # One WebDriver round trip for the entire results page.
            urls = driver.execute_script("""
                return arguments[0].map(card => card.querySelector(
                    'a[href*="/libro-"],a[href*="/product"]')?.href || null)
            """, products)
            urls = [url or extraer_url_libro(card) for card, url in zip(products, urls)]
            if not any(urls):
                return {"results": [], "error": "No se pudieron validar los enlaces de BuscaLibre."}
        for i, url in enumerate(pending_book_urls([u for u in urls if u]), 1):
            try:
                if not url:
                    continue
                detail = extraer_detalle_libro(driver, url, i, ganancia_envio)
                if not detail:
                    continue
                available = detail.get('precio_con_envio', 'No disponible') != 'No disponible'
                book = {
                    "title": detail.get('nombre', 'No disponible'),
                    "author": detail.get('autor', 'No disponible'),
                    "price": detail.get('precio_con_envio', 'No disponible'),
                    "price_original": detail.get('precio_original', 'No disponible'),
                    "source_price": detail.get('source_price', 0),
                    "supplier_list_price": detail.get('supplier_list_price', 0),
                    "markup_mxn": ganancia_envio,
                    "source": "buscalibre",
                    "currency": "MXN",
                    "availability": available,
                    "price_includes_shipping": available,
                    "url": detail.get('url_libro', ''),
                    "image_url": detail.get('url_imagen_hq', ''),
                    "editorial": detail.get('editorial', 'No disponible'),
                    "format": detail.get('formato', 'No disponible'),
                    "pages": detail.get('num_paginas', 'No disponible'),
                    "description": detail.get('descripcion', 'No disponible'),
                    "delivery_estimate": detail.get('delivery_estimate', 'No disponible'),
                    "delivery_dates": detail.get('delivery_dates', []),
                }
                results.append(book)

                # The product page has now been read completely.  Notify the
                # caller before moving to the next page so catalog persistence
                # never has to wait for the entire search batch.
                if on_result:
                    try:
                        on_result(book)
                    except Exception as callback_error:
                        print(f"Error publishing product {i}: {callback_error}")
                if (first_valid(book) if callable(first_valid) else first_valid) and (book.get('availability') and book.get('price_includes_shipping')
                                    and book.get('delivery_estimate') not in (None, '', 'No disponible')
                                    and book.get('format') not in (None, '', 'No disponible')):
                    break
            except Exception as e:
                print(f"Error extracting product {i}: {e}")
                continue
    except Exception as e:
        return {"results": [], "error": str(e)}
    finally:
        release(driver)
    return {"results": results}


async def search_buscalibre(
    query: str,
    max_results: int=15,
    ganancia_envio: float = 200,
    on_result: Optional[Callable[[Dict[str, Any]], None]] = None,
    first_valid: bool = False,
) -> Dict[str, Any]:
    async with _search_semaphore:
        try:
            # Add 120 second timeout to prevent hanging
            return await asyncio.wait_for(
                asyncio.to_thread(search_buscalibre_sync, query, max_results, ganancia_envio, on_result, first_valid),
                timeout=None if os.getenv("SCRAPER_PROGRESS_FILE") else 120.0
            )
        except asyncio.TimeoutError:
            return {"results": [], "error": "Search timed out after 120 seconds"}
        except Exception as e:
            return {"results": [], "error": f"Search error: {str(e)}"}


if __name__ == "__main__":
    import json
    result = asyncio.run(search_buscalibre("El Kybalion", max_results=3))
    print(json.dumps(result, ensure_ascii=False, indent=2))
