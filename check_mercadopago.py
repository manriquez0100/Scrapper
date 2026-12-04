"""Read-only release checks. Never creates orders, sends messages or charges money."""
import argparse
import asyncio
from urllib.parse import urlparse
from mercado_pago import Config, MercadoPago
from pathlib import Path
from dotenv import dotenv_values

def cloud_settings():
    return dotenv_values(Path(__file__).parent / 'mercadopago.cloud.env')

async def check_cloud(cfg, production=False, frontend=False):
    import httpx
    private=cloud_settings();base=str(private.get('MP_CLOUD_URL') or '').rstrip('/');errors=[]
    if not base.startswith('https://') or not (urlparse(base).hostname or '').endswith('.workers.dev'):
        print('PENDIENTE: La dirección del servicio Cloudflare no es válida.');return False
    async with httpx.AsyncClient(timeout=25,follow_redirects=True) as client:
        try:
            r=await client.get(base+'/admin/ready',headers={'Authorization':'Bearer '+str(private.get('MP_CLOUD_ADMIN_TOKEN') or '')});r.raise_for_status();ready=r.json()
            r=await client.get(base+'/health');r.raise_for_status();health=r.json()
            if production and (ready.get('mode')!='live' or health.get('mode')!='live'):errors.append('Cloudflare no está en producción.')
            if not ready.get('configured') or not ready.get('webhookConfigured'):errors.append('Faltan credenciales o firma del webhook en Cloudflare.')
            if not health.get('enabled'):errors.append('La creación de pagos está deshabilitada en Cloudflare.')
            print('Cloudflare: credenciales, Firestore y webhook verificados; creación de pagos', 'habilitada.' if health.get('enabled') else 'deshabilitada.')
            if frontend:
                r=await client.get(cfg.store_url+'/payments-config.json');r.raise_for_status();public=r.json()
                if public.get('apiBase','').rstrip('/')!=base or public.get('projectId')!='store-ea555' or (production and public.get('mode')!='live'):
                    errors.append('La tienda pública todavía no apunta a este servicio productivo de Cloudflare.')
                r=await client.get(cfg.store_url);r.raise_for_status()
                import re
                scripts=re.findall(r'<script[^>]+src="([^"]+)"',r.text)
                assets=[(await client.get(str(r.url.join(p)))).text for p in scripts if p.startswith('/assets/')]
                if not any('mp_cloud_checkout_requests' in body for body in assets):errors.append('El frontend publicado no incluye la conexión de pagos en la nube.')
        except Exception:errors.append('No se pudo verificar el servicio de pagos o la tienda publicada.')
    for error in errors:print('PENDIENTE:',error)
    if not errors:print('Producción en Cloudflare verificada. No se crearon órdenes ni se realizaron cargos.')
    return not errors

async def check(production=False, frontend=False):
    cfg=Config.load(); errors=[]
    if cloud_settings().get('MP_CLOUD_URL'):return await check_cloud(cfg,production,frontend)
    if not cfg.token: errors.append('Falta MP_ACCESS_TOKEN.')
    if production and cfg.mode!='live': errors.append('MP_MODE debe ser live para producción.')
    if cfg.api!='orders': errors.append('La aplicación nueva usa MP_API=orders.')
    url=urlparse(cfg.store_url)
    if url.scheme!='https' or not url.hostname or url.hostname in ('localhost','127.0.0.1'): errors.append('Falta una URL pública HTTPS de la tienda.')
    mp=MercadoPago(cfg)
    try:
        if cfg.token:
            try:
                await mp.identify()
                if mp.test_account != (cfg.mode=='test'): errors.append('La cuenta de la credencial no corresponde al entorno configurado.')
                else: print('Credencial autenticada y entorno de cuenta verificado.')
            except Exception: errors.append('No se pudo autenticar la credencial con Mercado Pago.')
        if frontend:
            import httpx
            try:
                async with httpx.AsyncClient(timeout=20,follow_redirects=True) as client:
                    html=await client.get(cfg.store_url);html.raise_for_status()
                    import re
                    scripts=re.findall(r'<script[^>]+src="([^"]+)"',html.text)
                    assets=[(await client.get(str(html.url.join(path)))).text for path in scripts if path.startswith('/assets/')]
                    if not any('Preparar pago con Mercado Pago' in body for body in assets): errors.append('La URL pública todavía no sirve la versión de Mercado Pago de la tienda.')
                    config=await client.get(cfg.store_url+'/firebase-config.json');config.raise_for_status()
                    if not config.json().get('projectId'): errors.append('No hay configuración pública de Firebase válida.')
            except Exception: errors.append('No se pudo verificar el frontend publicado.')
    finally: await mp.http.aclose()
    print('Activación local:', 'habilitada' if cfg.enabled else 'deshabilitada (preparado para habilitar tras publicar)')
    for error in errors: print('PENDIENTE:',error)
    if not errors: print('Verificaciones solicitadas completadas. No se realizaron cargos.')
    return not errors

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--production',action='store_true');p.add_argument('--frontend',action='store_true');p.add_argument('--enable',action='store_true');a=p.parse_args()
    if a.enable and not (a.production and a.frontend): p.error('--enable requiere --production y --frontend.')
    passed=asyncio.run(check(a.production,a.frontend))
    if passed and a.enable and not cloud_settings().get('MP_CLOUD_URL'):
        import os
        from pathlib import Path
        target=Path(os.getenv('MP_ENV_FILE','mercadopago.env'))
        if not target.is_absolute(): target=Path(__file__).parent/target
        text=target.read_text(encoding='utf-8')
        lines=text.splitlines()
        lines=[('MP_ENABLED=true' if line.startswith('MP_ENABLED=') else line) for line in lines]
        if not any(line.startswith('MP_ENABLED=') for line in lines): lines.append('MP_ENABLED=true')
        target.write_text('\n'.join(lines)+'\n',encoding='utf-8')
        print('Mercado Pago habilitado para producción. Inicia o reinicia el backend para aplicar la configuración.')
    raise SystemExit(0 if passed else 1)
