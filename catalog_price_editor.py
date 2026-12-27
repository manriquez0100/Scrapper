"""Private seller price editor; local discovery, authoritative price check at save."""
import asyncio
import json
import os
import re
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from urllib.parse import urlsplit, urlunsplit
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

class PriceChange(BaseModel):
    price: float = Field(gt=0, le=10000000)
    expectedPrice: float | None = Field(default=None, ge=0)

def adjusted_regular(new_sale, old_sale, old_regular):
    """Keep the existing discount ratio, rounded up so regular stays above offer."""
    result=(Decimal(str(new_sale))*Decimal(str(old_regular))/Decimal(str(old_sale))).quantize(Decimal('.01'),rounding=ROUND_CEILING)
    return float(result)

def price_patch(book, amount, now=None):
    from catalog_campaigns import retail_price
    from promotions import CAMPAIGN, END, promotional_price, catalog_cost
    now=now or datetime.now(timezone.utc)
    price=round(float(amount),2)
    cost=catalog_cost(book)
    if cost is not None and Decimal(str(price))<cost:
        raise ValueError(f'El precio de venta no puede ser menor al costo registrado (${cost}).')
    retail_sale=book.get('retailOfferPrice')
    retail_regular=book.get('retailRegularPrice')
    try:
        start=datetime.fromisoformat(book.get('retailOfferStartedAt',''))
        end=datetime.fromisoformat(book.get('retailOfferExpiresAt',''))
        retail_active=start<=now<end and 0<float(retail_sale)<float(retail_regular)
    except (TypeError,ValueError):retail_active=False
    base=retail_price(book,now)
    seasonal_active=(book.get('promotionId')==CAMPAIGN and book.get('promotionExpiresAt')==END
                     and float(promotional_price(book,now))==float(book.get('promotionPrice') or 0)
                     and float(book.get('promotionPrice') or 0)<base)
    patch={'manualPriceOverride':True,'updatedAt':now.isoformat()}
    if seasonal_active:
        if not price.is_integer() or int(price)%100!=99:
            raise ValueError('La oferta navideña debe conservar un precio terminado en 99.')
        regular=adjusted_regular(price,book['promotionPrice'],base)
        patch.update(price=regular,promotionPrice=int(price),promotionRegularPrice=regular,
                     promotionDiscount=int((1-price/regular)*100))
        if retail_active:
            patch.update(retailOfferPrice=regular,retailRegularPrice=adjusted_regular(regular,retail_sale,retail_regular))
    elif retail_active:
        patch.update(price=price,retailOfferPrice=price,
                     retailRegularPrice=adjusted_regular(price,retail_sale,retail_regular))
    else:
        patch['price']=price
        if book.get('retailOfferExpiresAt') and retail_regular:patch['retailRegularPrice']=price
    return patch

def price_editor_router(db):
    router = APIRouter(prefix='/catalog/price-editor', tags=['Editor de precios'])
    def collection():
        if db is None: raise HTTPException(503, 'Firebase no disponible.')
        return db.collection(os.getenv('FIREBASE_CATALOG_COLLECTION', 'books'))
    def clean_url(value):
        try:
            parsed=urlsplit(value.strip())
            return urlunsplit((parsed.scheme.lower(),parsed.netloc.lower(),parsed.path.rstrip('/'),'','')) if parsed.scheme in ('http','https') else ''
        except ValueError:return ''
    @router.get('')
    async def search(query: str = ''):
        query=query.strip()
        if len(query)<2: raise HTTPException(422,'Escribe al menos dos caracteres.')
        from catalog_cache import get_catalog_cache
        cache=get_catalog_cache()
        def find():
            from promotions import promotional_price
            store_match=re.search(r'/libro/([A-Za-z0-9_-]{1,100})/?',query) if clean_url(query) else None
            collection_name = os.getenv('FIREBASE_CATALOG_COLLECTION', 'books')
            scope = cache.state('scope')
            if db is not None and scope and scope != f'{db.project}/{collection_name}':
                raise HTTPException(503,'La copia local corresponde a otro catálogo.')
            if store_match:
                identifier=store_match.group(1)
                book=cache.book(identifier)
                if not book and db is not None:
                    snap=collection().document(identifier).get(timeout=10,retry=None)
                    if snap.exists:
                        book={**snap.to_dict(),'id':identifier}
                        cache.record(identifier,book)
                books=[book] if book else []
            elif clean_url(query):
                target=clean_url(query)
                with cache.connect() as conn:
                    # Filter in SQLite instead of loading every book into Python.
                    conn.create_function('listing_url',1,lambda url:clean_url(url or ''))
                    rows=conn.execute('''SELECT id,document FROM books
                        WHERE listing_url(json_extract(document,'$.url'))=? LIMIT 20''',(target,))
                    books=[{**json.loads(raw),'id':identifier} for identifier,raw in rows]
            else:
                books=cache.page(1,query,rank_titles=True)['books']
            result=[]
            for book in books:
                identifier=book['id']
                current=float(promotional_price(book))
                seasonal=book.get('promotionId') and float(book.get('promotionPrice') or 0)==current
                regular=float((book.get('promotionRegularPrice') if seasonal else book.get('retailRegularPrice')) or current)
                result.append({'id':identifier,'title':book.get('title',''),'url':book.get('url',''),'source':book.get('source',''),'price':current,
                               'regularPrice':regular if regular>current else None,'offerType':'navidad' if seasonal else 'automatica' if regular>current else None,
                               'imageUrl':book.get('imageUrl','')})
            return result
        return {'books':await asyncio.to_thread(find)}
    @router.put('/{identifier}')
    async def save(identifier:str, change:PriceChange):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',identifier):raise HTTPException(422,'Libro inválido.')
        from catalog_cache import get_catalog_cache
        ref=collection().document(identifier)
        def update():
            snap=ref.get()
            if not snap.exists:raise HTTPException(404,'Libro no encontrado.')
            from promotions import promotional_price
            current=snap.to_dict()
            if change.expectedPrice is not None and round(float(promotional_price(current)),2)!=round(change.expectedPrice,2):
                get_catalog_cache().record(identifier,current)
                raise HTTPException(409,'El precio cambió. Vuelve a buscar el libro para revisar el valor actualizado.')
            try:patch=price_patch(current,change.price)
            except ValueError as error:raise HTTPException(422,str(error))
            from google.api_core.exceptions import FailedPrecondition
            try:
                ref.update(patch,option=db.write_option(last_update_time=snap.update_time))
            except FailedPrecondition as exc:
                raise HTTPException(409,'La ficha cambió mientras editabas. Vuelve a consultarla.') from exc
            record={**current,**patch}
            get_catalog_cache().record(identifier,record)
            seasonal=record.get('promotionId') and float(record.get('promotionPrice') or 0)==float(promotional_price(record))
            return {'id':identifier,'price':float(promotional_price(record)),'regularPrice':record.get('promotionRegularPrice') if seasonal else record.get('retailRegularPrice'),
                    'title':record.get('title','')}
        return await asyncio.to_thread(update)
    return router
