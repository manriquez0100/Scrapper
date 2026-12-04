"""Private local bridge to the cloud sales ledger. No payment is created here."""
import httpx
from fastapi import APIRouter, HTTPException, Request


def sales_router(payments):
    router = APIRouter(prefix='/sales', tags=['Ventas y seguimiento'])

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
        return await call('PUT', '/admin/sales/' + identifier, data)

    return router
