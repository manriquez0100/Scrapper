"""Prepare private Cloudflare secret bundles without printing any credentials."""
import argparse
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlparse
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent
BACK = ROOT.parent

def prepare():
    local = {**dotenv_values(BACK / '.env'), **os.environ}
    target = Path(local.get('FIREBASE_SERVICE_ACCOUNT_KEY_PATH') or local.get('GOOGLE_APPLICATION_CREDENTIALS') or 'store-ea555-firebase-adminsdk-4znay-c3f26d3ea7.json')
    if not target.is_absolute(): target = BACK / target
    service = json.loads(target.read_text(encoding='utf-8'))
    if service.get('project_id') != 'store-ea555': raise RuntimeError('Proyecto de Firebase incorrecto.')
    for mode, filename in [('live', 'mercadopago.env'), ('test', 'mercadopago.test.env')]:
        values = dotenv_values(BACK / filename)
        if values.get('MP_MODE') != mode or not values.get('MP_ACCESS_TOKEN'): raise RuntimeError('Falta la configuración privada del entorno ' + mode)
        path = ROOT / ('.secrets-' + mode + '.json')
        prior = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        prior.update(FIREBASE_SERVICE_ACCOUNT=json.dumps(service, separators=(',', ':')), MP_ACCESS_TOKEN=values['MP_ACCESS_TOKEN'])
        prior.setdefault('ADMIN_TOKEN', secrets.token_urlsafe(48))
        if values.get('MP_WEBHOOK_SECRET'): prior['MP_WEBHOOK_SECRET'] = values['MP_WEBHOOK_SECRET']
        path.write_text(json.dumps(prior), encoding='utf-8')
        print('Secretos privados preparados para', mode, '(no se imprimieron valores).')

def connect(url):
    parsed = urlparse(url)
    if parsed.scheme != 'https' or not parsed.hostname.endswith('.workers.dev') or parsed.path not in ('','/') or parsed.username or parsed.query: raise RuntimeError('Dirección de Worker inválida.')
    base = 'https://' + parsed.hostname
    private = json.loads((ROOT / '.secrets-live.json').read_text(encoding='utf-8'))
    (BACK / 'mercadopago.cloud.env').write_text('MP_CLOUD_URL=' + base + '\nMP_CLOUD_MODE=live\nMP_CLOUD_ADMIN_TOKEN=' + private['ADMIN_TOKEN'] + '\n', encoding='utf-8')
    (BACK.parent / 'store' / 'public' / 'payments-config.json').write_text(json.dumps({'projectId':'store-ea555','apiBase':base,'mode':'live'},indent=2)+'\n', encoding='utf-8')
    print('Tienda y acceso local conectados al Worker. El token administrativo solo está en el archivo privado local.')

if __name__ == '__main__':
    p=argparse.ArgumentParser();p.add_argument('--connect');a=p.parse_args()
    if a.connect: connect(a.connect)
    else: prepare()
