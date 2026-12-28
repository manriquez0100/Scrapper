import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import meta_intake as m


class IntakeTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db=patch.object(m.jobs,'DB',Path(tmp.name)/'inbox.db')
        db.start()
        self.addCleanup(db.stop)
        self.state=dict(page_id=m.PAGE_ID,thread_id='12',status='history',needs_reply=True,
                        messages=[dict(role='user',content='Busco cuentos de Cortázar',id='mid.1')])
        self.data={'clients':{'customer':dict(name='Lector',meta=self.state)}}

    def recover(self):
        m.recover(self.data,{},lambda *args:False)
        with m.jobs.transaction(read=True) as db:
            return list(db.execute('SELECT * FROM meta_intake'))

    def test_attachment_is_review_only(self):
        self.state['messages'][-1].update(role='attachment',content='Foto')
        self.assertEqual(self.recover()[0]['status'],'review')
        self.assertEqual(len(self.recover()),1)

    def test_comment_without_text_and_reactivation(self):
        self.data['clients'].clear()
        with m.jobs.transaction() as db:
            db.execute("INSERT INTO ad_comments VALUES('16','','Persona','Persona · 3 h Me gusta Responder See Chat Ocultar',0,0)")
        item=self.recover()[0]
        self.assertEqual(item['status'],'review')
        jobs=m.jobs
        jobs.resume_intake(item['request'])
        self.assertEqual(self.recover()[0]['status'],'pending')
        with self.assertRaises(jobs.HTTPException):
            jobs.resume_intake(item['request'])

    def test_history_idempotent(self):
        self.assertEqual(self.recover()[0]['status'],'pending')
        self.assertEqual(len(self.recover()),1)
        with patch.object(m,'configured',return_value=True),patch.object(m,'send_trigger',return_value=True) as send:
            m.deliver()
            m.deliver()
            send.assert_called_once()
        self.assertEqual(self.recover()[0]['status'],'accepted')

    def test_ambiguous_mail_is_not_retried(self):
        self.recover()
        with patch.object(m,'configured',return_value=True),patch.object(m,'send_trigger',side_effect=m.DeliveryUncertain) as send:
            m.deliver()
            m.deliver()
            send.assert_called_once()
        self.assertEqual(self.recover()[0]['status'],'uncertain')

    def test_no_outbound_or_closed(self):
        self.state['status']='closed'
        self.assertEqual(self.recover(),[])
        self.state.update(status='history')
        self.state['messages'][-1]['role']='assistant'
        self.assertEqual(self.recover(),[])

    def test_comment_excludes_answered_and_repeated(self):
        self.data['clients'].clear()
        with m.jobs.transaction() as db:
            for cid in ('13','14'):
                db.execute("INSERT INTO ad_comments VALUES(?,'','Persona','Persona · 3 h Busco Pedro Páramo Responder',0,0)",(cid,))
            db.execute("INSERT INTO ad_comments VALUES('15','13','Página','Respuesta',1,0)")
        self.assertEqual(self.recover()[0]['channel'],'facebook')
        self.assertEqual(len(self.recover()),1)
