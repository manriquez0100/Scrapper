"""Private seller price editor; reads only selected Firestore documents."""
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
            if store_match:
                ids=[store_match.group(1)]
            elif clean_url(query):
                with cache.connect() as conn:
                    rows=conn.execute('SELECT id,document FROM books').fetchall()
                ids=[identifier for identifier,raw in rows if clean_url(json.loads(raw).get('url',''))==clean_url(query)][:20]
            else:
                ids=[row['id'] for row in cache.page(1,query,rank_titles=True)['books']]
            docs={snap.id:snap for snap in db.get_all([collection().document(identifier) for identifier in ids]) if snap.exists}
            result=[]
            for identifier in ids:
                if identifier not in docs:continue
                book=docs[identifier].to_dict()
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
            try:patch=price_patch(snap.to_dict(),change.price)
            except ValueError as error:raise HTTPException(422,str(error))
            ref.update(patch)
            record={**snap.to_dict(),**patch}
            get_catalog_cache().record(identifier,record)
            from promotions import promotional_price
            seasonal=record.get('promotionId') and float(record.get('promotionPrice') or 0)==float(promotional_price(record))
            return {'id':identifier,'price':float(promotional_price(record)),'regularPrice':record.get('promotionRegularPrice') if seasonal else record.get('retailRegularPrice'),
                    'title':record.get('title','')}
        return await asyncio.to_thread(update)
    return router
