"""Lectura de conversaciones visibles de Business Suite, con sesión local de Edge."""
import os
import threading
import time
from collections import deque
from itertools import count
from concurrent.futures import Future
from queue import Empty, Queue
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import InvalidSessionIdException, NoSuchWindowException, StaleElementReferenceException

PAGE_ID = "367726907539324"
DEFAULT_URL = f"https://business.facebook.com/latest/inbox/all/?asset_id={PAGE_ID}&mailbox_id={PAGE_ID}&selected_item_id=100017556138096&thread_type=FB_MESSAGE"
REGION = '[role="region"][aria-label*="Contenedor de la lista de mensajes"], [role="region"][aria-label*="Message list"]'
COMPOSER = 'div[contenteditable="true"][role="textbox"][data-lexical-editor="true"]'
THREAD_TITLE = '[data-surface*="thread_list/thread_row"][data-surface$="/lib:thread_title"]'
INBOX_URL = f'https://business.facebook.com/latest/inbox/messenger/?asset_id={PAGE_ID}&mailbox_id={PAGE_ID}'


def merge_messages(previous, incoming):
    """Une ventanas virtualizadas conservando el orden, también al cargar hacia atrás."""
    previous = list({m['id']: dict(m) for m in previous}.values())
    incoming = list({m['id']: dict(m) for m in incoming}.values())
    known = {m['id'] for m in previous}
    if known.issubset({m['id'] for m in incoming}):
        return incoming
    updates = {m['id']: m for m in incoming}
    before, pending = {}, []
    for message in incoming:
        if message['id'] in known:
            before[message['id']] = pending
            pending = []
        else:
            pending.append(message)
    result = []
    for message in previous:
        result.extend(before.get(message['id'], []))
        result.append(dict(updates.get(message['id'], message)))
    result.extend(pending)
    return result



class SendFailure(Exception):
    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def validate_url(url):
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    if parts.scheme != "https" or parts.hostname != "business.facebook.com" or not parts.path.startswith("/latest/inbox"):
        raise ValueError("Usa la URL HTTPS de una conversación en Meta Business Suite.")
    if query.get("asset_id") != [PAGE_ID] or not query.get("selected_item_id"):
        raise ValueError("Selecciona una conversación de la Página de la librería.")
    return query["selected_item_id"][0]


def parse_conversation(html, url, allow_empty=False, expected_name=None):
    thread_id = validate_url(url)
    soup = BeautifulSoup(html, "html.parser")
    region = soup.select_one(REGION)
    if region is None:
        raise ValueError("La conversación todavía no cargó o Meta requiere iniciar sesión.")
    profile_link = next((a for a in soup.find_all("a") if a.get_text(" ", strip=True) in ("Ver perfil", "View profile")), None)
    name = ""
    if profile_link:
        # Meta alterna etiquetas HTML y encabezados ARIA según la sesión.
        # Limita la búsqueda al contacto: un encabezado general de la bandeja
        # nunca debe convertirse en el nombre de un cliente.
        for parent in list(profile_link.parents)[:4]:
            if parent.name in ("body", "html", "[document]"):
                break
            heading = parent.select_one('h3, h2, [role="heading"]')
            if heading:
                name = heading.get_text(" ", strip=True)
                break
    if not name and expected_name:
        # Only the scanner's verified thread-ID/name mapping may replace a
        # missing contact panel. Never infer a customer from a general heading.
        name = expected_name.strip()
    if not name:
        raise ValueError("No se pudo identificar el nombre del cliente en el panel de contacto.")
    messages = []
    for item in region.select("[data-message-id]"):
        bubble = item.select_one('[dir="auto"]')
        content = bubble.get_text("\n", strip=True) if bubble else ""
        if not content:
            # No transcribir imágenes/audio con un modelo: conservar la referencia.
            media = item.select_one('img, video, audio, a[download]')
            if media is None:
                continue
            content = '[Adjunto: contenido multimedia, revisar en Meta]'
        classes = bubble.get("class", []) if bubble else []
        direction = "user" if "xogfrqt" in classes else "assistant" if "xg32yw2" in classes else "attachment" if bubble is None else "unknown"
        messages.append({"id": item["data-message-id"], "role": direction, "content": content})
    if (not messages and not allow_empty) or any(m["role"] == "unknown" for m in messages):
        raise ValueError("Cambió la estructura de los mensajes. Revisa el lector antes de procesarlos.")
    return {"thread_id": thread_id, "page_id": PAGE_ID, "name": name,
            "profile_url": profile_link.get("href", "") if profile_link else "",
            "url": url, "messages": messages}


def wait_for_conversation(driver, stop_event, timeout=30, expected_name=None):
    """Espera el contacto y los mensajes, que Meta carga por separado."""
    deadline = time.monotonic() + timeout
    last_error = ValueError("La conversación todavía no cargó.")
    while not stop_event.is_set():
        try:
            return parse_conversation(driver.page_source, driver.current_url, expected_name=expected_name)
        except ValueError as error:
            last_error = error
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise last_error
        stop_event.wait(min(0.5, remaining))
    return None


class MetaInboxReader:
    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None
        self.wake_event = threading.Event()
        self._urls_lock = threading.Lock()
        self._urls = []
        self.commands = Queue()
        self.auto_discover = False
        self.full_history = False
        self.history_loaded = set()
        self.discovered_names = {}
        self.excluded_ids = set()
        self.discovery_requested = threading.Event()
        self.priority_history = Queue()
        self.failed_histories = set()
        self.skip_initial_discovery = False
        self.resume_discovery = False
        self.discovery_checkpoint = {}
        self.folder_positions = {}
        self.history_checkpoints = {}
        self.state = {"status": "stopped", "error": "", "imported": 0, "conversation_errors": {}}

    def discover_conversations(self, driver, callback):
        coverage = dict(self.discovery_checkpoint.get('folder_coverage', {})) if self.resume_discovery else {}
        self.folder_positions = dict(self.discovery_checkpoint.get('folder_positions', {})) if self.resume_discovery else {}
        self.state.update(folder_coverage=coverage, discovery_status='discovering', discovery_complete=False,
                          scan_started_at=time.time(), scan_pages=self.discovery_checkpoint.get('scan_pages', 0) if self.resume_discovery else 0)
        folders = ['Principal', 'Listo', 'Spam']
        current = self.discovery_checkpoint.get('scan_folder') if self.resume_discovery else None
        if current in folders and coverage.get(current, {}).get('status') != 'complete':
            folders.remove(current)
            folders.insert(0, current)
        for folder in folders:
            if self.stop_event.is_set():
                return
            if self.resume_discovery and coverage.get(folder, {}).get('status') == 'complete':
                continue
            self.state['scan_folder'] = folder
            try:
                self._discover_folder(driver, callback, folder)
                self.state['folder_coverage'][folder] = {'status': 'complete' if self.state.get('discovery_complete') else 'partial',
                                                        'error': self.state.get('discovery_error', '')}
            except (InvalidSessionIdException, NoSuchWindowException):
                raise
            except Exception as error:
                self.state['folder_coverage'][folder] = {'status': 'error', 'error': str(error).split('\n')[0]}
            self.save_scan_checkpoint(callback)
        self.state['discovery_complete'] = len(self.state['folder_coverage']) == 3 and all(
            value['status'] == 'complete' for value in self.state['folder_coverage'].values())
        self.state['discovery_status'] = 'importing'
        self.resume_discovery = not self.state['discovery_complete']
        self.save_scan_checkpoint(callback)

    def save_scan_checkpoint(self, callback):
        self.discovery_checkpoint = {'folder_coverage': dict(self.state.get('folder_coverage', {})),
                                     'scan_folder': self.state.get('scan_folder'), 'scan_pages': self.state.get('scan_pages', 0),
                                     'discovery_complete': self.state.get('discovery_complete', False),
                                     'folder_positions': dict(self.folder_positions), 'updated_at': time.time()}
        callback({'scanner_checkpoint': self.discovery_checkpoint})

    def open_folder(self, driver, folder):
        position = self.folder_positions.get(folder, {}) if self.resume_discovery else {}
        anchor = position.get('anchor_url')
        if anchor:
            validate_url(anchor)
        driver.get(anchor or INBOX_URL)
        def control(browser, selector, text=None):
            return browser.execute_script('return Array.from(document.querySelectorAll(arguments[0])).find(e=>e.getBoundingClientRect().width>0 && (arguments[1]===null || e.innerText.trim()===arguments[1]))', selector, text)
        button = WebDriverWait(driver, 30).until(lambda d: control(d, '[role="button"][aria-label="Filtros"], [role="button"][aria-label="Filters"]'))
        driver.execute_script('arguments[0].click()', button)
        # Son filtros de lectura de la bandeja, no acciones sobre mensajes.
        clear = WebDriverWait(driver, 25).until(lambda d: control(d, '[role="dialog"] [role="button"]', 'Borrar todo') or control(d, '[role="dialog"] [role="button"]', 'Clear all'))
        driver.execute_script('arguments[0].click()', clear)
        if folder != 'Principal':
            label = 'Listo' if folder == 'Listo' else 'Spam'
            target = control(driver, f'[role="dialog"] [role="button"][aria-label="{label}"]')
            if target is None:
                raise ValueError(f'No se pudo abrir la carpeta {folder}; queda pendiente.')
            driver.execute_script('arguments[0].click()', target)
        apply = control(driver, '[role="dialog"] [role="button"]', 'Aplicar') or control(driver, '[role="dialog"] [role="button"]', 'Apply')
        if apply is None:
            raise ValueError('No se pudo aplicar el filtro de carpeta.')
        driver.execute_script('arguments[0].click()', apply)
        WebDriverWait(driver, 20).until(lambda d: not control(d, '[role="dialog"]'))
        self.stop_event.wait(1)

    def _discover_folder(self, driver, callback, folder):
        self.state.pop('discovery_error', None)
        self.state.update(discovery_status='discovering', discovery_complete=False)
        self.open_folder(driver, folder)
        deadline = time.monotonic() + 60
        while not self.stop_event.is_set() and not driver.find_elements('css selector', THREAD_TITLE):
            if any(part in driver.current_url for part in ('login', 'checkpoint')):
                self.state['status'] = 'waiting_login'
                deadline = time.monotonic() + 60
            elif time.monotonic() > deadline:
                raise ValueError('Meta no mostró la lista de conversaciones de Messenger.')
            if driver.execute_script('return /no (?:hay|tienes) (?:mensajes|conversaciones)|no (?:messages|conversations)/i.test(document.body.innerText)'):
                self.state['discovery_complete'] = True
                return
            self.stop_event.wait(1)
        # Descubrir primero toda la lista. Cargar mensajes aquí hacía que Meta
        # reconstruyera la lista y se perdiera la posición del recorrido.
        # Meta puede restaurar una posición antigua incluso al abrir otra carpeta.
        saved_position = self.folder_positions.get(folder, {}) if self.resume_discovery else {}
        if saved_position:
            self.restore_list_position(driver, folder, saved_position)
        else:
            self.list_position(driver, 0)
            self.stop_event.wait(1)
        # Meta abre el primer contacto sin escribir su identificador en la URL.
        # Cambiar de fila una vez permite obtener después también ese primer chat.
        if not saved_position and (not parse_qs(urlsplit(driver.current_url).query).get('selected_item_id') or self.auto_discover):
            alternative = driver.execute_script('return document.querySelectorAll(arguments[0])[1]?.firstElementChild', THREAD_TITLE)
            if alternative is not None:
                driver.execute_script('arguments[0].click()', alternative)
                WebDriverWait(driver, 10).until(lambda d: bool(parse_qs(urlsplit(d.current_url).query).get('selected_item_id')))
                self.stop_event.wait(.8)
                self.list_position(driver, max(0, saved_position.get('top', 0) - saved_position.get('height', 0)))
        visited, bottom_since, repeated_windows = {}, None, {}
        for page in range(10000):
            if self.stop_event.is_set():
                return
            signature = tuple(tuple(row) for row in self.list_rows(driver))
            if not signature:
                raise ValueError('Meta dejó de mostrar la lista; el recorrido queda pendiente.')
            position = self.list_position(driver)
            window = (round(position['top']), tuple(row[1] for row in signature))
            repeated_windows[window] = repeated_windows.get(window, 0) + 1
            if repeated_windows[window] >= 15:
                self.state.update(discovery_complete=False, discovery_error='Meta repitió la misma ventana sin avanzar. Se conserva el avance y se continuará con los historiales; esta carpeta queda pendiente de reintento.')
                break
            self.state['scan_pages'] = self.state.get('scan_pages', 0) + 1
            known_before_page = set(self.discovered_names)
            found = 0
            page_ids = set()
            page_names = {}
            anchor_url = None
            for ordinal, row in enumerate(signature):
                surface, name = row[:2]
                row_url = row[2] if len(row)>2 else None
                dom_ordinal = row[3] if len(row)>3 else ordinal
                if row_url:
                    try:validate_url(row_url)
                    except ValueError:row_url=None
                self.process_commands(driver)
                if not name.strip() or self.stop_event.is_set():
                    continue
                token = (surface, name, round(position['top']), ordinal)
                if token in visited:
                    page_ids.add(visited[token])
                    continue
                try:
                    if row_url:
                        identifier = validate_url(row_url)
                        url = row_url
                    else:
                        self.list_position(driver, position['top'])
                        element = driver.execute_script('const e=document.querySelectorAll(arguments[0])[arguments[3]];return e && e.getAttribute("data-surface")===arguments[1] && e.innerText.trim()===arguments[2] ? (e.firstElementChild || e) : null', THREAD_TITLE, surface, name.strip(), dom_ordinal)
                        if element is None:
                            continue
                        old_url = driver.current_url
                        was_selected = driver.execute_script('return !!arguments[0].closest("[aria-selected=true],[aria-current=true]")', element) is True
                        driver.execute_script('arguments[0].click()', element)
                        def selected(browser):
                            if self.stop_event.is_set():
                                return True
                            current = browser.current_url
                            try:
                                current_id = validate_url(current)
                            except ValueError:
                                return False
                            try:old_id = validate_url(old_url)
                            except ValueError:old_id = None
                            if current_id != old_id:
                                return True
                            if was_selected or len(signature)==1:
                                try:
                                    return parse_conversation(browser.page_source,current,allow_empty=True)['name']==name.strip()
                                except ValueError:
                                    return False
                            return False
                        WebDriverWait(driver, 8, poll_frequency=.3).until(selected)
                        if self.stop_event.is_set():
                            return
                        url = driver.current_url
                        identifier = validate_url(url)
                except (InvalidSessionIdException, NoSuchWindowException):
                    raise
                except Exception as error:
                    self.state['discovery_error'] = 'Hay filas pendientes de revisar; se reintentarán en el próximo recorrido.'
                    self.state['last_discovery_failure'] = {'contact': name.strip(), 'reason': error.__class__.__name__}
                    continue
                visited[token] = identifier
                page_ids.add(identifier)
                page_names[identifier] = name.strip()
                anchor_url = url
                found += 1
                fresh = identifier not in self.discovered_names
                self.discovered_names[identifier] = name.strip()
                if identifier in self.excluded_ids:
                    continue
                self.update_urls(self.get_urls() + [url])
                self.state['discovered'] = len(self.discovered_names)
                if fresh:
                    callback({'thread_id': identifier, 'page_id': PAGE_ID, 'name': name.strip(),
                              'profile_url': '', 'url': url, 'messages': [], 'discovered_only': True, 'source_folder': folder})
            # Pixel offsets are hints, not a reason to silently restart a folder.
            # Restoration verifies the loaded contact window before processing it.
            anchors = set(saved_position.get('ids', []))
            if anchors and not anchors.intersection(page_ids):
                raise ValueError('Meta cambió el tramo guardado. Se conserva el checkpoint; reintenta Reanudar o elige Escanear todo para reiniciar explícitamente.')
            saved_position = {}
            self.folder_positions[folder] = {'top': position['top'], 'height': position['height'],
                                           'ids': sorted(page_ids), 'names': page_names, 'anchor_url': anchor_url,
                                           'pages': self.folder_positions.get(folder, {}).get('pages', 0) + 1}
            self.save_scan_checkpoint(callback)
            self.list_position(driver, position['top'])
            after = self.list_position(driver, position['top'] + max(180, position['height'] * .75))
            at_bottom = after['top'] + after['height'] >= after['total'] - 2
            new_contacts = set(self.discovered_names) - known_before_page
            if at_bottom and not new_contacts and not after['loading']:
                bottom_since = bottom_since or time.monotonic()
                if time.monotonic() - bottom_since >= 12:
                    self.state.update(discovery_complete=not bool(self.state.get('discovery_error')), scan_finished_at=time.time())
                    break
            else:
                bottom_since = None
            if page % 10 == 0:
                self.save_scan_checkpoint(callback)
            self.stop_event.wait(1)
        self.state['discovery_status'] = 'importing'

    def restore_list_position(self, driver, folder, saved):
        """Load the saved lazy-list window without reopening already known rows."""
        target = max(0, saved.get('top', 0) - saved.get('height', 0))
        anchors = set(saved.get('ids', []))
        names = saved.get('names') or {i: self.discovered_names.get(i, '') for i in anchors}
        self.state['resume_note'] = f'Recuperando el tramo guardado de {folder}, sin volver a abrir los chats anteriores…'
        deadline = time.monotonic() + 90
        stable_since = None
        previous = None
        while not self.stop_event.is_set():
            position = self.list_position(driver)
            rows = [{'name': row[1].strip(), 'url': row[2] if len(row)>2 else ''} for row in self.list_rows(driver)]
            ids = set()
            for row in rows:
                try: ids.add(validate_url(row['url']))
                except ValueError: pass
            # Names help locate a window only; they never assign customer IDs.
            visible_names = {row['name'] for row in rows}
            expected_names = {value for value in names.values() if value}
            matches = expected_names.intersection(visible_names)
            unique_name = len(expected_names) == 1 and any(list(self.discovered_names.values()).count(name) == 1 for name in matches)
            matched = bool(anchors.intersection(ids)) or len(matches) >= 2 or unique_name
            near = abs(position['top'] - target) <= max(2, saved.get('height', 0))
            signature = (position['top'], position['total'], tuple((r['name'], r['url']) for r in rows))
            if near and not position['loading'] and (matched or not anchors):
                self.state['resume_note'] = f'Tramo recuperado en {folder}. Continuando desde el avance guardado.'
                return
            if matched and not position['loading']:
                # New messages can shift the old anchor. Replay this window for overlap.
                self.state['resume_note'] = f'Retomando {folder} desde las conversaciones de referencia guardadas.'
                return
            if signature == previous and not position['loading']:
                stable_since = stable_since or time.monotonic()
            else:
                stable_since = None
            if time.monotonic() >= deadline or (stable_since is not None and time.monotonic()-stable_since >= 12):
                raise ValueError('Meta no pudo recuperar el tramo guardado. El avance se conserva; pulsa Reanudar para reintentar. Escanear todo es la única opción que reinicia el recorrido.')
            previous = signature
            # Setting a large offset can clamp to the currently loaded bottom.
            # Repeat as Meta appends rows; no clicks, parsing histories or LLM calls.
            self.list_position(driver, target)
            self.stop_event.wait(.5)

    def list_rows(self, driver):
        # Only the visible window belongs to this checkpoint. Meta may retain
        # hundreds of offscreen rows in the DOM after lazy loading.
        return driver.execute_script('''
          return Array.from(document.querySelectorAll(arguments[0])).map((e,ordinal)=>({e,ordinal})).filter(({e})=>{
            let parent=e.parentElement;
            while(parent && !(parent.clientHeight>100 && /auto|scroll/.test(getComputedStyle(parent).overflowY))) parent=parent.parentElement;
            const r=e.getBoundingClientRect(), box=parent?.getBoundingClientRect();
            return r.width>0 && r.height>0 && (!box || (r.bottom>box.top && r.top<box.bottom));
          }).map(({e,ordinal})=>[e.getAttribute('data-surface'),e.innerText||'',e.closest('a[href]')?.href||e.querySelector('a[href*=selected_item_id]')?.href||'',ordinal]);
        ''', THREAD_TITLE)

    def list_position(self, driver, top=None):
        return driver.execute_script('''
          const title=document.querySelector(arguments[0]);
          let e=title?.parentElement;
          while(e){
            const style=getComputedStyle(e);
            if(e.clientHeight>100 && /(auto|scroll)/.test(style.overflowY)) break;
            e=e.parentElement;
          }
          if(!e) throw new Error('No se encontró el desplazamiento de la lista');
          if(arguments[1]!==null) e.scrollTop=arguments[1];
          return {top:e.scrollTop,height:e.clientHeight,total:e.scrollHeight,
            loading:!!e.querySelector('[role="progressbar"],[aria-busy="true"]')};
        ''', THREAD_TITLE, top)

    def message_region(self, driver):
        region = driver.find_element('css selector', REGION)
        return driver.execute_script('return [arguments[0],...arguments[0].querySelectorAll("div")].find(e=>e.clientHeight>100 && e.scrollHeight>e.clientHeight+1 && /auto|scroll/.test(getComputedStyle(e).overflowY) && e.querySelector("[data-message-id]")) || arguments[0]',region)

    def read_history(self, driver, url, initial=None, callback=None):
        self.state.pop('history_warning', None)
        snapshot = initial or self.read_conversation(driver, url)
        if snapshot is None:
            return None
        messages = snapshot['messages']
        unchanged, reached_start = 0, False
        last_growth = time.monotonic()
        saved_at = time.monotonic()
        self.state.update(history_customer=snapshot['name'], history_thread_id=snapshot['thread_id'])
        attempts = 0
        def checkpoint(complete=False):
            boundary = {'oldest_message_id':messages[0]['id'] if messages else '',
                        'message_count':len(messages), 'scroll_attempts':attempts,
                        'reached_start':complete, 'updated_at':time.time()}
            self.history_checkpoints[snapshot['thread_id']] = boundary
            return {**snapshot, 'messages':list(messages), 'history_complete':complete,
                    'history_checkpoint':boundary, 'historical_import':True}
        # Preserve the first window even if the reader stops during lazy loading.
        if callback:
            callback(checkpoint())
        try:
            for attempts in count(1):
                if self.stop_event.is_set():
                    break
                self.process_commands(driver)
                region = self.message_region(driver)
                driver.execute_script('arguments[0].scrollTop=0', region)
                self.stop_event.wait(.8)
                current = parse_conversation(driver.page_source, driver.current_url, expected_name=snapshot['name'])
                if current['thread_id'] != snapshot['thread_id'] or current['name'] != snapshot['name']:
                    raise ValueError('Cambió el contacto abierto en Meta. Se conservó el avance; vuelve a escanear este historial.')
                window = current['messages']
                # Some virtualized windows do not overlap at all. Here the
                # movement is explicitly backwards, so prepend the older page.
                if window and not {m['id'] for m in window}.intersection(m['id'] for m in messages):
                    merged = merge_messages(window, messages)
                else:
                    merged = merge_messages(messages, window)
                unchanged = unchanged + 1 if len(merged) == len(messages) else 0
                if len(merged) > len(messages):
                    last_growth = time.monotonic()
                messages = merged
                self.state['history_messages'] = len(messages)
                if callback and time.monotonic() - saved_at >= 5:
                    callback(checkpoint())
                    saved_at = time.monotonic()
                try:
                    region = self.message_region(driver)
                    at_top = driver.execute_script('return arguments[0].scrollTop<=1', region)
                    loading = any(e.is_displayed() for e in region.find_elements('css selector', '[role="progressbar"], [aria-busy="true"]'))
                except StaleElementReferenceException:
                    continue
                # A short quiet period is not proof that all old messages loaded.
                if unchanged >= 8 and at_top and not loading and time.monotonic() - last_growth >= 15:
                    reached_start = True
                    break
                if time.monotonic()-last_growth > 120:
                    self.state['history_warning'] = 'Meta no confirmó el inicio del historial. El avance está guardado y se reintentará.'
                    break
            if not self.stop_event.is_set():
                region = self.message_region(driver)
                driver.execute_script('arguments[0].scrollTop=arguments[0].scrollHeight', region)
                self.stop_event.wait(.5)
                latest = parse_conversation(driver.page_source, driver.current_url, expected_name=snapshot['name'])
                if latest['thread_id'] != snapshot['thread_id']:
                    raise ValueError('Cambió el contacto al terminar la lectura.')
                messages = merge_messages(messages, latest['messages'])
            return checkpoint(reached_start)
        finally:
            if callback:
                callback(checkpoint(reached_start))


    def update_urls(self, urls):
        unique = {validate_url(url): url for url in urls}
        with self._urls_lock:
            self._urls = list(unique.values())
        self.wake_event.set()

    def get_urls(self):
        with self._urls_lock:
            return list(self._urls)

    def enqueue_send(self, url, text, expected_customer_id, expected_name):
        validate_url(url)
        if not self.thread or not self.thread.is_alive() or self.stop_event.is_set():
            raise SendFailure('Reanuda el seguimiento antes de enviar desde la terminal.')
        if self.state['status'] == 'waiting_login':
            raise SendFailure('Completa el inicio de sesión en Edge antes de enviar.')
        future = Future()
        self.commands.put((future, url, text, expected_customer_id, expected_name))
        self.wake_event.set()
        return future

    def send_approved_text(self, driver, url, text, expected_customer_id, expected_name):
        original = driver.current_window_handle
        driver.switch_to.new_window('tab')
        try:
            return self._send_text_in_tab(driver, url, text, expected_customer_id, expected_name)
        finally:
            try:
                driver.close()
                driver.switch_to.window(original)
            except Exception:
                pass

    def _send_text_in_tab(self, driver, url, text, expected_customer_id, expected_name):
        """Solo ejecuta un envío solicitado explícitamente por el operador."""
        if not text.strip() or any('\ue000' <= character <= '\ue05d' for character in text):
            raise SendFailure('El texto está vacío o contiene teclas de control no permitidas.')
        snapshot = self.read_conversation(driver, url)
        if snapshot is None:
            raise SendFailure('El lector se detuvo antes del envío.')
        incoming = [m for m in snapshot['messages'] if m['role'] == 'user']
        if snapshot['name'] != expected_name or not incoming or incoming[-1]['id'] != expected_customer_id:
            raise SendFailure('La conversación cambió. Actualiza el chat y revisa el mensaje antes de enviarlo.')
        composers = [element for element in driver.find_elements('css selector', COMPOSER) if element.is_displayed()]
        if len(composers) != 1:
            raise SendFailure('No se pudo identificar el campo de respuesta de Meta.')
        composer = composers[0]
        if (composer.get_attribute('innerText') or '').strip():
            raise SendFailure('Hay texto sin enviar en Meta. Revísalo allí antes de volver a enviar desde la terminal.')
        before = {m['id'] for m in snapshot['messages']}
        composer.click()
        # Enter solo al final: las líneas intermedias nunca envían mensajes separados.
        for index, line in enumerate(text.split('\n')):
            if index:
                ActionChains(driver).key_down(Keys.SHIFT).send_keys(Keys.ENTER).key_up(Keys.SHIFT).perform()
            if line:
                driver.execute_cdp_cmd('Input.insertText', {'text': line})
        if (composer.get_attribute('innerText') or '').rstrip('\n') != text.rstrip('\n'):
            raise SendFailure('El texto de Meta no coincide con el aprobado. Revísalo allí; no se pulsó Enviar.')
        current = parse_conversation(driver.page_source, driver.current_url)
        if [m for m in current['messages'] if m['role'] == 'user'][-1]['id'] != expected_customer_id:
            raise SendFailure('Llegó otro mensaje durante la preparación. No se envió el borrador; revisa Meta.')
        if self.stop_event.is_set():
            raise SendFailure('Se pausó el lector. El texto quedó como borrador en Meta y no se envió.')
        try:
            composer.send_keys(Keys.ENTER)
            def receipt(browser):
                try:
                    parsed = parse_conversation(browser.page_source, browser.current_url)
                    return next((m for m in parsed['messages'] if m['id'] not in before and m['id'].startswith('mid.')
                                 and m['role'] == 'assistant' and ' '.join(m['content'].split()) == ' '.join(text.split())), False)
                except ValueError:
                    return False
            message = WebDriverWait(driver, 25).until(receipt)
            return {'status': 'sent', 'message_id': message['id']}
        except Exception as error:
            raise SendFailure('Meta no confirmó el envío. Revisa la conversación antes de intentar de nuevo.', uncertain=True) from error

    def process_commands(self, driver):
        while not self.stop_event.is_set():
            try:
                future, *arguments = self.commands.get_nowait()
            except Empty:
                return
            try:
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(self.send_approved_text(driver, *arguments))
                    except Exception as error:
                        future.set_exception(error)
            finally:
                self.commands.task_done()

    def start(self, urls, callback):
        if self.thread and self.thread.is_alive():
            raise ValueError("El lector de Meta ya está ejecutándose.")
        self.update_urls(urls)
        self.stop_event.clear()
        self.state = {"status": "starting", "error": "", "imported": 0, "conversation_errors": {}}
        self.thread = threading.Thread(target=self.run, args=(callback,), daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()
        if self.thread and self.thread.is_alive():
            self.state["status"] = "stopping"
        else:
            self.state.update(status="stopped", error="")

    def read_conversation(self, driver, url):
        driver.get(url)
        self.state["status"] = "reading"
        deadline = time.monotonic() + 60
        while not self.stop_event.is_set():
            if driver.find_elements("css selector", REGION):
                break
            needs_login = any(part in urlsplit(driver.current_url).path for part in ("login", "checkpoint", "two_step_verification"))
            self.state["status"] = "waiting_login" if needs_login else "reading"
            if needs_login:
                deadline = time.monotonic() + 60
            elif time.monotonic() > deadline:
                raise ValueError("Meta no mostró la conversación. Revisa la sesión y la URL.")
            self.stop_event.wait(2)
        snapshot = wait_for_conversation(driver, self.stop_event, expected_name=self.discovered_names.get(validate_url(url)))
        if snapshot and snapshot["thread_id"] != validate_url(url):
            raise ValueError("Meta abrió otra conversación. Revisa la URL guardada.")
        return snapshot

    def run(self, callback):
        driver = None
        profile_lock = None
        try:
            options = webdriver.EdgeOptions()
            folder = Path(os.getenv("META_BROWSER_PROFILE_DIR", Path(__file__).resolve().parents[1] / ".browser-profiles" / "meta"))
            folder.mkdir(parents=True, exist_ok=True)
            if os.name == 'nt':
                import msvcrt
                profile_lock = (folder / '.scanner.lock').open('a+b')
                if os.fstat(profile_lock.fileno()).st_size == 0:
                    profile_lock.write(b'1')
                    profile_lock.flush()
                profile_lock.seek(0)
                try:
                    msvcrt.locking(profile_lock.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as error:
                    raise ValueError('Otro backend ya está leyendo Meta. Usa una sola instancia del backend con este perfil.') from error
            options.add_argument(f"--user-data-dir={folder}")
            options.add_argument("--start-maximized")
            driver = webdriver.Edge(options=options)
            driver.set_page_load_timeout(45)
            last_discovery = time.monotonic() if self.skip_initial_discovery else 0
            while not self.stop_event.is_set():
                self.wake_event.clear()
                errors = {}
                if self.auto_discover and (self.discovery_requested.is_set() or time.monotonic() - last_discovery > 300):
                    self.discovery_requested.clear()
                    self.state['status'] = 'discovering'
                    try:
                        self.discover_conversations(driver, callback)
                    except (InvalidSessionIdException, NoSuchWindowException):
                        raise
                    except Exception as error:
                        self.state.update(discovery_status='retrying', discovery_complete=False,
                                          discovery_error=f'La lista de Meta cambió durante la lectura. Se reintentará; los chats guardados siguen activos. {error.__class__.__name__}')
                    last_discovery = time.monotonic()
                priority = []
                while not self.priority_history.empty():
                    priority.append(self.priority_history.get_nowait())
                urls = deque(sorted(self.get_urls(), key=lambda url: (validate_url(url) not in priority, validate_url(url) in self.history_loaded)))
                while urls:
                    while not self.priority_history.empty():
                        requested = self.priority_history.get_nowait()
                        requested_url = next((u for u in self.get_urls() if validate_url(u) == requested), None)
                        if requested_url:
                            urls.appendleft(requested_url)
                    url = urls.popleft()
                    self.process_commands(driver)
                    if self.stop_event.is_set():
                        break
                    if url not in self.get_urls():
                        continue
                    try:
                        identifier = validate_url(url)
                        self.state.update(status='reading', current_thread_id=identifier)
                        snapshot = self.read_history(driver, url, callback=callback) if self.full_history and identifier not in self.history_loaded else self.read_conversation(driver, url)
                        if snapshot is None:
                            break
                        if url in self.get_urls():
                            callback(snapshot)
                            if snapshot.get('history_complete'):
                                self.history_loaded.add(identifier)
                            self.state['histories_imported'] = len(self.history_loaded)
                            self.state["imported"] += 1
                            self.failed_histories.discard(identifier)
                            self.state['conversation_errors'].pop(identifier, None)
                    except Exception as error:
                        if isinstance(error, (InvalidSessionIdException, NoSuchWindowException)):
                            raise
                        errors[validate_url(url)] = str(error)
                        self.failed_histories.add(validate_url(url))
                        self.state['conversation_errors'][validate_url(url)] = str(error)
                self.state.update(status="watching", conversation_errors=errors,
                                  error=f"No se pudieron leer {len(errors)} conversaciones. El resto sigue activo." if errors else "")
                self.state['discovery_status'] = 'watching' if not self.full_history or all(validate_url(url) in self.history_loaded for url in self.get_urls()) else 'importing'
                self.process_commands(driver)
                self.state.update(last_cycle_at=time.time(), next_cycle_at=time.time()+300)
                self.wake_event.wait(300)
        except Exception as error:
            message = "Se cerró la ventana de Edge del lector. Pulsa Reanudar seguimiento para abrirla de nuevo." if isinstance(error, (InvalidSessionIdException, NoSuchWindowException)) else str(error)
            self.state.update(status="error", error=message)
        finally:
            while not self.commands.empty():
                future, *_ = self.commands.get_nowait()
                if not future.done():
                    future.set_exception(SendFailure('El lector se detuvo antes del envío.'))
                self.commands.task_done()
            if driver:
                try:
                    driver.quit()
                except Exception:
                    pass
            if profile_lock:
                profile_lock.close()
            if self.state["status"] != "error":
                self.state["status"] = "stopped"
