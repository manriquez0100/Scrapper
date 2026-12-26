"""Operator-reviewed product URL imports. Preview never writes to Firebase."""
import asyncio
import json
import re
import threading
from queue import Queue
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, FiniteFloat, field_validator
from product_images import marketplace_images
from catalog_formats import digital_reason, product_format
from catalog_pricing import marketing_price, RULE_VERSION
from mercadolibre import extraer_desde_html
from mercadolibre_shipping import delivery_from_product, shipping_allowance
from scraper_checkpoint import atomic_json, read_checkpoint

HOSTS = {'www.mercadolibre.com.mx', 'mercadolibre.com.mx', 'articulo.mercadolibre.com.mx'}


def product_url(value):
    parts = urlsplit(value.strip())
    if (parts.scheme != 'https' or parts.hostname not in HOSTS or parts.username or parts.password
        or parts.port not in (None,443) or not re.search(r'MLM(?:U)?-?\d{5,}',parts.path,re.I)):
        raise ValueError('Pega el enlace HTTPS de una publicación de Mercado Libre México.')
    return urlunsplit(('https',parts.netloc,parts.path,parts.query,''))


def preview_product(html, url, margin):
    """Parse the page actually rendered in Chrome; never fabricate missing prices."""
    soup=BeautifulSoup(html,'html.parser')
    data=extraer_desde_html(html,url)
    details={}
    for row in soup.select('tr'):
        label=row.select_one('th, [role="rowheader"]')
        cells=row.select('td')
        if label and cells:details[label.get_text(' ',strip=True).lower()]=cells[-1].get_text(' ',strip=True)
    fmt=product_format(html,'mercadolibre') or details.get('formato del libro') or details.get('tapa del libro') or details.get('tipo de tapa') or ''
    if digital_reason({'title':data.get('nombre'),'format':fmt,'url':url}):
        raise ValueError('Esta publicación corresponde a un libro digital. Solo se importan libros físicos.')
    try:cost=float(str(data.get('precio') or '').replace(',',''))
    except ValueError:cost=0
    # Client-rendered prices are sometimes absent from JSON-LD.
    if not cost:
        node=soup.select_one('.ui-pdp-price__second-line .andes-money-amount, .ui-pdp-price__second-line .price-tag')
        if node:
            fraction=node.select_one('.andes-money-amount__fraction, .price-tag-fraction')
            cents=node.select_one('.andes-money-amount__cents, .price-tag-cents')
            if fraction:
                value=re.sub(r'[^0-9]','',fraction.get_text())
                if value:cost=float(value)+(float(re.sub(r'[^0-9]','',cents.get_text()) or '0')/100 if cents else 0)
    if not data.get('nombre') or not cost or data.get('moneda','MXN')!='MXN':return None
    delivery, free_shipping = delivery_from_product(html, data.get('envio',''))
    shipping = shipping_allowance(free_shipping)
    images=marketplace_images([data.get('url_imagen',''),data.get('image_urls',[])],url)[:20]
    book={'actual_photo':False,'url':url,'title':data.get('nombre','')[:500],
          'author':details.get('autor',data.get('autor',''))[:250],
          'editorial':details.get('editorial del libro',details.get('editorial',data.get('editorial','')))[:250],
          'format':fmt or 'Libro físico','description':data.get('descripcion','')[:15000],
          'delivery_estimate':delivery,'condition':data.get('condicion',''),
          'cost':cost,'shipping':shipping,'margin':margin,'price':marketing_price(cost+shipping+margin,cost+shipping),
          'image_url':images[0] if images else '', 'image_urls':images}
    return {'mode':'automatic','book':book,'warnings':['El precio propuesto incluye $100 de envío si la ficha no indica envío gratis. Revisa el costo real y la disponibilidad antes de guardar.']}


class PreviewInput(BaseModel):
    url:str=Field(min_length=10,max_length=2500)


class ImportBook(BaseModel):
    title:str=Field(min_length=2,max_length=500)
    author:str=Field(default='',max_length=250)
    editorial:str=Field(default='',max_length=250)
    format:str=Field(default='Libro físico',min_length=2,max_length=100)
    description:str=Field(default='',max_length=15000)
    edition:str=Field(default='',max_length=150)
    year:str=Field(default='',pattern=r'^(?:[0-9]{4})?$')
    isbn:str=Field(default='',max_length=30)
    actual_photo:bool=False
    delivery_estimate:str=Field(min_length=3,max_length=500)
    cost:FiniteFloat=Field(gt=0,le=1000000)
    shipping:FiniteFloat=Field(default=0,ge=0,le=100000)
    margin:FiniteFloat=Field(default=150,ge=0,le=100000)
    price:FiniteFloat=Field(gt=0,le=1000000)
    image_url:str=Field(default='',max_length=2500)
    image_urls:list[str]=Field(default_factory=list,max_length=20)
    condition:str=Field(default='',max_length=100)

    @field_validator('image_urls', mode='before')
    @classmethod
    def clean_gallery(cls, value):
        # Previously opened previews can still contain duplicate sizes and logos.
        # Normalize those before applying the 20-photo model constraint.
        if not isinstance(value, list):
            raise ValueError('La galería debe ser una lista de enlaces de imágenes.')
        if len(value)>500:
            raise ValueError('La galería contiene demasiados enlaces. Vuelve a consultar la publicación.')
        return marketplace_images(value)[:20]


class ConfirmInput(BaseModel):
    preview_id:str=Field(pattern=r'^[a-f0-9]{32}$')
    book:ImportBook
    physical_confirmed:bool=False
    availability_confirmed:bool=False


def import_router(persist, folder=None, margin_provider=lambda:150, reader=None):
    folder=Path(folder or Path(__file__).parent/'data'/'catalog-imports')
    lock=threading.Lock()
    from catalog_import_browser import ChromeProductReader
    reader=reader or ChromeProductReader(preview_product,product_url)
    queue=Queue()
    events={}
    worker=[None]
    shutting_down=threading.Event()

    @asynccontextmanager
    async def lifespan(_app):
        try:yield
        finally:
            shutting_down.set()
            for event in list(events.values()):event.set()
            queue.put(None)
            if worker[0]:await asyncio.to_thread(worker[0].join,40)

    router=APIRouter(prefix='/catalog/import/mercadolibre',tags=['Importar libros'],lifespan=lifespan)

    def run():
        try:
            while not shutting_down.is_set():
                identifier=queue.get()
                if identifier is None:break
                cancelled=events[identifier]
                path=folder/(identifier+'.json')
                def update(status,message):
                    with lock:
                        current=read_checkpoint(path)
                        if current.get('status') in ('saved','cancelled'):return
                        atomic_json(path,{**current,'status':status,'message':message})
                try:
                    if cancelled.is_set():continue
                    job=read_checkpoint(path)
                    result=reader.read(job['request_url'],job['margin'],cancelled,update)
                    with lock:
                        latest=read_checkpoint(path)
                        if not cancelled.is_set() and result:
                            atomic_json(path,{**latest,**result,'status':'draft','message':'Ficha extraída. Revisa los datos antes de guardar.'})
                except Exception as error:
                    update('error',str(error).split('\n')[0][:500])
                finally:
                    with lock:events.pop(identifier,None)
                    queue.task_done()
        finally:reader.close()

    def enqueue(identifier):
        # Caller holds the preview lock. One browser serializes all URL reads.
        if identifier in events:return
        events[identifier]=threading.Event()
        queue.put(identifier)
        if worker[0] is None or not worker[0].is_alive():
            worker[0]=threading.Thread(target=run,name='catalog-url-reader',daemon=True)
            worker[0].start()

    def path_for(identifier):
        if not re.fullmatch(r'[a-f0-9]{32}',identifier):raise HTTPException(422,'Revisión inválida.')
        return folder/(identifier+'.json')

    @router.post('/preview')
    async def preview(body:PreviewInput):
        try:url=product_url(body.url)
        except ValueError as error:raise HTTPException(422,str(error))
        with lock:
            for active_id in events:
                current=read_checkpoint(folder/(active_id+'.json'))
                if current.get('request_url')==url and current.get('status')!='cancelled':return current
        identifier=uuid4().hex
        payload={'preview_id':identifier,'request_url':url,'margin':float(margin_provider()),
                 'created_at':datetime.now(timezone.utc).isoformat(),'status':'queued','mode':'loading',
                 'book':None,'warnings':[],'message':'Publicación en cola para leerla en Chrome…'}
        with lock:
            atomic_json(folder/(identifier+'.json'),payload)
            enqueue(identifier)
        return payload

    @router.get('/preview/{identifier}')
    async def status(identifier:str):
        with lock:
            path=path_for(identifier)
            job=read_checkpoint(path)
            if not job:raise HTTPException(404,'Revisión no encontrada.')
            if job.get('status')=='draft' and job.get('book'):
                book=job['book']
                # Drafts created before edition and photo verification remain editable.
                for field in ('actual_photo','year','edition','isbn'):
                    book.setdefault(field,ImportBook.model_fields[field].default)
                images=marketplace_images([book.get('image_url',''),book.get('image_urls',[])])[:20]
                if images!=book.get('image_urls'):
                    job['book']={**book,'image_urls':images,'image_url':images[0] if images else ''}
                    atomic_json(path,job)
            if job.get('mode')=='manual_required':
                previous=job.get('book') or {}
                job.update(request_url=product_url(previous['url']),margin=float(previous.get('margin',margin_provider())),
                    status='queued',mode='loading',book=None,warnings=[],message='Retomando la extracción automática en Chrome…')
                atomic_json(path,job)
            if job['status'] in ('queued','opening_browser','reading','waiting_verification'):
                enqueue(identifier)
            return job

    @router.post('/preview/{identifier}/retry')
    async def retry(identifier:str):
        with lock:
            path=path_for(identifier);job=read_checkpoint(path)
            if not job:raise HTTPException(404,'Revisión no encontrada.')
            if job['status']=='saved':return job
            if identifier not in events:
                job.update(status='queued',message='Retomando la lectura en Chrome…')
                atomic_json(path,job);enqueue(identifier)
            return job

    @router.post('/preview/{identifier}/cancel')
    async def cancel(identifier:str):
        with lock:
            path=path_for(identifier);job=read_checkpoint(path)
            if not job:raise HTTPException(404,'Revisión no encontrada.')
            if identifier in events:events[identifier].set()
            if job['status']!='saved':
                job.update(status='cancelled',message='Consulta cancelada; no se guardó el libro.')
                atomic_json(path,job)
            return job

    def confirm_sync(body):
        with lock:
            path=folder/(body.preview_id+'.json')
            preview=read_checkpoint(path)
            if not preview:raise HTTPException(404,'La revisión ya no existe. Vuelve a pegar el enlace.')
            if preview.get('status')=='saved':return preview['result']
            if preview.get('status')!='draft' or preview.get('mode')!='automatic' or not preview.get('book'):
                raise HTTPException(409,'Espera a que Chrome termine de extraer la ficha.')
            if (datetime.now(timezone.utc)-datetime.fromisoformat(preview['created_at'])).total_seconds()>86400:
                raise HTTPException(409,'La revisión tiene más de 24 horas. Vuelve a consultar la publicación.')
            if not body.physical_confirmed or not body.availability_confirmed:
                raise HTTPException(422,'Confirma que es un libro físico y que está disponible.')
            book=body.book.model_dump()
            book['title']=book['title'].strip()
            if len(book['title'])<2:raise HTTPException(422,'Escribe el título del libro.')
            book['delivery_estimate']=book['delivery_estimate'].strip()
            if len(book['delivery_estimate'])<3:raise HTTPException(422,'Escribe una llegada estimada válida.')
            if digital_reason(book):raise HTTPException(422,'No se pueden guardar ebooks, Kindle ni audiolibros.')
            cost=round(book['cost']+book['shipping'],2)
            if book['price']<=cost:raise HTTPException(422,'El precio de venta debe superar el costo del libro y su envío.')
            images=list(dict.fromkeys([book['image_url'],*book['image_urls']]))
            images=[u.strip() for u in images if u.strip()]
            if any(urlsplit(u).scheme!='https' or not urlsplit(u).hostname or urlsplit(u).username for u in images):
                raise HTTPException(422,'Las imágenes deben tener enlaces HTTPS válidos.')
            if book['actual_photo'] and not book['image_url'].strip():
                raise HTTPException(422,'Agrega el enlace de la fotografía del ejemplar.')
            payload={**book,'source':'mercadolibre','url':product_url(preview['book']['url']),
                'currency':'MXN','availability':True,'stock':1,'source_price':book['cost'],'source_currency':'MXN',
                'total_cost_mxn':cost,'shipping_cost_mxn':book['shipping'],'markup_mxn':book['margin'],
                'price_includes_shipping':True,'shipping_notes':'Envío a domicilio incluido en el precio publicado.',
                'price_original':f"$ {book['cost']:,.2f}",'image_url':images[0] if images else '',
                'image_urls':images,'pricingRuleVersion':RULE_VERSION,'priceBeforeMarketing':book['price'],
                'price_manually_set':True}
            from firestore_catalog import catalog_document_id
            identifier=catalog_document_id(payload)
            saved_ids = []
            try:count=persist([payload],book['title'],saved_ids=saved_ids)
            except Exception as error:raise HTTPException(503,'No se pudo guardar o publicar la ficha. Reintenta esta misma revisión para completar el proceso sin duplicarla.') from error
            if not count:raise HTTPException(422,'La ficha no se guardó; revisa el formato y los datos.')
            result={'status':'saved','id':saved_ids[0] if saved_ids else identifier,'title':book['title'],'price':book['price']}
            atomic_json(path,{**preview,'book':{**preview['book'],**book},'status':'saved','result':result})
            return result

    @router.post('/confirm')
    async def confirm(body:ConfirmInput):return await asyncio.to_thread(confirm_sync,body)
    return router
