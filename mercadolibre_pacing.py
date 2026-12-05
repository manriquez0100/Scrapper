"""Shared request pacing and backoff. Does not disguise browser automation."""
import os
import time
from pathlib import Path

from scraper_checkpoint import acquire_checkpoint_lock, atomic_json, read_checkpoint


class MercadoLibreVerificationRequired(RuntimeError):
    pass


class MercadoLibrePacing:
    def __init__(self, path=None):
        self.path = Path(path or os.getenv('MELI_PACING_FILE', Path(__file__).with_name('data') / 'mercadolibre_pacing.json'))
        self.lock = None
        self.state = {}

    def __enter__(self):
        try:
            self.lock = acquire_checkpoint_lock(self.path)
        except OSError as error:
            raise RuntimeError('Ya hay otra consulta de Mercado Libre ejecutándose. Espera a que termine antes de reanudar.') from error
        try:
            self.state = read_checkpoint(self.path)
            if float(self.state.get('blocked_until', 0)) > time.time():
                raise MercadoLibreVerificationRequired('Mercado Libre solicitó CAPTCHA o verificación. El lote está en pausa; completa la verificación manual y reanuda después del descanso de 15 minutos.')
            return self
        except Exception:
            self.lock.close()
            self.lock = None
            raise

    def __exit__(self, *args):
        if self.lock:
            self.lock.close()

    @staticmethod
    def seconds(variable, default, minimum):
        try:
            return max(minimum, float(os.getenv(variable, default)))
        except ValueError:
            return float(default)

    def wait(self, search=False):
        now = time.time()
        next_request = float(self.state.get('last_page', 0)) + self.seconds('MELI_MIN_PAGE_INTERVAL_SECONDS', 20, 5)
        if search:
            next_request = max(next_request, float(self.state.get('last_search', 0)) + self.seconds('MELI_MIN_SEARCH_INTERVAL_SECONDS', 90, 20))
        count = int(self.state.get('pages_since_rest', 0))
        if count >= 8:
            next_request = max(next_request, float(self.state.get('last_page', 0)) + self.seconds('MELI_BATCH_REST_SECONDS', 60, 20))
            count = 0
        remaining = next_request - now
        if remaining > 0:
            print(f'[PAUSA] Mercado Libre: {remaining:.0f}s antes de la siguiente navegación.', flush=True)
            time.sleep(remaining)
        now = time.time()
        self.state.update(last_page=now, pages_since_rest=count + 1)
        if search:
            self.state['last_search'] = now
        atomic_json(self.path, self.state)

    def block(self):
        self.state['blocked_until'] = time.time() + 15 * 60
        atomic_json(self.path, self.state)
