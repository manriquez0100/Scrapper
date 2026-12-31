"""Read-only Meta checks. All delivery evidence stays in the local request database."""
import asyncio
import logging
from arepo_public import plain, includes, reject, check_dialog
import json
import re
import sqlite3
import time
from urllib.parse import urlparse, parse_qs
from bs4 import BeautifulSoup
from fastapi import APIRouter, Depends, HTTPException
import arepo_requests as jobs
from scrappers.meta_inbox import DEFAULT_URL, PAGE_ID, wait_for_conversation

reader = ingest = None
router = APIRouter(prefix='/arepo/requests', dependencies=[Depends(jobs.local)])
INBOX = f'https://business.facebook.com/latest/inbox/facebook?asset_id={PAGE_ID}'
STORE = 'https://los-libros-de-la-buena-memoria-edks.onrender.com/libro/'


def link(db,row,mid,body,parent=''):
    db.execute('INSERT INTO delivery_links VALUES(?,?,?,?,?)',
               (row['id'],mid,parent,'facebook' if parent else 'messenger',body))
    db.execute("UPDATE customer_requests SET state='sent',responded=?,error='' WHERE id=?",
               (time.time(),row['id']))
    db.execute('DELETE FROM reconciliation WHERE request=?',(row['id'],))


def matches(part,book):
    text=jobs.normalized(part)
    title=jobs.normalized(book['title'].split(':')[0])
    amounts=re.findall(r'\$\s*([\d,]+(?:\.\d+)?)',text)
    period=jobs.normalized(jobs.arepo_terms.period(book))
    return (title and title in text and len(amounts)==1
            and float(amounts[0].replace(',',''))==float(book['price']) and period in text)


def bundle(db,chat,index,rows):
    messages=chat['messages']
    item=messages[index]
    body=item['content']
    mid=item['id']
    if not mid.startswith('mid.') or item['role']!='assistant':
        return
    if db.execute('SELECT 1 FROM delivery_links WHERE message=? UNION SELECT 1 FROM customer_requests WHERE proof=?',(mid,mid)).fetchone():
        return
    parts=re.split('('+re.escape(STORE)+r'[a-zA-Z0-9_-]+/)(?=\s|$)',body)
    urls=parts[1::2]
    if len(urls)<2 or len(set(urls))!=len(urls) or body.count('/libro/')!=len(urls):
        return
    ordered=[]
    for part,url in zip(parts[::2],urls):
        hits=[r for r in rows if r['public_url']==url]
        if len(hits)!=1: return
        row=hits[0]
        book=json.loads(row['result'])
        if not matches(part,book): return
        ordered.append((row,len(jobs.image_urls(book.get('image_urls',[])))))
    start=index-sum(count for _,count in ordered)
    if start<0: return
    photos=messages[start:index]
    ids=[p['id'] for p in photos]
    if len(set(ids+[mid]))!=len(ids)+1 or any(not p['id'].startswith('mid.') or not p.get('image_attachment')
            or p['role'] not in ('attachment','assistant') for p in photos): return
    pos=0
    for row,count in ordered:
        event=json.loads(row['details'])['event'].split(':',2)
        if event[:2]!=[PAGE_ID,row['conversation']] or not any(
                m['id']==event[2] and m['role'] in ('user','attachment') for m in messages[:start]): return
        receipts=list(db.execute('SELECT position,message FROM photo_receipts WHERE request=?',(row['id'],)))
        if any(i>=count or ids[pos+i]!=proof for i,proof in receipts): return
        pos+=count
    pos=0
    for row,count in ordered:
        for i in range(count):
            db.execute('INSERT INTO photo_receipts VALUES(?,?,?,?,?) ON CONFLICT(request,position) DO NOTHING',
                       (row['id'],i,row['conversation'],ids[pos+i],time.time()))
        pos+=count
        link(db,row,mid,body)


def reconcile_bundles(profiles):
    from arepo_reconciliation import reconcile_profiles
    reconcile_profiles(profiles)
    with jobs.transaction(read=True) as db:
        threads=[r[0] for r in db.execute("""SELECT conversation FROM customer_requests
            WHERE origin='messenger' AND state IN ('published','notified') GROUP BY conversation HAVING count(*)>1""")]
    for thread in threads:
        profile=profiles['clients'].get(f'meta:{PAGE_ID}:{thread}',{})
        chat=profile.get('meta',{})
        if (chat.get('thread_id')!=thread or chat.get('page_id')!=PAGE_ID or profile.get('automation_closed')
            or chat.get('status') in ('sending','delivery_unknown','paid','closed','unknown','uncertain')
            or profile.get('lifecycle',{}).get('stage') in ('Pago confirmado en el chat','Pago reportado por verificar','Envío reportado')):
            continue
        for index,item in enumerate(chat.get('messages',[])):
            if item.get('content','').count(STORE)<2: continue
            try:
                with jobs.transaction() as db:
                    rows=list(db.execute("""SELECT * FROM customer_requests WHERE origin='messenger'
                       AND conversation=? AND state IN ('published','notified')""",(thread,)))
                    bundle(db,chat,index,rows)
            except (sqlite3.IntegrityError,ValueError,KeyError,TypeError):
                continue


def find_private_chat(driver,name,stop,cid):
    from scrappers.meta_inbox import INBOX_URL, parse_conversation, validate_url
    from selenium.webdriver.support.ui import WebDriverWait
    driver.get(INBOX_URL)
    field=WebDriverWait(driver,15).until(lambda d:next((e for e in d.find_elements(
        'css selector','input[placeholder="Buscar"],input[placeholder="Search"]') if e.is_displayed()),None))
    field.click()
    field.clear()
    field.send_keys(name)
    if stop.wait(5): return
    hits=driver.execute_script("""
        const name=arguments[0];
        return Array.from(document.querySelectorAll('div,span,strong,b'))
          .filter(el=>el.childElementCount===0 && el.textContent.trim()===name &&
            el.offsetHeight && el.closest('li'));
    """,name)
    if len(hits)!=1: return
    hits[0].click()
    if stop.wait(4): return
    # Search results include a filter chip, private conversations and ad posts.
    rows=driver.execute_script("""
        return Array.from(document.querySelectorAll('div')).filter(el=>
            !el.childElementCount && el.offsetHeight && el.textContent.trim()===arguments[0]
            && !el.closest('[role=region],h2,h3,[role=heading]')
            && !el.parentElement.parentElement.parentElement.parentElement.innerText.includes('Asignar esta conversación'));
    """,name)
    if not rows or len(rows)>3: return
    # Open only a matching result. The ad itself is never a Messenger destination.
    rows[0].click()
    def selected(d):
        try:
            if 'thread_type=FB_MESSAGE' not in d.current_url or not validate_url(d.current_url).isdigit():
                return False
            snap=parse_conversation(d.page_source,d.current_url)
            if jobs.normalized(snap['name'])==jobs.normalized(name) and cid in snap.get('comment_ids',[]):
                return snap
        except ValueError: pass
        return False
    return WebDriverWait(driver,14,poll_frequency=1).until(selected)


_checked={}


async def recover_one():
    """One low-priority read per cycle. Missing/ambiguous matches stay in review."""
    if reader is None or not ingest or not reader.thread or not reader.thread.is_alive() or reader.stop_event.is_set():
        return
    from arepo_reconciliation import retry_one
    if await retry_one():
        return
    with jobs.transaction(read=True) as db:
        rows=db.execute("""SELECT r.id,r.customer,c.body FROM customer_requests r
            JOIN ad_comments c ON r.conversation='fb-'||c.id AND c.own=0
            WHERE NOT EXISTS(SELECT 1 FROM public_claims WHERE request=r.id)
            AND (c.body LIKE '%See Chat%' OR NOT EXISTS(SELECT 1 FROM comment_routes WHERE cid=c.id))
            AND r.origin='messenger' AND r.state IN ('notified','published')
            AND r.public_url IS NOT NULL ORDER BY (c.body LIKE '%See Chat%') DESC,r.received DESC""").fetchall()
    now=time.monotonic()
    # Alternate with private recovery. Only one thread per turn on the shared browser.
    if _checked.get('public_lane',0)<=now or not rows:
        _checked['public_lane']=now+110
        with jobs.transaction(read=True) as db:
            target=db.execute("""SELECT r.id FROM delivery_ready r
              JOIN comment_routes c ON r.conversation='fb-'||c.cid
              LEFT JOIN public_tracking t ON t.request=r.id
              WHERE (coalesce(t.checked,0)<? OR (t.reason LIKE '[queue_timeout]%' AND t.checked<strftime('%s','now')-180))
              ORDER BY coalesce(t.checked,0),r.published LIMIT 1""",
              (time.time()-3600,)).fetchone()
        if target:
            try:
                await public_reconcile(target['id'])
            except HTTPException:
                pass  # reason persisted by public_reconcile
            return
    for row in rows:
        name=row['customer']
        if not name or _checked.get(name,0)>now: continue
        _checked[name]=now+3600
        try:
            await refresh(row['id'])
            await jobs.reply(row['id'])
        except HTTPException as exc:
            with jobs.transaction() as db:
                if jobs.get(db,row['id'])['state']!='sent':
                    db.execute("INSERT OR REPLACE INTO reconciliation VALUES(?,?)",(row['id'],exc.detail))
        return


async def refresh(key,receipt=None,messenger_url=''):
    if reader is None: return
    with jobs.transaction(read=True) as db:
        row=jobs.get(db,key)
    thread=row['conversation']
    if row['state']=='sent' or (row['state']=='merged' and row['proof']): return
    if (not thread.isdigit() and not (jobs.is_comment(row) and thread.startswith('fb-'))) or row['origin']!='messenger' or (receipt and receipt.conversation!=thread):
        raise HTTPException(409,'Verifica la conversación')
    public=jobs.is_comment(row) and (thread.startswith('fb-') or thread==json.loads(row['details'])['event'].split(':')[-1])
    if public and getattr(reader,'incremental',False) is True and not messenger_url:
        raise HTTPException(409,'Utiliza la conciliación pública o un enlace privado verificado.')
    def read(driver):
        if public and thread.startswith('fb-'):
            if messenger_url:
                from scrappers.meta_inbox import validate_url
                identity=validate_url(messenger_url)
                if not identity.isdigit() or 'thread_type=FB_MESSAGE' not in messenger_url: raise ValueError()
                driver.get(DEFAULT_URL.replace('100017556138096',identity).replace('/inbox/all/','/inbox/messenger/'))
                result=wait_for_conversation(driver,reader.stop_event,timeout=15)
                if result['thread_id']!=identity: raise ValueError()
                return result
            return find_private_chat(driver,row['customer'],reader.stop_event,thread[3:])
        if public: return scan_comments(driver,reader.recent_window)
        driver.get(DEFAULT_URL.replace('100017556138096',thread))
        snap=wait_for_conversation(driver,reader.stop_event,timeout=15,expected_name=row['customer'] or None)
        if snap['thread_id']!=thread or snap['page_id']!=PAGE_ID: raise ValueError()
        return snap
    try:
        snap=await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(reader.enqueue_read(read))),45)
    except Exception as exc:
        from arepo_reconciliation import queue
        if not isinstance(exc,(ValueError,HTTPException)):
            code='private_read_timeout' if isinstance(exc,TimeoutError) else 'private_reader_error'
            with jobs.transaction() as db:
                if jobs.get(db,key)['state'] in ('published','notified'):
                    queue(db,key,'messenger',code)
            raise HTTPException(409,'Registro pendiente. Actualiza Meta antes de repetir el envío.',
                headers={'X-Arepo-Reason':code}) from exc
        raise HTTPException(409,'Registro pendiente. Actualiza Meta antes de repetir el envío.') from exc
    from arepo_reconciliation import clear
    with jobs.transaction() as db:
        clear(db,key)
    if public:
        if not thread.startswith('fb-'): return
        if not snap or thread[3:] not in snap.get('comment_ids',[]) or not any(m['role']=='user' for m in snap['messages']):
            raise HTTPException(409,'No hay conversación privada única con mensaje entrante verificable.')
        if snap['thread_id'] in reader.excluded_ids:
            raise HTTPException(409,'Conversación excluida del seguimiento.')
        # Only import an actual Messenger thread with the same incoming request.
        with jobs.transaction(read=True) as db:
            comment=db.execute('SELECT * FROM ad_comments WHERE id=? AND own=0',(thread[3:],)).fetchone()
        if (not comment or jobs.normalized(comment['author'])!=jobs.normalized(snap['name'])
                or not any(m['role']=='user' and jobs.normalized(row['title']) in jobs.normalized(m['content'])
                           and jobs.normalized(m['content']).strip(' .!?¡¿') in jobs.normalized(comment['body'])
                           for m in snap['messages'])):
            raise HTTPException(409,'El mensaje entrante no corresponde al comentario.')
        profiles=await jobs.load_profiles()
        profile=profiles['clients'].get(f"meta:{PAGE_ID}:{snap['thread_id']}",{})
        if profile.get('meta',{}).get('status') in ('closed','paid','unknown','delivery_unknown','sending','uncertain'):
            raise HTTPException(409,'Revisa el estado de Messenger.')
        await ingest(dict(snap,historical_import=True))
        return
    await ingest(dict(snap,receipt_only=True,historical_import=True))
    reconcile_bundles(await jobs.load_profiles())


@router.get('/queues/retry')
def retry_queue():
    from arepo_reconciliation import entries
    with jobs.transaction(read=True) as db:
        return entries(db)


@router.post('/{key}/reconcile')
async def check(key:str,messenger_url:str=''):
    await refresh(key,messenger_url=messenger_url)
    return await jobs.reply(key)


@router.post('/{key}/context')
async def context(key:str,anchor:str=''):
    await refresh(key)
    messages,status=await jobs.thread(key)
    if not messages or messages[-1]['role']!='user' or status in ('sending','closed','paid','delivery_unknown','unknown','uncertain'):
        raise HTTPException(409,'Revisa el estado y los mensajes de Meta.')
    if not anchor: return messages[-1]
    with jobs.transaction() as db:
        row=jobs.get(db,key)
        if (row['state'] not in ('published','notified') or messages[-1]['id']!=anchor
            or any(m['role']!='user' or re.search(r'\b(pago|pague|deposito|transferencia|cancelar|gracias)\b',jobs.normalized(m['content'])) for m in messages)
            or db.execute('SELECT 1 FROM photo_receipts WHERE request=?',(key,)).fetchone()):
            raise HTTPException(409,'No se puede omitir evidencia ni cambios del cliente.')
        db.execute("UPDATE customer_requests SET details=json_set(details,'$.reviewed_anchor',?) WHERE id=?",(anchor,key))
    return await jobs.reply(key)


def parse_comments(html,limit):
    found={}
    for node in BeautifulSoup(html,'html.parser').select('[role=article] a[href*="comment_id"]'):
        href=urlparse(node['href'])
        if href.netloc and href.netloc not in ('www.facebook.com','facebook.com','m.facebook.com','business.facebook.com'): continue
        params=parse_qs(href.query)
        if params.get('id')!=['100064161546206']: continue
        article=node.find_parent(attrs={'role':'article'})
        parent=params.get('comment_id',[''])[0]
        reply=params.get('reply_comment_id',[''])[0]
        cid=reply or parent
        if not parent.isdigit() or not cid.isdigit() or cid in found: continue
        article=BeautifulSoup(str(article),'html.parser').select_one('[role=article]')
        for child in article.select('[role=article]'): child.decompose()
        for a in article.select('a[href]'):
            url=urlparse(a['href'])
            target=parse_qs(url.query).get('u',[''])[0] if url.hostname in ('l.facebook.com','lm.facebook.com') else a['href']
            dest=urlparse(target)
            if target.startswith(STORE) and re.fullmatch('/libro/[a-zA-Z0-9_-]+/',dest.path):
                a.replace_with(' '+STORE+dest.path.split('/')[2]+'/ ')
        text=article.get_text(' ',strip=True)
        author=text.split('·')[0].strip()[:100]
        own=author.casefold()=='los libros de la buena memoria' and 'Autor' in text[:150]
        found[cid]=(cid,parent if reply else '',author,text,int(own))
        if len(found)>=limit: break
    return list(found.values())


def save_comments(items):
    with jobs.transaction() as db:
        for cid,parent,author,text,own in items:
            db.execute("""INSERT INTO ad_comments VALUES(?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET body=excluded.body,observed=excluded.observed
                WHERE excluded.author=author AND excluded.parent=parent AND excluded.own=own
                AND (excluded.body!=body AND (excluded.own=0 OR length(excluded.body)>length(body)))""",
                (cid,parent,author,text,own,time.time()))
            if not own or not parent or cid==parent or not cid.isdigit() or not parent.isdigit(): continue
            if jobs.normalized(author)!='los libros de la buena memoria': continue
            if not db.execute("SELECT 1 FROM ad_comments WHERE id=? AND own=1 AND parent=? AND author=?",(cid,parent,author)).fetchone(): continue
            for row in db.execute("""SELECT * FROM customer_requests WHERE origin='messenger'
                AND state IN ('published','notified') AND json_extract(details,'$.event')=
                ?||':'||conversation||':'||?""",(PAGE_ID,parent)):
                book=json.loads(row['result'])
                if row['conversation'].startswith('fb-'):
                    original=db.execute("SELECT author FROM ad_comments WHERE id=? AND own=0",(parent,)).fetchone()
                    if (row['conversation']!='fb-'+parent or not original
                        or jobs.normalized(original[0])!=jobs.normalized(row['customer'])
                        or row['public_url']!=STORE+str(row['book_id'])+'/'
                        or not db.execute("SELECT 1 FROM publication_outbox WHERE state='verified' AND book_id=?",(row['book_id'],)).fetchone()):
                        continue
                if public_match(text,book,row['public_url']):
                    link(db,row,cid,text,parent)


def permalink(href):
    parsed=urlparse(href)
    params=parse_qs(parsed.query)
    if (parsed.scheme!='https' or parsed.netloc not in ('www.facebook.com','facebook.com','m.facebook.com','business.facebook.com')
            or params.get('id')!=['100064161546206'] or 'reply_comment_id' in params
            or not re.fullmatch(r'/permalink\.php|/story\.php|/[\w.]+/posts/[\w.-]+/?',parsed.path)
            or not re.fullmatch(r'\d+',params.get('comment_id',[''])[0])
            or len(params['comment_id'])!=1):
        return None
    from urllib.parse import urlencode
    keys={k:params[k][0] for k in ('id','story_fbid','comment_id') if k in params}
    return 'https://'+parsed.netloc+parsed.path+'?'+urlencode(keys)


def paired_volumes(db,row,source,cid):
    """Accept only the specific question about both volumes and its affirmative answer."""
    title=jobs.normalized(row['title'])
    replies=db.execute('SELECT * FROM ad_comments WHERE parent=?',(cid,)).fetchall()
    match=re.fullmatch(r'(.+?)[,\s]+tomo\s+([12])',title)
    if not match or match[1] not in jobs.normalized(source['body']) or len(replies)!=2:
        return []
    ack=[jobs.normalized(c['body']) for c in replies if c['own']]
    buyer=[jobs.normalized(c['body']) for c in replies if not c['own']
           and jobs.normalized(c['author'])==jobs.normalized(row['customer'])]
    if len(ack)!=1 or len(buyer)!=1 or match[1] not in ack[0] or 'buscaremos' not in ack[0]:
        return []
    if not re.search(r'primer tomo.{0,20}segundo.{0,10}ambos',ack[0]):
        return []
    if re.search(r'https?://|\$|\b(pague|pago|deposito|transferencia|cancelar|mxn|pesos|vendido|cerrado)\b',ack[0]+buyer[0]):
        return []
    response=buyer[0].split('los libros de la buena memoria')[-1].split('me gusta responder')[0].strip(' .!')
    if response not in ('me encantaria los 2','los 2','ambos','los dos','ambos tomos'):
        return []
    items=[dict(r) for r in db.execute("""SELECT * FROM customer_requests WHERE conversation=?
        AND origin='messenger' AND state IN ('published','notified') ORDER BY title""",(row['conversation'],))]
    expected={match[1]+', tomo 1',match[1]+', tomo 2'}
    if len(items)!=2 or {jobs.normalized(r['title']) for r in items}!=expected:
        return []
    for child in items:
        d=json.loads(child['details'])
        if (jobs.normalized(child['customer'])!=jobs.normalized(row['customer'])
            or d['event']!=json.loads(row['details'])['event']
            or re.findall(r'\bcomment_id\b[\s:=#]*(\d+)\b',d['preferences'])!=[cid]
            or not child['book_id'] or child['public_url']!=STORE+child['book_id']+'/'
            or jobs.normalized(json.loads(child['result'])['title'])!=jobs.normalized(child['title'])
            or not db.execute("SELECT 1 FROM publication_outbox WHERE book_id=? AND state='verified'",(child['book_id'],)).fetchone()
            or db.execute('SELECT 1 FROM photo_receipts WHERE request=?',(child['id'],)).fetchone()):
            return []
    return items if len({r['book_id'] for r in items})==2 else []


def volumes(db,row,source,cid):
    replies=db.execute('SELECT * FROM ad_comments WHERE parent=?',(cid,)).fetchall()
    prior=list(db.execute('''SELECT r.book_id,r.title,r.customer,r.public_url,d.message,d.evidence
        FROM customer_requests r LEFT JOIN delivery_links d ON d.request=r.id AND d.parent=? AND d.channel='facebook'
        WHERE r.state='sent' AND json_extract(r.details,'$.event') LIKE ?''',(cid,'%:'+cid)))
    verified=set()
    for earlier in prior:
        if (not earlier['message'] or jobs.normalized(earlier['customer'])!=jobs.normalized(row['customer'])
                or not any(c['own'] and c['id']==earlier['message'] and c['body']==earlier['evidence'] for c in replies)):
            reject('prior_reply','Hay otra entrega sin vínculo público verificable.')
        verified.add(earlier['message'])
    replies=[c for c in replies if c['id'] not in verified]
    items=[dict(r) for r in db.execute("""SELECT * FROM customer_requests WHERE conversation=?
        AND origin='messenger' AND state IN ('published','notified') ORDER BY title,id""",(row['conversation'],))]
    if not items:
        reject('no_verified_listing','Falta una ficha para responder.')
    paired=paired_volumes(db,row,source,cid)
    if not paired:
        check_dialog(source,replies)
    seen=set()
    for item in items:
        info=json.loads(item['details'])
        if (jobs.normalized(item['customer'])!=jobs.normalized(source['author'])
                or info.get('event')!=f'{PAGE_ID}:fb-{cid}:{cid}'
                or re.findall(r'\bcomment_id\b[\s:=#]*(\d+)\b',info.get('preferences',''))!=[cid]):
            reject('identity_mismatch','Las fichas no corresponden al mismo comentario y autor.')
        if (not item['book_id'] or item['book_id'] in seen or item['public_url']!=STORE+item['book_id']+'/'
                or not db.execute("SELECT 1 FROM publication_outbox WHERE state='verified' AND book_id=?",(item['book_id'],)).fetchone()
                or db.execute('SELECT 1 FROM photo_receipts WHERE request=?',(item['id'],)).fetchone()):
            reject('listing_conflict','Comprueba las fichas y los envíos privados anteriores.')
        book=json.loads(item['result'])
        if (not paired and not includes(plain(source['body']),item['title'])) or not includes(book['title'],item['title']):
            reject('title_mismatch','El título no coincide con el comentario y la ficha.')
        if any(p['book_id']==item['book_id'] or jobs.normalized(p['title'])==jobs.normalized(item['title'])
               or item['public_url'] in p['evidence'] for p in prior):
            reject('prior_reply','Esta ficha o título ya se compartió.')
        seen.add(item['book_id'])
    return items


def public_match(text,book,url):
    if not url or url not in text.split(): return False
    # Pair each price with its own title and link. Ignore trailing link previews.
    # Old snapshots placed the full hrefs after the preview, in DOM order.
    short=STORE.split('/libro/')[0]+'/...'
    if short in text:
        links=list(dict.fromkeys(re.findall(re.escape(STORE)+r'[a-zA-Z0-9_-]+/',text)))
        if len(links)!=text.count(short) or text.find(STORE)<text.rfind(short):
            return False
        for href in links:
            text=text.replace(short,href,1)
    before=text.split(url,1)[0]
    part=re.split(r'https?://\S+',before)[-1]
    ranges=re.findall(r'\b(?:\d+\s+(?:a|al|y|-)\s+)?\d+\s+dias?\s+(?:habiles|naturales)\b',jobs.normalized(part))
    if ranges and (len(ranges)!=1 or re.sub(r' (al|y|-) ',' a ',ranges[0])!=jobs.normalized(jobs.arepo_terms.period(book))):
        return False
    amounts=re.findall(r'\$\s*([\d,]+(?:\.\d+)?)',part.replace(',',''))
    return (jobs.normalized(book['title']) in jobs.normalized(part) and len(amounts)==1
            and float(amounts[0])==float(book['price']))


def public_step(db,key,profiles,reserve=True,eligible=None):
    row=jobs.get(db,key)
    if row['state']=='sent' or (row['state']=='merged' and row['proof']):
        return dict(step='done')
    from arepo_reconciliation import check_request
    if check_request(db,row,profiles):
        return dict(step='done')
    info=json.loads(row['details'])
    cid=row['conversation'].removeprefix('fb-')
    if (not cid.isdigit() or row['conversation']!='fb-'+cid or row['origin']!='messenger'
            or row['state'] not in ('published','notified')
            or info.get('event')!=f'{PAGE_ID}:fb-{cid}:{cid}'
            or re.findall(r'\bcomment_id\b[\s:=#]*(\d+)\b',info.get('preferences',''))!=[cid]):
        raise HTTPException(409,'Comprueba el origen de la solicitud pública.')
    source=db.execute("""SELECT c.*,r.url,r.checked FROM ad_comments c JOIN comment_routes r
        ON c.id=r.cid WHERE c.id=? AND own=0 AND parent=''""",(cid,)).fetchone()
    title=jobs.normalized(row['title'])
    if source and jobs.normalized(source['author'])!=jobs.normalized(row['customer']):
        reject('identity_mismatch','El autor del comentario no coincide con la solicitud.')
    if db.execute("SELECT 1 FROM public_claims p JOIN customer_requests r ON r.id=p.request WHERE p.cid=? AND r.state!='sent'",(cid,)).fetchone():
        reject('reserved_unconfirmed','Reserva previa sin comprobante. Solo se permite conciliar.')
    if (not source or not title or not row['customer'] or not permalink(source['url'])
            or parse_qs(urlparse(source['url']).query)['comment_id']!=[cid]
            or source['checked']<time.time()-300
            or jobs.normalized(source['author'])!=jobs.normalized(row['customer'])
            or not plain(source['body'])):
        raise HTTPException(409,'Actualiza y revisa el comentario original.')
    group=volumes(db,row,source,cid)
    for p in profiles['clients'].values():
        chat=p.get('meta') or {}
        same_name=jobs.normalized(chat.get('name') or '')==jobs.normalized(row['customer'])
        conflict=(p.get('automation_closed') or chat.get('status') in ('paid','closed','sending','delivery_unknown','uncertain','unknown')
                  or p.get('lifecycle',{}).get('stage') in ('Pago confirmado en el chat','Pago reportado por verificar','Envío reportado')
                  or any(includes(m.get('content') or '',item['title']) or item['public_url'] in (m.get('content') or '') for m in chat.get('messages',[]) for item in group))
        if cid in chat.get('comment_ids',[]) or (same_name and conflict):
            reject('private_context','Hay contexto privado. Verifica Messenger antes de responder.')
    if (not row['book_id'] or row['public_url']!=STORE+row['book_id']+'/'
            or not db.execute("SELECT 1 FROM publication_outbox WHERE state='verified' AND book_id=?",(row['book_id'],)).fetchone()
            or db.execute("SELECT 1 FROM photo_receipts WHERE request=?",(key,)).fetchone()
            or db.execute("SELECT 1 FROM public_claims p JOIN customer_requests r ON r.id=p.request WHERE p.cid=? AND r.state!='sent'",(cid,)).fetchone()
            ):
        raise HTTPException(409,'Comprueba la ficha o la respuesta anterior. No repitas el envío.')
    # Keep identity, prior delivery and channel checks for the whole original thread.
    # A sibling still awaiting approval is not permission to include its price.
    if eligible is not None:
        group=[r for r in group if r['id'] in eligible]
        if key not in {r['id'] for r in group}:
            reject('group_changed','Cambiaron las fichas listas para cotizar.')
    text='\n\n'.join(jobs.quote_text(json.loads(r['result']),r['public_url']) for r in group)+jobs.arepo_terms.pending(db,row,group)
    if reserve:
        jobs.stages.require(db,'quote')
        jobs.stages.check_transport(row['conversation'])
        for child in group:
            jobs.offers.available(db,child)
    attempt=time.time() if reserve else None
    if reserve:
        for child in group:
            db.execute('INSERT INTO public_claims VALUES(?,?,?)',(child['id'],cid,attempt))
            db.execute("INSERT OR REPLACE INTO reconciliation VALUES(?,?)",(child['id'],'Respuesta pública reservada. Comprueba el envío antes de continuar.'))
    return dict(attempt=attempt,step='quote' if reserve else 'public_review',channel='facebook',comment_id=cid,comment_url=source['url'],
                requires_manual_approval=any('no enviar automaticamente' in jobs.normalized(json.loads(r['details'])['preferences']) for r in group),
                requests=[r['id'] for r in group],public_urls=[r['public_url'] for r in group],
                public_url=row['public_url'],text=text)


def track(db,key,phase,reason=''):
    db.execute("""INSERT OR REPLACE INTO public_tracking VALUES(?,?,?,?)""",(key,phase,reason,time.time()))


def failure(key,exc,reading=False):
    from selenium.common.exceptions import TimeoutException, StaleElementReferenceException
    if isinstance(exc,HTTPException) and exc.detail.startswith('['):
        problem=exc
    else:
        code=('timeout' if isinstance(exc,(TimeoutError,TimeoutException)) else
              'dom_changed' if isinstance(exc,StaleElementReferenceException) else
              'context_review' if isinstance(exc,HTTPException) else 'reader_error')
        message=exc.detail if isinstance(exc,HTTPException) else 'No se confirmó el hilo. No repitas el envío.'
        problem=HTTPException(409,f'[{code}] {message}',headers={'X-Arepo-Reason':code})
    with jobs.transaction() as db:
        row=jobs.get(db,key)
        if row['state']!='sent':
            if reading:
                db.execute('UPDATE comment_routes SET checked=0 WHERE cid=?',(row['conversation'].removeprefix('fb-'),))
                from arepo_reconciliation import queue,reason_code
                queue(db,key,'facebook',reason_code(problem))
            for item in db.execute('SELECT id FROM delivery_ready WHERE conversation=?',(row['conversation'],)):
                track(db,item['id'],'review',problem.detail)
    return problem


async def assess_public(key,reserve):
    try:
        if not jobs.load_profiles:
            reject('profiles_unavailable','Falta comprobar el historial privado.')
        profiles=await jobs.load_profiles()
        if reserve:
            import arepo_flow
            with jobs.transaction(read=True) as db:
                preview=public_step(db,key,profiles,reserve=False)
            if preview['step']=='done': return preview
            if getattr(reader,'incremental',False) is True:
                raise HTTPException(409,'La entrega está reservada al lector incremental. Consulta Operaciones AREPO.')
            await asyncio.to_thread(arepo_flow.refresh_catalog,preview['requests'],True)
            profiles=await jobs.load_profiles()
        with jobs.transaction() as db:
            action=public_step(db,key,profiles,reserve=reserve)
            if reserve and action.get('requests')!=preview['requests']:
                reject('group_changed','El grupo cambió. Comprueba la vigencia.')
            if reserve:
                for ident in action['requests']: arepo_flow.ensure_open(db,ident)
            for child in action.get('requests',[]):
                track(db,child,'reserved' if reserve else 'ready')
            return action
    except Exception as exc:
        if not isinstance(exc,HTTPException):
            logging.exception('AREPO public context request=%s',key)
        raise failure(key,exc)


@router.post('/{key}/public-reply')
async def public_reply(key:str):
    return await assess_public(key,True)


def read_direct(driver,url,cid):
    from arepo_public import read
    if not permalink(url) or parse_qs(urlparse(url).query).get('comment_id')!=[cid]:
        reject('invalid_route','El enlace no identifica este comentario.')
    canonical=url.replace('https://business.facebook.com/','https://www.facebook.com/')
    if getattr(reader,'incremental',False):
        from meta_turns import guard
        relevant=read(driver,canonical,cid,parse_comments,guard)
    else:
        relevant=read(driver,canonical,cid,parse_comments)
    roots=[i for i in relevant if i[0]==cid and not i[1] and not i[4]]
    with jobs.transaction(read=True) as db:
        original=db.execute("SELECT author,body FROM ad_comments WHERE id=? AND own=0",(cid,)).fetchone()
        if not original or len(roots)!=1 or jobs.normalized(original[0])!=jobs.normalized(roots[0][2]):
            reject('identity_mismatch','No se confirmó el autor del comentario.')
        if plain(original[1])!=plain(roots[0][3]):
            reject('comment_changed','El comentario original cambió. Comprueba la solicitud.')
        known={r[0] for r in db.execute('SELECT id FROM ad_comments WHERE parent=?',(cid,))}
        if not known.issubset({r[0] for r in relevant if r[1]==cid}):
            reject('thread_incomplete','Faltan respuestas anteriores en el hilo.')
    save_comments(relevant)



@router.post('/{key}/public-reconcile')
async def public_reconcile(key:str):
    return await verify_public(key)


async def verify_public(key,failed_attempt=None):
    with jobs.transaction() as db:
        row=jobs.get(db,key)
        if row['state']=='sent' or (row['state']=='merged' and row['proof']):
            return dict(step='done',message_id=row['proof'])
        cid=row['conversation'].removeprefix('fb-')
        route=db.execute('SELECT url FROM comment_routes WHERE cid=?',(cid,)).fetchone()
        if row['conversation']=='fb-'+cid:
            if db.execute('''SELECT 1 FROM public_tracking t JOIN delivery_ready r ON t.request=r.id
                    WHERE r.conversation=? AND t.phase='checking' AND t.checked>?''',
                    (row['conversation'],time.time()-60)).fetchone():
                reject('read_in_progress','Se está verificando este hilo. Espera el resultado.')
            db.execute('UPDATE comment_routes SET checked=0 WHERE cid=?',(cid,))
            track(db,key,'checking')
    try:
        if (not route or not permalink(route[0]) or not cid.isdigit()
                or parse_qs(urlparse(route[0]).query).get('comment_id')!=[cid]
                or row['conversation']!='fb-'+cid or not jobs.is_comment(row)):
            reject('invalid_route','No hay enlace público verificado.')
        if not reader or (hasattr(reader,'thread') and (not reader.thread or not reader.thread.is_alive())):
            reject('reader_offline','El lector de Meta está detenido.')
        queued=reader.enqueue_read(lambda driver:read_direct(driver,route[0],cid))
        try:
            await asyncio.wait_for(asyncio.wrap_future(queued),45)
        except TimeoutError:
            if queued.cancelled():
                reject('queue_timeout','El lector de Meta no se liberó a tiempo. Se reintentará la lectura.')
            raise
    except Exception as exc:
        logging.exception('AREPO public read request=%s comment=%s',key,cid)
        raise failure(key,exc,True)
    with jobs.transaction() as db:
        row=jobs.get(db,key)
        from arepo_reconciliation import clear
        clear(db,key)
        if row['state']=='sent' or (row['state']=='merged' and row['proof']):
            return dict(step='done',message_id=row['proof'])
        db.execute('UPDATE comment_routes SET checked=? WHERE cid=? AND url=?',(time.time(),cid,route[0]))
    if failed_attempt is not None:
        profiles=await jobs.load_profiles()
        with jobs.transaction() as db:
            row=jobs.get(db,key)
            if row['state']=='sent':
                return dict(step='done',message_id=row['proof'])
            claims=list(db.execute("SELECT * FROM public_claims WHERE cid=? AND created=?",(cid,failed_attempt)))
            if key not in {c['request'] for c in claims}:
                reject('attempt_changed','No coincide la reserva.')
            # Roll back release if any new reply, context or identity check fails.
            db.execute('DELETE FROM public_claims WHERE cid=? AND created=?',(cid,failed_attempt))
            plan=public_step(db,key,profiles,reserve=False)
            if set(plan['requests'])!={c['request'] for c in claims}:
                reject('attempt_changed','Cambiaron las fichas del grupo.')
            for child in plan['requests']:
                db.execute('DELETE FROM reconciliation WHERE request=?',(child,))
                track(db,child,'ready')
            return plan
    return await assess_public(key,False)


@router.post('/{key}/delivery-failed')
async def failed_before_submit(key:str,body:dict):
    # A timeout or a missing receipt is NOT a negative acknowledgement.
    with jobs.transaction(read=True) as db:
        row=jobs.get(db,key)
        if row['state']=='sent':
            return dict(step='done',message_id=row['proof'])
        if (body.get('failed_before_submit') is not True or not reader
                or body.get('clicked') or body.get('submitted') or body.get('timeout')
                or re.search('time.?out|uncertain|unknown|desconocido',str(body.get('reason','')),re.I)):
            reject('uncertain','Falta evidencia de que la operación se interrumpió antes de enviar.')
        public=row['conversation'].startswith('fb-')
        if public:
            if not db.execute("SELECT 1 FROM public_claims WHERE request=? AND created=?",(key,body.get('attempt'))).fetchone():
                reject('attempt_changed','Reserva pública diferente.')
        elif not db.execute("SELECT 1 FROM delivery_fence WHERE request=? AND token=? AND started IS NOT NULL",
                            (key,body.get('token'))).fetchone():
            reject('attempt_changed','Reserva privada diferente.')
    if public:
        return await verify_public(key,body['attempt'])
    await refresh(key)
    messages,status=await jobs.thread(key)
    with jobs.transaction() as db:
        current=jobs.get(db,key)
        if current['state']=='sent':
            return dict(step='done',message_id=current['proof'])
        fence=db.execute("SELECT * FROM delivery_fence WHERE request=? AND token=? AND conversation=?",
                         (key,body['token'],current['conversation'])).fetchone()
        if not fence or row['details']!=current['details'] or row['result']!=current['result']:
            reject('attempt_changed','Cambió la solicitud.')
        db.execute("DELETE FROM delivery_fence WHERE token=?",(body['token'],))
        plan=jobs.record_quote(db,current,messages,status)
        if plan['step']!='done' and (plan['step']!=fence['stage'] or plan.get('position',-1)!=fence['position']):
            reject('attempt_changed','El paso ya cambió.')
        return plan


def visible_comments(driver,seen):
    # Send only changed comment articles over WebDriver, not the entire growing inbox.
    html=driver.execute_script("""
        const known=new Set(arguments[0]), fragments=[];
        for(const anchor of document.querySelectorAll('[role=article] a[href*="comment_id"]')){
            const params=new URL(anchor.href).searchParams;
            const id=params.get('reply_comment_id')||params.get('comment_id');
            if(!id || known.has(id))continue;
            const article=anchor.closest('[role=article]');
            const clone=article.cloneNode(true);
            for(const link of clone.querySelectorAll('a[href]'))link.href=new URL(link.getAttribute('href'),document.baseURI).href;
            fragments.push(clone.outerHTML);
            known.add(id);
        }
        return fragments.join('');
    """,list(seen))
    items=parse_comments(html,10000)
    ids={item[0] for item in items if not item[1] and not item[4]}
    routes=[]
    if ids:
        for a in BeautifulSoup(html,'html.parser').select('[role=article] a[href*="comment_id"]'):
            url=permalink(a['href'])
            if not url: continue
            cid=parse_qs(urlparse(url).query)['comment_id'][0]
            if cid in ids: routes.append((cid,url,0))
    if routes:
        with jobs.transaction() as db:
            db.executemany('INSERT INTO comment_routes VALUES(?,?,?) ON CONFLICT(cid) DO NOTHING',routes)
    return items


def scan_comments(driver,limit):
    from selenium.webdriver.support.ui import WebDriverWait
    driver.get(INBOX)
    WebDriverWait(driver,15).until(lambda d:d.find_elements('css selector','a[href*="comment_id"]'))
    with jobs.transaction(read=True) as db:
        targets=[r[0].split(':',2)[-1] for r in db.execute("""SELECT json_extract(details,'$.event')
            FROM customer_requests WHERE state IN ('published','notified') AND origin='messenger'
            AND lower(details) LIKE '%comment_id%'""")]
    # Meta can replace a window when expanding older comments. Persist each page.
    # A full pass is expensive. Refresh the leading pages between full passes.
    full=time.monotonic()>=getattr(reader,'next_ad_sweep',0)
    seen=set()
    stagnant=0
    more=None
    for _ in range(80 if full else 2):
        if reader and reader.stop_event.is_set(): break
        if reader and hasattr(reader,'commands') and not reader.commands.empty() and not getattr(reader,'servicing_comments',False):
            # Preserve the inbox scroll position even if a pending action navigates.
            original=driver.current_window_handle
            driver.switch_to.new_window('tab')
            reader.servicing_comments=True
            try:
                reader.process_commands(driver)
            finally:
                reader.servicing_comments=False
                driver.close()
                driver.switch_to.window(original)
        items=visible_comments(driver,seen)
        if items: save_comments(items)
        previous=len(seen)
        seen.update(r[0] for r in items)
        stagnant=stagnant+1 if len(seen)==previous else 0
        buttons=driver.find_elements('xpath',"//*[not(*) and (contains(text(),'comentarios anteriores') or contains(text(),'más comentarios') or contains(text(),'comentarios nuevos') or contains(text(),'comentarios posteriores') or contains(text(),'View more comments'))]")
        more=next((b for b in buttons if b.is_displayed()),None)
        if not more or stagnant>=3:
            if full and reader and not more: reader.next_ad_sweep=time.monotonic()+3600
            break
        driver.execute_script("arguments[0].click()",more)
        time.sleep(1.2)
    if reader:
        reader.state['comment_partial']=bool(full and (stagnant>=3 or len(seen)>=10000 or len(seen) and more))
    for t in targets[:6]:
        if not t.isdigit(): continue
        for a in driver.find_elements('css selector',f'a[href*="comment_id={t}"]')[:1]:
            parent=a.find_element('xpath','./ancestor::*[@role="article"][1]/../..')
            for button in parent.find_elements('xpath',".//*[contains(text(),'respuesta') and not(*)]")[:1]:
                if re.fullmatch(r'Ver (?:\d+ )?respuestas?',button.text.strip()):
                    button.click()
                    time.sleep(2)
    driver.execute_script("""for (const el of document.querySelectorAll('[role=article] [role=button]'))
        if(el.innerText.trim()==='Ver más' && el.closest('[role=article]').querySelector('a[href*="comment_id"]')) el.click()""")
    time.sleep(.6)
    items=visible_comments(driver,seen.difference(targets)) if seen else visible_comments(driver,set())
    if not items and not seen: raise ValueError('No hay identificadores de comentarios visibles')
    if items: save_comments(items)
    import meta_intake
    with jobs.transaction() as db:
        meta_intake.comments(db)
        return db.execute('SELECT count(*) FROM ad_comments').fetchone()[0]


@router.get('/comments/recent/list')
def comments():
    with jobs.transaction(read=True) as db:
        return [dict(r) for r in db.execute('SELECT * FROM ad_comments ORDER BY observed DESC')]
