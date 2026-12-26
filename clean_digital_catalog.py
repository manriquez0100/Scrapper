"""Remove confirmed digital catalog offers. Dry run by default; --apply writes.

Every changed document is backed up locally before a conditional Firestore write.
Orders, customer data, and sales records are never queried or modified.
"""
import argparse
import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from catalog_formats import digital_reason


def cleanup_plan(book):
    history = book.get('priceHistory') or []
    keep = []
    for offer in history:
        evidence = {'title': book.get('title') or book.get('titulo'), **offer}
        if offer.get('url') == book.get('url') and not offer.get('format'):
            evidence['format'] = book.get('format')
        if not digital_reason(evidence):
            keep.append(offer)
    reason = digital_reason(book)
    if reason:
        alternatives = [offer for offer in keep if offer.get('url') and offer.get('source')
                        and isinstance(offer.get('price'), (float, int)) and offer['price'] > 0]
        if not alternatives:
            return 'delete', None, reason
        # Preserve a printed offer of the same title instead of deleting the title.
        chosen = alternatives[-1]
        replacement = {**book, **chosen, 'format': chosen.get('format') or 'No disponible',
                       'priceHistory': keep}
        if digital_reason(replacement):
            return 'delete', None, reason
        return 'replace', replacement, reason
    if len(keep) != len(history):
        return 'prune', {**book, 'priceHistory': keep}, 'digital secondary offers'
    return '', None, ''


def remove_local(cache, identifiers):
    with cache.connect() as local:
        local.executemany('DELETE FROM books WHERE id=?', [(i,) for i in identifiers])
        local.executemany('DELETE FROM scan_seen WHERE id=?', [(i,) for i in identifiers])
        local.commit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    from firestore_catalog import catalog_writer
    from catalog_cache import get_catalog_cache, sync_lock
    from public_catalog_index import publish_public_index
    from google.api_core.exceptions import FailedPrecondition, Aborted
    client = catalog_writer.db
    if not client:
        raise RuntimeError('Firebase no está disponible.')
    collection = client.collection(os.getenv('FIREBASE_CATALOG_COLLECTION', 'books'))
    cache = get_catalog_cache()
    # A fresh authoritative scan also covers manual additions absent from SQLite.
    snapshots = list(collection.stream(retry=None, timeout=120))
    candidates = [(snap.id, *cleanup_plan(snap.to_dict())) for snap in snapshots]
    candidates = [item for item in candidates if item[1]]
    print(json.dumps({'scanned': len(snapshots), 'candidates': len(candidates),
                      'actions': dict(Counter(item[1] for item in candidates)), 'apply': args.apply}), flush=True)
    if not args.apply:
        return
    folder = Path(__file__).resolve().parent / 'data' / 'digital-catalog-backup'
    folder.mkdir(parents=True, exist_ok=True)
    audit = folder / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f') + '.jsonl')
    counts = Counter()
    with audit.open('x', encoding='utf-8') as log, sync_lock(str(cache.path)):
        for start in range(0, len(candidates), 100):
            refs = [collection.document(item[0]) for item in candidates[start:start + 100]]
            for attempt in range(4):
                fresh = list(client.get_all(refs))
                batch = client.batch()
                saved = []
                for snap in fresh:
                    if not snap.exists:
                        saved.append((snap.id, 'missing', None))
                        continue
                    before = snap.to_dict()
                    action, replacement, reason = cleanup_plan(before)
                    if not action:
                        # The seller may have corrected this record after the scan.
                        saved.append((snap.id, 'retained', before))
                        continue
                    log.write(json.dumps({'id': snap.id, 'action': action, 'reason': reason,
                                          'updateTime': snap.update_time, 'document': before},
                                         ensure_ascii=False, default=str) + '\n')
                    option = client.write_option(last_update_time=snap.update_time)
                    if action == 'delete':
                        batch.delete(snap.reference, option=option)
                    else:
                        replacement['updatedAt'] = datetime.now(timezone.utc)
                        batch.update(snap.reference, replacement, option=option)
                    saved.append((snap.id, action, replacement))
                log.flush()
                os.fsync(log.fileno())
                try:
                    if any(action not in ('missing', 'retained') for _, action, _ in saved):
                        batch.commit()
                    break
                except (FailedPrecondition, Aborted):
                    if attempt == 3:
                        raise
            remove_local(cache, [i for i, action, _ in saved if action in ('delete', 'missing')])
            with cache.connect() as local:
                for identifier, action, replacement in saved:
                    if replacement:
                        cache._record(local, identifier, replacement)
                    counts[action] += 1
                local.commit()
            print(json.dumps({'processed': sum(counts.values()), 'actions': dict(counts)}), flush=True)
        # Refresh the mirror from this same scan without another full Firestore read.
        changed_ids = {item[0] for item in candidates}
        with cache.connect() as local:
            for snap in snapshots:
                if snap.id not in changed_ids:
                    cache._record(local, snap.id, snap.to_dict())
            local.commit()
    writes = publish_public_index(client, cache, force=True)
    print(json.dumps({'completed': True, 'actions': dict(counts), 'indexWrites': writes,
                      'backup': str(audit)}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
