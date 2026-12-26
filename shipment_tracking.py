"""Local, resumable shipment monitor. Only explicitly linked sales are published.

The browser reads supplier pages. The existing private ledger API atomically
updates Firebase's public projection; no payment endpoint is ever called.
"""
import json
import hashlib
import os
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, closing
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from shipment_readers import READERS, get_reader
from shipment_readers.base import NeedsSignIn, StructureChanged
from shipment_readers.mercadolibre import normalized
from chrome_shipment_session import ChromeShipmentSession, ChromeSessionDriver

ROOT = Path(__file__).resolve().parent
STATES = {'preparing': 'preparando', 'in_transit': 'en_envio', 'delivered': 'entregado'}
RANK = {'preparando': 0, 'en_envio': 1, 'entregado': 2}


def now():
    return datetime.now(ZoneInfo('America/Mexico_City')).isoformat()


def sale_identity(sale):
    value = '\0'.join(normalized(sale.get(key, '')) for key in ('customerName', 'bookTitle', 'store'))
    return hashlib.sha256(value.encode()).hexdigest()


def address_identity(shipment):
    return hashlib.sha256(normalized(shipment.get('shippingAddress', '')).encode()).hexdigest()


class ShipmentRepository:
    def __init__(self, path=None):
        self.path = Path(path or ROOT / 'data' / 'shipment_tracking.sqlite3')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS shipments (
                key TEXT PRIMARY KEY, store TEXT NOT NULL, payload TEXT NOT NULL,
                sale_id TEXT UNIQUE, binding TEXT NOT NULL DEFAULT '', sync_message TEXT NOT NULL DEFAULT 'Sin vincular');
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);''')
            if 'binding' not in {row['name'] for row in db.execute('PRAGMA table_info(shipments)')}:
                db.execute("ALTER TABLE shipments ADD COLUMN binding TEXT NOT NULL DEFAULT ''")
                db.commit()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return closing(db)

    def setting(self, key, fallback=None):
        with self.connect() as db:
            row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return json.loads(row['value']) if row else fallback

    def set_setting(self, key, value):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, json.dumps(value)))
            db.commit()

    def rows(self, store=None):
        with self.connect() as db:
            rows = db.execute('SELECT * FROM shipments WHERE store=? ORDER BY rowid DESC LIMIT 500', (store,)).fetchall() if store else db.execute('SELECT * FROM shipments ORDER BY rowid DESC LIMIT 500').fetchall()
        return [{**json.loads(row['payload']), 'key': row['key'], 'saleId': row['sale_id'] or '', 'binding': row['binding'], 'syncMessage': row['sync_message']} for row in rows]

    def row(self, key):
        with self.connect() as db:
            row = db.execute('SELECT * FROM shipments WHERE key=?', (key,)).fetchone()
        return {**json.loads(row['payload']), 'key': row['key'], 'saleId': row['sale_id'] or '', 'binding': row['binding'], 'syncMessage': row['sync_message']} if row else None

    def record(self, shipment):
        data = shipment.as_dict()
        data['observedAt'] = now()
        key = data['store'] + ':' + data['reference']
        with self.connect() as db:
            db.execute('''INSERT INTO shipments(key,store,payload) VALUES (?,?,?)
                ON CONFLICT(key) DO UPDATE SET payload=excluded.payload''', (key, data['store'], json.dumps(data, ensure_ascii=False)))
            db.commit()
        return self.row(key)

    def link(self, key, sale_id, sale=None):
        row = self.row(key)
        binding = json.dumps({'sale': sale_identity(sale), 'title': normalized(row['bookTitle']), 'address': address_identity(row)}) if sale and row else ''
        with self.connect() as db:
            try:
                cursor = db.execute('UPDATE shipments SET sale_id=?, binding=?, sync_message=? WHERE key=?',
                    (sale_id or None, binding, 'Vinculado; pendiente de sincronización' if sale_id else 'Sin vincular', key))
                if not cursor.rowcount:
                    raise ValueError('La compra ya no está en el registro local.')
                db.commit()
            except sqlite3.IntegrityError:
                raise ValueError('Esta venta ya está vinculada a otra compra. Desvincúlala primero.')

    def message(self, key, message):
        with self.connect() as db:
            db.execute('UPDATE shipments SET sync_message=? WHERE key=?', (message, key))
            db.commit()


def sale_update(sale, shipment):
    """Full current sale + changed tracking only. Preserve all financial inputs."""
    target = STATES.get(shipment['status'])
    if not target:
        return None, 'Requiere revisión: el proveedor no confirma un estado válido.'
    current = sale['status']
    # Never regress a manually confirmed delivery or a more advanced state.
    status = target if RANK[target] >= RANK[current] else current
    eta = shipment.get('arrivalTo') or sale.get('estimatedArrival', '')
    if status == 'en_envio' and not eta:
        return None, 'Revisa la fecha: el proveedor no indica una llegada válida.'
    if current == 'entregado':
        return None, 'Entregado; sin cambios.'
    if status == current and eta == sale.get('estimatedArrival', ''):
        return None, 'Al día; sin escrituras nuevas en Firebase.'
    body = {key: sale[key] for key in ('customerName', 'bookTitle', 'soldOn', 'version')}
    quantity = sale.get('quantity') or 1
    body.update(quantity=quantity, cost=f"{sale['costCents'] / quantity / 100:.2f}",
        salePrice=f"{sale['saleCents'] / quantity / 100:.2f}",
        expenses=f"{sale['expensesCents'] / quantity / 100:.2f}", status=status, estimatedArrival=eta)
    for key in ('imageUrl', 'store', 'paymentOrderId', 'paymentItemId'):
        if sale.get(key):
            body[key] = sale[key]
    return body, 'Cambio de avance listo para publicar.'


class CloudSales:
    def __init__(self, payments):
        self.payments = payments

    def call(self, method, path, **kwargs):
        if not self.payments.cloud_url or not self.payments.cloud_token:
            raise ValueError('Configura el servicio privado de ventas antes de vincular compras.')
        with httpx.Client(timeout=30) as client:
            response = client.request(method, self.payments.cloud_url + path,
                headers={'Authorization': 'Bearer ' + self.payments.cloud_token}, **kwargs)
        if response.status_code == 404:
            raise LookupError('Venta o ruta no encontrada.')
        if response.status_code == 409:
            raise ValueError('La venta cambió mientras se leía. Se revisará en la próxima sincronización.')
        if not response.is_success:
            raise ValueError('No se pudo actualizar Firebase. Reintenta la sincronización.')
        return response.json()

    def find(self, ids):
        found, after = {}, ''
        try:
            for identifier in ids:
                found[identifier] = self.call('GET', '/admin/sales/' + identifier)
            return found
        except LookupError:
            # Compatibility until the locally prepared Worker update is deployed.
            # Read the sales list once, never once per shipment.
            pass
        # One bounded pass per cycle, not one collection scan per shipment or UI poll.
        for _ in range(40):
            result = self.call('GET', '/admin/sales', params={'after': after} if after else None)
            for sale in result['sales']:
                if sale['id'] in ids:
                    found[sale['id']] = sale
            after = result.get('nextCursor', '')
            if len(found) == len(ids) or not after:
                break
        return found

    def save(self, identifier, body):
        return self.call('PUT', '/admin/sales/' + identifier, json=body)


class ShipmentMonitor:
    def __init__(self, repository, ledger, driver_factory=None, interval=1800):
        self.repo, self.ledger = repository, ledger
        self.driver_factory = driver_factory or self._driver
        self.interval = max(300, interval)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.reader_label = 'la tienda'
        self.chrome = ChromeShipmentSession(repository)
        self.browser_mode = repository.setting('shipment_browser', 'chrome')
        self.state = {'status': 'stopped', 'completed': 0, 'total': 0, 'percent': 0, 'message': 'Lector detenido.'}

    def status(self):
        with self.lock:
            result = dict(self.state)
        result['monitorEnabled'] = self.repo.setting('monitor', False)
        result['browser'] = self.browser_mode
        result['chrome'] = self.chrome.status()
        result['checkpoint'] = self.repo.setting('checkpoint', {})
        # No addresses, raw URLs, titles, cookies or prices in progress/status logs.
        result['checkpoint'] = {k: result['checkpoint'].get(k) for k in ('store', 'index', 'total', 'updatedAt')}
        return result

    def update(self, **kwargs):
        with self.lock:
            self.state.update(kwargs)

    def start(self, store, resume=False, monitor=False, browser=None):
        get_reader(store)
        browser = browser or self.browser_mode
        if browser not in ('chrome', 'edge'):
            raise ValueError('Selecciona Chrome con tu sesión o Edge independiente.')
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ValueError('El lector ya está activo. Deténlo antes de iniciar otro escaneo.')
            self.stop_event.clear()
            self.repo.set_setting('monitor', monitor)
            self.repo.set_setting('monitor_store', store)
            self.repo.set_setting('shipment_browser', browser)
            self.browser_mode = browser
            self.state = {'status': 'starting', 'completed': 0, 'total': 0, 'percent': 0, 'message': 'Conectando con tu sesión de Chrome.' if browser == 'chrome' else 'Abriendo la ventana privada de compras.'}
            self.thread = threading.Thread(target=self._run, args=(store, resume, monitor), daemon=True, name='shipment-reader')
            self.thread.start()
        return self.status()

    def stop(self):
        self.repo.set_setting('monitor', False)
        self.stop_event.set()
        self.update(status='stopping' if self.thread and self.thread.is_alive() else 'stopped', message='Deteniendo el lector; se conserva el avance.')
        return self.status()

    def _driver(self, store):
        if self.browser_mode == 'chrome':
            self.update(status='awaiting_browser', message='Conecta la extensión del lector en tu Chrome. Se utilizará la sesión que ya tienes iniciada.')
            self.chrome.wait_connected(self.stop_event)
            return ChromeSessionDriver(self.chrome, self.stop_event)
        from selenium import webdriver
        options = webdriver.EdgeOptions()
        folder = ROOT / '.browser-profiles' / ('shipments-' + store)
        folder.mkdir(parents=True, exist_ok=True)
        options.add_argument('--user-data-dir=' + str(folder))
        options.add_argument('--start-maximized')
        driver = webdriver.Edge(options=options)
        driver.set_page_load_timeout(40)
        return driver

    def _read(self, driver, url, parser):
        driver.get(url)
        deadline = time.monotonic() + 300
        last = None
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            try:
                # The browser may redirect to sign-in. Never parse another order.
                if '/login' in driver.current_url or '/auth/' in driver.current_url:
                    raise NeedsSignIn()
                result = parser(driver.page_source)
                self.update(status='reading', message='Leyendo el avance de las compras.')
                return result
            except NeedsSignIn:
                self.update(status='awaiting_login', message=f'Inicia sesión o completa la verificación en la pestaña de {self.reader_label} del lector. Después continuará solo.')
            except StructureChanged as error:
                last = error
                # Hydration is allowed a short wait, not five minutes of retries.
                if deadline - time.monotonic() < 280:
                    raise last
            if self.stop_event.wait(1):
                return None
        if not self.stop_event.is_set():
            raise NeedsSignIn('No se completó el acceso. Pulsa Reanudar después de iniciar sesión.')
        return None

    def sync(self, store, only_key=None, sales=None):
        linked = [row for row in self.repo.rows(store) if row['saleId'] and (not only_key or row['key'] == only_key)]
        if not linked:
            return
        if sales is None:
            sales = self.ledger.find({row['saleId'] for row in linked})
        for row in linked:
            if self.stop_event.is_set():
                break
            sale = sales.get(row['saleId'])
            if not sale:
                self.repo.message(row['key'], 'Venta no encontrada. Revisa la vinculación.'); continue
            if sale.get('store') != store:
                self.repo.message(row['key'], 'La tienda de la venta cambió. Revisa la vinculación.'); continue
            binding = json.loads(row.get('binding') or '{}')
            if binding.get('sale') != sale_identity(sale) or binding.get('title') != normalized(row['bookTitle']):
                self.repo.message(row['key'], 'El cliente o el título cambió. Revisa y vuelve a vincular la compra.'); continue
            if binding.get('address') != address_identity(row):
                self.repo.message(row['key'], 'El domicilio del proveedor cambió. Revisa y vuelve a vincular la compra.'); continue
            # Only snapshots successfully read in this cycle may be published.
            if row['key'] not in self.fresh:
                self.repo.message(row['key'], 'No se pudo actualizar la lectura; se conserva el avance publicado.'); continue
            body, message = sale_update(sale, row)
            if body:
                try:
                    if self.stop_event.is_set(): break
                    self.ledger.save(sale['id'], body)
                    message = 'Avance actualizado en Firebase · ' + now()
                except ValueError as error:
                    message = str(error)
            self.repo.message(row['key'], message)

    def _run(self, store, resume, monitor):
        driver = None
        try:
            reader = get_reader(store)
            self.reader_label = reader.label
            driver = self.driver_factory(store)
            while not self.stop_event.is_set():
                self.fresh = set()
                checkpoint = self.repo.setting('checkpoint', {})
                if resume and checkpoint.get('store') == store and checkpoint.get('index', 0) < len(checkpoint.get('urls', [])):
                    urls = checkpoint['urls']; index = checkpoint['index']
                else:
                    urls = self._read(driver, reader.list_url, reader.discover)
                    if urls is None: break
                    # Linked purchases remain trackable after disappearing from "upcoming".
                    urls = list(dict.fromkeys(urls + [row['detailUrl'] for row in self.repo.rows(store) if row['saleId']]))
                    if len(urls) > 500:
                        raise ValueError('Hay más de 500 compras. Divide la lectura en grupos antes de continuar.')
                    index = 0
                self.update(completed=index, total=len(urls), percent=round(index / len(urls) * 100) if urls else 100)
                self.repo.set_setting('checkpoint', {'store': store, 'urls': urls, 'index': index, 'total': len(urls), 'updatedAt': now()})
                ids = {row['saleId'] for row in self.repo.rows(store) if row['saleId']}
                sales = self.ledger.find(ids) if ids else {}
                for i in range(index, len(urls)):
                    if self.stop_event.is_set(): break
                    url = reader.validate_url(urls[i])
                    def parse(html):
                        # Reject accidental navigation to a different purchase.
                        try:
                            current_url = reader.validate_url(driver.current_url)
                        except ValueError:
                            raise NeedsSignIn()
                        if current_url != url:
                            raise NeedsSignIn()
                        return reader.parse(html, url, today=datetime.now(ZoneInfo('America/Mexico_City')).date())
                    shipment = self._read(driver, url, parse)
                    if shipment is None: break
                    row = self.repo.record(shipment)
                    self.fresh.add(row['key'])
                    if row['saleId']:
                        self.update(status='syncing', message='Actualizando el avance de la venta vinculada en Firebase.')
                        self.sync(store, only_key=row['key'], sales=sales)
                    # Commit each completed item before advancing; cancellation/restart resumes here.
                    self.repo.set_setting('checkpoint', {'store': store, 'urls': urls, 'index': i + 1, 'total': len(urls), 'updatedAt': now()})
                    self.update(completed=i + 1, total=len(urls), percent=round((i + 1) / len(urls) * 100))
                    if self.stop_event.wait(2): break
                if self.stop_event.is_set(): break
                self.update(status='watching' if monitor else 'completed', percent=100,
                    message='Seguimiento activo. Próxima revisión en 30 minutos.' if monitor else 'Lectura terminada. Vincula cada compra con su venta para actualizar Firebase.',
                    lastCompletedAt=now(), nextCheckAt=time.time() + self.interval if monitor else None)
                if not monitor or self.stop_event.wait(self.interval): break
                resume = False
        except (ValueError, NeedsSignIn, StructureChanged) as error:
            self.update(status='error', message=str(error))
        except Exception:
            # Do not expose browser exceptions containing private URLs/HTML.
            self.update(status='error', message='No se pudo completar la lectura. Revisa que el navegador y la pestaña del lector sigan abiertos; después pulsa Reanudar.')
        finally:
            if driver:
                try: driver.quit()
                except Exception: pass
            if self.stop_event.is_set():
                self.update(status='stopped', message='Lector detenido. El avance y las vinculaciones están guardados.')


def shipment_router(payments, repository=None, monitor=None):
    repo = repository or ShipmentRepository()
    ledger = CloudSales(payments)
    reader = monitor or ShipmentMonitor(repo, ledger)

    @asynccontextmanager
    async def lifespan(app):
        if repo.setting('monitor', False):
            reader.start(repo.setting('monitor_store', 'mercadolibre'), resume=True, monitor=True)
        yield
        # Keep the user's monitor preference for the next backend start.
        reader.stop_event.set()
        if reader.thread and reader.thread.is_alive():
            import asyncio
            await asyncio.to_thread(reader.thread.join, 45)

    router = APIRouter(prefix='/shipments', tags=['Seguimiento privado de compras'], lifespan=lifespan)

    # Restrict local purchase/address reads and browser controls to this computer.
    async def local_request(request: Request):
        origin = request.headers.get('origin', '')
        host = request.client.host if request.client else ''
        extension = urlsplit(origin).scheme == 'chrome-extension'
        allowed_extension = extension and '/shipments/chrome/' in request.url.path and reader.chrome.authorized(request.headers.get('Authorization', '').removeprefix('Bearer '))
        if host not in ('127.0.0.1', '::1', 'localhost', 'testclient') or origin and urlsplit(origin).hostname not in ('localhost', '127.0.0.1', '::1') and not allowed_extension:
            raise HTTPException(403, 'El lector de compras solo está disponible en el equipo vendedor.')

    from fastapi import Depends
    router.dependencies = [Depends(local_request)]

    async def body(request):
        if len(await request.body()) > 8192:
            raise HTTPException(413, 'Solicitud demasiado grande.')
        try:
            value = await request.json()
            if not isinstance(value, dict): raise ValueError()
            return value
        except ValueError:
            raise HTTPException(400, 'Solicitud inválida.')

    @router.get('')
    def state(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return {'state': reader.status(), 'shipments': repo.rows(),
            'stores': [{'id': key, 'label': adapter.label} for key, adapter in READERS.items()]}

    @router.post('/start')
    async def start(request: Request):
        data = await body(request)
        try:
            return reader.start(data.get('store', 'mercadolibre'), resume=data.get('resume') is True, monitor=data.get('monitor') is True, browser=data.get('browser'))
        except ValueError as error:
            raise HTTPException(409, str(error))

    @router.post('/stop')
    def stop():
        return reader.stop()

    @router.get('/chrome/pairing')
    def pairing(request: Request, response: Response):
        if urlsplit(request.headers.get('origin', '')).scheme == 'chrome-extension':
            raise HTTPException(403, 'El código se obtiene únicamente desde el panel vendedor local.')
        response.headers['Cache-Control'] = 'no-store'
        return {'token': reader.chrome.token(), 'extensionPath': str(ROOT / 'chrome-shipment-reader')}

    def chrome_auth(request):
        if not reader.chrome.authorized(request.headers.get('Authorization', '').removeprefix('Bearer ')):
            raise HTTPException(401, 'Conecta la extensión con el código del panel vendedor.')

    @router.get('/chrome/next')
    async def chrome_next(request: Request, response: Response):
        import asyncio
        chrome_auth(request)
        response.headers['Cache-Control'] = 'no-store'
        return {'task': await asyncio.to_thread(reader.chrome.next_task)}

    @router.post('/chrome/result/{identifier}')
    async def chrome_result(identifier: str, request: Request):
        chrome_auth(request)
        raw = await request.body()
        if len(raw) > 150000:
            raise HTTPException(413, 'Lectura de Chrome demasiado grande.')
        try:
            result = json.loads(raw)
            return {'accepted': reader.chrome.complete(identifier, result)}
        except (ValueError, TypeError):
            raise HTTPException(400, 'Respuesta de Chrome inválida.')

    @router.put('/link')
    async def link(request: Request):
        import asyncio
        data = await body(request)
        if reader.thread and reader.thread.is_alive():
            raise HTTPException(409, 'Detén el seguimiento antes de cambiar las vinculaciones.')
        row = repo.row(str(data.get('key', '')))
        if not row: raise HTTPException(404, 'Compra no encontrada.')
        sale_id = data.get('saleId', '')
        if sale_id:
            if not isinstance(sale_id, str) or not re.fullmatch(r'[a-f0-9-]{36}', sale_id):
                raise HTTPException(400, 'Venta inválida.')
            try:
                sales = await asyncio.to_thread(ledger.find, {sale_id})
                sale = sales.get(sale_id)
                if not sale or sale.get('store') != row['store']:
                    raise ValueError('Selecciona una venta registrada de la misma tienda.')
                if normalized(sale['bookTitle']) != normalized(row['bookTitle']) and data.get('confirmDifferentTitle') is not True:
                    raise ValueError('Los títulos son distintos. Confirma que se trata del mismo libro antes de vincular.')
                repo.link(row['key'], sale_id, sale)
            except ValueError as error:
                raise HTTPException(409, str(error))
        else:
            repo.link(row['key'], '')
        # Linking never publishes a possibly old snapshot. The next reading does.
        return {'ok': True, 'message': 'Vinculación guardada. Inicia el seguimiento para leer y actualizar la venta.'}

    return router
