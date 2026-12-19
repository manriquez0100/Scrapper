"""Prepare isolated search settings. Dry run unless --apply."""
import argparse
import json
from pathlib import Path

def configure(mode='test', apply=False):
    namespace = '' if mode == 'live' else 'test_'
    collection = namespace + 'search_queue'
    settings = namespace + 'storefront_metrics/public'
    seed = json.loads(Path(__file__).with_name('storefront-metrics.seed.example.json').read_text(encoding='utf-8'))
    print(f'Modo: {mode}; configuración: {settings}; cola LIFO: {collection}.')
    if not apply:
        print('Sin cambios en Firebase. Usa --apply después de revisar el modo elegido.')
        return
    from firebase_uploader import FirebaseUploader
    writer = FirebaseUploader()
    if not writer.enabled: raise RuntimeError('Firestore no está disponible.')
    ref = writer.db.document(settings)
    if not ref.get(timeout=20).exists: ref.create(seed)
    print('La cola procesa primero las solicitudes más recientes (LIFO). La posición pública usa un índice compuesto de status y createdAt.')
    print('Configuración preparada. No se modificaron reglas, credenciales ni documentos de pedidos.')

if __name__ == '__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--mode',choices=['test','live'],default='test');parser.add_argument('--apply',action='store_true')
    args=parser.parse_args();configure(args.mode,args.apply)
