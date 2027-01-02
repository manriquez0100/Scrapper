"""Importación persistente y generación de borradores por conversación."""
import asyncio
import hashlib
import json
import logging
import traceback
from logging.handlers import RotatingFileHandler
import os
import random
import time
import re
from contextlib import asynccontextmanager, closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, NAMESPACE_URL, uuid5
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from scrappers.meta_inbox import MetaInboxReader, SendFailure, validate_url, merge_messages, outgoing_after
from scraper_checkpoint import atomic_json
from sales_router import welcome_message
from business_insights import lifecycle, write_report
from customer_lifecycle import normalized, route, subscription
from arepo_email_trigger import configured as email_configured
from arepo_outbox import ArepoOutbox
import arepo_stages as stages

logger = logging.getLogger(__name__)


def write_delivery_log(directory, receipt, event, **details):
    # Correlate a failure by request UUID without storing customer names, text or URLs.
    path = directory / 'logs' / 'meta-delivery.log'
    try:
        path.parent.mkdir(exist_ok=True)
        message = json.dumps({'at': datetime.now(timezone.utc).isoformat(),
                              'request_id': receipt.get('request_id'), 'kind': receipt.get('kind'),
                              'event': event, **details}, ensure_ascii=False)
        with closing(RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3, encoding='utf-8')) as handler:
            handler.handle(logger.makeRecord(__name__, logging.INFO, __file__, 0, message, (), None))
    except OSError:
        logger.exception('No se pudo escribir el registro de envíos de Meta')


def delivery_diagnostic(error):
    cause = error.__cause__ or error
    stack = traceback.extract_tb(cause.__traceback__)
    reason = str(error) if isinstance(error, SendFailure) else 'Error del lector de Meta'
    if isinstance(cause, ValueError) and stack and Path(stack[-1].filename).name == 'meta_inbox.py':
        reason = str(cause)
    return {'stage': getattr(error, 'stage', 'reader'), 'exception': type(cause).__name__,
            'trace': [f'{Path(f.filename).name}:{f.lineno}:{f.name}' for f in stack[-8:]],
            'reason': reason}


class MonitorInput(BaseModel):
    urls: list[str] = Field(default_factory=list)
    mode: Literal['resume', 'restart'] = 'resume'


class TargetsInput(BaseModel):
    urls: list[str] = Field(min_length=1)


class DraftInput(BaseModel):
    response: str = Field(max_length=12000)
    fingerprint: str


class QuoteInput(BaseModel):
    fingerprint: str
    index: int = Field(ge=0)
    price: float = Field(gt=0, le=1_000_000)
    edition: str = Field(default='', max_length=160)
    delivery_estimate: str = Field(default='', max_length=160)
    url: str = Field(min_length=10, max_length=2000)
    confirmed: bool


class AutomationInput(BaseModel):
    assistant_enabled: bool | None = None
    auto_send_enabled: bool | None = None


class ScanSettingsInput(BaseModel):
    recent_window: int = Field(default=100, ge=1, le=100)
    batch_clients: int = Field(ge=1, le=30)
    interval_minutes: int = Field(ge=1, le=60)


class ThreadAutomationInput(BaseModel):
    closed: bool


class SentInput(BaseModel):
    fingerprint: str
    kind: Literal['welcome', 'results', 'reply', 'followup'] | None = None
    request_id: UUID | None = None


class SendInput(BaseModel):
    fingerprint: str
    kind: Literal['welcome', 'results', 'reply', 'followup']
    request_id: UUID
    response: str = Field(min_length=1, max_length=2000)


HISTORY_READER_VERSION = 3


def create_meta_workflow(load, save, generate, monitor_path=None, *, event_db=None):
    settings_path = Path(monitor_path) if monitor_path else Path(__file__).with_name("meta_monitor.json")
    reports_dir = settings_path.parent / 'reports'

    def log_attempt(receipt, event, **details):
        write_delivery_log(settings_path.parent, receipt, event, **details)

    def load_settings():
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            settings = {"urls": [], "enabled": False, 'auto_discover': True, 'history_loaded': []}
        settings.setdefault('assistant_enabled', True)
        settings.setdefault('auto_send_enabled', False)
        settings.setdefault('recent_window',100)
        settings.setdefault('batch_clients', max(1, min(30, int(os.getenv('META_MONITOR_RECENT_THREADS', '12')))))
        settings.setdefault('interval_minutes', max(1, min(60, int(os.getenv('META_MONITOR_POLL_MINUTES', '5')))))
        return settings

    def save_settings(settings):
        atomic_json(settings_path, settings)

    async def prepare_history_cache(settings):
        if settings.get('history_reader_version', 0) >= HISTORY_READER_VERSION:
            return
        # Los marcadores antiguos no garantizan que se haya recorrido el historial.
        # Revalidar una vez al actualizar el lector, conservando todos los mensajes.
        data = await load()
        for profile in data['clients'].values():
            if profile.get('meta'):
                profile['meta'].update(history_complete=False, history_status='pending')
        await save(data)
        settings.update(history_loaded=[], scan_checkpoint={}, force_discovery=True, history_reader_version=HISTORY_READER_VERSION)
        save_settings(settings)

    @asynccontextmanager
    async def lifespan(_app):
        settings = load_settings()
        if monitor_path is None:
            # Opening the backend never constitutes permission to open a Meta session.
            import meta_turns
            meta_turns.initialize(reader)
            if settings["enabled"]:
                settings["enabled"]=False
                save_settings(settings)
        elif settings["enabled"] and (settings["urls"] or settings.get('auto_discover', True)):
            await prepare_history_cache(settings)
            run_reader(settings["urls"])
            await queue_recent_pending()
        delivery_task = asyncio.create_task(delivery_loop())
        email_task = asyncio.create_task(outbox.run())
        intake_task = asyncio.create_task(recover_pending()) if monitor_path is None else None
        try:
            yield
        finally:
            delivery_task.cancel()
            if intake_task:
                intake_task.cancel()
                await asyncio.gather(intake_task,return_exceptions=True)
            email_task.cancel()
            await asyncio.gather(delivery_task, email_task, return_exceptions=True)
            reader.stop()
            if reader.thread:
                await asyncio.to_thread(reader.thread.join, 50)
            if getattr(reader,'incremental',False) and reader.owner:
                import meta_turns
                meta_turns.stop_reader(reader)
            if analysis_task and analysis_task.get_loop() == asyncio.get_running_loop():
                analysis_task.cancel()
                await asyncio.gather(analysis_task, return_exceptions=True)

    router = APIRouter(prefix="/facebook/meta", lifespan=lifespan)
    reader = MetaInboxReader()
    lock = asyncio.Lock()
    tasks = {}
    sending = set()
    analysis_task = None
    analysis_dirty = False

    def schedule_analysis():
        nonlocal analysis_task, analysis_dirty
        analysis_dirty = True
        async def update():
            nonlocal analysis_dirty
            while analysis_dirty:
                analysis_dirty = False
                await asyncio.sleep(1)
                await asyncio.to_thread(write_report, await load(), reports_dir)
        if analysis_task is None or analysis_task.done():
            analysis_task = asyncio.create_task(update())

    def enqueue_process(key):
        if getattr(reader,'incremental',False):
            return
        if key not in tasks and load_settings()['assistant_enabled']:
            tasks[key] = asyncio.create_task(process(key))

    def closed_conversation(profile, state):
        if profile.get('automation_closed'):
            return True
        stage = profile.get('lifecycle', {}).get('stage', '')
        if stage in ('Pago confirmado en el chat', 'Pago reportado por verificar', 'Envío reportado'):
            return True
        latest = normalized(state.get('latest_message', ''))
        if re.search(r'\b(?:ya (?:lo |la )?(?:compre|recibi|encontre)|ya no (?:lo |la )?necesito|no gracias|no me interesa)\b', latest):
            return True
        return bool(re.fullmatch(r'(?:ok|okay|gracias|muchas gracias|listo|perfecto|entendido|eso es todo|hasta luego|ya no necesito nada)[.! ]*', latest))

    async def recover_pending():
        import meta_intake
        until=0
        while True:
            try:
                settings=load_settings()
                if os.getenv('AREPO_PILOT')=='1':
                    now=asyncio.get_running_loop().time()
                    if now>=until and not getattr(reader,'incremental',False):
                        async with lock:
                            data=await load()
                            settings=load_settings()
                        await asyncio.to_thread(meta_intake.recover,data,settings,closed_conversation)
                        until=now+120
                    await asyncio.to_thread(meta_intake.deliver)
            except Exception:
                logger.exception('Revisión local de solicitudes pendiente')
            await asyncio.sleep(60)

    def ensure_due(state):
        marker = f"{state.get('fingerprint')}:{state.get('draft_kind')}"
        if state.get('auto_send_due_marker') == marker:
            return False
        base = datetime.now(timezone.utc)
        try:
            if state.get('draft_kind') == 'welcome':
                observed = datetime.fromisoformat(state.get('last_customer_observed_at', ''))
                if observed.tzinfo is None: observed = observed.replace(tzinfo=timezone.utc)
                base = max(base, observed)
            else:
                last_outbound = state.get('last_outbound_at')
                if last_outbound:
                    sent = datetime.fromisoformat(last_outbound)
                    if sent.tzinfo is None: sent = sent.replace(tzinfo=timezone.utc)
                    base = max(base, sent)
        except (ValueError, TypeError):
            pass
        state['auto_send_due_marker'] = marker
        state['auto_send_due_at'] = (base + timedelta(minutes=random.randint(5, 20))).isoformat()
        return True

    async def delivery_loop():
        while True:
            try:
                if monitor_path is None:
                    await search_followups.run_once()
                if not getattr(reader,'incremental',False) and load_settings()['auto_send_enabled']:
                    data = await load()
                    for key, profile in data['clients'].items():
                        state = profile.get('meta', {})
                        if state.get('status') == 'ready' and state.get('auto_send_eligible'):
                            await send_ready_automatically(key)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('No se pudo revisar la agenda de envíos de Meta')
            await asyncio.sleep(30)

    outbox = ArepoOutbox(load_settings, save_settings, load, lock, reader, closed_conversation, event_db)
    search_followups = None
    if monitor_path is None:
        from arepo_followups import PendingFollowups, drafts
        from arepo_requests import local
        from fastapi import Depends
        import arepo_autonomy, arepo_dot_queue
        def transport_settings():
            return arepo_autonomy.transport(reader,load_settings)
        search_followups = PendingFollowups(reader, load, save, lock, transport_settings)
        router.add_api_route('/pending-search-followups',drafts,methods=['GET'],dependencies=[Depends(local)])
        outbox.stage_gate = stages.meta_allowed
        stages.transport = transport_settings

    async def queue_recent_pending():
        """Recheck recent unsent drafts in Meta before automatic delivery."""
        data = await load()
        cutoff = datetime.now(timezone.utc) - timedelta(hours=12)
        for profile in data['clients'].values():
            state = profile.get('meta', {})
            if state.get('status') != 'ready' or not state.get('needs_reply'):
                continue
            try:
                observed = datetime.fromisoformat(state.get('last_customer_observed_at', ''))
                if observed.tzinfo is None:
                    observed = observed.replace(tzinfo=timezone.utc)
                if observed < cutoff:
                    continue
            except (TypeError, ValueError):
                continue
            if any(receipt.get('fingerprint') == state.get('fingerprint')
                   and receipt.get('status') in ('sent', 'sending', 'unknown')
                   and receipt.get('kind') != 'welcome'
                   for receipt in profile.get('outbound', {}).values()):
                continue
            identifier = state.get('thread_id')
            if identifier and identifier not in reader.attention_ids:
                reader.attention_ids.add(identifier)
                reader.priority_history.put(identifier)
        reader.wake_event.set()

    async def send_ready_automatically(key):
        if getattr(reader,'incremental',False) or not load_settings()['auto_send_enabled']:
            return
        if not reader.thread or not reader.thread.is_alive() or reader.state.get('status') in ('waiting_login', 'error', 'stopped', 'stopping', 'reconnecting', 'starting'):
            return
        async with lock:
            data = await load()
            profile = data['clients'].get(key, {})
            state = profile.get('meta', {})
            if closed_conversation(profile, state) or not state.get('needs_reply') or state.get('status') != 'ready':
                return
            try:
                observed = datetime.fromisoformat(state['last_customer_observed_at'])
                if observed.tzinfo is None: observed = observed.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - observed > timedelta(hours=12):
                    return
            except (KeyError, ValueError, TypeError):
                return
            if ensure_due(state):
                await save(data)
            try:
                due = datetime.fromisoformat(state['auto_send_due_at'])
                if datetime.now(timezone.utc) < due:
                    return
            except (KeyError, ValueError, TypeError):
                return
        kind = state.get('draft_kind')
        if kind != 'welcome' and state.get('progress', {}).get('review_required'):
            return
        if not state.get('auto_send_eligible') or not state.get('needs_reply') or state.get('status') != 'ready':
            return
        # Payment questions and ambiguous requests remain for human review.
        # A completed search with no verified result can still receive an update.
        search_unavailable = (kind == 'reply' and state.get('progress', {}).get('request', {}).get('action') == 'search'
                              and not state.get('results'))
        if kind not in ('welcome', 'results', 'followup') and not search_unavailable:
            return
        if kind == 'results' and (not state.get('results') or any(
                result.get('availability') is not True or result.get('price_includes_shipping') is not True
                or not result.get('url') or not isinstance(result.get('price'), (int, float))
                or result['price'] <= 0 or result.get('source') in ('abebooks', 'tobeiradeoza', 'patricksrarebooks')
                and not result.get('seller_verified_at') for result in state['results'])):
            return
        fingerprint = state['fingerprint']
        request_id = uuid5(NAMESPACE_URL, f'{key}:{fingerprint}:{kind}')
        try:
            await send(state['thread_id'], SendInput(fingerprint=fingerprint, kind=kind,
                       request_id=request_id, response=state['response']), auto=True)
        except HTTPException:
            # The draft stays visible for manual review if Meta or verification fails.
            pass
        except Exception:
            logger.exception('No se pudo enviar automáticamente el borrador de Meta')

    def finish_delivery(profile, fingerprint, kind):
        state = profile['meta']
        state['last_outbound_at'] = now()
        if kind == 'welcome':
            profile['service_intro_sent_at'] = now()
            if state['fingerprint'] == fingerprint:
                pending = state.pop('pending_results_draft', None)
                if pending:
                    state.update(pending)
                    state.update(status='ready', draft_kind=pending.get('draft_kind', 'results'),
                                 awaiting_results=False, needs_reply=True)
                    ensure_due(state)
                elif state.get('search_in_progress'):
                    state.update(status='processing', response='', draft_kind='results',
                                 awaiting_results=True, needs_reply=True)
                else:
                    state.update(status='queued', response='', draft_kind='results', progress={},
                                 awaiting_results=True, needs_reply=True)
        elif kind == 'results' and state['fingerprint'] == fingerprint:
            state.update(status='ready', draft_kind='followup', response=(
                f"Si alguna de estas opciones le interesa, {profile['name'].split()[0]}, "
                'con gusto le ayudo a confirmar la edición y a completar su pedido. Quedo al pendiente de sus dudas.'),
                processed_at=now(), needs_reply=True, awaiting_results=False)
            ensure_due(state)
        elif state['fingerprint'] == fingerprint:
            state.update(status='sent', manually_sent_at=now(), needs_reply=False, awaiting_results=False)

    def run_reader(urls):
        loop = asyncio.get_running_loop()
        settings = load_settings()
        reader.recent_window = settings['recent_window']
        reader.recent_limit = settings['batch_clients']
        reader.poll_seconds = settings['interval_minutes'] * 60
        reader.auto_discover = settings.get('auto_discover', True)
        reader.full_history = True
        reader.history_loaded = set(settings.get('history_loaded', []))
        reader.discovered_names = settings.get('discovered_names', {})
        reader.excluded_ids = set(settings.get('excluded_thread_ids', []))
        checkpoint = settings.get('scan_checkpoint', {})
        pending_discovery = bool(checkpoint.get('folder_positions')) and not checkpoint.get('discovery_complete')
        reader.skip_initial_discovery = settings.get('last_mode', 'resume') == 'resume' and bool(urls) and not settings.get('force_discovery') and not pending_discovery
        # Only the explicit restart action clears checkpoints. A backend restart
        # after Escanear todo must resume the checkpoint it has since created.
        reader.resume_discovery = bool(checkpoint)
        reader.discovery_checkpoint = checkpoint
        reader.history_checkpoints = settings.get('history_checkpoints', {})
        reader.profiles=lambda: asyncio.run_coroutine_threadsafe(load(),loop).result(timeout=20)
        reader.start(urls, lambda snapshot: asyncio.run_coroutine_threadsafe(ingest(snapshot), loop).result(timeout=30))

    def view():
        settings = load_settings()
        visible = {key:value for key,value in settings.items() if key not in ('arepo_email_pending', 'arepo_email_sent', 'arepo_registry', 'arepo_email_uncertain')}
        return {**reader.state, **visible, 'arepo_email_configured':email_configured(),
                'arepo_email_sent_count':len(settings.get('arepo_email_sent', [])),
                'arepo_email_uncertain_count':len(settings.get('arepo_email_uncertain', [])),
                'arepo_registry_pending_count':len(settings.get('arepo_registry', [])),
                'arepo_email_pending_count':len(settings.get('arepo_email_pending', [])),
                'urls': list(dict.fromkeys(settings['urls'] + reader.get_urls())),
                'discovered_names': dict(reader.discovered_names),
                'auto_send_enabled': settings['auto_send_enabled'],
                'assistant_enabled': settings['assistant_enabled']}

    @router.put('/automation')
    async def automation(body: AutomationInput):
        if monitor_path is None and (arepo_dot_queue.enabled() or arepo_dot_queue.opening):
            raise HTTPException(409,'Detén la sesión de Dot antes de cambiar de piloto.')
        async with lock:
            settings = load_settings()
            if body.assistant_enabled is not None:
                settings['assistant_enabled'] = body.assistant_enabled
            if body.auto_send_enabled is not None:
                settings['auto_send_enabled'] = body.auto_send_enabled
            save_settings(settings)
            if settings['assistant_enabled']:
                data = await load()
                for key, profile in data['clients'].items():
                    if profile.get('meta', {}).get('status') == 'queued':
                        enqueue_process(key)
        return view()

    @router.put('/scan-settings')
    async def scan_settings(body: ScanSettingsInput):
        async with lock:
            settings = load_settings()
            reader.recent_window = settings['recent_window'] = body.recent_window
            reader.window_offset = 0
            settings['batch_clients'] = body.batch_clients
            settings['interval_minutes'] = body.interval_minutes
            save_settings(settings)
            reader.recent_limit = body.batch_clients
            reader.poll_seconds = body.interval_minutes * 60
            reader.wake_event.set()
        return view()

    async def activate(urls, mode='resume', authorized=False):
        if monitor_path is None and not authorized:
            raise HTTPException(409,'Usa el inicio autorizado del lector incremental en Scrapers y avisos.')
        async with lock:
            settings = load_settings()
            if not settings_path.exists():
                data = await load()
                settings["urls"] = [p["meta"]["url"] for p in data["clients"].values()
                                    if p.get("meta", {}).get("url")]
            if monitor_path is not None:
                await prepare_history_cache(settings)
            # Agregar es acumulativo; una URL nueva nunca sustituye las anteriores.
            unique = {}
            try:
                for url in settings["urls"] + urls:
                    unique[validate_url(url)] = url
            except ValueError as error:
                raise HTTPException(422, str(error))
            if not unique and not settings.get('auto_discover', True):
                raise HTTPException(422, "Agrega la URL de al menos una conversación.")
            if reader.state["status"] == "stopping":
                raise HTTPException(409, "Espera a que termine de detenerse el lector.")
            if mode == 'restart':
                if reader.thread and reader.thread.is_alive():
                    raise HTTPException(409, 'Pausa el lector antes de iniciar un escaneo completo nuevo.')
                data = await load()
                for profile in data['clients'].values():
                    if profile.get('meta'):
                        profile['meta'].update(history_complete=False, history_status='pending')
                await save(data)
                settings.update(history_loaded=[], scan_checkpoint={}, history_checkpoints={})
            settings['last_mode'] = mode
            settings.update(urls=list(unique.values()), enabled=True)
            added_ids = {validate_url(url) for url in urls}
            settings['excluded_thread_ids'] = [i for i in settings.get('excluded_thread_ids', []) if i not in added_ids]
            reader.excluded_ids = set(settings['excluded_thread_ids'])
            save_settings(settings)
            if reader.thread and reader.thread.is_alive():
                reader.update_urls(settings["urls"])
            else:
                if mode == 'restart':
                    reader.discovery_requested.set()
                run_reader(settings["urls"])
        if monitor_path is not None:
            await queue_recent_pending()
        return view()

    def now():
        return datetime.now(timezone.utc).isoformat()

    async def process(key):
        try:
            async with lock:
                data = await load()
                profile = data["clients"][key]
                state = profile["meta"]
                fingerprint = state["fingerprint"]
                if state["status"] != "queued":
                    return
                state.update(status="processing", draft_kind='reply', error="", progress={"stage": "extracting", "message": "Interpretando la solicitud"})
                snapshot = dict(state)
                intent, response = route(profile, state["latest_message"], now())
                await save(data)
            images, results = [], []
            async def report(**updates):
                async with lock:
                    current = await load()
                    target = current["clients"][key]["meta"]
                    if target["fingerprint"] == fingerprint:
                        target.setdefault("progress", {}).update(updates)
                        if updates.get('stage') == 'searching':
                            target['draft_kind'] = 'results'
                            target['search_in_progress'] = True
                            if not current['clients'][key].get('service_intro_sent_at'):
                                request = target['progress']['request']
                                target.update(status='ready', draft_kind='welcome', response=welcome_message(profile['name'], request['query']), results=[], catalog_images=[])
                                target['progress'].update(stage='searching', message='Saludo listo; búsqueda en curso')
                        await save(current)
            if intent in ("atencion", "busqueda", "seguimiento"):
                response, images, results = await generate(profile["name"], snapshot["messages"], snapshot["latest_message"], report)
            async with lock:
                data = await load()
                profile = data["clients"][key]
                state = profile["meta"]
                if state["fingerprint"] == fingerprint:
                    request = state.get("progress", {}).get("request", {})
                    if request.get("action") == "search":
                        intent = "busqueda"
                        profile["last_book_request"] = {**request, "updated_at": now()}
                        searches = profile.setdefault("searches", [])
                        query_key = normalized(request["query"])
                        search = next((s for s in searches if s["key"] == query_key), None)
                        if search is None:
                            search = {"key": query_key, "request": snapshot["latest_message"], "created_at": now()}
                            searches.append(search)
                        search.update(status="RESULTS_FOUND" if results else "SEARCHING_BOOK", results_count=len(results),
                                      updated_at=now())
                    completed_draft = {'response': response, 'catalog_images': images,
                                       'results': results, 'intent': intent, 'processed_at': now()}
                    state['search_in_progress'] = False
                    if closed_conversation(profile, state) or state.get('status') == 'closed':
                        state.update(status='closed', needs_reply=False, response='', auto_send_eligible=False)
                        await save(data)
                        return
                    if request.get('action') == 'search' and state.get('draft_kind') == 'welcome' and not profile.get('service_intro_sent_at'):
                        if not results:
                            completed_draft['draft_kind'] = 'reply'
                        state['pending_results_draft'] = completed_draft
                        state.setdefault('progress', {}).update(stage='results_waiting_welcome', count=len(results),
                            message='Cotización preparada; envía primero el saludo')
                    else:
                        state.update(status='ready', **completed_draft)
                        if request.get('action') == 'search' and not results:
                            state['draft_kind'] = 'reply'
                        state.setdefault('progress', {}).update(stage='ready', count=len(results), message='Respuesta lista para revisar y enviar')
                    profile.setdefault("events", []).append({
                        "id": fingerprint, "at": now(), "channel": "Messenger importado",
                        "intent": intent, "message": snapshot["latest_message"], "response": response,
                    })
                    if not request and intent == "busqueda" and profile.get("searches"):
                        profile["searches"][-1]["status"] = "RESULTS_FOUND" if results else "SEARCHING_BOOK"
                    await save(data)
        except Exception as error:
            async with lock:
                data = await load()
                state = data["clients"][key]["meta"]
                if state["status"] == "processing":
                    state.update(status="error", error=str(error))
                    await save(data)
        finally:
            tasks.pop(key, None)
            data = await load()
            if data["clients"].get(key, {}).get("meta", {}).get("status") == "queued":
                enqueue_process(key)
            else:
                await send_ready_automatically(key)

    async def ingest(snapshot):
        snapshot = dict(snapshot)
        incremental = snapshot.pop('incremental',False)
        if 'scanner_checkpoint' in snapshot:
            async with lock:
                settings = load_settings()
                settings['scan_checkpoint'] = snapshot['scanner_checkpoint']
                settings['last_mode'] = 'resume'
                if snapshot['scanner_checkpoint'].get('discovery_complete'):
                    settings['force_discovery'] = False
                save_settings(settings)
            return
        key = f"meta:{snapshot['page_id']}:{snapshot['thread_id']}"
        incoming = [m for m in snapshot["messages"] if m["role"] == "user"]
        discovered_only = snapshot.pop('discovered_only', False)
        historical_import = snapshot.pop('historical_import', False)
        live_new_thread = snapshot.pop('live_new_thread', False)
        recent_inbox = snapshot.pop('recent_inbox', False)
        if not incoming and incremental:
            import meta_incremental, arepo_requests
            with arepo_requests.transaction() as db:
                meta_incremental.record(db,snapshot,time.time(),closed=True)
            return
        if not incoming and not (discovered_only or historical_import):
            return
        window_backfill = snapshot.pop('window_backfill',False)
        fingerprint = hashlib.sha256(incoming[-1]["id"].encode()).hexdigest() if incoming else ''
        async with lock:
            data = await load()
            profile = data["clients"].setdefault(key, {
                "name": snapshot["name"], "first_seen": now(), "conversation_ids": [],
            })
            previous = profile.get("meta", {})
            if snapshot.get('receipt_only'):
                if not previous: raise HTTPException(409,'No existe historial local')
                previous['messages']=merge_messages(previous.get('messages',[]), snapshot['messages'])
                await save(data)
                return
            # A recent scan often returns the same conversations for hours.
            # Keep the old values of this one client, including delivery receipts,
            # so a no-op scan need not rewrite the entire local archive.
            before = deepcopy(profile) if recent_inbox and previous else None
            baseline = bool(previous.get('fingerprint'))
            if discovered_only:
                fingerprint = previous.get('fingerprint', '')
            if previous.get('status') == 'sending' and key not in sending:
                previous.update(status='delivery_unknown', error='El servicio se reinició durante un envío. Revísalo en Meta antes de continuar.')
                for receipt in profile.get('outbound', {}).values():
                    if receipt['status'] == 'sending':
                        receipt['status'] = 'unknown'
            # Meta puede volver a mostrar una ventana antigua del historial.
            # Un mensaje ya procesado nunca vuelve a reemplazar al último nuevo.
            processed = {event["id"] for event in profile.get("events", [])}
            if fingerprint != previous.get("fingerprint") and fingerprint in processed:
                fingerprint = previous.get("fingerprint", fingerprint)
            changed = previous.get("fingerprint") != fingerprint
            if window_backfill and (not previous.get('fingerprint') or (not changed and previous.get('status')=='history')):
                historical_import = True
            profile.update(name=snapshot["name"], profile_url=snapshot["profile_url"] or profile.get('profile_url', ''),
                           last_seen=now(),
                           channel_identifiers={"page_id": snapshot["page_id"], "thread_id": snapshot["thread_id"]})
            state = {**previous, **snapshot, "fingerprint": fingerprint, "imported_at": now()}
            state["messages"] = merge_messages(previous.get('messages', []), snapshot['messages'])
            history_changed = state['messages'] != previous.get('messages', [])
            if historical_import:
                # Una ventana antigua o un punto de guardado nunca es una nueva
                # solicitud: importar el archivo completo no llama al modelo.
                merged_incoming = [m for m in state['messages'] if m['role'] == 'user']
                latest = merged_incoming[-1] if merged_incoming else None
                state.update(fingerprint=hashlib.sha256(latest['id'].encode()).hexdigest() if latest else '',
                             latest_message=latest['content'] if latest else '',
                             last_customer_message_id=latest['id'] if latest else '',
                             history_checked_at=now(), history_status='complete' if snapshot.get('history_complete') else 'partial')
                state['history_reader_version'] = HISTORY_READER_VERSION
            if discovered_only:
                state.setdefault('status', 'history')
                state.setdefault('latest_message', '')
                state.setdefault('response', '')
            elif historical_import:
                if not baseline or previous.get('fingerprint') != state['fingerprint'] or previous.get('status') in ('history', 'error', 'queued') or (previous.get('status') == 'processing' and key not in tasks):
                    state.update(status='history', response='', results=[], catalog_images=[], progress={})
            elif changed:
                state.update(status="queued", response="", catalog_images=[], error="",
                             progress={}, results=[], latest_message=incoming[-1]["content"], last_customer_message_id=incoming[-1]["id"],
                             last_customer_observed_at=snapshot.get('observed_at') or now(),
                             auto_send_eligible=(baseline or live_new_thread or recent_inbox) and state['messages'][-1]['role'] == 'user',
                             awaiting_results=False, search_in_progress=False)
                state.pop('pending_results_draft', None)
                state.pop('auto_send_due_at', None)
                state.pop('auto_send_due_marker', None)
            elif state.get("status") == "processing" and key not in tasks:
                state["status"] = "queued"
            profile["meta"] = state
            # Meta can show the sent text before its DOM receipt is detectable.
            # Confirm an uncertain send from the actual conversation before
            # continuing; never submit the same greeting a second time.
            for receipt in profile.get('outbound', {}).values():
                if receipt.get('status') != 'unknown' or discovered_only:
                    continue
                anchor = next((m['id'] for m in snapshot['messages'] if m['role'] == 'user'
                               and hashlib.sha256(m['id'].encode()).hexdigest() == receipt['fingerprint']), None)
                if not anchor:
                    continue
                delivered = outgoing_after(snapshot['messages'], anchor, receipt['text'])
                if delivered:
                    receipt.update(status='sent', message_id=delivered['id'], confirmed_at=now(), error='')
                    log_attempt(receipt, 'confirmed_by_history')
                    if receipt['fingerprint'] == state['fingerprint']:
                        state.update(delivery=receipt, error='')
                        finish_delivery(profile, receipt['fingerprint'], receipt['kind'])
            last_is_user = bool(state['messages'] and state['messages'][-1]['role'] == 'user')
            if recent_inbox and last_is_user and not historical_import:
                if state['status'] == 'history':
                    state.update(status='queued', latest_message=incoming[-1]['content'],
                                 last_customer_message_id=incoming[-1]['id'], response='', progress={}, results=[])
                if state['status'] in ('queued', 'ready') and not any(
                        r.get('fingerprint') == state['fingerprint'] and r.get('status') in ('sent', 'sending', 'unknown')
                        and r.get('kind') != 'welcome' for r in profile.get('outbound', {}).values()):
                    state['auto_send_eligible'] = True
            state['needs_reply'] = last_is_user or bool(state.get('awaiting_results')) or (
                state.get('status') in ('ready', 'reviewed') and state.get('draft_kind') in ('followup','results','reply'))
            profile['lifecycle'] = lifecycle(state['messages'])
            if closed_conversation(profile, state) and state.get('status') in ('queued', 'ready', 'reviewed'):
                state.update(status='closed', needs_reply=False, response='', auto_send_eligible=False,
                             awaiting_results=False)
            if historical_import and snapshot.get('history_complete') and not profile.get('historical_consent_checked'):
                if subscription(profile)['status'] == 'NOT_INVITED':
                    for message in state['messages']:
                        if message['role'] != 'user':
                            continue
                        words = normalized(message['content'])
                        if words in ('cancelar', 'baja', 'stop') or any(term in words for term in ('no quiero recibir', 'no mas mensajes', 'dame de baja', 'quiero suscribirme', 'quiero recibir recomendaciones')):
                            route(profile, message['content'], now())
                    subscription(profile)['historical_review'] = True
                profile['historical_consent_checked'] = True
            settings = load_settings()
            if incremental:
                import meta_incremental, arepo_requests
                with arepo_requests.transaction() as db:
                    registered=meta_incremental.record(db,snapshot,time.time(),not last_is_user or closed_conversation(profile,state)
                        or previous.get('status') in ('paid','closed','sending','delivery_unknown','uncertain'))
                if registered:
                    state['followup_anchor']=incoming[-1]['id']
                state['auto_send_eligible']=False
            elif not historical_import and not discovered_only and incoming and (baseline or live_new_thread or recent_inbox):
                if validate_url(snapshot['url']) == snapshot['thread_id']:
                    # A freshly discovered message may already have been cached
                    # by an archive scan. Only promote it on a live inbox read.
                    live_pending = recent_inbox and last_is_user and previous.get('status') == 'history'
                    outbox.observe(settings, profile, snapshot, changed or live_pending)
                    if monitor_path is None and os.getenv('AREPO_PILOT')=='1':
                        event=next((e for e in settings.get('arepo_email_pending',[]) if e['thread_id']==snapshot['thread_id']),None)
                        if event:
                            import meta_intake
                            await asyncio.to_thread(meta_intake.live,event,state['messages'])
            if not any(validate_url(url) == snapshot['thread_id'] for url in settings['urls']):
                settings['urls'].append(snapshot['url'])
            if snapshot.get('history_complete'):
                settings['history_loaded'] = list(set(settings.get('history_loaded', [])) | {snapshot['thread_id']})
            if snapshot.get('history_checkpoint'):
                settings.setdefault('history_checkpoints', {})[snapshot['thread_id']] = snapshot['history_checkpoint']
            settings.setdefault('discovered_names', {})[snapshot['thread_id']] = snapshot['name']
            save_settings(settings)
            session_id = f"meta-{snapshot['page_id']}-{snapshot['thread_id']}"
            if session_id not in profile["conversation_ids"]:
                profile["conversation_ids"].append(session_id)
            conv = next((c for c in data["conversations"] if c["id"] == session_id), None)
            if conv is None:
                conv = {"id": session_id, "created_at": now(), "messages": []}
                data["conversations"].append(conv)
            imported = dict(customer_id=key, client_name=profile["name"], channel="Messenger importado",
                            messages=[{"role": m["role"], "content": m["content"], "source_message_id": m["id"]} for m in state["messages"]])
            subscription(profile)
            if before is not None:
                before['last_seen'] = profile['last_seen']
                before['meta']['imported_at'] = state['imported_at']
            if before != profile or any(conv.get(k) != v for k, v in imported.items()):
                conv.update(imported, updated_at=now())
                await save(data)
        if history_changed or discovered_only:
            schedule_analysis()
        if incremental:
            return
        if not historical_import and state["status"] == "queued" and key not in tasks:
            enqueue_process(key)
        elif not historical_import and recent_inbox and state['status'] == 'ready':
            # The reader calls ingest synchronously. Sending here would wait
            # for that same reader and deadlock the current conversation.
            asyncio.create_task(send_ready_automatically(key))

    @router.post("/start")
    async def start(body: MonitorInput):
        return await activate(body.urls, body.mode)

    @router.post('/resume')
    async def resume():
        result = await activate([], 'resume')
        reader.window_offset = 0
        reader.wake_event.set()
        return result

    @router.post('/scan-all')
    async def scan_all():
        return await activate([], 'restart')

    @router.post("/targets")
    async def add_targets(body: TargetsInput):
        return await activate(body.urls)

    @router.post('/sync')
    async def sync():
        result = await activate([])
        reader.window_offset = 0
        reader.wake_event.set()
        return result

    @router.delete("/targets/{thread_id}")
    async def remove_target(thread_id: str):
        async with lock:
            settings = load_settings()
            settings["urls"] = [url for url in settings["urls"] if validate_url(url) != thread_id]
            settings['excluded_thread_ids'] = list(set(settings.get('excluded_thread_ids', [])) | {thread_id})
            reader.excluded_ids = set(settings['excluded_thread_ids'])
            if not settings["urls"] and not settings.get('auto_discover', True):
                settings["enabled"] = False
                reader.stop()
            reader.update_urls(settings["urls"])
            save_settings(settings)
        return view()

    @router.post("/stop")
    async def stop():
        async with lock:
            if monitor_path is None and arepo_dot_queue.owner==getattr(reader,'owner',None):
                arepo_dot_queue.owner=None
            settings = load_settings()
            settings["enabled"] = False
            save_settings(settings)
            if getattr(reader,'incremental',False):
                import meta_turns
                meta_turns.stop_reader(reader)
            reader.stop()
        return view()

    if monitor_path is None:
        import meta_turns
        start_incremental=meta_turns.install(router,reader,activate,stop)
        arepo_autonomy.install(router,reader,start_incremental,stop,load_settings)

    @router.get("/status")
    async def status():
        data = await load()
        profiles = [p['meta'] for p in data['clients'].values() if p.get('meta')]
        complete = sum(bool(p.get('history_complete')) for p in profiles)
        folders = reader.state.get('folder_coverage', load_settings().get('scan_checkpoint', {}).get('folder_coverage', {}))
        return {**view(), 'scan_progress': {'folders_total':3, 'folders_complete':sum(v.get('status') == 'complete' for v in folders.values()),
                                           'histories_percent':round(complete / len(profiles) * 100, 1) if profiles else 0},
                'stats': {'contacts': len(profiles), 'messages': sum(len(p.get('messages', [])) for p in profiles),
                                  'complete': complete, 'pending': len(profiles) - complete,
                                  'errors': len(reader.state.get('conversation_errors', {}))}}

    @router.post('/history/{thread_id}')
    async def reload_history(thread_id: str):
        async with lock:
            data = await load()
            profile = next((p for p in data['clients'].values() if p.get('meta', {}).get('thread_id') == thread_id), None)
            if profile is None:
                raise HTTPException(404, 'Conversación no encontrada.')
            settings = load_settings()
            settings['history_loaded'] = [i for i in settings.get('history_loaded', []) if i != thread_id]
            save_settings(settings)
            profile['meta'].update(history_complete=False, history_status='pending')
            await save(data)
            reader.history_loaded.discard(thread_id)
            reader.priority_history.put(thread_id)
            reader.wake_event.set()
        return {'status': 'queued', 'thread_id': thread_id}

    @router.get("/threads")
    async def threads(include_messages: bool = True):
        data = await load()
        return [{"key": key, "name": p["name"], **p["meta"], 'message_count': len(p['meta'].get('messages', [])),
                 'messages': p['meta'].get('messages', []) if include_messages else [],
                 "subscription": subscription(p), 'lifecycle': p.get('lifecycle'),
                 'automation_closed': bool(p.get('automation_closed')),
                 'customer_context': {'last_book_request': p.get('last_book_request'),
                                      'searches': p.get('searches', [])[-5:]}}
                for key,p in data["clients"].items() if "meta" in p]

    @router.get('/threads/{thread_id}')
    async def thread_detail(thread_id: str):
        data = await load()
        item = next((p for p in data['clients'].values() if p.get('meta', {}).get('thread_id') == thread_id), None)
        if item is None:
            raise HTTPException(404, 'Conversación no encontrada.')
        return {'name': item['name'], **item['meta'], 'message_count': len(item['meta'].get('messages', [])),
                'automation_closed': bool(item.get('automation_closed')),
                'subscription': subscription(item), 'lifecycle': item.get('lifecycle'),
                'customer_context': {'last_book_request': item.get('last_book_request'),
                                     'searches': item.get('searches', [])[-5:]}}

    @router.put('/threads/{thread_id}/automation')
    async def thread_automation(thread_id: str, body: ThreadAutomationInput):
        async with lock:
            data = await load()
            key = next((key for key, item in data['clients'].items()
                        if item.get('meta', {}).get('thread_id') == thread_id), None)
            if key is None:
                raise HTTPException(404, 'Conversación no encontrada.')
            profile = data['clients'][key]
            profile['automation_closed'] = body.closed
            state = profile['meta']
            if body.closed and state.get('status') in ('queued', 'ready', 'reviewed'):
                state.update(status='closed', needs_reply=False, response='', auto_send_eligible=False)
            await save(data)
        return {'closed': body.closed}

    @router.get('/insights')
    async def insights():
        return await asyncio.to_thread(write_report, await load(), reports_dir)

    @router.get('/report')
    async def report():
        await asyncio.to_thread(write_report, await load(), reports_dir)
        return FileResponse(reports_dir / 'customer_report.html', media_type='text/html')

    @router.put("/draft/{thread_id}")
    async def edit(thread_id: str, body: DraftInput):
        async with lock:
            data = await load()
            profile = next((p for p in data["clients"].values() if p.get("meta",{}).get("thread_id") == thread_id), None)
            if not profile:
                raise HTTPException(404, "Conversación no encontrada.")
            state = profile["meta"]
            if closed_conversation(profile,state) or not body.response.strip() or (state.get("delivery") or {}).get("status") in ("sending","unknown"):
                raise HTTPException(409,"Revisa el texto y el estado del chat.")
            if state["status"] not in ("ready", "reviewed", "queued"):
                raise HTTPException(409, "Espera a que termine el procesamiento.")
            if profile["meta"]["fingerprint"] != body.fingerprint:
                raise HTTPException(409, "Llegó otro mensaje del cliente. Revisa el nuevo borrador antes de editarlo.")
            if state["status"]=="queued":
                state.update(draft_kind="results" if state.get("results") else "reply",auto_send_eligible=False)
            profile["meta"].update(response=body.response, status="reviewed")
            await save(data)
        return {"status": "reviewed"}

    @router.put('/quote/{thread_id}')
    async def verify_quote(thread_id: str, body: QuoteInput):
        if body.confirmed is not True:
            raise HTTPException(422, 'Confirma disponibilidad y total con envío antes de guardar.')
        link = urlsplit(body.url)
        if link.scheme != 'https' or not link.netloc or link.username or link.password:
            raise HTTPException(422, 'Indica un enlace HTTPS válido para revisar el ejemplar.')
        async with lock:
            data = await load()
            profile = next((p for p in data['clients'].values() if p.get('meta', {}).get('thread_id') == thread_id), None)
            if not profile:
                raise HTTPException(404, 'Conversación no encontrada.')
            state = profile['meta']
            if state.get('fingerprint') != body.fingerprint or state.get('status') not in ('ready', 'reviewed') or state.get('draft_kind') != 'results':
                raise HTTPException(409, 'El mensaje o los resultados cambiaron. Revisa la ficha actual.')
            results = state.get('results') or []
            if body.index >= len(results):
                raise HTTPException(404, 'Ejemplar no encontrado en esta cotización.')
            results[body.index] = {**results[body.index], 'price': round(body.price, 2),
                'availability': True, 'price_includes_shipping': True,
                'edition': body.edition.strip(), 'delivery_estimate': body.delivery_estimate.strip(),
                'url': body.url, 'seller_verified_at': now()}
            state['results'] = results
            await save(data)
        return {'status': 'verified', 'result': results[body.index]}

    @router.post("/retry/{thread_id}")
    async def retry(thread_id: str):
        async with lock:
            data = await load()
            key = next((k for k,p in data["clients"].items() if p.get("meta",{}).get("thread_id") == thread_id), None)
            if not key:
                raise HTTPException(404)
            if key in tasks:
                raise HTTPException(409, "La conversación se está procesando.")
            if not data['clients'][key]['meta'].get('last_customer_message_id'):
                raise HTTPException(409, 'Espera a que se importe el historial antes de preparar una respuesta.')
            data["clients"][key]["meta"].update(status="queued", response="", results=[], catalog_images=[], progress={})
            await save(data)
        tasks[key] = asyncio.create_task(process(key))
        return {"status": "queued"}

    @router.post("/sent/{thread_id}")
    async def mark_sent(thread_id: str, body: SentInput):
        async with lock:
            data = await load()
            key = next((k for k,p in data['clients'].items() if p.get('meta', {}).get('thread_id') == thread_id), None)
            profile = data['clients'].get(key)
            if not profile:
                raise HTTPException(404, "Conversación no encontrada.")
            state = profile["meta"]
            receipt = profile.get('outbound', {}).get(str(body.request_id)) if body.request_id else None
            if receipt:
                if receipt['fingerprint'] != body.fingerprint or receipt['status'] not in ('unknown', 'sent'):
                    raise HTTPException(409, 'Revisa el envío actual en Meta.')
                if receipt['status'] == 'sent':
                    return {'status': 'sent', 'kind': receipt['kind']}
                receipt.update(status='sent', manually_confirmed_at=now(), error='')
                log_attempt(receipt, 'manually_confirmed')
                if state['fingerprint'] == body.fingerprint:
                    state.update(delivery=receipt, error='')
            elif state["fingerprint"] != body.fingerprint or state["status"] not in ("ready", "reviewed", "sent", 'delivery_unknown'):
                raise HTTPException(409, "El borrador cambió. Revisa la respuesta actual.")
            elif state['status'] == 'delivery_unknown' or (body.kind and body.kind != state.get('draft_kind')):
                raise HTTPException(409, 'Verifica el intento de envío correspondiente.')
            kind = receipt['kind'] if receipt else body.kind or state.get('draft_kind', 'results')
            finish_delivery(profile, body.fingerprint, kind)
            await save(data)
        if profile['meta']['status'] == 'queued':
            enqueue_process(key)
        return {"status": "sent", 'kind': kind}

    def owns_delivery(db,thread_id):
        return db.execute("""SELECT 1 FROM delivery_ready WHERE conversation=?
            UNION SELECT 1 FROM meta_attempts WHERE conversation=?
            UNION SELECT 1 FROM delivery_fence WHERE conversation=? AND (started IS NOT NULL OR expires>?)""",
            (thread_id,thread_id,thread_id,time.time())).fetchone()

    @router.post('/send/{thread_id}')
    async def send(thread_id: str, body: SendInput, auto: bool = False):
        if getattr(reader,'incremental',False):
            import arepo_requests as deliveries
            with deliveries.transaction(read=True) as pending:
                if auto or owns_delivery(pending,thread_id):
                    raise HTTPException(409,'AREPO coordina esta entrega. Revisa la cola antes de enviar.')
        text = body.response.strip()
        if not text:
            raise HTTPException(422, 'El mensaje está vacío.')
        identifier = str(body.request_id)
        async with lock:
            data = await load()
            key = next((k for k,p in data['clients'].items() if p.get('meta', {}).get('thread_id') == thread_id), None)
            if key is None:
                raise HTTPException(404, 'Conversación no encontrada.')
            profile = data['clients'][key]
            state = profile['meta']
            if auto and monitor_path is None:
                if not stages.meta_allowed(profile, load_settings(), body.kind=='results'):
                    raise HTTPException(409,'Etapa manual o envío bloqueado. Conserva el borrador.')
                import arepo_requests as deliveries
                with deliveries.transaction(read=True) as pending:
                    if pending.execute('SELECT 1 FROM delivery_fence WHERE conversation=? AND (started IS NOT NULL OR expires>?)',
                                       (thread_id,datetime.now(timezone.utc).timestamp())).fetchone():
                        raise HTTPException(409,'AREPO está verificando la entrega en este chat.')
            if auto:
                if (not load_settings()['auto_send_enabled'] or closed_conversation(profile, state)
                        or not state.get('auto_send_eligible') or state.get('status') != 'ready'
                        or text != state.get('response', '').strip()):
                    raise HTTPException(409, 'El envío automático está pausado para esta conversación.')
                try:
                    if datetime.now(timezone.utc) < datetime.fromisoformat(state['auto_send_due_at']):
                        raise HTTPException(409, 'Aún no llega la hora programada para este mensaje.')
                except (KeyError, ValueError, TypeError):
                    raise HTTPException(409, 'Este mensaje no tiene una hora de envío válida.')
            outbound = profile.setdefault('outbound', {})
            previous = outbound.get(identifier)
            if previous:
                if (previous['fingerprint'], previous['kind'], previous['text']) != (body.fingerprint, body.kind, text):
                    raise HTTPException(409, 'Este envío ya corresponde a otro texto.')
                if previous['status'] == 'failed':
                    # Failed means Enter was never pressed. An uncertain send
                    # stays blocked until Meta confirms it or a person reviews it.
                    outbound.pop(identifier)
                else:
                    return {'status': previous['status'], 'request_id': identifier}
            if any(r['status'] in ('sending', 'unknown') for r in outbound.values()):
                raise HTTPException(409, 'Hay un envío pendiente de confirmar. Revísalo en Meta antes de enviar otro.')
            if any(r['status'] == 'sent' and r['fingerprint'] == body.fingerprint and r['kind'] == body.kind
                   for r in outbound.values()):
                raise HTTPException(409, 'Este mensaje ya se envió para la misma solicitud.')
            if key in sending or state['status'] not in ('ready', 'reviewed') or state['fingerprint'] != body.fingerprint or state.get('draft_kind', 'results') != body.kind:
                raise HTTPException(409, 'El borrador o la conversación cambió. Revisa la respuesta actual.')
            if body.kind == 'results':
                results = state.get('results') or []
                if not results or any(
                    result.get('availability') is not True
                    or result.get('price_includes_shipping') is not True
                    or not isinstance(result.get('price'), (int, float))
                    or result['price'] <= 0
                    or not result.get('url')
                    for result in results
                ):
                    raise HTTPException(409, 'Confirma existencia y total con envío de cada ejemplar antes de enviar.')
                if any(result.get('source') in ('abebooks', 'tobeiradeoza', 'patricksrarebooks')
                       and not result.get('seller_verified_at') for result in results):
                    raise HTTPException(409, 'Confirma disponibilidad y envío internacional antes de enviar.')
            receipt = {'request_id': identifier, 'status': 'sending', 'kind': body.kind, 'fingerprint': body.fingerprint, 'text': text, 'created_at': now(),
                       'customer_message_id': state['last_customer_message_id']}
            outbound[identifier] = receipt
            state.update(status='sending', response=text, delivery=receipt, error='')
            await save(data)
            sending.add(key)
            url, customer_id, name = state['url'], state['last_customer_message_id'], profile['name']
        error = None
        diagnostic = {}
        log_attempt(receipt, 'queued', automatic=auto)
        try:
            args = (url, text, customer_id, name)
            if getattr(reader,'incremental',False):
                # A manually approved draft can wait several minutes before its turn.
                # Recheck that a quote did not take ownership while it waited.
                def still_manual():
                    import meta_incremental
                    with deliveries.transaction(read=True) as pending:
                        return (meta_incremental.active(pending,reader.owner)
                            and meta_incremental.state(pending)['last_kind']=='command'
                            and thread_id not in reader.excluded_ids
                            and not owns_delivery(pending,thread_id))
                args += (still_manual,)
            elif auto and monitor_path is None:
                loop = asyncio.get_running_loop()
                async def current_permission():
                    current = (await load())['clients'].get(key,{})
                    chat = current.get('meta') or {}
                    if (chat.get('last_customer_message_id')!=customer_id or chat.get('fingerprint')!=body.fingerprint
                            or chat.get('status')!='sending' or closed_conversation(current,chat)):
                        return False
                    return stages.meta_allowed({**current,'meta':{**chat,'status':'ready'}},load_settings(),body.kind=='results')
                def final_check():
                    return asyncio.run_coroutine_threadsafe(current_permission(),loop).result(timeout=5)
                args += (final_check,)
            result = await asyncio.wrap_future(reader.enqueue_send(*args))
            outcome = 'sent'
        except SendFailure as failure:
            error = str(failure)
            diagnostic = delivery_diagnostic(failure)
            outcome = 'unknown' if failure.uncertain else 'failed'
            result = {}
        except Exception as failure:
            diagnostic = delivery_diagnostic(failure)
            error = 'No se pudo confirmar el envío. Revisa Meta antes de reintentar.'
            outcome, result = 'unknown', {}
        async with lock:
            sending.discard(key)
            data = await load()
            profile = data['clients'][key]
            state = profile['meta']
            receipt = profile['outbound'][identifier]
            receipt.update(status=outcome, finished_at=now(), error=error or '', message_id=result.get('message_id'))
            log_attempt(receipt, 'already_present' if result.get('already_present') else outcome, **diagnostic)
            if diagnostic:
                receipt['diagnostic'] = diagnostic
            if state['fingerprint'] == body.fingerprint:
                state['delivery'] = receipt
                if outcome != 'sent':
                    state.update(status='delivery_unknown' if outcome == 'unknown' else 'reviewed', error=error,
                                 auto_send_eligible=False)
            if outcome == 'sent':
                if not any(m['id'] == result['message_id'] for m in state['messages']):
                    state['messages'].append({'id': result['message_id'], 'role': 'assistant', 'content': text})
                finish_delivery(profile, body.fingerprint, body.kind)
            await save(data)
        if profile['meta']['status'] == 'queued':
            enqueue_process(key)
        if error:
            if outcome == 'unknown':
                reader.priority_history.put(thread_id)
                reader.wake_event.set()
            raise HTTPException(502 if outcome == 'unknown' else 409, error)
        return {'status': outcome, 'request_id': identifier, 'message_id': result.get('message_id')}

    return router, reader, ingest
