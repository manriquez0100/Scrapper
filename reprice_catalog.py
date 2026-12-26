"""Apply confirmed marketing prices once; --apply writes, default is read-only."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from catalog_cache import get_catalog_cache
from catalog_pricing import RULE_VERSION, pricing_fields


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args=parser.parse_args()
    from firestore_catalog import catalog_writer
    from firebase_admin import firestore
    from public_catalog_index import publish_public_index
    cache=get_catalog_cache()
    cache.sync_changes(catalog_writer.db, 'books')
    with cache.connect() as local:
        rows=local.execute('SELECT id,document FROM books').fetchall()
    candidates=[]
    for identifier, serialized in rows:
        book=json.loads(serialized)
        if book.get('pricingRuleVersion') == RULE_VERSION: continue
        patch=pricing_fields(book)
        if not patch or float(book.get('price') or book.get('precio') or 0)==patch['price']: continue
        candidates.append((identifier,book,patch))
    print(json.dumps({'books':len(rows),'pending':len(candidates),'priceChanges':sum(float(book.get('price') or book.get('precio') or 0)!=patch['price'] for _,book,patch in candidates),'apply':args.apply}))
    if not args.apply: return
    folder=Path(__file__).resolve().parent/'data'/'pricing-audit'
    folder.mkdir(parents=True,exist_ok=True)
    audit=folder/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')+'.jsonl')
    written=0
    from google.api_core.exceptions import FailedPrecondition, Aborted
    with audit.open('a',encoding='utf-8') as log:
        for start in range(0,len(candidates),100):
            refs=[catalog_writer.db.collection('books').document(identifier) for identifier,_,_ in candidates[start:start+100]]
            for attempt in range(4):
                snapshots=list(catalog_writer.db.get_all(refs))
                batch=catalog_writer.db.batch();saved=[]
                for snap in snapshots:
                    if not snap.exists:continue
                    before=snap.to_dict()
                    if before.get('pricingRuleVersion')==RULE_VERSION:continue
                    patch=pricing_fields(before)
                    if not patch or float(before.get('price') or before.get('precio') or 0)==patch['price']:continue
                    patch['updatedAt']=datetime.now(timezone.utc)
                    log.write(json.dumps({'id':snap.id,'price':before.get('price'),'priceText':before.get('priceText'),'updatedAt':before.get('updatedAt'),'nextPrice':patch['price']},default=str)+'\n')
                    batch.update(snap.reference,patch,option=catalog_writer.db.write_option(last_update_time=snap.update_time))
                    saved.append((snap.id,{**before,**patch}))
                log.flush()
                try:
                    if saved:batch.commit()
                    break
                except (FailedPrecondition,Aborted):
                    if attempt==3:raise
            with cache.connect() as local:
                for identifier,document in saved:cache._record(local,identifier,document)
                local.commit()
            written+=len(saved)
            print(json.dumps({'processed':written,'pending':len(candidates)}),flush=True)
    index_writes=publish_public_index(catalog_writer.db,cache,force=True)
    print(json.dumps({'processed':written,'indexWrites':index_writes,'rule':RULE_VERSION}))


if __name__=='__main__': main()
