"""Authenticated local bridge to a Chrome extension; never reads browser cookies."""
import hmac
import secrets
import threading
import time
import uuid


class ChromeShipmentSession:
    def __init__(self, repository):
        self.repo = repository
        self.condition = threading.Condition()
        self.tasks = {}
        self.last_seen = 0

    def token(self):
        with self.condition:
            value = self.repo.setting('chrome_pairing_token')
            if not value:
                value = secrets.token_urlsafe(32)
                self.repo.set_setting('chrome_pairing_token', value)
            return value

    def authorized(self, supplied):
        expected = self.repo.setting('chrome_pairing_token', '')
        return bool(expected and isinstance(supplied, str) and hmac.compare_digest(expected, supplied))

    def status(self):
        return {'connected': time.monotonic() - self.last_seen < 50 if self.last_seen else False}

    def wait_connected(self, stop_event, timeout=300):
        deadline = time.monotonic() + timeout
        while not stop_event.is_set() and time.monotonic() < deadline:
            if self.status()['connected']:
                return
            stop_event.wait(.5)
        raise ValueError('Conecta la extensión del lector en tu Chrome y pulsa Reanudar lectura.')

    def exchange(self, action, url, stop_event, timeout=90):
        identifier = str(uuid.uuid4())
        with self.condition:
            self.tasks[identifier] = {'id': identifier, 'action': action, 'url': url, 'issued': False, 'result': None}
            self.condition.notify_all()
        try:
            deadline = time.monotonic() + timeout
            while not stop_event.is_set() and time.monotonic() < deadline:
                with self.condition:
                    task = self.tasks.get(identifier)
                    if task and task['result'] is not None:
                        result = task['result']
                        if result.get('error'):
                            raise ValueError('Chrome no pudo leer la compra. Revisa la pestaña del lector y reanuda la lectura.')
                        return result
                    self.condition.wait(.25)
            if stop_event.is_set():
                raise ValueError('Lectura detenida.')
            raise ValueError('Chrome no respondió. Mantén abierta la pestaña de la extensión y pulsa Reanudar lectura.')
        finally:
            with self.condition:
                self.tasks.pop(identifier, None)

    def next_task(self, wait=20):
        with self.condition:
            self.last_seen = time.monotonic()
            deadline = time.monotonic() + wait
            while True:
                for task in list(self.tasks.values()):
                    if not task['issued']:
                        task['issued'] = True
                        result = {key: task[key] for key in ('id', 'action', 'url')}
                        if task['action'] == 'release':
                            self.tasks.pop(task['id'], None)
                        return result
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.last_seen = time.monotonic()
                    return None
                self.condition.wait(remaining)

    def complete(self, identifier, result):
        if not isinstance(result, dict) or set(result) - {'url', 'html', 'error'}:
            raise ValueError('Respuesta de Chrome inválida.')
        if not isinstance(result.get('html', ''), str) or len(result.get('html', '')) > 120000:
            raise ValueError('Lectura de Chrome demasiado grande.')
        url = result.get('url', '')
        from urllib.parse import urlsplit
        parts = urlsplit(url)
        if parts.scheme != 'https' or parts.hostname != 'myaccount.mercadolibre.com.mx' or parts.port not in (None, 443) or parts.username or parts.password:
            raise ValueError('Chrome respondió desde una página no autorizada.')
        with self.condition:
            task = self.tasks.get(identifier)
            if not task or not task['issued']:
                return False
            task['result'] = {'url': url, 'html': result.get('html', ''), 'error': bool(result.get('error'))}
            self.last_seen = time.monotonic()
            self.condition.notify_all()
            return True

    def release(self):
        with self.condition:
            # One cleanup instruction, even if Chrome disconnected mid-scan.
            self.tasks.clear()
            identifier = str(uuid.uuid4())
            self.tasks[identifier] = {'id': identifier, 'action': 'release', 'url': '', 'issued': False, 'result': None}
            self.condition.notify_all()


class ChromeSessionDriver:
    """Small read-only driver contract used by ShipmentMonitor."""
    def __init__(self, session, stop_event):
        self.session, self.stop_event = session, stop_event
        self.url = ''
        self.html = ''
        self.updated = 0

    def get(self, url):
        self._accept(self.session.exchange('navigate', url, self.stop_event))

    def _accept(self, result):
        self.url, self.html = result['url'], result['html']
        self.updated = time.monotonic()

    def _refresh(self):
        if time.monotonic() - self.updated > .5:
            self._accept(self.session.exchange('snapshot', self.url, self.stop_event))

    @property
    def current_url(self):
        self._refresh()
        return self.url

    @property
    def page_source(self):
        self._refresh()
        return self.html

    def quit(self):
        # The extension closes ONLY the purchase tab that it created.
        self.session.release()
