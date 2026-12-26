"""Private local bridge to the cloud sales ledger. No payment is created here."""
import asyncio
import json
import httpx
from fastapi import APIRouter, HTTPException, Request


def catalog_cover(title):
    """Resolve spelling/case/accents from the existing local mirror, with no cloud scan."""
    try:
        from catalog_cache import get_catalog_cache, normalize
        cache = get_catalog_cache()
        with cache.connect() as db:
            rows = db.execute('SELECT document FROM books WHERE title = ? LIMIT 2', (normalize(title),)).fetchall()
        if len(rows) != 1:
            return ''
        book = json.loads(rows[0][0])
        return book.get('imageUrl') or book.get('image_url') or book.get('portada') or ''
    except Exception:
        return ''


def sales_router(payments):
    router = APIRouter(prefix='/sales', tags=['Ventas y seguimiento'])
    from shipment_tracking import shipment_router
    router.include_router(shipment_router(payments), prefix='')

    async def call(method, path, data=None, params=None):
        if not payments.cloud_url or not payments.cloud_token:
            raise HTTPException(503, 'Configura el servicio privado de Cloudflare para registrar ventas.')
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.request(method, payments.cloud_url + path, params=params, json=data,
                    headers={'Authorization': 'Bearer ' + payments.cloud_token})
            result = response.json()
        except (httpx.HTTPError, ValueError):
            raise HTTPException(503, 'No se pudo conectar con el registro de ventas. Reintenta.')
        if not response.is_success:
            raise HTTPException(response.status_code, result.get('detail', 'No se pudo actualizar la venta.'))
        return result

    @router.get('/catalog/analytics')
    async def analytics(scope: str = ''):
        return await call('GET','/admin/catalog/analytics', params={'scope': 'developer'} if scope == 'developer' else None)

    @router.get('/catalog/developer-session')
    async def developer_session(request: Request):
        import hashlib, hmac, time
        if not request.client or request.client.host not in ('127.0.0.1', '::1'):
            raise HTTPException(403, 'La sesión de pruebas solo está disponible desde el agente local.')
        if not payments.cloud_token:
            raise HTTPException(503, 'Configura el servicio privado de Cloudflare.')
        expiry = str(int(time.time()) + 12 * 3600)
        signature = hmac.new(payments.cloud_token.encode(), ('developer:' + expiry).encode(), hashlib.sha256).hexdigest()
        return {'token': expiry + '.' + signature}

    @router.get('/catalog/activity')
    async def catalog_activity():
        return await call('GET','/admin/catalog/activity')

    @router.get('')
    async def sales(after: str = ''):
        return await call('GET', '/admin/sales', params={'after': after} if after else None)

    @router.put('/{identifier}')
    async def save(identifier: str, request: Request):
        import re
        if not re.fullmatch(r'[a-f0-9-]{36}', identifier):
            raise HTTPException(400, 'Registro de venta inválido.')
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, 'Datos de venta inválidos.')
        if isinstance(data, dict) and not data.get('imageUrl') and not data.get('paymentOrderId'):
            cover = await asyncio.to_thread(catalog_cover, data.get('bookTitle', ''))
            if cover:
                data['imageUrl'] = cover
        return await call('PUT', '/admin/sales/' + identifier, data)

    return router
