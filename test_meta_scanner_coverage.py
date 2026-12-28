import itertools
import unittest
from unittest.mock import Mock,patch
from scrappers.meta_inbox import MetaInboxReader,DEFAULT_URL,merge_messages,parse_conversation,watch_batch,selected_snapshot,validate_url


def html(ids):
    return '<aside><h3>Cliente de prueba</h3><a>Ver perfil</a></aside><div role="region" aria-label="Message list">'+''.join(f'<div data-message-id="{i}"><div dir="auto" class="xogfrqt">Mensaje {i}</div></div>' for i in ids)+'</div>'


class CoverageTests(unittest.TestCase):
    def test_recent_limit_rotates_and_wraps(self):
        reader=MetaInboxReader()
        reader.recent_limit=2
        reader.recent_window=3
        reader.list_position=Mock(return_value={'top':0,'height':100})
        urls=[DEFAULT_URL.replace('100017556138096',str(100017556138100+i)) for i in range(5)]
        reader.list_rows=Mock(return_value=[('row',str(i),url,i) for i,url in enumerate(urls)])
        with patch('scrappers.meta_inbox.WebDriverWait'):
            for expected in (urls[:2],urls[2:3],urls[:2]):
                self.assertEqual(reader.scan_recent(Mock(),Mock()),expected)

    def test_recent_selection_reuses_verified_page_and_reopens_ambiguous_one(self):
        for inline in (True,False):
            reader = MetaInboxReader()
            reader.recent_limit = 1
            reader.list_position = Mock(return_value={'top':0,'height':100})
            reader.list_rows = Mock(return_value=[['row','Cliente de prueba','',0]])
            driver = Mock(current_url=DEFAULT_URL, page_source=html(['new']))
            driver.execute_script.side_effect = [Mock(), ['old'], [DEFAULT_URL,html(['new'])] if inline else None]
            reader.read_conversation = Mock(return_value=parse_conversation(html(['new']),DEFAULT_URL))
            received = Mock()
            with patch('scrappers.meta_inbox.WebDriverWait') as wait:
                wait.return_value.until.side_effect = lambda predicate:predicate(driver)
                recent=reader.monitor_recent(driver,received,{})
            self.assertEqual(recent,[DEFAULT_URL])
            self.assertEqual(reader.state['recent_inline_reads'],int(inline))
            self.assertEqual(reader.read_conversation.call_count,int(not inline))
            self.assertEqual(reader.state['imported'],1)
            messages = [entry.args[0] for entry in received.call_args_list if entry.args[0].get('recent_inbox')]
            self.assertEqual(len(messages),1)
            self.assertEqual(messages[0]['messages'][0]['id'],'new')

    def test_previous_bubbles_or_wrong_contact_cannot_be_used_inline(self):
        driver = Mock()
        driver.execute_script.return_value = [DEFAULT_URL,html(['old'])]
        identifier = validate_url(DEFAULT_URL)
        with patch('scrappers.meta_inbox.WebDriverWait') as wait:
            wait.return_value.until.side_effect = lambda predicate:predicate(driver)
            self.assertFalse(selected_snapshot(driver,identifier,'Cliente de prueba',{'old'}))
            self.assertFalse(selected_snapshot(driver,identifier,'Otra persona',set()))
            self.assertFalse(selected_snapshot(driver,'another','Cliente de prueba',set()))

    def test_label_before_message_does_not_hide_direction(self):
        markup = html([1]).replace('<div dir="auto"', '<span dir="auto">Etiqueta</span><div dir="auto"')
        row = parse_conversation(markup, DEFAULT_URL)['messages'][0]
        self.assertEqual((row['role'],row['content']), ('user','Mensaje 1'))
        with self.assertRaises(ValueError):
            parse_conversation(markup.replace('xogfrqt','unrecognized'), DEFAULT_URL)

    def test_recent_scan_is_scheduled_from_start_and_delivers_without_history_flag(self):
        reader=MetaInboxReader()
        reader.poll_seconds=60
        reader.update_urls([DEFAULT_URL])
        reader.scan_recent=Mock(return_value=[DEFAULT_URL])
        reader.read_conversation=Mock(return_value={'messages':[]})
        ingest=Mock()
        with patch('scrappers.meta_inbox.time.monotonic',side_effect=[100,130,130]):
            reader.monitor_recent(Mock(),ingest,{})
        self.assertEqual(reader.recent_deadline,160)
        self.assertTrue(ingest.call_args.args[0]['recent_inbox'])
        self.assertIn('last_recent_read_at', reader.state)

    def test_full_import_interrupts_for_recent_scan_and_returns_to_same_tab(self):
        reader=MetaInboxReader()
        reader.history_monitor=(Mock(),{})
        reader.monitor_recent=Mock()
        driver=Mock(current_window_handle='history')
        reader.process_commands(driver)
        reader.monitor_recent.assert_called_once()
        driver.switch_to.window.assert_called_once_with('history')
        driver.close.assert_called_once()

    def test_lost_session_reconnects_but_stop_does_not(self):
        reader=MetaInboxReader()
        def lost(callback): reader.state.update(session_lost=True)
        reader.run_session=Mock(side_effect=lost)
        with patch.object(reader.stop_event,'wait',side_effect=[False,True]):
            reader.run(Mock())
        self.assertEqual(reader.run_session.call_count,2)
        reader.stop()
        reader.run(Mock())
        self.assertEqual(reader.run_session.call_count,2)

    def test_watch_batch_keeps_newest_first_and_rotates_old_chats(self):
        urls = [DEFAULT_URL.replace('100017556138096', str(100000000000000 + index))
                for index in range(40)]
        first, offset = watch_batch(urls, [urls[35], urls[2]], 0, 3)
        second, offset = watch_batch(urls, [urls[35], urls[2]], offset, 3)
        self.assertEqual(first[:2], [urls[35], urls[2]])
        self.assertEqual(second[:2], [urls[35], urls[2]])
        self.assertEqual(len(first), 5)
        self.assertFalse(set(first[2:]).intersection(second[2:]))

    def test_resume_loads_lazy_windows_without_opening_previous_chats(self):
        reader=MetaInboxReader();clock=[0.0]
        position={'top':0,'height':100,'total':500,'loading':False}
        saved={'top':4000,'height':100,'ids':['100017556138096'],'names':{'100017556138096':'Cliente de prueba'}}
        jumps=[]
        def locate(driver,top=None):
            if top is not None:
                jumps.append(top)
                position['top']=min(top,position['total']-100)
            return dict(position)
        def wait(seconds):
            clock[0]+=seconds
            position['total']=min(5000,position['total']+600)
        reader.list_position=Mock(side_effect=locate)
        reader.list_rows=Mock(side_effect=lambda driver:[['row','Cliente de prueba',DEFAULT_URL]] if position['top']>=3900 else [['row','Otro cliente','']])
        reader.stop_event.wait=Mock(side_effect=wait)
        driver=Mock()
        with patch('scrappers.meta_inbox.time.monotonic',side_effect=lambda:clock[0]):
            reader.restore_list_position(driver,'Principal',saved)
        self.assertGreater(len(jumps),1)
        self.assertEqual(set(jumps),{3900})
        driver.execute_script.assert_not_called()
        self.assertIn('recuperado',reader.state['resume_note'])

    def test_changed_anchor_keeps_checkpoint_instead_of_restarting_from_top(self):
        reader=MetaInboxReader();clock=[0.0]
        saved={'top':4000,'height':100,'ids':['100017556138096']}
        reader.folder_positions={'Principal':dict(saved)}
        reader.list_position=Mock(return_value={'top':300,'height':100,'total':400,'loading':False})
        reader.list_rows=Mock(return_value=[['row','Otra persona','']])
        reader.stop_event.wait=Mock(side_effect=lambda seconds:clock.__setitem__(0,clock[0]+seconds))
        with patch('scrappers.meta_inbox.time.monotonic',side_effect=lambda:clock[0]):
            with self.assertRaisesRegex(ValueError,'avance se conserva'):
                reader.restore_list_position(Mock(),'Principal',saved)
        self.assertEqual(reader.folder_positions['Principal'],saved)
        self.assertFalse(any(len(call.args)>1 and call.args[1]==0 for call in reader.list_position.call_args_list))

    def test_resume_accepts_visible_thread_anchor_after_inbox_shift(self):
        reader=MetaInboxReader()
        reader.list_position=Mock(return_value={'top':900,'height':100,'total':1000,'loading':False})
        reader.list_rows=Mock(return_value=[['row','Cliente de prueba',DEFAULT_URL]])
        reader.restore_list_position(Mock(),'Principal',{'top':4000,'height':100,'ids':['100017556138096']})
        self.assertEqual(reader.list_position.call_count,1)

    def test_partial_scan_resumes_active_folder_and_preserves_page_count(self):
        reader=MetaInboxReader();reader.resume_discovery=True
        reader.discovery_checkpoint={'scan_folder':'Spam','scan_pages':40,'folder_positions':{'Spam':{'top':2000}},
            'folder_coverage':{'Principal':{'status':'complete'},'Listo':{'status':'complete'},'Spam':{'status':'partial'}}}
        reader._discover_folder=Mock()
        saved=[]
        reader.discover_conversations(Mock(),saved.append)
        self.assertEqual(reader._discover_folder.call_args.args[-1],'Spam')
        self.assertEqual(reader._discover_folder.call_count,1)
        self.assertEqual(reader.state['scan_pages'],40)
        self.assertTrue(reader.resume_discovery)
        self.assertEqual(saved[-1]['scanner_checkpoint']['folder_positions']['Spam']['top'],2000)

    def test_same_name_rows_remain_two_different_contacts(self):
        reader=MetaInboxReader();reader.open_folder=Mock();reader.process_commands=Mock()
        reader.stop_event.wait=Mock(return_value=False)
        reader.list_position=Mock(return_value={'top':0,'height':100,'total':100,'loading':False})
        url2=DEFAULT_URL.replace('100017556138096','100000771712297')
        driver=Mock(current_url=DEFAULT_URL)
        driver.execute_script.return_value=[['same-surface','Ana Pérez',DEFAULT_URL],['same-surface','Ana Pérez',url2]]
        saved=[]
        with patch('scrappers.meta_inbox.time.monotonic',side_effect=itertools.count(0,5)):
            reader._discover_folder(driver,saved.append,'Principal')
        contacts=[s for s in saved if 'thread_id' in s]
        self.assertEqual(len(contacts),2)
        self.assertEqual(len(set(s['thread_id'] for s in contacts)),2)
        self.assertTrue(reader.state['discovery_complete'])
        self.assertEqual(len(reader.folder_positions['Principal']['ids']),2)

    def test_history_waits_for_delayed_old_messages_and_saves_final_boundary(self):
        reader=MetaInboxReader();clock=[0.0]
        region=Mock();region.find_elements.return_value=[]
        driver=Mock(current_url=DEFAULT_URL,page_source=html([5,6]))
        def wait(seconds):
            clock[0]+=seconds
            if clock[0]>=10:driver.page_source=html([1,2,3,4,5])
        reader.stop_event.wait=Mock(side_effect=wait)
        reader.message_region=Mock(return_value=region)
        def script(code,*args):
            if 'scrollTop<=1' in code:return True
            if 'scrollHeight' in code:driver.page_source=html([5,6])
        driver.execute_script.side_effect=script
        saved=[]
        with patch('scrappers.meta_inbox.time.monotonic',side_effect=lambda:clock[0]):
            result=reader.read_history(driver,DEFAULT_URL,parse_conversation(html([5,6]),DEFAULT_URL),saved.append)
        self.assertTrue(result['history_complete'])
        self.assertEqual([m['id'] for m in result['messages']],list('123456'))
        self.assertGreaterEqual(clock[0],25)
        self.assertEqual(saved[-1]['history_checkpoint']['oldest_message_id'],'1')
        self.assertTrue(all(s['historical_import'] for s in saved))

    def test_pause_always_preserves_partial_window(self):
        reader=MetaInboxReader();clock=[0.0]
        region=Mock();region.find_elements.return_value=[]
        driver=Mock(current_url=DEFAULT_URL,page_source=html([4,5]))
        reader.message_region=Mock(return_value=region)
        def wait(seconds):
            clock[0]+=seconds
            reader.stop_event.set()
        reader.stop_event.wait=Mock(side_effect=wait)
        saved=[]
        with patch('scrappers.meta_inbox.time.monotonic',side_effect=lambda:clock[0]):
            result=reader.read_history(driver,DEFAULT_URL,parse_conversation(html([5]),DEFAULT_URL),saved.append)
        self.assertFalse(result['history_complete'])
        self.assertEqual([m['id'] for m in saved[-1]['messages']],['4','5'])

    def test_large_overlapping_windows_keep_edits_without_duplicates(self):
        make=lambda a,b:[{'id':str(i),'content':str(i),'role':'user'} for i in range(a,b)]
        result=merge_messages(make(5000,10000),make(0,5001))
        self.assertEqual([m['id'] for m in result],[str(i) for i in range(10000)])
        result=merge_messages(result,[{'id':'5000','content':'editado','role':'user'}])
        self.assertEqual(result[5000]['content'],'editado')
        self.assertEqual(len(result),10000)

    def test_verified_thread_name_supports_hidden_contact_panel(self):
        data=html([1]).replace('<h3>Cliente de prueba</h3>','')
        with self.assertRaises(ValueError):parse_conversation(data,DEFAULT_URL)
        self.assertEqual(parse_conversation(data,DEFAULT_URL,expected_name='Ana Pérez')['name'],'Ana Pérez')


if __name__=='__main__':unittest.main()
