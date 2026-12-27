import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
from fastapi import FastAPI
from fastapi.testclient import TestClient
import arepo_requests as arepo
import local_search_queue as local


class Queue(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = patch.object(arepo,'DB',Path(tmp.name)/'pilot.db')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.key = str(uuid4())
        self.row = dict(requestId=self.key,status='pendiente',createdAt='2026-12-25T08:00:00Z',
                        query='El principito',progress=0)
        self.initial = local.prepare('live')
        self.page = {'rows':[self.row],'cursor':9}
        local.receive(self.initial,self.page)
        app = FastAPI()
        app.include_router(local.LocalSearchQueue().router())
        self.c = TestClient(app)
        self.path = '/scrapers/search-queue'

    def test_replay_restart_and_result(self):
        local.receive(self.initial,self.page)
        self.assertEqual(len(arepo.board()),1)
        self.assertEqual(arepo.deep_notice()['id'],self.key)
        self.assertIsNone(arepo.deep_notice())
        arepo.claim(self.key)
        batch = local.prepare('live')
        self.assertEqual(batch['after'],9)
        self.assertEqual(batch['updates'][0]['patch']['status'],'en_proceso')
        with arepo.transaction() as db:
            db.execute("UPDATE customer_requests SET state='published',book_id='book1',public_url='https://example.org/libro/book1/'")
        final = local.prepare('live')
        self.assertEqual(final['updates'][0]['patch']['resultIds'],['book1'])
        local.receive(batch,{'rows':[],'cursor':10})
        self.assertEqual(local.prepare('live')['updates'],final['updates'])
        local.receive(final,{'rows':[],'cursor':11})
        self.assertEqual(local.prepare('live')['updates'],[])

    def test_cancel_retained_offline(self):
        self.assertEqual(self.c.post(self.path+'/'+self.key+'/cancel').status_code,200)
        self.assertIsNone(arepo.deep_notice())
        self.assertEqual(local.prepare('live')['updates'][0]['patch']['status'],'cancelado')
        self.assertTrue(self.c.get(self.path).json()['requests'][0]['localOnly'])

    def test_no_results_requires_confirmation(self):
        arepo.claim(self.key)
        arepo.no_results(self.key,{'confirmed':False})
        self.assertEqual(local.prepare('live')['updates'][0]['patch']['status'],'revision')

    def test_old_results_do_not_relaunch(self):
        local.receive(self.initial,{'cursor':10,'rows':[{**self.row,'status':'terminado','requestId':str(uuid4())}]})
        self.assertEqual(len(arepo.board()),1)
        self.assertEqual(len(self.c.get(self.path).json()['requests']),2)
        with self.assertRaises(RuntimeError):
            local.prepare('test')


    def test_import_preserves_old_private_link(self):
        from migrate_search_mailbox import convert
        from hashlib import sha256
        from urllib.parse import urlparse, parse_qs
        record = convert('solicitudes_busqueda','owner',dict(self.row),'secret','https://example.test')
        token = parse_qs(urlparse(record['data']['trackingUrl']).fragment)['token'][0]
        self.assertEqual(record['data']['statusTokenHash'],sha256(token.encode()).hexdigest())
        existing = convert('search_queue',self.key,record['data'].copy(),'rotated','https://example.test')
        self.assertEqual(existing['data']['trackingUrl'],record['data']['trackingUrl'])

    def test_remote_cancel_stops_new_notifications(self):
        local.receive(self.initial,{'cursor':12,'rows':[{**self.row,'status':'cancelado'}]})
        self.assertIsNone(arepo.deep_notice())
        self.assertEqual(arepo.detail(self.key)['state'],'cancelled')
