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
        self.http_active = 0
        self.owned = defaultdict(dict)
        self.samples = defaultdict(list)
        self.cooldown = {}
        current = now or datetime.now(timezone.utc).timestamp()
        self.current = current
        self.intervals = defaultdict(list)
        self.quote_samples = []
        self.wait = 0
        for job in jobs.jobs.values():
            kind = job['kind']
            owner = job.get('deep_request_id')
            if owner:
                self.owned[owner][kind] = job
            if job['status'] in active:
                self.busy[kind] += 1
                if job.get("http_only"):
                    self.http_active += 1
                if not owner:
                    self.manual.add(kind)
            elif job['status'] in ('failed', 'completed') and kind in sources:
                end = timestamp(job.get('finished_at'))
                start = timestamp(job.get('started_at'))
                if end and start:
                    self.samples[kind].append((end, max(0, end-start), job['status']=='completed', job.get('error') or ''))
            began = timestamp(job.get('started_at'))
            ended = current if job['status'] == 'running' else timestamp(job.get('finished_at'))
            if began and ended > current-3600 and ended > began:
                self.intervals[kind].append((max(current-3600,began), min(ended,current)))
            if job.get('ranked_quote') and job['status'] in ('failed','completed') and began and ended:
                self.quote_samples.append((ended,ended-began,bool(job.get('verified_quote'))))
        self.quote_samples.sort(reverse=True)
        del self.quote_samples[20:]
        if not self.busy['mercadolibre'] and any(j.get('kind')=='mercadolibre' and j.get('ranked_quote') for j in jobs.jobs.values()):
            from mercadolibre_pacing import next_search_delay
            self.wait = next_search_delay(current)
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
        return (not (kind == "mercadolibre" and self.wait) and kind not in self.manual and self.busy[kind] < maximum
                and sum(self.busy.values()) < self.limit
                and (kind not in BROWSERS or sum(self.busy[k] for k in BROWSERS) - self.http_active < self.browser_limit))

    def choose(self, heads):
        browser_heads = [h for h in heads if h[-1] in BROWSERS]
        ml = [h for h in browser_heads if h[-1] == 'mercadolibre']
        others = [h for h in browser_heads if h[-1] != 'mercadolibre']
        if not ml or not others:
            return min(heads)[-1]
        remaining = self.browser_limit + self.http_active - sum(self.busy[k] for k in BROWSERS)
        if remaining != 1:
            return min(heads)[-1]
        if self.browser_limit > 1:
            preferred_heads = ml
        else:
            last = max(((r[0], k) for k in BROWSERS for r in self.samples[k][:1]), default=(0,None))[1]
            preferred_heads = others if last in (None,'mercadolibre') else ml
        return min(preferred_heads + [h for h in heads if h[-1] not in BROWSERS])[-1]

    def metrics(self, rows, sources):
        stats = []
        for kind in sources:
            samples = self.samples[kind]
            occupied = 0
            previous = self.current-3600
            for start,end in sorted(self.intervals[kind]):
                occupied += max(0, end-max(previous,start))
                previous = max(previous,end)
            stats.append(dict(source=kind, active=self.busy[kind], busyPercent=round(occupied/36,1),
                waiting=sum(kind not in row.get('sources', []) and
                            self.owned[row['requestId']].get(kind, {}).get('status') not in ('running','queued','stopping')
                            for row in rows),
                samples=len(samples), completed=sum(s[2] for s in samples),
                seconds=round(sum(s[1] for s in samples) / len(samples), 1) if samples else None,
                cooldown=max(self.cooldown.get(kind, 0), self.wait if kind=="mercadolibre" else 0)))
        return dict(limit=self.limit, browserLimit=self.browser_limit, sources=stats,
                    rankedQuotes=len(self.quote_samples), verifiedQuotes=sum(r[2] for r in self.quote_samples),
                    rankedSeconds=round(sum(r[1] for r in self.quote_samples)/len(self.quote_samples),1)
                    if self.quote_samples else None)
