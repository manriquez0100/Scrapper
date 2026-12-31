"""A single local read-only shift. Never clear a block or retry a start."""
from datetime import datetime
import argparse
import json
import threading
import time
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def api(path, method='GET', body=None):
    url='http://127.0.0.1:8000/facebook/meta/'+path
    data=None if body is None else json.dumps(body).encode('utf-8')
    request=Request(url,data=data,method=method,headers={'Content-Type':'application/json'})
    with build_opener(ProxyHandler({}),NoRedirect()).open(request,timeout=12) as response:
        return json.load(response)


def log(message):
    print(datetime.now().isoformat(timespec='seconds'),message,flush=True)


def close_shift():
    # Only the local stop is retried. Never open or sync a conversation here.
    for attempt in range(24):
        try:
            result=api('stop','POST')
            if result.get('enabled') is False:
                log('Lector desactivado.')
                return
        except Exception as exc:
            log('No se confirmó la detención local. '+type(exc).__name__)
        time.sleep(min(30,2+attempt*2))
    raise RuntimeError('No se pudo confirmar el apagado en el backend local.')


def run(deadline):
    remaining=deadline-time.time()
    if not 60<remaining<=24*3600:
        raise ValueError('La hora de apagado debe estar entre un minuto y un día en el futuro.')
    state=api('status')
    if state.get('restriction_active') is not False or state.get('enabled') is not False or state.get('status')!='stopped':
        raise RuntimeError('Se requiere acceso permitido y el lector detenido.')
    if state.get('auto_send_enabled') or state.get('assistant_enabled'):
        state=api('automation','PUT',dict(auto_send_enabled=False,assistant_enabled=False))
    if state.get('auto_send_enabled') is not False or state.get('assistant_enabled') is not False or state.get('restriction_active') is not False:
        raise RuntimeError('No se pudo verificar el modo de solo lectura.')
    if time.time()>=deadline-30:
        raise RuntimeError('Tiempo insuficiente antes del apagado.')
    done=threading.Event()
    stop_now=threading.Event()
    def watchdog():
        while not stop_now.is_set():
            left=deadline-time.time()
            if left<=0:
                break
            stop_now.wait(min(left,5))
        try:
            close_shift()
        finally:
            done.set()
    timer=threading.Thread(target=watchdog,name='meta-local-cutoff',daemon=False)
    timer.start()
    log('Apagado programado para '+datetime.fromtimestamp(deadline).isoformat(timespec='seconds'))
    try:
        response=api('resume','POST')
        if response.get('enabled') is not True or response.get('restriction_active') or response.get('auto_send_enabled'):
            raise RuntimeError('Inicio no confirmado.')
        log('Lectura activada. Envíos automáticos desactivados.')
        while not done.wait(60):
            if time.time()>=deadline:
                break
            try:
                current=api('status')
            except Exception:
                continue
            if (current.get('restriction_active') or current.get('enabled') is False
                    or current.get('auto_send_enabled') or current.get('assistant_enabled')
                    or current.get('status') in ('stopped','error','restricted','waiting_login')):
                log('Parada anticipada por cambio de estado o acceso. Sin reintentos.')
                break
    finally:
        stop_now.set()
        timer.join()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--until',type=datetime.fromisoformat,required=True)
    args=parser.parse_args()
    if args.until.tzinfo is None:
        parser.error('Incluye la zona horaria en --until.')
    run(args.until.timestamp())
