"""Private affiliate administration and server-side attribution for local MP checkout."""
import asyncio
import re
from fastapi import APIRouter, HTTPException, Query
from google.cloud.firestore_v1.base_query import FieldFilter

COMMISSION_CENTS = 2000
TERMS_VERSION = 'referrals-v2'


def affiliate_snapshot(db, code, owner, customer):
    if code is None or code == '':
        return None
    if not isinstance(code, str) or not re.fullmatch(r'[A-Z0-9]{1,5}', code):
        raise ValueError('Usa un código de 1 a 5 letras mayúsculas o números.')
    registry = db.collection('affiliate_codes').document(code).get().to_dict() or {}
    profile = db.collection('affiliates').document(registry['ownerId']).get().to_dict() if registry.get('ownerId') else None
    if not profile or profile.get('code') != code or profile.get('active') is not True:
        raise ValueError('El código no existe o no está activo. Revisa el código o continúa sin él.')
    phone = re.sub(r'\D', '', customer.get('phone', ''))
    if profile.get('ownerId') == owner or profile.get('email') == customer.get('email', '').strip().lower() or (phone and re.sub(r'\D', '', profile.get('phone', '')) == phone):
        raise ValueError('El código de afiliado no se puede usar en una compra propia.')
    return {'code': code, 'name': profile['name'], 'commissionCents': COMMISSION_CENTS, 'termsVersion': TERMS_VERSION}


def commission_eligible(order):
    affiliate = order.get('affiliate') or {}
    return (affiliate.get('commissionCents') == COMMISSION_CENTS and affiliate.get('termsVersion') == TERMS_VERSION
            and order.get('mode') == 'live' and order.get('paymentStatus') == 'approved'
            and order.get('fulfillmentStatus') == 'delivered' and bool(order.get('paidAt')) and not order.get('paymentReview'))


def affiliates_router(db):
    router = APIRouter(prefix='/payments/affiliates')

    def database():
        if db is None:
            raise HTTPException(503, 'Firebase no está disponible.')
        return db

    @router.get('')
    async def listing(after: str = Query('', max_length=128)):
        if after and not re.fullmatch(r'[A-Za-z0-9_-]+', after):
            raise HTTPException(422, 'Cursor inválido.')
        def read():
            collection = database().collection('affiliates')
            query = collection.order_by('__name__')
            if after:
                query = query.start_after({'__name__': collection.document(after)})
            rows = list(query.limit(21).stream(timeout=20))
            return {'affiliates': [{'id': d.id, **{key: (d.to_dict() or {}).get(key) for key in ('name', 'code', 'phone', 'email', 'active', 'createdAt')}} for d in rows[:20]],
                    'nextCursor': rows[19].id if len(rows) > 20 else None}
        return await asyncio.to_thread(read)

    @router.get('/{code}/orders')
    async def orders(code: str, after: str = Query('', max_length=36)):
        if not re.fullmatch(r'[A-Z0-9]{1,5}', code) or (after and not re.fullmatch(r'[a-f0-9-]{36}', after)):
            raise HTTPException(422, 'Código o cursor inválido.')
        def read():
            collection = database().collection('mp_orders')
            query = collection.where(filter=FieldFilter('affiliate.code', '==', code)).order_by('__name__')
            if after:
                query = query.start_after({'__name__': collection.document(after)})
            rows = list(query.limit(51).stream(timeout=20))
            result = []
            for doc in rows[:50]:
                b = doc.to_dict() or {}
                result.append({'id': doc.id, **{k: b.get(k) for k in ('items', 'totalCents', 'createdAt', 'paidAt', 'paymentStatus', 'fulfillmentStatus', 'mode', 'affiliate')},
                               'commissionEligible': commission_eligible(b), 'commissionCents': COMMISSION_CENTS if commission_eligible(b) else 0})
            return {'orders': result, 'nextCursor': rows[49].id if len(rows) > 50 else None}
        return await asyncio.to_thread(read)
    return router
