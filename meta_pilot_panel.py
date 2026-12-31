"""Local schedule/stop surface for an incremental pilot alongside a legacy seller backend.

No start, send, inbox or access to customer data. Only shares the scheduler table.
"""
import sqlite3
from contextlib import closing
import time
from fastapi import Depends, FastAPI, HTTPException, Request
import meta_incremental as queue
import arepo_requests as jobs


def local_control(request: Request):
    if (request.client.host not in ('127.0.0.1','::1','testclient')
            or request.headers.get('origin','') not in ('','http://localhost:5175','http://127.0.0.1:5175',
                                                     'http://localhost:5173','http://127.0.0.1:5173')):
        raise HTTPException(403,'Solo panel vendedor local.')
    if request.method=='POST' and request.headers.get('content-type','').split(';')[0]!='application/json':
        raise HTTPException(415,'Se requiere JSON.')


app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None,dependencies=[Depends(local_control)])
path='/facebook/meta/incremental'


def response(db):
    return dict(queue.view(db),pilot_only=True)


@app.get(path)
def status():
    with jobs.transaction(read=True) as db:
        return response(db)


@app.post(path+'/settings')
def save(body:queue.Schedule):
    with jobs.transaction() as db:
        queue.save_schedule(db,body)
        return response(db)


@app.post(path+'/{action}')
def stop(action:str):
    if action not in ('pause','stop'):
        raise HTTPException(404,'Operación no disponible en la prueba.')
    with jobs.transaction() as db:
        s=queue.state(db)
        if s.get('pilot_until') and s.get('owner'):
            queue.halt(db,'paused' if action=='pause' else 'stopped','Prueba detenida desde el panel.',s['owner'])
        return response(db)


def prepare():
    with closing(sqlite3.connect(jobs.DB.resolve().as_uri()+'?mode=rw',uri=True)) as db:
        if db.execute('PRAGMA user_version').fetchone()[0]!=12:
            raise RuntimeError('Esquema incompatible.')
    with jobs.transaction() as db:
        queue.setup(db)
        s=queue.state(db)
        if (s.get('pilot_until') and s['owner'] and
            (s['lease']<=time.time() or s['pilot_until']<=time.time())):
            queue.halt(db,'stopped','Prueba concluida.',s['owner'])


if __name__=='__main__':
    import uvicorn
    prepare()
    uvicorn.run(app,host='127.0.0.1',port=8018,access_log=False,log_level='warning',proxy_headers=False)
