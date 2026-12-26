"""One scraper CLI at a time per child. Never share a browser across suppliers."""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
import json
from pathlib import Path
import runpy
import subprocess
import sys
import time
import traceback
import os

_driver = None
_reuse = False


def close_browser(driver):
    try:
        driver.quit()
    except Exception:
        pass
    finally:
        lock = getattr(driver, '_amazon_profile_lock', None)
        if lock:
            lock.close()


def acquire(factory):
    global _driver
    if not _reuse:
        return factory()
    if _driver is not None:
        try:
            if len(_driver.window_handles) == 1:
                return _driver
        except Exception:
            pass
        close_browser(_driver)
        _driver = None
    _driver = factory()
    return _driver


def release(driver):
    if driver is not _driver:
        close_browser(driver)


def serve(script):
    global _reuse
    _reuse = True
    sys.path.insert(0, str(Path(script).parent))
    try:
        for line in sys.stdin:
            args, path, log = json.loads(line)
            os.environ['SCRAPER_PROGRESS_FILE'] = path
            sys.argv = [script, *args]
            code = 0
            with open(log, 'a', encoding='utf-8', buffering=1) as stream, redirect_stdout(stream), redirect_stderr(stream):
                try:
                    runpy.run_path(script, run_name='__main__')
                except SystemExit as exc:
                    if exc.code:
                        print(exc.code)
                        code = 1
                except Exception:
                    traceback.print_exc()
                    code = 1
                finally:
                    import scraper_checkpoint
                    if scraper_checkpoint._active_checkpoint:
                        scraper_checkpoint._active_checkpoint.close()
                    # Recheck the next customer's results against Firestore.
                    if 'firestore_catalog' in sys.modules:
                        sys.modules['firestore_catalog']._recent_saves.clear()
            print('CLI_DONE', code, flush=True)
            if code:
                break
    finally:
        if _driver is not None:
            close_browser(_driver)


class SessionPool:
    def __init__(self):
        self.idle = {}
        self.leased = set()

    def discard(self, process):
        entry = self.idle.pop(process, None)
        if entry:
            entry[1].cancel()
        self.leased.discard(process)
        try:
            process.stdin.close()
        except OSError:
            pass
        def reap():
            process.wait()
            process.stdout.close()
        asyncio.create_task(asyncio.to_thread(reap))

    def take(self, command, env, cwd, cap):
        key = command[2]
        for proc, (script, timer) in list(self.idle.items()):
            if proc.poll() is not None:
                self.discard(proc)
            elif script == key:
                timer.cancel()
                del self.idle[proc]
                self.leased.add(proc)
                return proc
        while self.idle and len(self.idle) + len(self.leased) >= cap:
            self.discard(next(iter(self.idle)))
        proc = subprocess.Popen([sys.executable, '-u', __file__, key], cwd=cwd, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.leased.add(proc)
        return proc

    def put(self, proc, script, healthy):
        if not healthy or proc.poll() is not None:
            self.discard(proc)
            return
        self.leased.discard(proc)
        timer = asyncio.get_running_loop().call_later(75, self.discard, proc)
        self.idle[proc] = (script, timer)

    async def execute(self, process, args, job, timeout):
        payload = [args, job['progress_file'], job['log_file']]
        process.stdin.write((json.dumps(payload) + '\n').encode())
        process.stdin.flush()
        progress = Path(job['progress_file'])
        stamp, changed = progress.stat().st_mtime_ns, time.monotonic()
        while True:
            read = asyncio.create_task(asyncio.to_thread(process.stdout.readline))
            while not read.done():
                await asyncio.wait([read], timeout=min(10, timeout))
                current = progress.stat().st_mtime_ns
                if current != stamp:
                    stamp, changed = current, time.monotonic()
                if not read.done() and time.monotonic() - changed >= timeout:
                    raise TimeoutError('El navegador dejó de actualizar su avance. Se conserva el checkpoint.')
            line = read.result()
            if not line:
                raise RuntimeError('La sesión del navegador se cerró antes de terminar.')
            if line.startswith(b'CLI_DONE '):
                return int(line.split()[1])

    def close(self):
        for process in list(self.idle):
            self.discard(process)


if __name__ == '__main__':
    sys.modules['scraper_session'] = sys.modules[__name__]
    serve(sys.argv[1])
