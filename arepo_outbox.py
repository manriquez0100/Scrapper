"""Dispatch only the latest unanswered inbound message confirmed by a live Meta read."""
import asyncio
from datetime import datetime, timezone
import hashlib
import logging
import time

from arepo_email_trigger import configured, send_trigger, DeliveryUncertain

log = logging.getLogger(__name__)


def eligible(profile, event, closed):
    state = profile.get('meta', {})
    messages = state.get('messages') or []
    if not messages or messages[-1]['role'] != 'user' or not state.get('needs_reply'):
        return False
    if state.get('status') in ('closed', 'sent', 'sending', 'delivery_unknown') or closed(profile, state):
        return False
    if event['id'] != f"{state['page_id']}:{state['thread_id']}:{messages[-1]['id']}":
        return False
    return not any(r.get('fingerprint') == state.get('fingerprint') and
                   r.get('status') in ('sent', 'sending', 'unknown')
                   for r in profile.get('outbound', {}).values())


def profile_for(data, event):
    return data['clients'].get('meta:' + event['id'].split(':', 1)[0] + ':' + event['thread_id'], {})


def register(db, event):
    # One deterministic private document, with no contact details or conversation text.
    digest = hashlib.sha256(event['id'].encode()).hexdigest()
    db.collection('meta_arepo_events').document(digest).set({
        'threadHash': hashlib.sha256(event['thread_id'].encode()).hexdigest(),
        'observedAt': event['observed_at'], 'channel': 'messenger',
    }, timeout=10, retry=None)


class ArepoOutbox:
    stage_gate = None
    def __init__(self, read, write, load, lock, reader, closed, db):
        self.read, self.write, self.load = read, write, load
        self.lock, self.reader, self.closed, self.db = lock, reader, closed, db
        self.wake = asyncio.Event()
        self.registry_wake = asyncio.Event()
        self.verified = {}
        self.review_at = 0
        self.reviewed = {}

    def observe(self, settings, profile, snapshot, changed):
        thread = snapshot['thread_id']
        messages = snapshot['messages']
        if not messages:
            return
        event = {'id':f"{snapshot['page_id']}:{thread}:{messages[-1]['id']}",
                 'thread_id':thread, 'name':snapshot['name'], 'url':snapshot['url']}
        pending = settings.setdefault('arepo_email_pending', [])
        prior = next((x for x in pending if x['id'] == event['id']), None)
        if not changed and not any(x['thread_id'] == thread for x in pending):
            return
        if messages[-1]['id'] != profile['meta']['messages'][-1]['id']:
            return  # Older window, not proof of a reply.
        pending[:] = [x for x in pending if x['thread_id'] != thread]
        if (not (prior or changed) or not eligible(profile, event, self.closed)
                or event['id'] in settings.get('arepo_email_sent', [])
                or event['id'] in settings.get('arepo_email_uncertain', [])):
            return
        event = {**(prior or {}), **event}
        event.pop('messages', None)
        event.setdefault('observed_at', datetime.now(timezone.utc).isoformat())
        pending.insert(0, event)
        self.verified[event['id']] = time.monotonic()
        self.wake.set()

    async def prepare(self):
        async with self.lock:
            settings = self.read()
            pending = settings.get('arepo_email_pending', [])
            if not settings.get('enabled') or not pending:
                return
            now = time.monotonic()
            data = await self.load()
            valid, check, selected = [], [], None
            sent = set(settings.get('arepo_email_sent', []))
            uncertain = settings.setdefault('arepo_email_uncertain', [])
            for event in pending:
                eid, thread = event['id'], event['thread_id']
                if event.get('sending'):
                    if eid not in uncertain:
                        uncertain.append(eid)
                    continue
                profile = profile_for(data, event)
                if (eid in sent or eid in uncertain or thread in settings.get('excluded_thread_ids', [])
                        or not eligible(profile, event, self.closed)):
                    continue
                valid.append(event)
                if self.stage_gate and not self.stage_gate(profile, settings):
                    continue
                if now - self.verified.get(eid, -1000) > 300:
                    if now >= self.reviewed.get(thread, 0):
                        check.append(thread)
                elif selected is None and event.get('retry_at', 0) <= time.time():
                    selected = event
            if check and now >= self.review_at:
                for thread in dict.fromkeys(check[:settings['batch_clients']]):
                    self.reader.priority_history.put(thread)
                    self.reviewed[thread] = now + max(600, settings['interval_minutes'] * 120)
                if not self.review_at:
                    self.reader.wake_event.set()
                self.review_at = now + settings['interval_minutes'] * 60
            settings['arepo_email_pending'] = valid
            if selected:
                selected['sending'] = True
                if not selected.get('registered'):
                    selected['registered'] = True
                    settings.setdefault('arepo_registry', []).append(
                        {k:selected[k] for k in ('id','thread_id','observed_at')})
                    self.registry_wake.set()
            if selected or len(pending) != len(valid):
                self.write(settings)
            if selected:
                profile = profile_for(data, selected)
                state = profile['meta']
                # A repeated title updates its old record in-place. Do not
                # mistake the most recently appended record for that quote.
                searches = profile.get('searches') or []
                search = max(searches, key=lambda s:s.get('updated_at') or s.get('created_at') or '', default={})
                quote = {key: search[key] for key in ('key','status','created_at','results_count') if key in search}
                return {**selected, 'messages':state['messages'][-10:], 'status':state['status'], 'quote':quote,
                        'local_pilot':bool(settings.get('auto_send_enabled'))}

    async def finish(self, event, outcome):
        async with self.lock:
            settings = self.read()
            eid = event['id']
            pending = settings.get('arepo_email_pending', [])
            if outcome == 'retry':
                for item in pending:
                    if item['id'] == eid:
                        item.pop('sending', None)
                        item['attempts'] = item.get('attempts', 0) + 1
                        item['retry_at'] = time.time() + min(1800, 30 * 2**min(item['attempts'], 6))
                settings['arepo_email_last_error'] = 'SMTP pendiente de reintento'
            else:
                self.verified.pop(eid, None)
                settings['arepo_email_pending'] = [x for x in pending if x['id'] != eid]
                key = 'arepo_email_' + outcome
                settings[key] = (settings.get(key, []) + [eid])[-2000:]
                if outcome == 'sent':
                    settings['arepo_email_last_sent_at'] = datetime.now(timezone.utc).isoformat()
                    settings.pop('arepo_email_last_error', None)

            self.write(settings)

    async def sync_registry(self):
        for _ in range(5):
            if self.db is None:
                return
            rows = self.read().get('arepo_registry', [])
            if not rows:
                return
            await asyncio.to_thread(register, self.db, rows[0])
            async with self.lock:
                settings = self.read()
                settings['arepo_registry'] = [r for r in settings.get('arepo_registry', []) if r['id'] != rows[0]['id']]
                self.write(settings)

    async def registry_loop(self):
        # A delayed or rejected Firestore audit cannot hold the SMTP queue.
        while True:
            self.registry_wake.clear()
            try:
                if configured():
                    await self.sync_registry()
            except Exception as exc:
                log.warning('AREPO Firestore %s', type(exc).__name__)
                await asyncio.sleep(300)
                continue
            try:
                await asyncio.wait_for(self.registry_wake.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass

    async def run(self):
        registry = asyncio.create_task(self.registry_loop())
        try:
            await self.dispatch()
        finally:
            registry.cancel()
            await asyncio.gather(registry, return_exceptions=True)

    async def dispatch(self):
        import arepo_dot_queue
        while True:
            self.wake.clear()
            try:
                if configured() and not arepo_dot_queue.enabled() and not arepo_dot_queue.opening:
                    event = await self.prepare()
                    if event:
                        try:
                            def dispatch_current():
                                if arepo_dot_queue.enabled() or arepo_dot_queue.opening:
                                    return False
                                if self.stage_gate:
                                    profile = profile_for(data, event)
                                    if not eligible(profile, event, self.closed) or not self.stage_gate(profile, self.read()):
                                        return False
                                return send_trigger(event)
                            data = await self.load() if self.stage_gate else None
                            outcome = 'sent' if await asyncio.to_thread(dispatch_current) else 'retry'
                        except DeliveryUncertain:
                            outcome = 'uncertain'
                        except Exception as exc:
                            log.warning('AREPO SMTP %s', type(exc).__name__)
                            outcome = 'retry'
                        await self.finish(event, outcome)
                        self.wake.set()
            except Exception:
                log.exception('AREPO: error al revisar la cola')
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass
