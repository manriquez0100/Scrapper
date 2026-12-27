import asyncio
import os
import unittest
from copy import deepcopy
from unittest.mock import Mock, AsyncMock, patch

from arepo_email_trigger import build_body
from arepo_outbox import ArepoOutbox, register


class OutboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = {'enabled':True, 'batch_clients':12, 'interval_minutes':5}
        self.data = {'clients':{}}
        self.reader = Mock()
        self.db = Mock()
        self.box = ArepoOutbox(lambda:deepcopy(self.settings), self.settings.update,
                               AsyncMock(return_value=self.data), asyncio.Lock(),
                               self.reader, lambda p,s:p.get('closed'), self.db)

    def observe(self, thread='10', msg='1', role='user', changed=True):
        state = {'thread_id':thread,'page_id':'page','name':'Cliente','url':'https://business.facebook.com/',
                 'status':'queued','needs_reply':True,'messages':[{'role':role,'id':msg,'content':'Busco el libro'}]}
        profile = {'meta':state, 'searches':[{'key':'obra','status':'SEARCHING_BOOK'}]}
        self.data['clients']['meta:page:'+thread] = profile
        self.box.observe(self.settings, profile, state, changed)

    async def test_old_pending_requires_fresh_read(self):
        self.observe()
        self.box.verified.clear()
        self.assertIsNone(await self.box.prepare())
        self.reader.priority_history.put.assert_called_once_with('10')
        self.observe(changed=False)
        event = await self.box.prepare()
        self.assertEqual(event['quote']['status'],'SEARCHING_BOOK')
        await self.box.finish(event,'sent')
        self.observe()
        self.assertIsNone(await self.box.prepare())
        await self.box.sync_registry()
        ref = self.db.collection.return_value.document.return_value
        ref.set.assert_called_once()
        self.assertEqual(set(ref.set.call_args.args[0]),{'observedAt','channel','threadHash'})

    async def test_replied_closed_superseded_and_uncertain(self):
        self.observe()
        self.observe(msg='2',role='assistant',changed=False)
        self.assertIsNone(await self.box.prepare())
        self.observe()
        self.data['clients']['meta:page:10']['closed']=True
        self.assertIsNone(await self.box.prepare())
        self.observe()
        self.observe(msg='3')
        event = await self.box.prepare()
        self.assertEqual(event['id'],'page:10:3')
        self.assertIsNone(await self.box.prepare())
        self.assertIn(event['id'],self.settings['arepo_email_uncertain'])

    async def test_failed_attempt_does_not_block_another_thread(self):
        self.observe()
        self.observe(thread='20')
        first = await self.box.prepare()
        await self.box.finish(first,'retry')
        second = await self.box.prepare()
        self.assertNotEqual(first['thread_id'],second['thread_id'])
        self.assertIn('un plazo de un día',build_body(second))
        self.assertIn('exclusivamente los scrapers',build_body(second))

    async def test_registry_latency_does_not_block_following_chat(self):
        started, blocked, accepted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def slow_registry():
            started.set()
            await blocked.wait()
        self.box.sync_registry = slow_registry
        finished = self.box.finish
        async def finish(event, outcome):
            await finished(event,outcome)
            accepted.set()
        self.box.finish = finish
        with patch('arepo_outbox.configured',return_value=True), patch('arepo_outbox.send_trigger',return_value=True) as send:
            task = asyncio.create_task(self.box.run())
            try:
                await asyncio.wait_for(started.wait(),2)
                self.observe()
                await asyncio.wait_for(accepted.wait(),2)
                accepted.clear()
                self.observe(thread='20')
                await asyncio.wait_for(accepted.wait(),2)
                self.assertEqual(send.call_count,2)
                self.assertEqual(len(self.settings['arepo_registry']),2)
            finally:
                blocked.set()
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)

    async def test_latest_quote_redaction_and_local_pilot(self):
        self.observe()
        self.settings['auto_send_enabled']=True
        self.data['clients']['meta:page:10']['searches']=[
            {'key':'obra ejemplo@example.test','created_at':'2026-01-01','updated_at':'2026-04-01'},
            {'key':'otro libro','created_at':'2026-02-01'}]
        event = await self.box.prepare()
        with patch.dict(os.environ,{'AREPO_REPLY_MODE':'verified'}):
            body = build_body(event)
        self.assertNotIn('ejemplo@example.test',body)
        self.assertNotIn('otro libro',body)
        self.assertIn('obra [correo]',body)
        self.assertIn('No envíes al cliente',body)

    async def test_wake_without_minute_delay(self):
        with patch('arepo_outbox.configured',return_value=True), patch('arepo_outbox.send_trigger',return_value=True) as send:
            task = asyncio.create_task(self.box.run())
            try:
                await asyncio.sleep(.01)
                self.observe()
                self.observe(thread='20')
                for _ in range(100):
                    if len(self.settings.get('arepo_email_sent',[]))==2:
                        break
                    await asyncio.sleep(.01)
                self.assertEqual(send.call_count,2)
                self.assertEqual(len(self.settings['arepo_email_sent']),2)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
