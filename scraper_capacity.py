"""Capacity planning for one local machine. No remote calls or catalog reads."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import os
import re

BROWSERS = {'amazon', 'mercadolibre', 'abebooks', 'buscalibre'}


def limit(name, default, high):
    try:
        return min(max(int(os.getenv(name, default)), 1), high)
    except ValueError:
        return default


def browser_slots():
    cap = limit('SCRAPER_BROWSER_LIMIT', 2, 4)
    if os.name == 'nt':
        import ctypes
        # MEMORYSTATUSEX: length, load, total physical, available physical, ...
        memory = (ctypes.c_ulonglong * 8)()
        memory[0] = ctypes.sizeof(memory)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)) and memory[2] < 1024 ** 3:
            return 1
    return cap


def preferred(query, sources):
    rare = re.search(r'\b(antigu\w*|raro\w*|descatalogad\w*|primera edicion|agotad\w*|1[5-8]\d\d)\b', query)
    order = (['abebooks', 'patricksrarebooks', 'tobeiradeoza', 'libreroenandanzas'] if rare
             else ['buscalibre', 'amazon', 'mercadolibre', 'gandhi', 'porrua'])
    return sorted(sources, key=lambda k: order.index(k) if k in order else len(order))


def timestamp(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (AttributeError, ValueError, TypeError):
        return 0


class Capacity:
    def __init__(self, jobs, active, sources, now=None):
        self.limit = getattr(jobs, 'max_concurrent', 4)
        self.browser_limit = browser_slots()
        self.busy = Counter()
        self.manual = set()
        self.owned = defaultdict(dict)
        self.samples = defaultdict(list)
        self.cooldown = {}
        current = now or datetime.now(timezone.utc).timestamp()
        for job in jobs.jobs.values():
            kind = job['kind']
            owner = job.get('deep_request_id')
            if owner:
                self.owned[owner][kind] = job
            if job['status'] in active:
                self.busy[kind] += 1
                if not owner:
                    self.manual.add(kind)
            elif job['status'] in ('failed', 'completed') and kind in sources:
                end = timestamp(job.get('finished_at'))
                start = timestamp(job.get('started_at'))
                if end and start:
                    self.samples[kind].append((end, max(0, end-start), job['status']=='completed', job.get('error') or ''))
        for kind, samples in self.samples.items():
            samples.sort(reverse=True)
            del samples[20:]
            end, _, ok, reason = samples[0]
            if ok:
                continue
            pause = 900 if re.search(r'captcha|verificaci[oó]n manual|429|too many requests', reason, re.I) else (
                120 if len(samples) >= 3 and all(not s[2] for s in samples[:3]) else 0)
            if end + pause > current:
                self.cooldown[kind] = int(end + pause - current) + 1

    def available(self, kind):
        maximum = limit('SCRAPER_BUSCALIBRE_LIMIT', 2, 2) if kind == 'buscalibre' else 1
        return (kind not in self.manual and self.busy[kind] < maximum
                and sum(self.busy.values()) < self.limit
                and (kind not in BROWSERS or sum(self.busy[k] for k in BROWSERS) < self.browser_limit))

    def metrics(self, rows, sources):
        stats = []
        for kind in sources:
            samples = self.samples[kind]
            stats.append(dict(source=kind, active=self.busy[kind],
                waiting=sum(kind not in row.get('sources', []) and
                            self.owned[row['requestId']].get(kind, {}).get('status') not in ('running','queued','stopping')
                            for row in rows),
                samples=len(samples), completed=sum(s[2] for s in samples),
                seconds=round(sum(s[1] for s in samples) / len(samples), 1) if samples else None,
                cooldown=self.cooldown.get(kind, 0)))
        return dict(limit=self.limit, browserLimit=self.browser_limit, sources=stats)
