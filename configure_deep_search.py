"""Configure the existing Firebase project. Never prints credentials or tokens."""
import argparse
import json
from pathlib import Path
import firebase_admin
from firebase_uploader import FirebaseUploader
from google.auth.transport.requests import AuthorizedSession


def configure(apply=False):
    writer = FirebaseUploader()
    if not writer.enabled: raise RuntimeError('Firestore no disponible')
    project = writer.db.project
    session = AuthorizedSession(firebase_admin.get_app().credential.get_credential())
    root = Path(__file__).resolve().parent
    store = root.parent / 'store'
    def call(method, url, **kwargs):
        response = session.request(method, url, timeout=30, **kwargs)
        if not response.ok:
            raise RuntimeError(f'Firebase devolvió {response.status_code}: {response.json().get("error", {}).get("message", "Error de configuración")}')
        return response.json()
    api = f'https://firebaserules.googleapis.com/v1/projects/{project}'
    release = call('GET', api + '/releases/cloud.firestore')
    existing = call('GET', 'https://firebaserules.googleapis.com/v1/' + release['rulesetName'])
    backup = root / 'logs' / 'deep_search_rules_backup.json'
    if not backup.exists():
        backup.parent.mkdir(exist_ok=True)
        backup.write_text(json.dumps({'release': release, 'ruleset': existing}), encoding='utf-8')
    content = (store / 'firestore.rules').read_text(encoding='utf-8')
    response = session.post(api + ':test', json={'source': {'files': [{'name': 'firestore.rules', 'content': content}]}}, timeout=30)
    # Some service accounts can deploy but cannot invoke the separate test API.
    # Ruleset creation below also validates syntax before the release is changed.
    if response.status_code == 403:
        result = {}
        print('La cuenta no tiene permiso para el simulador; la publicación validará la sintaxis.')
    else:
        response.raise_for_status()
        result = response.json()
    errors = [issue for issue in result.get('issues', []) if issue.get('severity') == 'ERROR']
    if errors: raise RuntimeError(str(errors))
    print('Reglas preparadas; copia anterior guardada localmente.')
    apps = call('GET', f'https://firebase.googleapis.com/v1beta1/projects/{project}/webApps')['apps']
    config = call('GET', 'https://firebase.googleapis.com/v1beta1/' + apps[0]['name'] + '/config')
    public_config = {'projectId': project, 'apiKey': config['apiKey']}
    if apply:
        auth_url = f'https://identitytoolkit.googleapis.com/admin/v2/projects/{project}/config'
        call('PATCH', auth_url + '?updateMask=signIn.anonymous.enabled', json={'name': f'projects/{project}/config', 'signIn': {'anonymous': {'enabled': True}}})
        created = call('POST', api + '/rulesets', json={'source': {'files': [{'name': 'firestore.rules', 'content': content}]}})
        call('PATCH', api + '/releases/cloud.firestore', json={'release': {'name': release['name'], 'rulesetName': created['name']}, 'updateMask': 'rulesetName'})
        (store / 'public').mkdir(exist_ok=True)
        (store / 'public' / 'firebase-config.json').write_text(json.dumps(public_config, indent=2), encoding='utf-8')
        print('Autenticación anónima habilitada, reglas publicadas y configuración web pública preparada.')
    return public_config


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    configure(parser.parse_args().apply)
