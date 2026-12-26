import asyncio
from concurrent.futures import Future
from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from business_insights import analyze_conversations, lifecycle, write_report
from meta_workflow import create_meta_workflow, MonitorInput, SentInput, SendInput, WelcomePending
from scrappers.meta_inbox import DEFAULT_URL, MetaInboxReader, SendFailure, merge_messages
from selenium.webdriver.common.keys import Keys


class HistoryTests(unittest.TestCase):
    def test_older_windows_merge_in_chronological_order(self):
        messages = lambda ids: [{'id': str(i), 'role': 'user', 'content': str(i)} for i in ids]
        result = merge_messages(messages([4,5]), messages([1,2,3,4]))
        self.assertEqual([m['id'] for m in result], ['1','2','3','4','5'])
        result = merge_messages(result, messages([5,6]))
        self.assertEqual([m['id'] for m in result], ['1','2','3','4','5','6'])

    def test_purchase_questions_and_instructions_are_not_sales(self):
        messages = [{'role':'user','content':'¿Cómo es el proceso de compra?'}, {'role':'assistant','content':'Cuando recibimos su pago hacemos el envío.'}]
        state = lifecycle(messages)
        self.assertFalse(state['payment_confirmed'])
        self.assertFalse(state['payment_reported'])
        self.assertEqual(state['stage'], 'Compra por concretar')

    def test_report_is_local_and_does_not_treat_manual_drafts_as_payment_evidence(self):
        data = {'clients':{}, 'conversations':[{'id':'manual','messages':[{'role':'assistant','content':'Recibimos su pago'}]}]}
        with tempfile.TemporaryDirectory() as folder:
            result = write_report(data, Path(folder))
            self.assertEqual(result['payments_confirmed_in_chat'], 0)
            self.assertTrue((Path(folder)/'customer_report.html').exists())


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.data = {'clients':{}, 'conversations':[]}
        async def load(): return deepcopy(self.data)
        async def save(data): self.data = deepcopy(data)
        self.generate = AsyncMock(return_value=('Respuesta final',[],[]))
        self.router,self.reader,self.ingest = create_meta_workflow(load,save,self.generate,Path(self.folder.name)/'monitor.json')
        self.snapshot = {'page_id':'367726907539324','thread_id':'100017556138096','name':'Antonio Martínez','url':DEFAULT_URL,'profile_url':'',
                         'messages':[{'id':'mid.in','role':'user','content':'Busco un libro'}]}
    def endpoint(self, suffix): return next(route.endpoint for route in self.router.routes if route.path.endswith(suffix))
    async def completed(self):
        for _ in range(100):
            await asyncio.sleep(0)
            state=next(iter(self.data['clients'].values()))['meta']
            if state['status'] in ('ready','history','error'): return state
        self.fail('No terminó el procesamiento')

    async def test_historical_import_has_no_llm_or_search_calls(self):
        self.snapshot.update(historical_import=True, history_complete=True)
        await self.ingest(self.snapshot)
        state=await self.completed()
        self.assertEqual(state['status'],'history')
        self.assertNotIn('last_customer_observed_at',state)
        self.generate.assert_not_awaited()
        fresh=deepcopy(self.snapshot)
        fresh.pop('historical_import', None)
        fresh['messages'].append({'id':'mid.new','role':'user','content':'Busco otro libro'})
        await self.ingest(fresh)
        state=await self.completed()
        self.assertTrue(state['last_customer_observed_at'])
        self.generate.assert_awaited_once()

    async def test_thread_summary_exposes_local_search_context_without_full_messages(self):
        await self.ingest({**self.snapshot,'historical_import':True,'history_complete':True})
        profile=next(iter(self.data['clients'].values()))
        profile['last_book_request']={'query':'Casa de hojas'}
        profile['searches']=[{'request':'Casa de hojas','status':'SEARCHING_BOOK'}]
        rows=await self.endpoint('/threads')(False)
        self.assertEqual(rows[0]['customer_context']['last_book_request']['query'],'Casa de hojas')
        self.assertEqual(rows[0]['messages'],[])

    async def test_discovery_adds_contact_before_loading_history(self):
        snapshot={**self.snapshot,'messages':[],'discovered_only':True}
        await self.ingest(snapshot)
        self.assertEqual((await self.completed())['name'],'Antonio Martínez')
        self.generate.assert_not_awaited()

    async def test_partial_history_checkpoints_never_generate_old_requests(self):
        first = {**deepcopy(self.snapshot), 'historical_import': True, 'history_complete': False}
        await self.ingest(first)
        older = {**deepcopy(first), 'messages': [{'id':'mid.old','role':'user','content':'Un pedido anterior'}, *self.snapshot['messages']]}
        await self.ingest(older)
        state = next(iter(self.data['clients'].values()))['meta']
        self.assertEqual([m['id'] for m in state['messages']], ['mid.old', 'mid.in'])
        self.assertEqual(state['history_status'], 'partial')
        self.assertEqual(state['status'], 'history')
        self.generate.assert_not_awaited()

    async def test_status_counts_and_reload_history_keeps_messages(self):
        self.snapshot.update(historical_import=True,history_complete=True)
        await self.ingest(self.snapshot)
        status = await self.endpoint('/status')()
        self.assertEqual(status['stats'], {'contacts':1,'messages':1,'complete':1,'pending':0,'errors':0})
        await self.endpoint('/history/{thread_id}')(self.snapshot['thread_id'])
        state = next(iter(self.data['clients'].values()))['meta']
        self.assertEqual(state['messages'], self.snapshot['messages'])
        self.assertFalse(state['history_complete'])
        self.assertEqual(self.reader.priority_history.get_nowait(), self.snapshot['thread_id'])
        self.generate.assert_not_awaited()

    async def test_upgrade_revalidates_old_history_without_losing_messages(self):
        self.snapshot.update(historical_import=True,history_complete=True)
        await self.ingest(self.snapshot)
        with patch.object(self.reader, 'start'):
            await self.endpoint('/start')(MonitorInput())
        state = next(iter(self.data['clients'].values()))['meta']
        self.assertFalse(state['history_complete'])
        self.assertEqual(state['messages'], self.snapshot['messages'])
        self.assertFalse(self.reader.history_loaded)
        self.generate.assert_not_awaited()

    async def test_scanner_checkpoint_is_durable_and_does_not_create_a_customer(self):
        checkpoint = {'folder_coverage':{'Principal':{'status':'complete'}}, 'scan_pages':42}
        await self.ingest({'scanner_checkpoint':checkpoint})
        self.assertEqual(self.data['clients'], {})
        state = await self.endpoint('/status')()
        self.assertEqual(state['scan_checkpoint'], checkpoint)
        self.assertEqual(state['scan_progress']['folders_complete'], 1)
        self.generate.assert_not_awaited()

    async def test_resume_loads_histories_first_and_full_scan_keeps_saved_messages(self):
        self.snapshot.update(historical_import=True,history_complete=True)
        await self.ingest(self.snapshot)
        # An already-current scanner resumes histories first. Upgrading an old
        # discovery checkpoint is tested separately and must rescan the folders.
        import json
        from meta_workflow import HISTORY_READER_VERSION
        settings_path=Path(self.folder.name)/'monitor.json'
        settings=json.loads(settings_path.read_text(encoding='utf-8'))
        settings['history_reader_version']=HISTORY_READER_VERSION
        settings_path.write_text(json.dumps(settings),encoding='utf-8')
        with patch.object(self.reader, 'start'):
            await self.endpoint('/resume')()
        self.assertTrue(self.reader.skip_initial_discovery)
        await self.ingest(self.snapshot)
        with patch.object(self.reader, 'start'):
            await self.endpoint('/scan-all')()
        state = next(iter(self.data['clients'].values()))['meta']
        self.assertFalse(state['history_complete'])
        self.assertEqual(state['messages'], self.snapshot['messages'])
        self.assertFalse(self.reader.skip_initial_discovery)
        self.generate.assert_not_awaited()

    async def test_history_boundary_is_durable_without_llm(self):
        import json
        boundary={'oldest_message_id':'mid.in','message_count':1,'scroll_attempts':9,'reached_start':False,'updated_at':1}
        await self.ingest({**self.snapshot,'historical_import':True,'history_complete':False,'history_checkpoint':boundary})
        settings=json.loads((Path(self.folder.name)/'monitor.json').read_text(encoding='utf-8'))
        self.assertEqual(settings['history_checkpoints'][self.snapshot['thread_id']],boundary)
        self.generate.assert_not_awaited()

    async def test_resume_prioritizes_saved_discovery_after_backend_restart(self):
        import json
        from meta_workflow import HISTORY_READER_VERSION
        await self.ingest({**self.snapshot,'historical_import':True,'history_complete':False})
        checkpoint={'scan_folder':'Principal','scan_pages':40,'discovery_complete':False,
                    'folder_positions':{'Principal':{'top':8000,'height':350,'ids':['100017556138096'],'anchor_url':DEFAULT_URL}}}
        await self.ingest({'scanner_checkpoint':checkpoint})
        settings_path=Path(self.folder.name)/'monitor.json'
        settings=json.loads(settings_path.read_text(encoding='utf-8'))
        self.assertEqual(settings['last_mode'],'resume')
        settings.update(history_reader_version=HISTORY_READER_VERSION,last_mode='restart')
        settings_path.write_text(json.dumps(settings),encoding='utf-8')
        with patch.object(self.reader,'start'):
            await self.endpoint('/resume')()
        self.assertTrue(self.reader.resume_discovery)
        self.assertFalse(self.reader.skip_initial_discovery)
        self.assertEqual(self.reader.discovery_checkpoint,checkpoint)
        self.generate.assert_not_awaited()

    async def test_historical_unsubscribe_is_preserved_without_generating_replies(self):
        self.snapshot.update(historical_import=True,history_complete=True)
        self.snapshot['messages'].append({'id':'mid.cancel','role':'user','content':'CANCELAR'})
        await self.ingest(self.snapshot)
        profile=next(iter(self.data['clients'].values()))
        self.assertEqual(profile['recommendations']['status'],'OPTED_OUT')
        self.generate.assert_not_awaited()

    async def test_welcome_blocks_search_until_operator_confirms_send(self):
        searched=[]
        async def generator(name,messages,latest,report):
            await report(request={'action':'search','query':'Historia de la educación','author':'','language':''})
            await report(stage='searching')
            searched.append(True)
            return 'Opciones verificadas',[],[]
        self.generate.side_effect=generator
        await self.ingest(self.snapshot)
        state=await self.completed()
        self.assertEqual(state['draft_kind'],'welcome')
        self.assertIn('buena memoria',state['response'])
        self.assertFalse(searched)
        await self.endpoint('/sent/{thread_id}')(state['thread_id'],SentInput(fingerprint=state['fingerprint'],kind='welcome'))
        state=await self.completed()
        self.assertEqual(state['draft_kind'],'results')
        self.assertEqual(searched,[True])

    async def test_approved_send_is_idempotent_and_checks_kind(self):
        await self.ingest(self.snapshot)
        state=await self.completed()
        future=Future();future.set_result({'status':'sent','message_id':'mid.out'})
        self.reader.enqueue_send=Mock(return_value=future)
        body=SendInput(fingerprint=state['fingerprint'],kind='reply',request_id=uuid4(),response='Texto aprobado')
        first=await self.endpoint('/send/{thread_id}')(state['thread_id'],body)
        second=await self.endpoint('/send/{thread_id}')(state['thread_id'],body)
        self.assertEqual(first['status'],'sent');self.assertEqual(second['status'],'sent')
        self.reader.enqueue_send.assert_called_once()

    async def test_uncertain_send_never_retries_automatically(self):
        await self.ingest(self.snapshot)
        state=await self.completed()
        future=Future();future.set_exception(SendFailure('Sin confirmación',uncertain=True))
        self.reader.enqueue_send=Mock(return_value=future)
        body=SendInput(fingerprint=state['fingerprint'],kind='reply',request_id=uuid4(),response='Texto aprobado')
        with self.assertRaises(Exception): await self.endpoint('/send/{thread_id}')(state['thread_id'],body)
        self.assertEqual(next(iter(self.data['clients'].values()))['meta']['status'],'delivery_unknown')
        self.reader.enqueue_send.assert_called_once()


class BrowserSendTests(unittest.TestCase):
    def test_changed_customer_message_prevents_typing_or_sending(self):
        reader=MetaInboxReader()
        reader.read_conversation=Mock(return_value={'name':'Otro cliente','messages':[]})
        driver=Mock()
        with self.assertRaises(SendFailure): reader._send_text_in_tab(driver,DEFAULT_URL,'Hola','mid.in','Antonio')
        driver.execute_cdp_cmd.assert_not_called()

    def test_multiline_text_has_one_final_enter_and_requires_receipt(self):
        reader=MetaInboxReader()
        snapshot={'name':'Antonio','messages':[{'id':'mid.in','role':'user','content':'Libro'}]}
        reader.read_conversation=Mock(return_value=snapshot)
        composer=Mock();composer.get_attribute.side_effect=['','Hola\n\nSegunda línea']
        driver=Mock(current_url=DEFAULT_URL);driver.find_elements.return_value=[composer]
        reader_receipt={**snapshot,'messages':snapshot['messages']+[{'id':'mid.sent','role':'assistant','content':'Hola\nSegunda línea'}]}
        with patch('scrappers.meta_inbox.parse_conversation',side_effect=[snapshot,reader_receipt]), patch('scrappers.meta_inbox.ActionChains'), patch('scrappers.meta_inbox.WebDriverWait') as wait:
            wait.return_value.until.side_effect=lambda callback: callback(driver)
            result=reader._send_text_in_tab(driver,DEFAULT_URL,'Hola\n\nSegunda línea','mid.in','Antonio')
        self.assertEqual(result['message_id'],'mid.sent')
        composer.send_keys.assert_called_once_with(Keys.ENTER)
        self.assertEqual(driver.execute_cdp_cmd.call_count,2)


if __name__=='__main__': unittest.main()
