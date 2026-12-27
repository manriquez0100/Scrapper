"""One-time, read-only Firestore export to the authenticated Cloudflare mailbox."""
import argparse
import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from urllib.parse import urlencode

import httpx
from dotenv import load_dotenv
from arepo_requests import transaction
from local_search_queue import remote

COLLECTIONS = ('search_queue_keys','search_queue_limits','search_queue_notices',
               'search_push_outbox','search_queue')


def convert(kind, key, row, secret, store):
    if kind=='solicitudes_busqueda':
        owner = key
        key = row['requestId']
        kind = 'search_queue'
        signature = hmac.new(secret.encode(),f'search-status:{key}:{owner}'.encode(),hashlib.sha256).hexdigest()
        row.update(ownerId=owner,trackingUrl=store.rstrip('/')+'/mi-busqueda/#'+urlencode(dict(id=key,token=signature)),
                   statusTokenHash=hashlib.sha256(signature.encode()).hexdigest())
    if kind=='search_queue':
        if row.get('cancelRequested'):
            row.update(status='cancelado',message='Búsqueda cancelada.')
        for field in ('jobs','workerId','leaseUntil','sharedFrom'):
            row.pop(field,None)
        row.setdefault('resultIds',[])
        row.setdefault('progress',0)
        row.setdefault('updatedAt',row.get('createdAt'))
    return dict(kind=kind,id=key,data=row)


def migrate(mode, store):
    from google.cloud.firestore_v1.field_path import FieldPath
    from firebase_uploader import FirebaseUploader
    url, headers = remote()
    token = headers['Authorization'].split(' ',1)[1]
    client = FirebaseUploader().db
    prefix = 'test_' if mode=='test' else ''
    with httpx.Client(headers=headers,timeout=35) as http:
        # Fail before reading any documents if the binding, mode or credentials are wrong.
        def upload(rows):
            response=http.post(url+'import',json=dict(mode=mode,records=rows))
            response.raise_for_status()
            if not response.json().get('ok'):
                raise RuntimeError('Importación sin confirmar')
        upload([])
        for kind in COLLECTIONS + (('solicitudes_busqueda',) if mode=='live' else ()):
            name = prefix+kind
            collection = client.collection(name)
            with transaction() as db:
                db.execute('CREATE TABLE IF NOT EXISTS backfill(source TEXT PRIMARY KEY, last_id TEXT)')
                bookmark = db.execute('SELECT last_id FROM backfill WHERE source=?',(name,)).fetchone()
            key = bookmark[0] if bookmark else None
            while True:
                query = collection.order_by(FieldPath.document_id()).limit(30)
                if key:
                    query = query.start_after({'__name__':collection.document(key)})
                docs = list(query.stream(timeout=30))
                if not docs:
                    break
                records = [convert(kind,d.id,d.to_dict(),token,store) for d in docs]
                def encode(value):
                    if isinstance(value,datetime):
                        return value.astimezone(timezone.utc).isoformat()
                    raise TypeError(type(value).__name__)
                rows = json.loads(json.dumps(records,default=encode))
                for i in range(0,len(rows),5):
                    upload(rows[i:i+5])
                key = docs[-1].id
                with transaction() as db:
                    db.execute('INSERT OR REPLACE INTO backfill VALUES(?,?)',(name,key))
                print(name,len(rows),'registros procesados')
                if len(docs)<30:
                    break


if __name__=='__main__':
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode',choices=('live','test'),required=True)
    parser.add_argument('--apply',action='store_true')
    options = parser.parse_args()
    if options.apply:
        migrate(options.mode,os.getenv('STORE_URL','https://los-libros-de-la-buena-memoria-edks.onrender.com'))
    else:
        print('Sin lecturas ni escrituras. Usa --apply solo durante el cambio al buzón SQLite.')
