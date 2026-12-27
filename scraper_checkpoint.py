"""Puntos de reanudación por consulta, compartidos por los cuatro CLI."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
import re

_active_checkpoint = None


def mark_firestore_pause():
    if _active_checkpoint:
        _active_checkpoint.state['firestore_paused'] = True
        _active_checkpoint.write()


def defer_public_index():
    """Only CLI jobs holding their own durable checkpoint can batch index writes."""
    if _active_checkpoint is None:
        return False
    _active_checkpoint.state['index_pending'] = True
    return True

def book_key(url):
    parts=urlsplit(url)
    if 'abebooks' in (parts.hostname or ''):
        identifier=parse_qs(parts.query).get('bi')
        if identifier: return 'abebooks:'+identifier[0]
    asin=re.search(r'/dp/([A-Z0-9]{10})',parts.path)
    return (parts.hostname or '')+(':'+asin[1] if asin else parts.path.rstrip('/'))

def saved_plan():
    checkpoint = _active_checkpoint
    if not checkpoint:
        return None
    return checkpoint.state.get('book_plans', {}).get(str(checkpoint.state.get('current_index')))


def pending_book_urls(urls):
    checkpoint=_active_checkpoint
    if not checkpoint: return list(urls)
    index=str(checkpoint.state['current_index'])
    plans=checkpoint.state.setdefault('book_plans',{})
    if index not in plans:
        plans[index]=list(dict.fromkeys(urls));checkpoint.write()
    done=checkpoint.state.get('books',{}).get(index,{})
    return [url for url in plans[index] if book_key(url) not in done]


def complete_quote_plan():
    """Once a quote is durable, do not resume unopened alternatives."""
    checkpoint = _active_checkpoint
    if checkpoint:
        index = str(checkpoint.state['current_index'])
        checkpoint.state['verified_quote'] = True
        done = checkpoint.state.get('books', {}).get(index, {})
        checkpoint.state.setdefault('book_plans', {})[index] = [
            u for u in saved_plan() or [] if book_key(u) in done]
        checkpoint.write()


def skip_book_url(url, reason):
    """A revalidated unavailable/non-book listing is scanned, never counted as saved."""
    checkpoint = _active_checkpoint
    if checkpoint:
        index = str(checkpoint.state['current_index'])
        checkpoint.state.setdefault('books', {}).setdefault(index, {})[book_key(url)] = {
            'url': url, 'status': 'skipped', 'reason': reason,
            'scanned_at': datetime.now(timezone.utc).isoformat(),
        }
        checkpoint.write()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    with temporary.open('r+b') as durable:
        durable.flush();os.fsync(durable.fileno())
    temporary.replace(path)


def read_checkpoint(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}


def acquire_checkpoint_lock(path):
    lock_path = Path(str(path) + '.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open('a+b')
    if os.fstat(handle.fileno()).st_size == 0:
        handle.write(b'1'); handle.flush()
    handle.seek(0)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise
    return handle


def checkpoint_busy(path):
    try:
        handle = acquire_checkpoint_lock(path)
        handle.close()
        return False
    except OSError:
        return True


class ScanCheckpoint:
    def __init__(self, queries, path=None):
        global _active_checkpoint
        configured = path or os.getenv('SCRAPER_PROGRESS_FILE')
        self.path = Path(configured) if configured else None
        self.lock = None
        if self.path and path is None:
            try:
                self.lock = acquire_checkpoint_lock(self.path)
            except OSError as error:
                raise RuntimeError('Este trabajo sigue ejecutándose en otro proceso. No se iniciará una copia.') from error
        self.state = read_checkpoint(self.path) if self.path else {}
        self.state.setdefault('queries', list(queries))
        self.state.setdefault('completed', [])
        self.state.setdefault('failures', {})
        self.state.setdefault('saved', 0)
        self.queries = self.state['queries']
        self.credited_current=0
        if self.lock: _active_checkpoint=self

    def write(self):
        self.state['updated_at'] = datetime.now(timezone.utc).isoformat()
        if self.path:
            atomic_json(self.path, self.state)

    def pending(self):
        completed = set(self.state['completed'])
        self.state.pop('firestore_paused', None)
        try:
            for index, query in enumerate(self.queries, 1):
                if index in completed:
                    continue
                self.state.update(current_index=index, current_query=query)
                self.credited_current=0
                self.write()
                yield index, query
                if self.state.get('firestore_paused'):
                    break
        finally:
            self.close()

    def close(self):
        global _active_checkpoint
        if _active_checkpoint is self: _active_checkpoint=None
        if self.lock:
            self.lock.close()
            self.lock = None

    def __del__(self):
        if getattr(self, 'lock', None):
            self.close()

    def finish(self, index, error=None, saved=0):
        if self.state.get('index_pending'):
            try:
                from firestore_catalog import flush_public_index
                flush_public_index()
                self.state.pop('index_pending')
            except Exception as exc:
                error = error or str(exc)
        from quota_recovery import exhausted
        if exhausted(error):
            self.state['firestore_paused'] = True
        if self.state.get('firestore_paused'):
            error = 'Firestore: cuota agotada (429).'
        self.state['saved'] += max(0, int(saved)-self.credited_current)
        plan=self.state.get('book_plans',{}).get(str(index),[])
        books=self.state.get('books',{}).get(str(index),{})
        if not error and any(book_key(url) not in books for url in plan):
            error='Quedan publicaciones de esta consulta pendientes de validar o guardar.'
        if error:
            self.state['failures'][str(index)] = str(error)
        else:
            if index not in self.state['completed']:
                self.state['completed'].append(index)
            self.state['failures'].pop(str(index), None)
        self.state.update(current_index=None, current_query=None)
        self.write()

    def record_book(self,index,book,saved=1):
        if saved<=0 or not book.get('url'): return
        books=self.state.setdefault('books',{}).setdefault(str(index),{})
        key=book_key(book['url'])
        if key not in books:
            books[key]={'url':book['url'],'title':book.get('title',''),'saved_at':datetime.now(timezone.utc).isoformat()}
            self.state['saved']+=int(saved)
            self.credited_current+=int(saved)
            self.write()


def progress_view(state):
    total = len(state.get('queries', []))
    completed = len(set(state.get('completed', [])))
    failed = len(state.get('failures', {}))
    return {'total': total, 'completed': completed, 'failed': failed,
            'pending': max(0, total - completed),
            'percent': round(completed / total * 100, 1) if total else 0,
            'current_query': state.get('current_query'), 'current_index': state.get('current_index'),
            'saved': state.get('saved', 0), 'updated_at': state.get('updated_at')}
