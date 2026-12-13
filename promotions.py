"""Seasonal catalog prices, shared by administration and local checkout."""
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
import asyncio
import os
import re
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from google.cloud.firestore_v1.base_query import FieldFilter

CAMPAIGN='christmas-2026'
START='2026-12-07T00:00:00-06:00'
END='2026-12-21T00:00:00-06:00'

def money_number(value):
    try:
        n=Decimal(str(value))
        return n if n.is_finite() and n>0 else None
    except (ValueError,ArithmeticError):return None

def catalog_cost(book):
    total=money_number(book.get('totalCostMXN'))
    if total:return total
    # International originals may be in foreign currency; never assume MXN.
    if str(book.get('source','')).lower() in ('abebooks','tobeiradeoza'):return None
    if str(book.get('currency','MXN')).upper()!='MXN':return None
    original=money_number(book.get('priceOriginalValue'))
    return original+max(Decimal(0),money_number(book.get('shippingCostMXN')) or Decimal(0)) if original else None

def price_limits(regular,cost):
    base=money_number(regular)
    if not base or not cost:return {'costMXN':None,'minimumPrice':None,'maxDiscountPercent':0,'maxDiscountAmount':0}
    minimum=((cost+1)/100).to_integral_value(rounding=ROUND_CEILING)*100-1
    maximum=max(Decimal(0),(base-minimum)/base*100).quantize(Decimal('.01'),rounding=ROUND_FLOOR)
    return {'costMXN':float(cost),'minimumPrice':int(minimum),'maxDiscountPercent':float(maximum),'maxDiscountAmount':float(max(Decimal(0),base-minimum))}

def promotional_price(book, clock=None):
    from catalog_campaigns import retail_price
    regular=Decimal(str(retail_price(book,clock)))
    try:
        price=Decimal(str(book.get('promotionPrice',0)))
        now=clock or datetime.now(timezone.utc)
        valid=(book.get('promotionId')==CAMPAIGN and datetime.fromisoformat(START)<=now<datetime.fromisoformat(END)
               and book.get('promotionExpiresAt')==END and Decimal(str(book.get('promotionRegularPrice',0)))==regular
               and (catalog_cost(book) is None or price>=catalog_cost(book))
               and 0<price<regular and price==price.to_integral_value() and price%100==99)
        return price if valid else regular
    except (ValueError,TypeError,ArithmeticError): return regular

def discount_price(regular, percent, desired=None, cost=None):
    base=Decimal(str(regular))
    target=Decimal(str(desired)) if desired is not None else base*(1-Decimal(str(percent))/100)
    price=((target+1)/100).to_integral_value(rounding=ROUND_FLOOR)*100-1
    if not 0<price<base: raise ValueError('El descuento debe generar un precio positivo menor al regular y terminado en 99.')
    if cost is not None and price<Decimal(str(cost)):
        raise ValueError(f'El precio final no puede ser menor al costo base (${cost}); el descuento solo puede salir del margen agregado.')
    return int(price)

class Offer(BaseModel):
    discountPercent: float=Field(gt=0,lt=100)
    desiredPrice: float|None=Field(default=None,gt=0)
    costMXN: float|None=Field(default=None,gt=0,le=1000000)

def promotion_router(db):
    router=APIRouter(prefix='/promotions/christmas')
    def collection():
        if db is None: raise HTTPException(503,'Firebase no disponible.')
        return db.collection(os.getenv('FIREBASE_CATALOG_COLLECTION','books'))
    def public(doc, confirmed=None):
        b=doc.to_dict() or {}
        from catalog_campaigns import retail_price
        b['price']=retail_price(b)
        raw=catalog_cost(b)
        saved=money_number(confirmed)
        cost=max(raw or Decimal(0),saved or Decimal(0)) or None
        return {**price_limits(b.get('price',0),cost),**{k:v for k,v in {'id':doc.id,'title':b.get('title',''),'author':b.get('author',''),'imageUrl':b.get('imageUrl',''),'source':b.get('source',''),'price':b.get('price',0),'promotionPrice':b.get('promotionPrice'), 'promotionDiscount':b.get('promotionDiscount')}.items()}}
    @router.get('')
    async def listing(query:str=''):
        collection()
        if query.strip():
            from catalog_cache import get_catalog_cache
            data=await asyncio.to_thread(get_catalog_cache().page,1,query.strip(),rank_titles=True)
            # Search the local mirror, then read only the displayed books from Firebase.
            def fresh():
                # Firestore get_all does not guarantee request order. Keep the title/store ranking.
                found={d.id:public(d) for d in db.get_all([collection().document(b['id']) for b in data['books']]) if d.exists}
                return [found[b['id']] for b in data['books'] if b['id'] in found]
            books=await asyncio.to_thread(fresh)
        else:
            books=await asyncio.to_thread(lambda:[public(d) for d in collection().where(filter=FieldFilter('promotionId','==',CAMPAIGN)).limit(500).stream(timeout=20)])
        if books:
            def enrich():
                refs=[db.collection('promotion_costs').document(b['id']) for b in books]
                saved={d.id:(d.to_dict() or {}).get('costMXN') for d in db.get_all(refs) if d.exists}
                for b in books:
                    cost=max(money_number(b.get('costMXN')) or Decimal(0),money_number(saved.get(b['id'])) or Decimal(0)) or None
                    b.update(price_limits(b['price'],cost))
                return books
            books=await asyncio.to_thread(enrich)
        return {'books':books,'endsAt':END}
    @router.put('/{identifier}')
    async def save(identifier:str, offer:Offer):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',identifier):raise HTTPException(422,'Libro inválido.')
        ref=collection().document(identifier)
        def update():
            from firebase_admin import firestore
            @firestore.transactional
            def transaction(tx):
                snap=ref.get(transaction=tx)
                if not snap.exists:raise HTTPException(404,'Libro no encontrado.')
                b=snap.to_dict()
                from catalog_campaigns import retail_price
                b['price']=retail_price(b)
                cost_ref=db.collection('promotion_costs').document(identifier)
                saved=cost_ref.get(transaction=tx).to_dict() or {}
                cost=max(catalog_cost(b) or Decimal(0),money_number(saved.get('costMXN')) or Decimal(0),money_number(offer.costMXN) or Decimal(0))
                if not cost:raise HTTPException(422,'Falta confirmar el costo base en pesos para calcular el descuento máximo.')
                if b.get('availability') is False or float(b.get('stock',1))<=0:raise HTTPException(409,'El libro no está disponible.')
                try:price=discount_price(b.get('price',0),offer.discountPercent,offer.desiredPrice,cost)
                except (ValueError,ArithmeticError) as e:raise HTTPException(422,str(e))
                regular=float(b['price'])
                if offer.costMXN is not None and cost!=catalog_cost(b) and cost!=money_number(saved.get('costMXN')):tx.set(cost_ref,{'costMXN':float(cost)},merge=True)
                tx.update(ref,{'promotionId':CAMPAIGN,'promotionPrice':price,'promotionRegularPrice':regular,
                              'promotionExpiresAt':END,'promotionDiscount':int((1-price/regular)*100)})
                return {'price':price,'regularPrice':regular,'discountPercent':int((1-price/regular)*100)}
            return transaction(db.transaction())
        return await asyncio.to_thread(update)
    @router.delete('/{identifier}')
    async def remove(identifier:str):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',identifier):raise HTTPException(422,'Libro inválido.')
        from firebase_admin import firestore
        await asyncio.to_thread(collection().document(identifier).update,{key:firestore.DELETE_FIELD for key in ('promotionId','promotionPrice','promotionRegularPrice','promotionExpiresAt','promotionDiscount')})
        return {'ok':True}
    return router
