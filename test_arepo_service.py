import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import arepo_service as service
import arepo_requests as requests


class PilotService(unittest.IsolatedAsyncioTestCase):
    async def test_switch_and_delivery(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(requests,'DB',Path(tmp)/'test.db'), patch.object(service,'env_file',Path(tmp)/'.env'), patch.dict(os.environ,AREPO_PILOT='0'), patch('arepo_email_trigger.configured',return_value=True), patch('arepo_publisher.send_trigger',return_value=True) as send:
            requests.register(requests.Intake(origin='deep',event='one',title='Test'))
            self.assertEqual(service.status()['waiting'],1)
            service.toggle(service.Switch(enabled=True))
            stop=asyncio.Event()
            task=asyncio.create_task(service.run(stop))
            for _ in range(100):
                await asyncio.sleep(.02)
                if service.status()['last']:
                    break
            self.assertTrue(service.status()['running'])
            stop.set()
            await task
            service.arepo_publisher.tick()
            send.assert_called_once()
            self.assertEqual(service.status()['waiting'],0)
            self.assertIsNotNone(service.status()['last'])
            service.toggle(service.Switch(enabled=False))
            self.assertIn('AREPO_PILOT=0', service.env_file.read_text())
            self.assertFalse(service.status()['enabled'])

    def test_single_subject(self):
        from arepo_email_trigger import send_trigger
        with patch.dict(os.environ,AREPO_EMAIL_ENABLED='true',AREPO_EMAIL_TO='test@example.org',AREPO_EMAIL_FROM='test@example.org',AREPO_SMTP_HOST='example.org',AREPO_SMTP_USER='test',AREPO_SMTP_PASSWORD='test',AREPO_SMTP_SECURITY='starttls'), patch('smtplib.SMTP') as smtp:
            self.assertTrue(send_trigger(dict(id='test',deep=dict(id='abc',title='Test'))))
            message=smtp.return_value.send_message.call_args.args[0]
            self.assertEqual(message.get_all('Subject'),['AREPO | SEARCH_REQUESTED | abc'])

    def test_live_routing(self):
        import arepo_routing as routing
        from catalog_jobs import SOURCES, SELLER_ONLY
        self.assertEqual(set(routing.sites),set(SOURCES | SELLER_ONLY))
        active={'amazon'}
        with patch.object(routing,'source_enabled',active.__contains__),patch.dict(os.environ,AREPO_HYBRID='1'):
            route=routing.plan()
            self.assertEqual(route['local'],['amazon'])
            self.assertNotIn('amazon',route['direct'])
            self.assertIn('www.mercadolibre.com.mx',routing.instructions())
            active.clear()
            self.assertEqual(len(routing.plan()['direct']),11)
            active.update(routing.sites)
            self.assertEqual(routing.plan()['direct'],{})
            active.clear()
            os.environ['AREPO_HYBRID']='0'
            self.assertEqual(len(routing.plan()['excluded']),11)
            self.assertFalse(routing.plan()['direct'])
