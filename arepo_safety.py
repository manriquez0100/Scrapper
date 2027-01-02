"""Carry local operator exclusions and unresolved pilot submits into the shared queue."""
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent


def held(db, request_id, conversation):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='arepo_holds'").fetchone():
        return False
    return bool(db.execute("""SELECT 1 FROM arepo_holds WHERE
        (kind='thread' AND ref=?) OR (kind='request' AND ref=?)""",
        (conversation, request_id)).fetchone())


def reserved(db,key,thread,now):
    if held(db,key,thread):
        return True
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='dot_work'").fetchone():
        return False
    return bool(db.execute("""SELECT 1 FROM dot_work WHERE request=? AND
        (state='review' OR (state='claimed' AND expires>?))""",(key,now)).fetchone())


def legacy_holds(root=ROOT):
    """Never ingest messages, names or credentials into this table."""
    rows=set()
    path=root.parent.parent/'AREPO-manual-29122026'/'holds.json'
    if path.exists():
        for key, value in json.loads(path.read_text(encoding='utf-8-sig')).items():
            if value['active']:
                rows.add(('request',key,'manual'))
    for folder in (root/'reports').glob('*'):
        if not folder.is_dir() or not (folder/'targets.json').exists():
            continue
        for file in folder.glob('[0-9][0-9]*.json'):
            if not file.stem.isdigit():
                continue
            item=json.loads(file.read_text(encoding='utf-8-sig'))
            if item.get('state')=='unconfirmed' and re.fullmatch(r'[0-9]+',str(item.get('thread',''))):
                rows.add(('thread',str(item['thread']),'unconfirmed'))
    return rows


def import_holds(db,rows):
    db.execute("""CREATE TABLE IF NOT EXISTS arepo_holds(
        kind TEXT,ref TEXT,reason TEXT,PRIMARY KEY(kind,ref))""")
    db.executemany('INSERT OR IGNORE INTO arepo_holds VALUES(?,?,?)',sorted(rows))
    # A manual request exclusion applies to its conversation too: a second
    # title or a follow-up must never accidentally contact that recipient.
    db.execute("""INSERT OR IGNORE INTO arepo_holds
        SELECT 'thread',r.conversation,'manual' FROM customer_requests r
        JOIN arepo_holds h ON h.ref=r.id AND h.kind='request'
        WHERE r.origin='messenger' AND r.conversation!=''""")
