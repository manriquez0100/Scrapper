"""Publish only the Mercado Pago branch's restrictive Firestore rules."""
import argparse
from pathlib import Path
import firebase_admin
from firebase_uploader import FirebaseUploader
from google.auth.transport.requests import AuthorizedSession

def configure(apply=False):
    writer=FirebaseUploader()
    if not writer.enabled: raise RuntimeError('Firestore no está disponible.')
    session=AuthorizedSession(firebase_admin.get_app().credential.get_credential())
    api=f'https://firebaserules.googleapis.com/v1/projects/{writer.db.project}'
    def call(method,path,**kwargs):
        r=session.request(method,api+path,timeout=30,**kwargs)
        if not r.ok: raise RuntimeError(f'No se pudo configurar Firestore: HTTP {r.status_code}')
        return r.json()
    release=call('GET','/releases/cloud.firestore')
    rules=(Path(__file__).resolve().parent.parent/'store'/'firestore.rules').read_text(encoding='utf-8')
    result=call('POST','/rulesets',json={'source':{'files':[{'name':'firestore.rules','content':rules}]}})
    if apply:
        call('PATCH','/releases/cloud.firestore',json={'release':{'name':release['name'],'rulesetName':result['name']},'updateMask':'rulesetName'})
        print('Reglas de pedidos publicadas: lectura privada por comprador, escritura solo del backend.')
    else: print('Reglas compiladas correctamente. Usa --apply para publicarlas.')

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--apply',action='store_true');configure(p.parse_args().apply)
