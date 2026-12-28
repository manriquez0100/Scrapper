"""Regresiones del lector y del procesamiento incremental de Meta, sin navegador."""
import asyncio
import json
from copy import deepcopy
import unittest
import threading
import tempfile
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from selenium.common.exceptions import InvalidSessionIdException

from meta_workflow import create_meta_workflow
from scrappers.meta_inbox import DEFAULT_URL, MetaInboxReader, parse_conversation, validate_url, wait_for_conversation, receipt_signature, SendFailure


HTML = '''<aside><h3>Cliente de prueba</h3><a href="https://facebook.com/test">Ver perfil</a></aside>
<div role="region" aria-label="Contenedor de la lista de mensajes">
<div data-message-id="1"><div dir="auto" class="xogfrqt">Busco un libro</div></div>
<div data-message-id="2"><div dir="auto" class="xg32yw2">¿Cuál libro?</div></div></div>'''


class MetaReaderTests(unittest.TestCase):
    def test_existing_message_after_customer_is_not_typed_again(self):
        reader, driver = MetaInboxReader(), Mock()
        chat = parse_conversation(HTML.replace('data-message-id="2"', 'data-message-id="mid.2"'), DEFAULT_URL)
        reader.read_conversation = Mock(return_value=chat)
        result = reader.send_approved_text(driver, DEFAULT_URL, '¿Cuál libro?', '1', chat['name'])
        self.assertTrue(result['already_present'])
        driver.find_elements.assert_not_called()

    def test_missing_contact_panel_can_confirm_in_verified_thread(self):
        reader, driver, composer = MetaInboxReader(), Mock(), Mock()
        chat = parse_conversation(HTML, DEFAULT_URL)
        reader.read_conversation = Mock(return_value=chat)
        driver.current_url = DEFAULT_URL
        source = HTML.replace('<h3>Cliente de prueba</h3>', '')
        driver.find_elements.return_value = [composer]
        composer.get_attribute.side_effect = ['', 'Respuesta']
        sent = source.replace('</div></div></div>', '</div></div><div data-message-id="mid.3"><div dir="auto" class="xg32yw2">Respuesta</div></div></div>')
        driver.page_source = source
        def submit(key):
            driver.page_source = sent
        composer.send_keys.side_effect = submit
        result = reader.send_approved_text(driver, DEFAULT_URL, 'Respuesta', '1', chat['name'])
        self.assertEqual(result['message_id'], 'mid.3')
        composer.send_keys.assert_called_once()

    def test_failure_before_and_during_enter_are_distinct(self):
        reader, driver, composer = MetaInboxReader(), Mock(), Mock()
        chat = parse_conversation(HTML, DEFAULT_URL)
        reader.read_conversation = Mock(return_value=chat)
        driver.current_url, driver.page_source = DEFAULT_URL, HTML
        driver.find_elements.return_value = [composer]
        composer.send_keys.side_effect = RuntimeError('browser lost')
        composer.click.side_effect = [RuntimeError('field disappeared'), None]
        for stage, uncertain in [('prepare_text', False), ('press_enter', True)]:
            with self.assertRaises(SendFailure) as caught:
                composer.get_attribute.side_effect = ['', 'Respuesta']
                reader.send_approved_text(driver, DEFAULT_URL, 'Respuesta', '1', chat['name'])
            self.assertEqual(caught.exception.uncertain, uncertain)
            self.assertEqual(caught.exception.stage, stage)
        composer.send_keys.assert_called_once()

    def test_receipt_matches_when_meta_renders_emoji_as_images(self):
        self.assertEqual(receipt_signature('¡Hola! 😊 Somos la librería.'),
                         receipt_signature('¡Hola!  Somos la librería.'))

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

    async def test_historical_inbound_promoted_once_only_after_live_check(self):
        self.monitor_path.write_text(json.dumps(dict(enabled=True,urls=[],assistant_enabled=False)))
        snapshot = deepcopy(self.snapshot)
        snapshot['messages'] = snapshot['messages'][:1]
        await self.ingest(dict(snapshot,historical_import=True))
        self.assertFalse(json.loads(self.monitor_path.read_text()).get('arepo_email_pending'))
        await self.ingest(dict(snapshot,recent_inbox=True))
        await self.ingest(dict(snapshot,recent_inbox=True))
        self.assertEqual(len(json.loads(self.monitor_path.read_text())['arepo_email_pending']),1)
        await self.ingest(dict(self.snapshot,recent_inbox=True))
        self.assertFalse(json.loads(self.monitor_path.read_text())['arepo_email_pending'])
        self.generate.assert_not_awaited()

    async def test_unchanged_recent_chat_does_not_rewrite_archive_but_detects_a_reply(self):
        self.monitor_path.write_text(json.dumps(dict(enabled=True, urls=[], assistant_enabled=False)))
        save = AsyncMock(side_effect=self.save)
        _, _, ingest = create_meta_workflow(self.load, save, self.generate, self.monitor_path)
        first = dict(self.snapshot, messages=self.snapshot['messages'][:1], recent_inbox=True)
        await ingest(first)
        await ingest(first)
        save.assert_awaited_once()
        self.assertEqual(len(json.loads(self.monitor_path.read_text())['arepo_email_pending']), 1)
        await ingest(dict(self.snapshot, recent_inbox=True))
        self.assertEqual(save.await_count, 2)
        self.assertFalse(json.loads(self.monitor_path.read_text())['arepo_email_pending'])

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

    async def test_new_customer_message_stays_in_review_with_pilot_off(self):
        await self.ingest(self.snapshot)
        await self.completed()
        async def generate(name, messages, latest, report):
            await report(stage='searching', request={'action': 'search', 'query': 'Casa de hojas'},
                         message='Buscando opciones')
            return 'Sin opciones verificadas', [], []
        replacement = deepcopy(self.snapshot)
        replacement['messages'].append({'id': '3', 'role': 'user', 'content': 'Busco Casa de hojas'})
        receipt = Future()
        receipt.set_result({'status': 'sent', 'message_id': 'mid.auto-welcome'})
        router, reader, ingest = create_meta_workflow(self.load, self.save, generate, self.monitor_path)
        reader.enqueue_send = Mock(return_value=receipt)
        await ingest(replacement)
        for _ in range(100):
            await asyncio.sleep(0.01)
            profile = next(iter(self.data['clients'].values()))
            if profile['meta'].get('draft_kind') == 'welcome' and profile['meta']['status'] == 'ready': break
        self.assertEqual(profile['meta']['status'], 'ready')
        self.assertEqual(profile['meta']['draft_kind'], 'welcome')
        reader.enqueue_send.assert_not_called()

    async def test_edit_queued_without_automatic_delivery(self):
        thread=self.snapshot['thread_id']
        self.data['clients']['sample']={'meta':dict(self.snapshot,status='queued',fingerprint='abc')}
        app=FastAPI()
        app.include_router(self.router)
        with TestClient(app) as client:
            url='/facebook/meta/draft/'+thread
            self.assertEqual(client.put(url,json={'fingerprint':'old','response':'Texto'}).status_code,409)
            self.assertEqual(client.put(url,json={'fingerprint':'abc','response':'Texto'}).status_code,200)
            state=self.data['clients']['sample']['meta']
            self.assertEqual(state['status'],'reviewed')
            self.assertFalse(state['auto_send_eligible'])

    async def test_automation_switches_default_to_drafts_only_and_persist(self):
        app = FastAPI()
        app.include_router(self.router)
        with TestClient(app) as client:
            status = client.get('/facebook/meta/status').json()
            self.assertTrue(status['assistant_enabled'])
            self.assertFalse(status['auto_send_enabled'])
            changed = client.put('/facebook/meta/automation', json={'assistant_enabled':False,'auto_send_enabled':True})
            self.assertEqual(changed.status_code, 200)
            self.assertFalse(changed.json()['assistant_enabled'])
            self.assertTrue(changed.json()['auto_send_enabled'])
        renewed, _, _ = create_meta_workflow(self.load, self.save, self.generate, self.monitor_path)
        app2 = FastAPI()
        app2.include_router(renewed)
        with TestClient(app2) as client:
            self.assertTrue(client.get('/facebook/meta/status').json()['auto_send_enabled'])

    async def test_payment_confirmation_closes_automatic_attention(self):
        snapshot = deepcopy(self.snapshot)
        snapshot['messages'] = [
            {'id':'1','role':'user','content':'Busco Casa de hojas'},
            {'id':'2','role':'assistant','content':'Recibimos su pago, gracias.'},
            {'id':'3','role':'user','content':'Gracias'},
        ]
        snapshot['recent_inbox'] = True
        await self.ingest(snapshot)
        profile = next(iter(self.data['clients'].values()))
        self.assertEqual(profile['meta']['status'], 'closed')
        self.assertFalse(profile['meta']['needs_reply'])
        self.generate.assert_not_awaited()

    async def test_results_generate_one_followup_draft_with_delayed_time(self):
        await self.ingest(self.snapshot)
        profile = await self.completed()
        profile['meta'].update(status='ready', draft_kind='results', response='Tres opciones verificadas',
                               results=[{'title':'Casa de hojas','availability':True,'price':699,
                                         'price_includes_shipping':True,'url':'https://example.com/libro'}])
        key = next(iter(self.data['clients']))
        self.data['clients'][key] = profile
        app = FastAPI()
        app.include_router(self.router)
        with TestClient(app) as client:
            response = client.post('/facebook/meta/sent/' + self.snapshot['thread_id'],
                                   json={'fingerprint':profile['meta']['fingerprint'],'kind':'results'})
            self.assertEqual(response.status_code, 200)
            state = client.get('/facebook/meta/threads/' + self.snapshot['thread_id']).json()
        self.assertEqual(state['draft_kind'], 'followup')
        self.assertEqual(state['status'], 'ready')
        self.assertIn('Quedo al pendiente', state['response'])
        from datetime import datetime, timezone
        remaining = (datetime.fromisoformat(state['auto_send_due_at']) - datetime.now(timezone.utc)).total_seconds()
        self.assertGreater(remaining, 4*60)
        self.assertLess(remaining, 21*60)

    async def test_search_continues_while_welcome_waits_for_manual_review(self):
        searching, release = asyncio.Event(), asyncio.Event()
        async def generate(name, messages, latest, report):
            await report(stage='searching', request={'action':'search','query':'Cortázar'})
            searching.set()
            await release.wait()
            return 'Encontramos un ejemplar verificado', [], [{'title':'Cortázar'}]
        router, reader, ingest = create_meta_workflow(self.load, self.save, generate, self.monitor_path)
        snapshot = deepcopy(self.snapshot)
        snapshot['messages'] = [{'id':'1','role':'user','content':'Busco algo de Cortázar'}]
        await ingest(snapshot)
        await searching.wait()
        profile = next(iter(self.data['clients'].values()))
        self.assertEqual(profile['meta']['draft_kind'], 'welcome')
        self.assertTrue(profile['meta']['search_in_progress'])
        release.set()
        for _ in range(50):
            await asyncio.sleep(0.01)
            profile = next(iter(self.data['clients'].values()))
            if profile['meta'].get('pending_results_draft'): break
        self.assertEqual(profile['meta']['status'], 'ready')
        self.assertIn('Encontramos', profile['meta']['pending_results_draft']['response'])
        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            response = client.post('/facebook/meta/sent/' + snapshot['thread_id'],
                                   json={'fingerprint':profile['meta']['fingerprint'],'kind':'welcome'})
            self.assertEqual(response.status_code, 200)
            state = client.get('/facebook/meta/threads/' + snapshot['thread_id']).json()
        self.assertEqual(state['draft_kind'], 'results')
        self.assertEqual(state['status'], 'ready')
        self.assertIn('Encontramos', state['response'])

    async def test_new_thread_does_not_send_without_pilot(self):
        async def generate(name, messages, latest, report):
            await report(stage='searching', request={'action': 'search', 'query': 'Casa de hojas'},
                         message='Buscando opciones')
            return 'Sin opciones verificadas', [], []
        snapshot = deepcopy(self.snapshot)
        snapshot['messages'] = [{'id': 'first', 'role': 'user', 'content': 'Busco Casa de hojas'}]
        snapshot['live_new_thread'] = True
        receipt = Future()
        receipt.set_result({'status': 'sent', 'message_id': 'mid.first-welcome'})
        router, reader, ingest = create_meta_workflow(self.load, self.save, generate, self.monitor_path)
        reader.enqueue_send = Mock(return_value=receipt)
        await ingest(snapshot)
        for _ in range(100):
            await asyncio.sleep(0.01)
            profile = next(iter(self.data['clients'].values()))
            if profile['meta'].get('draft_kind') == 'welcome' and profile['meta']['status'] == 'ready': break
        self.assertEqual(profile['meta']['status'], 'ready')
        reader.enqueue_send.assert_not_called()

    async def test_recent_customer_gets_welcome_draft_without_sending(self):
        option = {'title': 'Casa de hojas', 'price': 699, 'availability': True,
                  'price_includes_shipping': True, 'source': 'buscalibre',
                  'url': 'https://www.buscalibre.com.mx/libro-casa-de-hojas'}
        async def generate(name, messages, latest, report):
            await report(stage='searching', request={'action': 'search', 'query': 'Casa de hojas'})
            return 'Encontramos Casa de hojas por $699 con envío.', [], [option]
        snapshot = deepcopy(self.snapshot)
        snapshot['messages'] = [{'id': 'first', 'role': 'user', 'content': 'Busco Casa de hojas'}]
        snapshot['recent_inbox'] = True
        router, reader, ingest = create_meta_workflow(self.load, self.save, generate, self.monitor_path)
        sent = []
        def enqueue_send(url, text, customer_id, name):
            sent.append(text)
            receipt = Future()
            receipt.set_result({'status': 'sent', 'message_id': f'mid.sent-{len(sent)}'})
            return receipt
        reader.enqueue_send = Mock(side_effect=enqueue_send)
        await ingest(snapshot)
        for _ in range(100):
            await asyncio.sleep(0.01)
            profile = next(iter(self.data['clients'].values()))
            if profile['meta'].get('draft_kind') == 'welcome' and profile['meta']['status'] == 'ready': break
        self.assertEqual(profile['meta']['status'], 'ready')
        self.assertEqual(profile['meta']['draft_kind'], 'welcome')
        self.assertEqual(sent, [])

    async def test_uncertain_welcome_is_confirmed_from_meta_and_search_continues(self):
        async def generate(name, messages, latest, report):
            await report(stage='searching', request={'action': 'search', 'query': 'Moby Dick'})
            return 'Sin opciones verificadas', [], []
        snapshot = deepcopy(self.snapshot)
        snapshot['messages'] = [{'id': 'first', 'role': 'user', 'content': 'Busco Moby Dick'}]
        router, reader, ingest = create_meta_workflow(self.load, self.save, generate, self.monitor_path)
        with patch.dict('os.environ', {'META_AUTO_SEND_ENABLED': 'false'}):
            await ingest(snapshot)
            profile = await self.completed()
            self.assertEqual(profile['meta']['draft_kind'], 'welcome')
            text = profile['meta']['response']
            fingerprint = profile['meta']['fingerprint']
            profile['meta']['status'] = 'delivery_unknown'
            profile['outbound'] = {'test-send': {'status': 'unknown', 'kind': 'welcome',
                'fingerprint': fingerprint, 'text': text}}
            self.data['clients'][next(iter(self.data['clients']))] = profile
            snapshot['messages'].append({'id': 'mid.confirmed', 'role': 'assistant', 'content': text.replace('😊', '')})
            await ingest(snapshot)
        profile = next(iter(self.data['clients'].values()))
        self.assertEqual(profile['outbound']['test-send']['status'], 'sent')
        self.assertTrue(profile.get('service_intro_sent_at'))
        self.assertEqual(profile['meta']['draft_kind'], 'reply')
        self.assertEqual(profile['meta']['status'], 'ready')

    async def test_log_and_uncertain_attempt_do_not_duplicate_or_match_an_older_reply(self):
        snapshot = deepcopy(self.snapshot)
        snapshot['messages'] = [{'id':'mid.old', 'role':'assistant', 'content':'Respuesta privada'},
                                {'id':'mid.new', 'role':'user', 'content':'Hola'}]
        await self.ingest(snapshot)
        profile = await self.completed()
        failed = Future()
        failure = SendFailure('Meta no confirmó el envío.', uncertain=True, stage='confirm_message')
        failure.__cause__ = TimeoutError('contenido privado')
        failed.set_exception(failure)
        self.reader.enqueue_send = Mock(return_value=failed)
        payload = {'kind':'reply', 'fingerprint':profile['meta']['fingerprint'], 'response':'Respuesta privada',
                   'request_id':'9f28b462-9e66-4cbc-8189-2ace25a803f1'}
        app = FastAPI()
        app.include_router(self.router)
        endpoint = '/facebook/meta/send/' + snapshot['thread_id']
        with TestClient(app) as client:
            self.assertEqual(client.post(endpoint, json=payload).status_code, 502)
            self.assertEqual(client.post(endpoint, json={**payload,'request_id':'9f28b462-9e66-4cbc-8189-2ace25a803f2'}).status_code, 409)
        self.reader.enqueue_send.assert_called_once()
        audit = (self.monitor_path.parent / 'logs/meta-delivery.log').read_text(encoding='utf8')
        self.assertNotIn('contenido privado', audit)
        self.assertNotIn('Respuesta privada', audit)
        record = json.loads(audit.splitlines()[-1])
        self.assertEqual((record['stage'], record['exception']), ('confirm_message','TimeoutError'))
        await self.ingest(snapshot)
        self.assertEqual(next(iter(self.data['clients'].values()))['meta']['status'], 'delivery_unknown')

    async def test_ready_recent_welcome_does_not_block_the_reader_callback(self):
        async def generate(name, messages, latest, report):
            await report(stage='searching', request={'action': 'search', 'query': 'Moby Dick'})
            return 'Sin opciones verificadas', [], []
        snapshot = deepcopy(self.snapshot)
        snapshot['messages'] = [{'id': 'first', 'role': 'user', 'content': 'Busco Moby Dick'}]
        router, reader, ingest = create_meta_workflow(self.load, self.save, generate, self.monitor_path)
        with patch.dict('os.environ', {'META_AUTO_SEND_ENABLED': 'false'}):
            await ingest(snapshot)
            await self.completed()
        pending = Future()
        reader.enqueue_send = Mock(return_value=pending)
        reader.thread = Mock()
        reader.thread.is_alive.return_value = True
        reader.state['status'] = 'watching'
        snapshot['recent_inbox'] = True
        self.monitor_path.write_text('{"auto_send_enabled":true,"assistant_enabled":true,"urls":[],"enabled":false}')
        profile = next(iter(self.data['clients'].values()))
        profile['meta'].update(auto_send_due_marker=profile['meta']['fingerprint']+':welcome',
                               auto_send_due_at='2000-01-01T00:00:00+00:00')
        await asyncio.wait_for(ingest(snapshot), 0.5)
        for _ in range(20):
            await asyncio.sleep(0.01)
            if reader.enqueue_send.called: break
        self.assertTrue(reader.enqueue_send.called)
        pending.set_result({'status': 'sent', 'message_id': 'mid.confirmed'})

    async def test_quote_verification_requires_current_message_and_manual_confirmation(self):
        await self.ingest(self.snapshot)
        profile = await self.completed()
        state = profile['meta']
        state.update(draft_kind='results', response='Borrador por revisar', results=[{
            'title': 'Libro raro', 'price': 500, 'availability': False,
            'price_includes_shipping': False, 'source': 'abebooks',
            'url': 'https://www.abebooks.com/book'
        }])
        self.data['clients'][next(iter(self.data['clients']))] = profile
        app = FastAPI()
        app.include_router(self.router)
        payload = {'fingerprint': state['fingerprint'], 'index': 0, 'price': 799,
                   'edition': 'Primera edición', 'delivery_estimate': '15 a 20 días',
                   'url': 'https://www.abebooks.com/book', 'confirmed': True}
        with TestClient(app) as client:
            blocked = client.post('/facebook/meta/send/' + self.snapshot['thread_id'], json={
                'fingerprint': state['fingerprint'], 'kind': 'results',
                'request_id': '9f28b462-9e66-4cbc-8189-2ace25a803f1', 'response': 'Oferta sin verificar'})
            self.assertEqual(blocked.status_code, 409)
            self.assertEqual(client.put('/facebook/meta/quote/' + self.snapshot['thread_id'],
                                        json={**payload, 'confirmed': False}).status_code, 422)
            self.assertEqual(client.put('/facebook/meta/quote/' + self.snapshot['thread_id'],
                                        json={**payload, 'fingerprint': 'viejo'}).status_code, 409)
            self.assertEqual(client.put('/facebook/meta/quote/' + self.snapshot['thread_id'],
                                        json={**payload, 'url': 'http://example.com/book'}).status_code, 422)
            verified = client.put('/facebook/meta/quote/' + self.snapshot['thread_id'], json=payload)
            self.assertEqual(verified.status_code, 200)
            result = client.get('/facebook/meta/threads/' + self.snapshot['thread_id']).json()
            self.assertEqual(result['results'][0]['price'], 799)
            self.assertEqual(result['results'][0]['edition'], 'Primera edición')
            self.assertTrue(result['results'][0]['price_includes_shipping'])
            self.assertTrue(result['results'][0]['seller_verified_at'])
            self.assertEqual(result['response'], 'Borrador por revisar')
            self.assertEqual(result['status'], 'ready')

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
        with patch('scrappers.meta_inbox.webdriver.Edge'), patch.object(reader.stop_event, 'wait', return_value=False) as delay:
            reader.run(Mock())
        self.assertEqual([call.args[0] for call in delay.call_args_list], [60, 120, 240])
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
