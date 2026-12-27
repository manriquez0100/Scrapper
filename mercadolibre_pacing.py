"""Shared request pacing and backoff across scraper processes and restarts."""
import os
import random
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
                raise MercadoLibreVerificationRequired('Mercado Libre solicitó CAPTCHA o verificación. El lote está en pausa; completa la verificación manual antes de reanudar.')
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
        next_request = float(self.state.get('last_page', 0)) + self.seconds('MELI_MIN_PAGE_INTERVAL_SECONDS', 35, 5)
        if search:
            next_request = max(next_request, float(self.state.get('last_search', 0)) + self.seconds('MELI_MIN_SEARCH_INTERVAL_SECONDS', 150, 20))
        count = int(self.state.get('pages_since_rest', 0))
        if count >= int(self.seconds('MELI_REST_EVERY_PAGES', 5, 2)):
            next_request = max(next_request, float(self.state.get('last_page', 0)) + self.seconds('MELI_BATCH_REST_SECONDS', 150, 20))
            count = 0
        window_start = float(self.state.get('hour_window_start', 0))
        pages_this_hour = int(self.state.get('pages_this_hour', 0))
        if not window_start or now - window_start >= 3600:
            window_start, pages_this_hour = now, 0
        if pages_this_hour >= int(self.seconds('MELI_MAX_PAGES_PER_HOUR', 45, 5)):
            next_request = max(next_request, window_start + 3600)
        next_request += random.uniform(0, self.seconds('MELI_INTERVAL_JITTER_SECONDS', 8, 0))
        remaining = next_request - now
        if remaining > 0:
            print(f'[PAUSA] Mercado Libre: {remaining:.0f}s antes de la siguiente navegación.', flush=True)
            time.sleep(remaining)
        now = time.time()
        if now - window_start >= 3600:
            window_start, pages_this_hour = now, 0
        self.state.update(last_page=now, pages_since_rest=count + 1,
                          hour_window_start=window_start, pages_this_hour=pages_this_hour + 1)
        if search:
            self.state['last_search'] = now
        atomic_json(self.path, self.state)

    def block(self):
        self.state['blocked_until'] = time.time() + self.seconds('MELI_VERIFICATION_COOLDOWN_SECONDS', 3600, 900)
        atomic_json(self.path, self.state)


def next_search_delay(now):
    """Scheduling hint only. wait() under the process lock remains authoritative."""
    limiter = MercadoLibrePacing()
    try:
        state = read_checkpoint(limiter.path)
        last = float(state.get('last_page',0))
        due = max(float(state.get('blocked_until',0)),
                  last+limiter.seconds('MELI_MIN_PAGE_INTERVAL_SECONDS',35,5),
                  float(state.get('last_search',0))+limiter.seconds('MELI_MIN_SEARCH_INTERVAL_SECONDS',150,20))
        if state.get('pages_since_rest',0) >= int(limiter.seconds('MELI_REST_EVERY_PAGES',5,2)):
            due = max(due,last+limiter.seconds('MELI_BATCH_REST_SECONDS',150,20))
        if state.get('pages_this_hour',0) >= int(limiter.seconds('MELI_MAX_PAGES_PER_HOUR',45,5)):
            due = max(due,float(state.get('hour_window_start',0))+3600)
        return max(0,int(due-now+0.999))
    except (OSError,TypeError,ValueError):
        return 0
