"""Regresiones del lector y del procesamiento incremental de Meta, sin navegador."""
import asyncio
from copy import deepcopy
import unittest
import threading
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from selenium.common.exceptions import InvalidSessionIdException

from meta_workflow import create_meta_workflow
from scrappers.meta_inbox import DEFAULT_URL, MetaInboxReader, parse_conversation, validate_url, wait_for_conversation


HTML = '''<aside><h3>Cliente de prueba</h3><a href="https://facebook.com/test">Ver perfil</a></aside>
<div role="region" aria-label="Contenedor de la lista de mensajes">
<div data-message-id="1"><div dir="auto" class="xogfrqt">Busco un libro</div></div>
<div data-message-id="2"><div dir="auto" class="xg32yw2">¿Cuál libro?</div></div></div>'''


class MetaReaderTests(unittest.TestCase):
    def test_keeps_attachment_reference_without_inventing_its_direction(self):
        html = HTML.replace('<div data-message-id="2">', '<div data-message-id="photo"><img src="photo.jpg"></div><div data-message-id="2">')
        parsed = parse_conversation(html, DEFAULT_URL)
        self.assertEqual(parsed['messages'][1]['role'], 'attachment')
        self.assertIn('Adjunto', parsed['messages'][1]['content'])

    def test_extracts_customer_and_message_direction(self):
        parsed = parse_conversation(HTML, DEFAULT_URL)
        self.assertEqual(parsed["name"], "Cliente de prueba")
        self.assertEqual([m["role"] for m in parsed["messages"]], ["user", "assistant"])

    def test_rejects_unknown_direction_and_foreign_urls(self):
        with self.assertRaises(ValueError):
            parse_conversation(HTML.replace("xogfrqt", "changed"), DEFAULT_URL)
        with self.assertRaises(ValueError):
            validate_url(DEFAULT_URL.replace("business.facebook.com", "example.com"))

    def test_extracts_aria_heading_next_to_profile_link(self):
        html = HTML.replace('<h3>Cliente de prueba</h3>', '<div role="heading" aria-level="3">Cliente de prueba</div>')
        self.assertEqual(parse_conversation(html, DEFAULT_URL)["name"], "Cliente de prueba")

    def test_does_not_use_general_inbox_heading_as_customer_name(self):
        html = '<h2>Mensajes</h2>' + HTML.replace('<h3>Cliente de prueba</h3>', '')
        with self.assertRaisesRegex(ValueError, "nombre del cliente"):
            parse_conversation(html, DEFAULT_URL)

    def test_waits_for_contact_after_messages_load(self):
        driver = Mock(current_url=DEFAULT_URL)
        driver.page_source = HTML.replace('<h3>Cliente de prueba</h3>', '')
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = lambda _: setattr(driver, 'page_source', HTML)
        self.assertEqual(wait_for_conversation(driver, stop)["name"], "Cliente de prueba")
        stop.wait.assert_called_once()

    def test_wait_is_cancellable_and_preserves_useful_error(self):
        driver = Mock(current_url=DEFAULT_URL, page_source=HTML.replace('<h3>Cliente de prueba</h3>', ''))
        stop = threading.Event()
        with self.assertRaisesRegex(ValueError, "nombre del cliente"):
            wait_for_conversation(driver, stop, timeout=0)
        stop.set()
        self.assertIsNone(wait_for_conversation(driver, stop))


class MetaWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.monitor_path = Path(self.temporary.name) / 'monitor.json'
        self.data = {"clients": {}, "conversations": []}
        async def load():
            return deepcopy(self.data)
        async def save(data):
            self.data = deepcopy(data)
        self.generate = AsyncMock(return_value=("Respuesta de prueba", ["/catalogos/test.png"], [{"title": "Libro"}]))
        self.load, self.save = load, save
        self.router, self.reader, self.ingest = create_meta_workflow(load, save, self.generate, self.monitor_path)
        self.snapshot = parse_conversation(HTML, DEFAULT_URL)

    async def completed(self):
        for _ in range(50):
            await asyncio.sleep(0)
            profile = next(iter(self.data["clients"].values()))
            if profile["meta"]["status"] in ("ready", "error"):
                return profile
        self.fail("El procesamiento no terminó")

    async def test_deduplication_history_and_edit(self):
        await self.ingest(self.snapshot)
        profile = await self.completed()
        self.assertEqual(profile["meta"]["status"], "ready")
        await self.ingest(self.snapshot)
        self.generate.assert_awaited_once()
        self.assertEqual(len(self.data["conversations"]), 1)
        self.assertTrue(self.data["conversations"][0]["customer_id"].startswith("meta:"))
        app = FastAPI()
        app.include_router(self.router)
        with TestClient(app) as client:
            response = client.put('/facebook/meta/draft/' + self.snapshot["thread_id"], json={"response": "Texto revisado", "fingerprint": profile["meta"]["fingerprint"]})
            self.assertEqual(response.status_code, 200)
            stale = client.put('/facebook/meta/draft/' + self.snapshot["thread_id"], json={"response": "Anterior", "fingerprint": "obsoleto"})
            self.assertEqual(stale.status_code, 409)
            marked = client.post('/facebook/meta/sent/' + self.snapshot['thread_id'], json={'fingerprint': profile['meta']['fingerprint']})
            self.assertEqual(marked.status_code, 200)
            self.assertEqual(marked.json()['status'], 'sent')
        profile = next(iter(self.data["clients"].values()))
        self.assertEqual(profile["meta"]["response"], "Texto revisado")
        # Una ventana parcial conserva los mensajes anteriores.
        self.snapshot["messages"] = [{"id": "3", "role": "user", "content": "CANCELAR"}]
        await self.ingest(self.snapshot)
        profile = await self.completed()
        self.assertEqual(profile["recommendations"]["status"], "OPTED_OUT")
        self.assertEqual(len(profile["meta"]["messages"]), 3)
        self.generate.assert_awaited_once()

    async def test_older_window_does_not_regenerate_an_already_processed_message(self):
        original = deepcopy(self.snapshot)
        await self.ingest(self.snapshot)
        await self.completed()
        self.snapshot['messages'].append({'id': '3', 'role': 'user', 'content': 'Busco otro libro'})
        await self.ingest(self.snapshot)
        current = await self.completed()
        fingerprint = current['meta']['fingerprint']
        await self.ingest(original)
        self.assertEqual(next(iter(self.data['clients'].values()))['meta']['fingerprint'], fingerprint)
        self.assertEqual(self.generate.await_count, 2)

    async def test_new_message_during_search_discards_old_draft(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def slow(*args):
            started.set()
            await release.wait()
            return "Borrador obsoleto", [], []
        self.generate.side_effect = slow
        await self.ingest(self.snapshot)
        await started.wait()
        self.snapshot["messages"].append({"id": "3", "role": "user", "content": "CANCELAR"})
        await self.ingest(self.snapshot)
        release.set()
        profile = await self.completed()
        self.assertEqual(profile["meta"]["intent"], "baja")
        self.assertNotEqual(profile["meta"]["response"], "Borrador obsoleto")

    async def test_targets_accumulate_deduplicate_and_resume_after_restart(self):
        app = FastAPI()
        app.include_router(self.router)
        other_url = DEFAULT_URL.replace('100017556138096', '222')
        def fake_start(reader, urls, callback):
            reader.update_urls(urls)
            reader.thread = Mock()
            reader.thread.is_alive.return_value = True
            reader.state['status'] = 'watching'
        with patch.object(MetaInboxReader, 'start', autospec=True, side_effect=fake_start) as start:
            with TestClient(app) as client:
                first = client.post('/facebook/meta/targets', json={'urls': [DEFAULT_URL]})
                self.assertEqual(first.status_code, 200)
                response = client.post('/facebook/meta/targets', json={'urls': [other_url, DEFAULT_URL + '&extra=1']})
                self.assertEqual(len(response.json()['urls']), 2)
                self.assertEqual(len(self.reader.get_urls()), 2)
                self.assertTrue(self.reader.wake_event.is_set())
                start.assert_called_once()
                invalid = client.post('/facebook/meta/targets', json={'urls': ['https://example.com/']})
                self.assertEqual(invalid.status_code, 422)
                self.assertEqual(len(client.get('/facebook/meta/status').json()['urls']), 2)
            new_router, new_reader, _ = create_meta_workflow(self.load, self.save, self.generate, self.monitor_path)
            restarted = FastAPI()
            restarted.include_router(new_router)
            with TestClient(restarted) as client:
                self.assertEqual(start.call_count, 2)
                self.assertTrue(client.get('/facebook/meta/status').json()['enabled'])
                client.post('/facebook/meta/stop')
            paused_router, _, _ = create_meta_workflow(self.load, self.save, self.generate, self.monitor_path)
            paused = FastAPI()
            paused.include_router(paused_router)
            with TestClient(paused) as client:
                state = client.get('/facebook/meta/status').json()
                self.assertFalse(state['enabled'])
                self.assertEqual(len(state['urls']), 2)
                self.assertEqual(start.call_count, 2)

    async def test_new_target_keeps_previously_imported_conversation(self):
        await self.ingest(self.snapshot)
        await self.completed()
        app = FastAPI()
        app.include_router(self.router)
        with patch.object(self.reader, 'start'), TestClient(app) as client:
            response = client.post('/facebook/meta/targets', json={'urls': [DEFAULT_URL.replace('100017556138096', '222')]})
            self.assertEqual(len(response.json()['urls']), 2)
            removed = client.delete('/facebook/meta/targets/222')
            self.assertEqual(removed.json()['urls'], [DEFAULT_URL])
            self.assertEqual(len(self.data['clients']), 1)


class MetaMonitorTests(unittest.TestCase):
    def test_resume_skips_completed_folders_once(self):
        reader = MetaInboxReader()
        reader.resume_discovery = True
        reader.discovery_checkpoint = {'folder_coverage':{'Principal':{'status':'complete'}}}
        def scan(driver, callback, folder):
            reader.state['discovery_complete'] = True
        reader._discover_folder = Mock(side_effect=scan)
        callback = Mock()
        reader.discover_conversations(Mock(), callback)
        self.assertEqual([c.args[2] for c in reader._discover_folder.call_args_list], ['Listo','Spam'])
        self.assertTrue(reader.state['discovery_complete'])
        self.assertFalse(reader.resume_discovery)
        self.assertIn('scanner_checkpoint', callback.call_args.args[0])

    def setUp(self):
        profile = tempfile.TemporaryDirectory()
        self.addCleanup(profile.cleanup)
        environment = patch.dict('os.environ', {'META_BROWSER_PROFILE_DIR': profile.name})
        environment.start()
        self.addCleanup(environment.stop)

    def test_same_visible_rows_do_not_end_scan_before_list_bottom(self):
        reader = MetaInboxReader()
        reader.open_folder = Mock()
        reader.process_commands = Mock()
        reader.stop_event.wait = Mock(return_value=False)
        driver = Mock(current_url=DEFAULT_URL, page_source=HTML)
        def script(source, *args):
            if '=>[e.getAttribute' in source:
                return [['row1', 'Cliente de prueba']]
            return Mock()
        driver.execute_script.side_effect = script
        page = [0]
        def position(driver, top=None):
            if top is None:
                page[0] += 1
            return {'top':0, 'height':100, 'total':1000 if page[0] < 5 else 100, 'loading':False}
        reader.list_position = Mock(side_effect=position)
        reader.read_history = Mock()
        with patch('scrappers.meta_inbox.time.monotonic', side_effect=range(0,10000,5)):
            reader._discover_folder(driver, Mock(), 'Principal')
        self.assertGreaterEqual(page[0], 6)
        self.assertTrue(reader.state['discovery_complete'])
        reader.read_history.assert_not_called()

    def test_first_chat_without_url_id_is_revisited_after_selecting_another_row(self):
        reader = MetaInboxReader()
        reader.open_folder = Mock()
        reader.list_position = Mock()
        reader.stop_event.wait = Mock(return_value=False)
        driver = Mock(current_url='https://business.facebook.com/latest/inbox/messenger/?asset_id=367726907539324')
        alternative = Mock()
        def script(source, *args):
            if '[1]?.firstElementChild' in source:
                return alternative
            if source == 'arguments[0].click()':
                driver.current_url = DEFAULT_URL
                reader.stop_event.set()
        driver.execute_script.side_effect = script
        reader._discover_folder(driver, Mock(), 'Principal')
        self.assertEqual(driver.current_url, DEFAULT_URL)
        driver.execute_script.assert_any_call('arguments[0].click()', alternative)
        reader.list_position.assert_any_call(driver, 0)

    def test_scans_other_folders_even_if_one_folder_fails(self):
        reader = MetaInboxReader()
        def scan(driver, callback, folder):
            if folder == 'Listo':
                raise ValueError('No disponible')
            reader.state['discovery_complete'] = True
        reader._discover_folder = Mock(side_effect=scan)
        reader.discover_conversations(Mock(), Mock())
        self.assertEqual([c.args[2] for c in reader._discover_folder.call_args_list], ['Principal', 'Listo', 'Spam'])
        self.assertFalse(reader.state['discovery_complete'])
        self.assertEqual(reader.state['folder_coverage']['Spam']['status'], 'complete')

    def test_discovery_failure_keeps_saved_chats_active(self):
        reader = MetaInboxReader()
        reader.auto_discover = True
        reader.discovery_requested.set()
        reader.update_urls([DEFAULT_URL])
        reader.discover_conversations = Mock(side_effect=ValueError('La lista cambió'))
        snapshot = parse_conversation(HTML, DEFAULT_URL)
        reader.read_conversation = Mock(return_value=snapshot)
        reader.wake_event = Mock()
        reader.wake_event.wait.side_effect = lambda _: reader.stop()
        callback = Mock()
        with patch('scrappers.meta_inbox.webdriver.Edge'):
            reader.run(callback)
        callback.assert_called_once_with(snapshot)
        self.assertEqual(reader.state['status'], 'stopped')
        self.assertIn('Se reintentará', reader.state['discovery_error'])

    def test_closed_browser_reports_error_without_losing_targets(self):
        reader = MetaInboxReader()
        reader.update_urls([DEFAULT_URL])
        reader.read_conversation = Mock(side_effect=InvalidSessionIdException('closed'))
        with patch('scrappers.meta_inbox.webdriver.Edge'):
            reader.run(Mock())
        self.assertEqual(reader.state['status'], 'error')
        self.assertIn('Reanudar seguimiento', reader.state['error'])
        self.assertEqual(reader.get_urls(), [DEFAULT_URL])

    def test_one_failed_chat_does_not_stop_other_chats(self):
        reader = MetaInboxReader()
        reader.update_urls([DEFAULT_URL, DEFAULT_URL.replace('100017556138096', '222')])
        snapshot = parse_conversation(HTML, DEFAULT_URL)
        reader.read_conversation = Mock(side_effect=[ValueError('Chat no disponible'), snapshot])
        reader.wake_event = Mock()
        reader.wake_event.wait.side_effect = lambda _: reader.stop()
        callback = Mock()
        with patch('scrappers.meta_inbox.webdriver.Edge'):
            reader.run(callback)
        callback.assert_called_once_with(snapshot)
        self.assertEqual(reader.state['imported'], 1)
        self.assertIn(validate_url(DEFAULT_URL), reader.state['conversation_errors'])


if __name__ == "__main__":
    unittest.main()
