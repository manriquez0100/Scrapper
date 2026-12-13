"""Valhalla public search and WooCommerce detail pages; physical in-stock books."""
from __future__ import annotations
import argparse
import asyncio
from decimal import Decimal
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

BACKEND_DIR=Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:sys.path.insert(0,str(BACKEND_DIR))

import requests
from bs4 import BeautifulSoup
from catalog_formats import digital_reason
from catalog_pricing import amount
from default_queries import DEFAULT_QUERIES
from firestore_catalog import catalog_writer,persist_catalog_books
from product_images import image_urls
from scraper_checkpoint import ScanCheckpoint,pending_book_urls,skip_book_url,acquire_checkpoint_lock
from scrappers.scrapperGandhi import normalize

HOME='https://libreriavalhalla.com'
SEARCH=HOME+'/wp-json/valhalla/v1/buscar'
SHIPPING_MXN=Decimal('80')  # Published national Correos de México tariff.
_semaphore=asyncio.Semaphore(1)

def safe_url(value):
    parts=urlsplit(urljoin(HOME,str(value or '')))
    if (parts.scheme!='https' or parts.hostname not in ('libreriavalhalla.com','www.libreriavalhalla.com')
        or parts.username or parts.password or parts.port not in (None,443)
        or not re.fullmatch(r'/product/[^/]+/?',parts.path)):
        raise ValueError('El enlace no es una ficha de Librería Valhalla.')
    return urlunsplit(('https','libreriavalhalla.com',parts.path.rstrip('/')+'/','',''))

def listing_urls(data,max_results=15):
    if not isinstance(data,dict) or not isinstance(data.get('items'),list) or not isinstance(data.get('total'),int):
        raise ValueError('Valhalla no devolvió una búsqueda válida.')
    urls=[]
    for item in data['items']:
        if not isinstance(item,dict) or item.get('fuente')!='web':continue
        try:url=safe_url(item.get('url'))
        except ValueError:continue
        if url not in urls:urls.append(url)
        if len(urls)>=max_results:break
    return urls

def _products(value):
    if isinstance(value,list):
        for child in value:yield from _products(child)
    elif isinstance(value,dict):
        kinds=value.get('@type',[])
        if 'Product' in (kinds if isinstance(kinds,list) else [kinds]):yield value
        yield from _products(value.get('@graph',[]))

def parse_product(html,url,ganancia_envio=200):
    canonical=safe_url(url)
    soup=BeautifulSoup(html,'html.parser')
    root=soup.select_one('div.product[id^="product-"]')
    if not root:raise ValueError('No se encontró la ficha del producto de Valhalla.')
    root_classes=set(root.get('class',[]))
    if root_classes & {'virtual','downloadable'}:return None
    summary=root.select_one('.summary') or root
    heading=summary.select_one('h1.product_title')
    if not heading:raise ValueError('La ficha no contiene el título del libro.')
    title=heading.get_text(' ',strip=True)
    structured=None
    for script in soup.select('script[type="application/ld+json"]'):
        try:nodes=list(_products(json.loads(script.string or script.get_text())))
        except (ValueError,TypeError):continue
        for node in nodes:
            main=node.get('mainEntityOfPage') or {}
            target=node.get('url') or (main.get('@id') if isinstance(main,dict) else main)
            try:matches=safe_url(target)==canonical
            except ValueError:matches=False
            if matches:structured=node;break
        if structured:break
    if not structured:raise ValueError('No se pudo verificar la publicación solicitada.')
    facts={}
    for row in root.select('.woocommerce-product-attributes tr'):
        key=row.select_one('th');value=row.select_one('td')
        if key and value:facts[normalize(key.get_text(' ',strip=True))]=value.get_text(' ',strip=True)
    description=root.select_one('#tab-description') or summary.select_one('.woocommerce-product-details__short-description')
    description=description.get_text(' ',strip=True) if description else ''
    category=BeautifulSoup(str(structured.get('category') or ''),'html.parser').get_text(' ',strip=True)
    if re.search(r'papeleria|tarjeta de regalo|playeras|agendas',normalize(category)):return None
    offered_format=facts.get('encuadernacion') or facts.get('formato') or facts.get('tapa') or ''
    if digital_reason({'title':title,'url':canonical,'format':offered_format}):return None
    offers=structured.get('offers') or []
    offers=offers if isinstance(offers,list) else [offers]
    offers=[o for o in offers if isinstance(o,dict) and o.get('priceCurrency')=='MXN'
            and str(o.get('availability','')).lower().endswith('/instock')]
    if not offers:return None
    if summary.select_one('.out-of-stock,.available-on-backorder') or root_classes & {'outofstock','onbackorder'}:return None
    form=summary.select_one('form.cart')
    if not form:return None
    chosen=None;extra_images=[];result_url=canonical
    if 'variations_form' in form.get('class',[]):
        try:variants=json.loads(form.get('data-product_variations',''))
        except (ValueError,TypeError):raise ValueError('No se pudieron verificar las variantes de Valhalla.')
        if not isinstance(variants,list):raise ValueError('Las variantes requieren revisión de disponibilidad.')
        candidates=[]
        for v in variants:
            if not isinstance(v,dict) or any(v.get(k) is not True for k in ('is_in_stock','is_purchasable','variation_is_active','variation_is_visible')):continue
            if v.get('is_virtual') is not False or v.get('is_downloadable') is not False or v.get('backorders_allowed') is not False:continue
            if not isinstance(v.get('variation_id'),int) or v['variation_id']<=0:continue
            attributes=v.get('attributes') or {}
            if not isinstance(attributes,dict):continue
            fmt=' · '.join(str(x) for x in attributes.values())
            if digital_reason({'title':title,'format':fmt}):continue
            cost=amount(v.get('display_price'))
            verified=any(amount(o.get('price'))==cost or (amount(o.get('lowPrice'))<=cost<=amount(o.get('highPrice')) and amount(o.get('lowPrice'))>0) for o in offers)
            if cost and verified:candidates.append((cost,v,fmt))
        if not candidates:return None
        cost,chosen,offered_format=min(candidates,key=lambda x:x[0])
        attributes={k:v for k,v in chosen['attributes'].items() if k.startswith('attribute_') and isinstance(v,str)}
        if not attributes or not all(attributes.values()):return None
        result_url=canonical+'?'+urlencode({**attributes,'variation_id':chosen['variation_id']})
        image=chosen.get('image') or {}
        extra_images=[image.get('full_src'),image.get('url')]
    else:
        # WooCommerce may omit the stock label for products without quantity
        # tracking. InStock metadata plus an enabled purchase button and matching
        # payable price still verify availability; explicit negative states veto it.
        stock=summary.select_one('.stock.in-stock')
        button=form.select_one('button[name="add-to-cart"]')
        if not button or button.has_attr('disabled') or button.get('aria-disabled')=='true' or 'disabled' in button.get('class',[]):return None
        if stock and re.search(r'preventa|pre-venta|sobre pedido|bajo demanda|reservar',normalize(stock.get_text(' ',strip=True))):return None
        price=summary.select_one('p.price')
        payable=(price.select_one('ins') or price) if price else None
        cost=amount(payable.get_text(' ',strip=True)) if payable else Decimal(0)
        if not cost or not any(amount(o.get('price'))==cost for o in offers):return None
        physical=normalize(offered_format+' '+description)
        # WooCommerce adds shipping-taxable only when needs_shipping() is true.
        # This verifies a physical copy even when its binding is not described.
        ships_physical={'product-type-simple','shipping-taxable'}<=root_classes
        if not ships_physical and not re.search(r'pasta|tapa|encuadern|rustica|cartone|libro impreso|ejemplar usado|hardcover|paperback',physical):return None
        if not offered_format:
            match=re.search(r'(?:pasta|tapa)\s+(?:dura|blanda)|rústica|rústico|cartoné|encuadernaci[oó]n[^.]{0,90}',description,re.I)
            offered_format=match.group(0) if match else 'Libro físico'
    gallery=root.select_one('.woocommerce-product-gallery')
    photos=[a.get('href') for a in gallery.select('.woocommerce-product-gallery__image a[href]')] if gallery else []
    images=image_urls([extra_images,photos,structured.get('image',[])],HOME)
    margin=Decimal(str(ganancia_envio))
    if not margin.is_finite() or margin<0:raise ValueError('El margen debe ser positivo o cero.')
    author=facts.get('autor') or facts.get('autores') or ''
    if not author and ' – ' in title:title,author=title.rsplit(' – ',1)
    return {'title':title,'author':author or 'No disponible','editorial':facts.get('editorial','No disponible'),
        'format':offered_format,'pages':facts.get('paginas',''),'isbn':facts.get('isbn',''),
        'category':category or 'Libros','description':description[:2500],
        'source':'valhalla','url':result_url,'availability':True,'stock':1,
        'source_price':float(cost),'source_currency':'MXN','price_original':f'MXN {cost:.2f}',
        'shipping_cost_mxn':float(SHIPPING_MXN),'total_cost_mxn':float(cost+SHIPPING_MXN),
        'markup_mxn':float(margin),'price':float(cost+SHIPPING_MXN+margin),'currency':'MXN',
        'image_url':images[0] if images else '','image_urls':images,
        'condition':'Usado' if re.search(r'usado|segunda mano',normalize(description)) else 'No disponible',
        'seller_name':'Librería Valhalla','seller_url':HOME,'origin_country':'México',
        'seller_rating':None,'seller_reputation':'No disponible','price_includes_shipping':True,
        'shipping_notes':'Incluye $80 MXN de envío nacional por Correos de México. Otra paquetería requiere cotización.',
        'delivery_estimate':'Fecha de llegada por confirmar','delivery_dates':[]}

class CatalogClient:
    last_request=0
    def __init__(self):
        self.session=requests.Session()
        self.session.headers.update({'User-Agent':'BuenaMemoriaCatalog/1.0','Accept-Language':'es-MX'})
    def get(self,url,**kwargs):
        for _ in range(3):
            parts=urlsplit(url)
            if parts.scheme!='https' or parts.hostname not in ('libreriavalhalla.com','www.libreriavalhalla.com') or parts.username or parts.password or parts.port not in (None,443) or not (parts.path=='/wp-json/valhalla/v1/buscar' or re.fullmatch(r'/product/[^/]+/?',parts.path)):
                raise ValueError('Solo se consultan búsquedas y fichas públicas de Valhalla.')
            delay=max(0,2-(time.monotonic()-CatalogClient.last_request))
            if delay:time.sleep(delay)
            CatalogClient.last_request=time.monotonic()
            response=self.session.get(url,timeout=(10,30),allow_redirects=False,**kwargs)
            if response.is_redirect:
                url=urljoin(url,response.headers.get('Location',''));kwargs.pop('params',None);continue
            response.raise_for_status();response.encoding='utf-8';return response
        raise ValueError('Valhalla devolvió demasiadas redirecciones.')
    def close(self):self.session.close()

def search_valhalla_sync(query,max_results=15,ganancia_envio=200,on_result=None):
    books=[];client=None;lock=None
    try:
        if not str(query).strip():raise ValueError('Escribe un título, autor o tema.')
        maximum=max(1,min(int(max_results),15))
        lock=acquire_checkpoint_lock(BACKEND_DIR/'data'/'valhalla_reader')
        client=CatalogClient()
        data=client.get(SEARCH,params={'q':str(query).strip(),'fuente':'web','pagina':1,'por':maximum}).json()
        for url in pending_book_urls(listing_urls(data,maximum)):
            print(f'[FICHA] Librería Valhalla: {url}',flush=True)
            book=parse_product(client.get(url).text,url,ganancia_envio)
            if not book:
                reason='No se verificó un libro físico disponible con precio coincidente en la ficha.'
                print(f'[OMITIDO] Valhalla: {url} | {reason}',flush=True)
                skip_book_url(url,reason);continue
            if on_result:on_result(book)
            books.append(book)
        return {'results':books}
    except Exception as error:return {'results':books,'error':f'No se pudo consultar Valhalla: {error}'}
    finally:
        if client:client.close()
        if lock:lock.close()

async def search_valhalla(query,**kwargs):
    async with _semaphore:return await asyncio.to_thread(search_valhalla_sync,query,**kwargs)

def main():
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,'reconfigure'):stream.reconfigure(encoding='utf-8',errors='backslashreplace',line_buffering=True)
    parser=argparse.ArgumentParser(description='Valhalla: libros físicos disponibles y envío nacional, MXN.')
    parser.add_argument('queries',nargs='*');parser.add_argument('--limit',type=int,default=20)
    parser.add_argument('--max-results',type=int,default=15);parser.add_argument('--ganancia-envio',type=float,default=200)
    parser.add_argument('--dry-run',action='store_true');args=parser.parse_args()
    if not args.dry_run and not catalog_writer.enabled:raise SystemExit('Firestore no está disponible.')
    progress=ScanCheckpoint((args.queries or DEFAULT_QUERIES)[:max(1,args.limit)])
    for index,query in progress.pending():
        saved=0
        def save_book(book):
            nonlocal saved
            if not args.dry_run:
                count=persist_catalog_books([book],query);progress.record_book(index,book,count);saved+=count
                print(f"[OK] Publicado: {book['title']} | MXN {book['price']:.2f}",flush=True)
        print(f'[{index}/{len(progress.queries)}] Valhalla: {query}',flush=True)
        result=asyncio.run(search_valhalla(query,max_results=args.max_results,ganancia_envio=args.ganancia_envio,on_result=save_book))
        error=result.get('error');progress.finish(index,error=error,saved=saved)
        print(f"[RESUMEN] Libros físicos disponibles: {len(result['results'])}",flush=True)
        if error:print(error,flush=True);raise SystemExit(1)

if __name__=='__main__':main()
