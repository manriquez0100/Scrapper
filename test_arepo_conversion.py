import json
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import arepo_requests as jobs
import arepo_conversion as metrics


class ConversionTests(TestCase):
    def test_dashboard_read_only_and_no_double_count(self):
        now=datetime.now(metrics.TZ)
        t=now.timestamp()
        with tempfile.TemporaryDirectory() as temp,patch.object(jobs,'DB',Path(temp)/'test.db'):
            def insert(db,key,state,origin='messenger',data=None,proof=None,error='',offset=0,invalid=False):
                received=t-7200-offset
                db.execute('INSERT INTO customer_requests(id,origin,state,received,started,found,published,responded,result,proof,error,customer,conversation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (key,origin,state,received,received+60,received+180,received+240,received+300 if state=='sent' else None,
                     json.dumps(data) if data else None,proof,error,'PRIVATE PERSON','PRIVATE THREAD'))
                if invalid:
                    db.execute('UPDATE customer_requests SET found=started-3 WHERE id=?',(key,))
            with jobs.transaction() as db:
                insert(db,'sent','sent',data=dict(price=500,cost='300',shipping='50'),proof='mid.a')
                insert(db,'linked','sent',data=dict(price=350),invalid=True)
                db.execute("INSERT INTO delivery_links VALUES('linked','reply.1','123','facebook','evidence')")
                insert(db,'unknown-price','sent',proof='mid.b')
                insert(db,'no-proof','sent',data=dict(price=100))
                insert(db,'review','review',error='Cliente rechazó expresamente la cotización por su precio')
                insert(db,'error','searching',error='Timeout')
                insert(db,'merged','merged')
                insert(db,'superseded','superseded')
                insert(db,'deep','closed',origin='deep')
                insert(db,'old-received','sent',data=dict(price=200,cost=100,shipping=0),proof='mid.c',offset=45*86400)
                db.execute("UPDATE customer_requests SET responded=? WHERE id='old-received'",(t-60,))
            with jobs.transaction(read=True) as db:
                report=metrics.conversion(db,30,now)
            self.assertEqual(report['intake']['customer_requests'],6)
            self.assertEqual(report['intake']['confirmed_quotes_in_cohort'],3)
            self.assertEqual(report['intake']['quoted_pct'],50.0)
            self.assertEqual(report['quotes']['confirmed'],4)
            self.assertEqual(report['quotes']['quoted_cents'],105000)
            self.assertEqual(report['quotes']['expected_margin_cents'],25000)
            self.assertEqual(report['quotes']['unknown_price'],1)
            self.assertEqual(report['quotes']['unknown_supplier_cost'],2)
            self.assertEqual(report['elapsed_seconds']['started_found']['n'],3)
            self.assertEqual(report['elapsed_seconds']['started_found']['median_seconds'],120)
            self.assertEqual(report['recorded_endings'],{'precio_rechazado':1,'sin_coincidencia_confirmada':1})
            self.assertEqual(report['open_blockers'],{'bloqueo_tecnico':1})
            # Exercise precisely the seller panel route with local access checks.
            app=FastAPI();app.include_router(jobs.router)
            with jobs.transaction(read=True) as db:
                snapshot=[tuple(r) for r in db.execute('SELECT * FROM customer_requests ORDER BY id')]
            with TestClient(app) as client:
                r=client.get('/arepo/requests/metrics/conversion?days=30')
                self.assertEqual(r.status_code,200)
                self.assertEqual(r.json()['quotes'],report['quotes'])
                self.assertNotIn('PRIVATE',r.text)
                self.assertEqual(client.get('/arepo/requests/metrics/conversion?days=365').status_code,422)
                self.assertEqual(client.get('/arepo/requests/metrics/conversion',headers={'origin':'https://other.example'}).status_code,403)
            with jobs.transaction(read=True) as db:
                self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM customer_requests ORDER BY id')],snapshot)

    def test_period_and_invalid_amounts(self):
        self.assertIsNone(metrics.money_cents(float('nan')))
        self.assertIsNone(metrics.money_cents(True))
        self.assertIsNone(metrics.money_cents('1.001'))
        self.assertEqual(metrics.money_cents('0.00'),0)
        with tempfile.TemporaryDirectory() as temp,patch.object(jobs,'DB',Path(temp)/'test.db'):
            with jobs.transaction() as db: pass
            with jobs.transaction(read=True) as db:
                report=metrics.conversion(db,7,datetime(2026,12,28,23,45,tzinfo=metrics.TZ))
            self.assertEqual(report['period']['from_date'],'2026-12-22')
            self.assertEqual(report['period']['to_date'],'2026-12-28')
            self.assertIsNone(report['quotes']['expected_margin_cents'])
            self.assertIsNone(report['intake']['quoted_pct'])
