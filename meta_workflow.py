"""Importación persistente y generación de borradores por conversación."""
import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from scrappers.meta_inbox import MetaInboxReader, SendFailure, validate_url, merge_messages
from scraper_checkpoint import atomic_json
from sales_router import welcome_message
from business_insights import lifecycle, write_report
from customer_lifecycle import normalized, route, subscription


class MonitorInput(BaseModel):
    urls: list[str] = Field(default_factory=list)
    mode: Literal['resume', 'restart'] = 'resume'


class TargetsInput(BaseModel):
    urls: list[str] = Field(min_length=1)


class DraftInput(BaseModel):
    response: str = Field(max_length=12000)
    fingerprint: str


class SentInput(BaseModel):
    fingerprint: str
    kind: Literal['welcome', 'results', 'reply'] | None = None
    request_id: UUID | None = None


class SendInput(BaseModel):
    fingerprint: str
    kind: Literal['welcome', 'results', 'reply']
    request_id: UUID
    response: str = Field(min_length=1, max_length=2000)


class WelcomePending(Exception):
    pass


HISTORY_READER_VERSION = 3


def create_meta_workflow(load, save, generate, monitor_path=None):
    settings_path = Path(monitor_path) if monitor_path else Path(__file__).with_name("meta_monitor.json")
    reports_dir = settings_path.parent / 'reports'

    def load_settings():
        try:
            return json.loads(settings_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"urls": [], "enabled": False, 'auto_discover': True, 'history_loaded': []}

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
        if settings["enabled"] and (settings["urls"] or settings.get('auto_discover', True)):
            await prepare_history_cache(settings)
            run_reader(settings["urls"])
        try:
            yield
        finally:
            reader.stop()
            if reader.thread:
                await asyncio.to_thread(reader.thread.join, 50)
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
        if key not in tasks:
            tasks[key] = asyncio.create_task(process(key))

    def finish_delivery(profile, fingerprint, kind):
        state = profile['meta']
        if kind == 'welcome':
            profile['service_intro_sent_at'] = now()
            if state['fingerprint'] == fingerprint or state.get('draft_kind') == 'welcome':
                state.update(status='queued', response='', draft_kind='results', progress={})
        elif state['fingerprint'] == fingerprint:
            state.update(status='sent', manually_sent_at=now())

    def run_reader(urls):
        loop = asyncio.get_running_loop()
        settings = load_settings()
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
        reader.start(urls, lambda snapshot: asyncio.run_coroutine_threadsafe(ingest(snapshot), loop).result(timeout=30))

    def view():
        settings = load_settings()
        return {**reader.state, **settings, 'urls': list(dict.fromkeys(settings['urls'] + reader.get_urls())), 'discovered_names': dict(reader.discovered_names)}

    async def activate(urls, mode='resume'):
        async with lock:
            settings = load_settings()
            if not settings_path.exists():
                data = await load()
                settings["urls"] = [p["meta"]["url"] for p in data["clients"].values()
                                    if p.get("meta", {}).get("url")]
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
                run_reader(settings["urls"])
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
                            if not current['clients'][key].get('service_intro_sent_at'):
                                request = target['progress']['request']
                                target.update(status='ready', draft_kind='welcome', response=welcome_message(profile['name'], request['query']), results=[], catalog_images=[])
                                target['progress'].update(stage='awaiting_welcome', message='Aprueba el saludo para enviarlo e iniciar la búsqueda')
                                await save(current)
                                raise WelcomePending()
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
                        search.update(status="RESULTS_FOUND" if results else "SEARCHING_BOOK", results_count=len(results))
                    state.update(status="ready", response=response, catalog_images=images,
                                 results=results, intent=intent, processed_at=now())
                    state.setdefault("progress", {}).update(stage="ready", count=len(results), message="Respuesta lista para envío manual")
                    profile.setdefault("events", []).append({
                        "id": fingerprint, "at": now(), "channel": "Messenger importado",
                        "intent": intent, "message": snapshot["latest_message"], "response": response,
                    })
                    if not request and intent == "busqueda" and profile.get("searches"):
                        profile["searches"][-1]["status"] = "RESULTS_FOUND" if results else "SEARCHING_BOOK"
                    await save(data)
        except WelcomePending:
            pass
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

    async def ingest(snapshot):
        snapshot = dict(snapshot)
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
        if not incoming and not (discovered_only or historical_import):
            return
        fingerprint = hashlib.sha256(incoming[-1]["id"].encode()).hexdigest() if incoming else ''
        async with lock:
            data = await load()
            profile = data["clients"].setdefault(key, {
                "name": snapshot["name"], "first_seen": now(), "conversation_ids": [],
            })
            previous = profile.get("meta", {})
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
                             last_customer_observed_at=now())
            elif state.get("status") == "processing" and key not in tasks:
                state["status"] = "queued"
            profile["meta"] = state
            state['needs_reply'] = bool(state['messages'] and state['messages'][-1]['role'] == 'user')
            profile['lifecycle'] = lifecycle(state['messages'])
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
            conv.update(customer_id=key, client_name=profile["name"], updated_at=now(), channel="Messenger importado",
                        messages=[{"role": m["role"], "content": m["content"], "source_message_id": m["id"]} for m in state["messages"]])
            subscription(profile)
            await save(data)
        if history_changed or discovered_only:
            schedule_analysis()
        if not historical_import and state["status"] == "queued" and key not in tasks:
            enqueue_process(key)

    @router.post("/start")
    async def start(body: MonitorInput):
        return await activate(body.urls, body.mode)

    @router.post('/resume')
    async def resume():
        return await activate([], 'resume')

    @router.post('/scan-all')
    async def scan_all():
        return await activate([], 'restart')

    @router.post("/targets")
    async def add_targets(body: TargetsInput):
        return await activate(body.urls)

    @router.post('/sync')
    async def sync():
        result = await activate([])
        reader.discovery_requested.set()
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
            settings = load_settings()
            settings["enabled"] = False
            save_settings(settings)
            reader.stop()
        return view()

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
                'subscription': subscription(item), 'lifecycle': item.get('lifecycle'),
                'customer_context': {'last_book_request': item.get('last_book_request'),
                                     'searches': item.get('searches', [])[-5:]}}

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
            if profile["meta"]["status"] not in ("ready", "reviewed"):
                raise HTTPException(409, "Espera a que termine el procesamiento.")
            if profile["meta"]["fingerprint"] != body.fingerprint:
                raise HTTPException(409, "Llegó otro mensaje del cliente. Revisa el nuevo borrador antes de editarlo.")
            profile["meta"].update(response=body.response, status="reviewed")
            await save(data)
        return {"status": "reviewed"}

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
                receipt.update(status='sent', manually_confirmed_at=now())
            elif state["fingerprint"] != body.fingerprint or state["status"] not in ("ready", "reviewed", "sent", 'delivery_unknown'):
                raise HTTPException(409, "El borrador cambió. Revisa la respuesta actual.")
            kind = receipt['kind'] if receipt else body.kind or state.get('draft_kind', 'results')
            finish_delivery(profile, body.fingerprint, kind)
            await save(data)
        if profile['meta']['status'] == 'queued':
            enqueue_process(key)
        return {"status": "sent", 'kind': kind}

    @router.post('/send/{thread_id}')
    async def send(thread_id: str, body: SendInput):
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
            outbound = profile.setdefault('outbound', {})
            previous = outbound.get(identifier)
            if previous:
                if (previous['fingerprint'], previous['kind'], previous['text']) != (body.fingerprint, body.kind, text):
                    raise HTTPException(409, 'Este envío ya corresponde a otro texto.')
                return {'status': previous['status'], 'request_id': identifier}
            if any(r['status'] in ('sending', 'unknown') for r in outbound.values()):
                raise HTTPException(409, 'Hay un envío pendiente de confirmar. Revísalo en Meta antes de enviar otro.')
            if key in sending or state['status'] not in ('ready', 'reviewed') or state['fingerprint'] != body.fingerprint or state.get('draft_kind', 'results') != body.kind:
                raise HTTPException(409, 'El borrador o la conversación cambió. Revisa la respuesta actual.')
            receipt = {'request_id': identifier, 'status': 'sending', 'kind': body.kind, 'fingerprint': body.fingerprint, 'text': text, 'created_at': now()}
            outbound[identifier] = receipt
            state.update(status='sending', response=text, delivery=receipt, error='')
            sending.add(key)
            await save(data)
            url, customer_id, name = state['url'], state['last_customer_message_id'], profile['name']
        error = None
        try:
            result = await asyncio.wrap_future(reader.enqueue_send(url, text, customer_id, name))
            outcome = 'sent'
        except SendFailure as failure:
            error = str(failure)
            outcome = 'unknown' if failure.uncertain else 'failed'
            result = {}
        except Exception:
            error = 'No se pudo confirmar el envío. Revisa Meta antes de reintentar.'
            outcome, result = 'unknown', {}
        finally:
            sending.discard(key)
        async with lock:
            data = await load()
            profile = data['clients'][key]
            state = profile['meta']
            receipt = profile['outbound'][identifier]
            receipt.update(status=outcome, finished_at=now(), error=error or '', message_id=result.get('message_id'))
            if state['fingerprint'] == body.fingerprint:
                state['delivery'] = receipt
                if outcome != 'sent':
                    state.update(status='delivery_unknown' if outcome == 'unknown' else 'ready', error=error)
            if outcome == 'sent':
                if not any(m['id'] == result['message_id'] for m in state['messages']):
                    state['messages'].append({'id': result['message_id'], 'role': 'assistant', 'content': text})
                finish_delivery(profile, body.fingerprint, body.kind)
            await save(data)
        if profile['meta']['status'] == 'queued':
            enqueue_process(key)
        if error:
            raise HTTPException(502 if outcome == 'unknown' else 409, error)
        return {'status': outcome, 'request_id': identifier, 'message_id': result.get('message_id')}

    return router, reader, ingest
