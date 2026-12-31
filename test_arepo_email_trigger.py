import os
import unittest
from unittest.mock import Mock, patch

from arepo_email_trigger import configured, send_trigger


class EmailTriggerTests(unittest.TestCase):
    def test_delivery_checks_panel_and_channel(self):
        from arepo_email_trigger import DELIVERY_RULES,QUOTE_FLOW
        for marker in ('auto_send_enabled','sin pedir aprobación individual','envíos inciertos'):
            self.assertIn(marker,DELIVERY_RULES)
        for marker in ('/public-reconcile','/public-reply','/photo-sent','/response-sent'):
            self.assertIn(marker,QUOTE_FLOW)

    def test_requires_explicit_activation_and_credentials(self):
        with patch.dict(os.environ, {'AREPO_EMAIL_ENABLED':'false'}, clear=True):
            self.assertFalse(configured())

    def test_incremental_dotmail_retains_each_search_and_excludes_delivery_commands(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        values={'AREPO_PILOT':'1','AREPO_EMAIL_ENABLED':'true','AREPO_EMAIL_TO':'arepo@example.test',
                'AREPO_EMAIL_FROM':'store@example.test','AREPO_SMTP_HOST':'smtp.example.test',
                'AREPO_SMTP_USER':'store@example.test','AREPO_SMTP_PASSWORD':'private-test-password'}
        transport=MagicMock()
        with patch.dict(os.environ,values,clear=True), patch('arepo_email_trigger.smtplib.SMTP',return_value=transport), \
                patch('arepo_email_trigger.instructions',return_value='Plan local'), \
                patch('arepo_evidence.reader',SimpleNamespace(incremental=True)):
            for kind in ('quotes','recovery'):
                self.assertTrue(send_trigger(dict(id='test-'+kind,**{kind:[
                    dict(request='libro-1',status='candidate'),dict(request='libro-2',status='partial')]})))
                body=transport.send_message.call_args.args[0].get_content()
                for word in ('libro-1','libro-2','No abras Meta','local_quote','Plan local'):
                    self.assertIn(word,body)
                for word in ('/public-reply','/delivery-start','https://business.facebook.com'):
                    self.assertNotIn(word,body)

    def test_sends_context_without_credentials_in_message(self):
        values = {'AREPO_EMAIL_ENABLED':'true','AREPO_EMAIL_TO':'arepo@example.test',
                  'AREPO_EMAIL_FROM':'store@example.test','AREPO_SMTP_HOST':'smtp.example.test',
                  'AREPO_SMTP_USER':'store@example.test','AREPO_SMTP_PASSWORD':'private-test-password'}
        smtp = Mock()
        smtp.__enter__ = Mock(return_value=smtp)
        smtp.__exit__ = Mock(return_value=False)
        event = {'id':'page:thread:message','thread_id':'thread','name':'Cliente de prueba',
                 'url':'https://business.facebook.com/latest/inbox/all/?selected_item_id=thread',
                 'messages':[{'role':'user','content':'Busco la segunda edición'}]}
        with patch.dict(os.environ,values,clear=True), patch('arepo_email_trigger.smtplib.SMTP',return_value=smtp):
            self.assertTrue(send_trigger(event))
        message = smtp.send_message.call_args.args[0]
        self.assertIn('Cliente de prueba',message.get_content())
        self.assertIn('Busco la segunda edición',message.get_content())
        self.assertNotIn('private-test-password',str(message))


if __name__ == '__main__':
    unittest.main()
