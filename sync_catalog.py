"""Resume the one-time catalog import without running a scraper or writing Firebase."""
import os
import argparse
from catalog_cache import get_catalog_cache
from firestore_catalog import catalog_writer

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--refresh', action='store_true', help='Reconciliar también cambios hechos directamente en Firebase (una lectura completa).')
    args = parser.parse_args()
    if not catalog_writer.enabled:
        raise SystemExit('Configura Firebase en el backend antes de importar el catálogo.')
    cache = get_catalog_cache()
    cache.bootstrap(catalog_writer.db, os.getenv('FIREBASE_CATALOG_COLLECTION', 'books'), refresh=args.refresh)
    print(f"Catálogo local listo: {cache.page()['catalogTotal']} títulos. Sin escrituras en Firebase.")
