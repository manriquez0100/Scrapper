"""One bounded Messenger run, either scan-only or attended."""
import argparse
import math
import json
import os
import re
import time
from fastapi import HTTPException
from datetime import datetime
from pathlib import Path
from urllib.request import urlopen
from urllib.parse import urlsplit, parse_qs

from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import TimeoutException, StaleElementReferenceException
import arepo_requests as jobs
import meta_incremental as queue
import meta_turns as turns
from scrappers.meta_inbox import (INBOX_URL, THREAD_TITLE, PAGE_ID, REGION,
                                 MetaInboxReader, parse_conversation)
from meta_pilot_review import review

ROOT = Path(__file__).resolve().parent
LIMIT = 10
blocked = {'Sin seguimiento','Revisar identidad','Conciliar primero','Revisar compra',
           'Esperando al cliente'}


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def write(path, obj):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def settings():
    cfg = load(ROOT / 'meta_monitor.json')
    with urlopen('http://127.0.0.1:8000/facebook/meta/status', timeout=6) as r:
        live = json.load(r)
    if (live.get('status') != 'stopped' or any(v.get(k) for v in (cfg,live)
            for k in ('enabled','restriction_active','auto_send_enabled','assistant_enabled'))):
        raise RuntimeError('Existe un lector externo o una pausa activa.')
    return set(cfg.get('excluded_thread_ids',[]))


def context(snap):
    cid = snap['thread_id']
    profile = load(ROOT/'conversations.json')['clients'].get(f'meta:{PAGE_ID}:{cid}', {})
    with jobs.transaction(read=True) as db:
        rows = [dict(r) for r in db.execute('SELECT * FROM customer_requests WHERE conversation=? ORDER BY received DESC',(cid,))]
        busy = (db.execute('SELECT 1 FROM delivery_fence WHERE conversation=?',(cid,)).fetchone()
             or db.execute("SELECT 1 FROM search_followups WHERE conversation=? AND state IN ('started','sending','reserved','uncertain','unknown')",(cid,)).fetchone()
             or db.execute("SELECT 1 FROM customer_requests r LEFT JOIN public_claims p ON p.request=r.id LEFT JOIN flow_outcome o ON o.request=r.id WHERE r.conversation=? AND (o.request IS NOT NULL OR p.request IS NOT NULL)",(cid,)).fetchone())
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'meta_attempts' in tables and db.execute("SELECT 1 FROM meta_attempts WHERE conversation=?",(cid,)).fetchone():
            busy=True
        if 'delivery_tasks' in tables and db.execute("SELECT 1 FROM delivery_tasks WHERE conversation=? AND state IN ('active','uncertain','review')",(cid,)).fetchone():
            busy=True
    # Supply a quote only for a single verified publication. The review
    # module still checks identity, previous replies and conversation state.
    from arepo_evidence import STORE
    verified = {}
    with jobs.transaction(read=True) as db:
        for row in rows:
            if (row.get('state') not in ('published','notified') or not row.get('book_id')
                    or row.get('public_url') != STORE+row['book_id']+'/' or not row.get('result')):
                continue
            if not db.execute("SELECT 1 FROM publication_outbox WHERE book_id=? AND state='verified'",
                              (row['book_id'],)).fetchone():
                continue
            try:
                book=json.loads(row['result'])
                price=float(book['price'])
                jobs.offers.available(db,row)
                if (not 0<price<=1500 or not book.get('title') or book.get('image_urls')
                        or not book.get('delivery_from') or not book.get('delivery_to')):
                    continue
                verified[row['id']]=jobs.quote_text(book,row['public_url'])
            except (HTTPException,ValueError,TypeError,KeyError):
                continue
    plan = review(snap,profile,rows)
    if (plan['status']=='Revisar ficha' and len(verified)==1
            and len([r for r in rows if r.get('state') not in ('superseded','merged')])==1):
        plan.update(status='Cotización verificada',reason='Publicación verificada.',
                    draft=next(iter(verified.values())))
    if (busy or (profile.get('recommendations') or {}).get('status')=='OPTED_OUT'
            or ((profile.get('meta') or {}).get('progress') or {}).get('review_required')
            or any(item.get('status')=='sent' and item.get('customer_message_id')==snap['messages'][-1]['id']
                   for item in (profile.get('outbound') or {}).values())):
        plan.update(status='Conciliar primero',reason='Existe una reserva de envío.')
    return plan,[{k:r[k] for k in ('id','title','state','public_url','received','responded')} for r in rows]


def first_rows(driver,limit=LIMIT):
    # Never compact missing/ambiguous rows, which would promote the eleventh.
    turns.guard(driver)
    return driver.execute_script("""
      return Array.from(document.querySelectorAll(arguments[0])).slice(0,arguments[1]).map((t,i)=>{
        const row=t.closest('[data-thread-id],[data-conversation-id],[role=row],[role=listitem]') || t.parentElement.parentElement;
        const link=t.closest('a[href*="selected_item_id"]') || row.querySelector('a[href*="selected_item_id"]');
        return {surface:t.getAttribute('data-surface'),name:t.innerText.trim(),url:link?.href||'',
          id:row.dataset.threadId||row.dataset.conversationId||'',ordinal:i}
      })""",THREAD_TITLE,limit)


def freeze(rows,limit=LIMIT):
    targets=[]
    for row in rows[:limit]:
        info=dict(row)
        if row.get('url'):
            try:
                cid=turns.check_target(row['url'])
                if row['id'] and cid!=row['id']:
                    info['invalid']=True
                info['id']=cid
            except Exception:
                info['invalid']=True
        if (not info['name'] or not info['surface'] or
            (info['id'] and not re.fullmatch(r'[1-9]\d{0,29}',info['id'])) or
            (not info['id'] and sum(r['name']==info['name'] for r in rows[:limit])!=1)):
            info['invalid']=True
        targets.append(info)
    return tuple(targets)


def selected_link(driver):
    """An already selected first chat may only be identified in the two inbox tabs."""
    links=driver.execute_script("""return Array.from(document.querySelectorAll('a[href*="selected_item_id"]'))
        .filter(a=>['Messenger','Todos los mensajes','All messages'].some(n=>a.innerText.trim().startsWith(n)))
        .map(a=>a.href)""")
    pairs=set()
    for url in links:
        try:
            pairs.add((urlsplit(url).path.rstrip('/').split('/')[-1],turns.check_target(url)))
        except Exception:
            continue
    ids={cid for kind,cid in pairs}
    if len(ids)==1 and {kind for kind,cid in pairs}=={'all','messenger'}:
        return ids.pop()


def reconcile_only(item,snap):
    """Check a historical delivery without accepting new commands or sending."""
    if (item.get('state')!='unconfirmed' or not item.get('text') or
            snap.get('thread_id')!=item.get('thread') or snap.get('name')!=item.get('name')
            or snap.get('page_id')!=PAGE_ID or turns.check_target(snap['url'])!=item['thread']):
        return item
    messages=snap.get('messages',[])
    indices=[i for i,m in enumerate(messages) if m['role']=='user' and m['id']==item['anchor']]
    if len(indices)!=1 or not re.fullmatch(r'mid\.\S+',item['anchor']):
        return item
    following=messages[indices[0]+1:]
    if not following or following[0]['role']!='assistant':
        return item
    expected=jobs.normalize_quote_text(item['text'])
    matches=[m for m in following if m['role']=='assistant' and
             jobs.normalize_quote_text(m.get('content',''))==expected]
    if (not expected or len(matches)!=1 or matches[0]!=following[0]
            or not re.fullmatch(r'mid\.\S+',matches[0]['id'])
            or matches[0]['id'] in {m['id'] for m in item['messages']}
            or sum(m['id']==matches[0]['id'] for m in messages)!=1):
        return item
    confirmed=dict(item,state='sent',confirmed=time.time(),receipt=matches[0]['id'],reconciled=True)
    confirmed.pop('error',None)
    return confirmed


def verified_absence(item,snap,verified,now):
    """A timeout alone never authorizes another attempt. Require an attended
    inbox review plus an independent, identical, freshly loaded transcript."""
    if (item.get('state')!='unconfirmed' or item.get('receipt') or not item.get('text')
            or item.get('previous_attempt') or not verified or not snap.get('messages')
            or verified.get('observed_absent') is not True
            or not item.get('time',now)+600<=verified.get('checked',0)<=now
            or now-verified['checked']>900 or snap.get('page_id')!=PAGE_ID
            or snap.get('thread_id')!=item['thread'] or snap.get('name')!=item['name']
            or turns.check_target(snap['url'])!=item['thread']
            or any(item[k]!=verified.get(k) for k in ('step','thread','anchor','text'))
            or snap['messages'][-12:]!=item['messages']):
        return False
    tail=snap['messages'][-1]
    return (tail['role']=='user' and tail['id']==item['anchor']
        and bool(re.fullmatch(r'mid\.\S+',tail['id']))
        and not any(m['role']=='assistant' and jobs.normalize_quote_text(m['content'])==
                    jobs.normalize_quote_text(item['text']) for m in snap['messages']))


def select(reader,driver,target,seen,excluded):
    """Open only the original row, even if incoming traffic has reordered the list."""
    turns.guard(driver)
    if target.get('invalid') or target['id'] in seen | excluded:
        return
    def matches_open(panel,cid):
        # A homonym in the open panel cannot establish the identity of a row.
        if panel.get('name')!=target['name'] or panel.get('thread_id')!=cid:
            return False
        if target['id']:
            return target['id']==cid
        return bool(target.get('mid') and panel.get('messages')
                    and panel['messages'][-1]['id']==target['mid'])

    if target.get('fixed_id'):
        href=INBOX_URL+'&selected_item_id='+target['id']+'&thread_type=FB_MESSAGE'
        driver.get(href)
        turns.guard(driver)
    if not target.get('fixed_id') and not target.get('signature'):
        for _ in range(3):
            if driver.execute_script("return [...document.querySelectorAll(arguments[0])].some(t=>t.innerText.trim()===arguments[1])",THREAD_TITLE,target['name']):
                break
            pos=reader.list_position(driver)
            reader.list_position(driver,pos['top']+pos['height']*.65)
            time.sleep(.6)
            turns.guard(driver)
    node=driver.execute_script("""
      const a=Array.from(document.querySelectorAll(arguments[0])), p=arguments[1];
      const hits=a.filter(e=>e.innerText.trim()===p.name && e.getAttribute('data-surface')?.includes('/thread_row'));
      if(hits.length!==1 || (!p.id && a.filter(e=>e.innerText.trim()===p.name).length!==1))return null;
      const t=hits[0], row=t.closest('[data-thread-id],[data-conversation-id],[role=row],[role=listitem]')||t.parentElement.parentElement;
      const link=t.closest('a[href*="selected_item_id"]') || row.querySelector('a[href*="selected_item_id"]');
      if(p.url && link?.href!==p.url)return null;
      const id=row.dataset.threadId||row.dataset.conversationId;
      if(p.id && id && id!==p.id)return null;
      if(p.signature && (id || link || t.getAttribute('data-surface')!==p.surface ||
          (row.dataset.lastMessageId||null)!==(p.mid||null)))return null;
      return t
    """,THREAD_TITLE,target)
    if node is None and not target.get('fixed_id'):
        return
    previous=set(driver.execute_script("return [...(document.querySelector(arguments[0])?.querySelectorAll('[data-message-id]')||[])].map(e=>e.dataset.messageId)",REGION))
    old=''
    try:
        old=turns.check_target(driver.current_url)
    except Exception:
        pass
    same=bool(target.get('fixed_id'))
    if not old and previous and not same:
        linked=selected_link(driver)
        if linked and linked not in seen | excluded and (not target['id'] or target['id']==linked):
            href=INBOX_URL+'&selected_item_id='+linked+'&thread_type=FB_MESSAGE'
            try:
                panel=parse_conversation(driver.page_source,href)
            except ValueError:
                panel={}
            if matches_open(panel,linked):
                old=linked
                driver.get(href)
                turns.guard(driver)
                same=True
    if old and previous and not same:
        try:
            current=parse_conversation(driver.page_source,driver.current_url)
            same=matches_open(current,old)
        except ValueError:
            pass
    if not same:
        if reader.stop_event.is_set():
            return
        driver.execute_script("""const e=arguments[0], p=arguments[1];
            if(!e.isConnected||e.innerText.trim()!==p.name||!e.getAttribute('data-surface')?.includes('/thread_row'))
              throw Error('Changed row');
            if(p.signature){
              const row=e.closest('[data-thread-id],[data-conversation-id],[role=row],[role=listitem]')||e.parentElement.parentElement;
              if(e.getAttribute('data-surface')!==p.surface || row.dataset.threadId || row.dataset.conversationId ||
                  e.closest('a[href*="selected_item_id"]') || row.querySelector('a[href*="selected_item_id"]') ||
                  (row.dataset.lastMessageId||null)!==(p.mid||null) ||
                  [...document.querySelectorAll(arguments[2])].filter(t=>t.innerText.trim()===p.name).length!==1)
                throw Error('Changed row');
            }
            (e.firstElementChild||e).click()""",node,target,THREAD_TITLE)
    def ready(d):
        turns.guard(d)
        try:
            cid=turns.check_target(d.current_url)
        except Exception:
            return False
        if (cid in seen | excluded or (target['id'] and target['id']!=cid)
                or (not same and old==cid)):
            return False
        if not d.execute_script("""const r=document.querySelectorAll(arguments[0]);
            return r.length===1&&!r[0].closest('[aria-busy=true]')&&!r[0].querySelector('[role=progressbar],[aria-busy=true]')""",REGION):
            return False
        try:
            snap=parse_conversation(d.page_source,d.current_url)
        except ValueError:
            return False
        ids=[m['id'] for m in snap['messages']]
        if (snap['name']!=target['name'] or snap['thread_id']!=cid or snap['page_id']!=PAGE_ID
                or len(set(ids))!=len(ids) or not all(re.fullmatch(r'mid\.\S+',i) for i in ids)
                or (not same and previous.intersection(ids))):
            return False
        return snap
    try:
        snap=WebDriverWait(driver,25,poll_frequency=.55).until(ready)
    except TimeoutException:
        try:
            sample=parse_conversation(driver.page_source,driver.current_url)
            print('chat diagnostics:',sample['name']==target['name'],len(sample['messages']),
                  sum(m['id'] in previous for m in sample['messages']),same,flush=True)
        except ValueError as error:
            print('chat diagnostics:',str(error),flush=True)
        raise
    time.sleep(1)
    return ready(driver) or None


class Pilot:
    def __init__(self,path,until,previous=None,timed=False,*,scan_only=False,resume=None):
        if resume and (not timed or previous or scan_only):
            raise ValueError('La continuación requiere una nueva atención por horario.')
        self.resume=resume
        if scan_only and previous is not None:
            raise ValueError('El modo de solo lectura no recupera intentos de envío.')
        self.scan_only=scan_only
        self.path=path
        self.stop=path/'STOP'
        self.seen=set()
        self.seen_messages=set()
        self.uncertain_threads=set()
        self.previous=previous
        self.until=until
        self.capacity=min(100,max(1,math.ceil((until-time.time())/180))) if timed else LIMIT
        self.timed=timed
        self.limit=time.monotonic()+max(0,until-time.time())

    def pending_turns(self):
        """Resume a closed shift by MID, never by name or by an old approval."""
        prior=self.resume
        end=load(prior/'closed.json')
        if end.get('running') is not False or end.get('status')!='stopped':
            raise ValueError('El turno anterior no está cerrado.')
        roster=load(prior/'targets.json')
        pending={}
        uncertain={}
        for f in sorted(prior.glob('[0-9][0-9].json')):
            item=load(f)
            if item.get('state')=='unverified':
                continue
            i=int(f.stem)
            cid=item['thread']
            if (not 1<=i<=len(roster) or item['step']!=i or not item['name']
                    or roster[i-1]['name']!=item['name'] or turns.check_target(item['url'])!=cid
                    or not re.fullmatch(r'mid\.\S+',item['anchor'])):
                raise ValueError('Identidad inválida en un turno anterior.')
            if cid in uncertain:
                snap=dict(item,thread_id=cid,page_id=parse_qs(urlsplit(item['url']).query)['asset_id'][0])
                if reconcile_only(uncertain[cid],snap).get('state')=='sent':
                    del uncertain[cid]
            pending.pop(cid,None)
            if item['state']=='deferred' and not item.get('text'):
                pending[cid]=item
            else:
                self.seen_messages.add((cid,item['anchor']))
                if item['state']=='unconfirmed' or (item.get('text') and item['state']!='sent'):
                    uncertain[cid]=item
        self.uncertain_threads.update(uncertain)
        pending.update(uncertain)
        work=[]
        for item in pending.values():
            row=roster[item['step']-1]
            if row.get('id') and row['id']!=item['thread']:
                raise ValueError('El destinatario cambió.')
            target=dict(row,id=item['thread'],url=item['url'],fixed_id=True)
            work.append((target,item))
        return work

    def valid(self,reader,token=None):
        if reader.stop_event.is_set() or self.stop.exists() or time.monotonic()>=self.limit or time.time()>=self.until:
            return False
        with jobs.transaction(read=True) as db:
            s=queue.state(db)
            return (queue.active(db,reader.owner) and not s['dispatch'] and s['turn']==token)

    def handle(self,reader,driver,slot,snap,token,missing=None):
        cid=snap['thread_id']
        self.seen.add(cid)
        plan,rows=context(snap)
        last=snap['messages'][-1]
        result={'thread':cid,'name':snap['name'],'anchor':last['id'],'step':slot,
                'status':plan['status'],'reason':plan['reason'],'rows':rows,'url':snap['url'],
                'messages':snap['messages'][-12:],'draft':plan.get('draft',''),'time':time.time()}
        item=self.path/f'{slot:02}.json'
        eligible=last['role']=='user' and plan['status'] not in blocked
        key=(cid,last['id'])
        if key in self.seen_messages or cid in self.uncertain_threads:
            write(item,dict(result,state='kept',reason='El último mensaje ya se revisó o queda pendiente de conciliación.',scan_only=self.scan_only))
            return
        self.seen_messages.add(key)
        if self.scan_only:
            # Never read decisions, touch the composer or enter the delivery path.
            result.update(state='deferred' if eligible else 'kept',scan_only=True)
            write(item,result)
            print(slot,'scan-only',result['state'],flush=True)
            return
        import arepo_transport
        if missing:
            result['previous_attempt']=missing['time']
        if eligible:
            result['state']='review'
        else:
            result['state']='kept'
        write(item,result)
        print(slot, result['state'], flush=True)
        if not eligible:
            return
        choice=self.path/f'review-{slot:02}.json'
        deadline=time.monotonic()+240
        while self.valid(reader,token) and not choice.exists() and time.monotonic()<deadline:
            reader.stop_event.wait(1)
        if not self.valid(reader,token) or not choice.exists():
            write(item,dict(result,state='deferred'))
            return
        decision=load(choice)
        text=decision.get('text','').strip()
        if not text or (missing and text!=missing['text']) or any(decision.get(k)!=result[k] for k in ('thread','anchor','step')):
            write(item,dict(result,state='kept',note=decision.get('reason','')))
            return
        def permit():
            if (result['state']!='review' or cid in settings() or not self.valid(reader,token)
                    or context(snap)!=(plan,rows) or turns.check_target(driver.current_url)!=cid):
                return False
            result.update(state='unconfirmed',text=text)
            self.uncertain_threads.add(cid)
            write(item,result)
            return True
        try:
            if not self.valid(reader,token) or cid in settings() or context(snap)!=(plan,rows):
                write(item,dict(result,state='deferred'))
                return
            sent=arepo_transport.send_text(driver,reader,snap,text,permit)
            receipt=sent['messages'][-1]
            if (result['state']!='unconfirmed' or sent['thread_id']!=cid or sent['name']!=snap['name']
                    or sent['messages'][:-1]!=snap['messages'] or receipt['role']!='assistant'
                    or not re.fullmatch(r'mid\.\S+',receipt['id'])
                    or jobs.normalize_quote_text(receipt['content'])!=jobs.normalize_quote_text(text)):
                raise ValueError('Falta evidencia del envío')
            result.update(state='sent',receipt=receipt['id'],confirmed=time.time())
            write(item,result)
            self.uncertain_threads.discard(cid)
        except turns.Restricted:
            raise
        except Exception as error:
            if turns.restriction(str(error)):
                raise turns.Restricted('Restricción') from error
            if result['state']=='review':
                result['state']='deferred'
            result.update(error=str(error)[:180] if isinstance(error,arepo_transport.TransportError) else type(error).__name__)
            write(item,result)
        print(slot,result['state'],flush=True)

    def run(self,reader,driver):
        if not self.valid(reader):
            return
        driver.set_window_size(1450,1540)
        driver.get(INBOX_URL)
        WebDriverWait(driver,30).until(lambda d: turns.guard(d) or d.find_elements('css selector',THREAD_TITLE))
        turns.guard(driver)
        def inbox(d):
            u=urlsplit(d.current_url)
            return (u.scheme=='https' and u.netloc=='business.facebook.com'
                and u.path.rstrip('/')=='/latest/inbox/messenger'
                and parse_qs(u.query).get('asset_id')==[PAGE_ID])
        if not inbox(driver):
            raise ValueError('Bandeja distinta')
        reader.list_position(driver,0)
        time.sleep(2)
        resumed=self.pending_turns() if self.resume else []
        rows=([t for t,_ in resumed] if resumed else
              load(self.previous/'targets.json') if self.previous else first_rows(driver,self.capacity))
        # Longer shifts may require more than four windows of a virtualized list.
        # Stay inside the authorized time budget and stop at the end of the list.
        for _ in range(4 if self.scan_only else max(4,self.capacity) if self.timed else 4):
            if resumed or self.previous or len(rows)>=self.capacity or not self.valid(reader):
                break
            p=reader.list_position(driver)
            advanced=reader.list_position(driver,p['top']+p['height']*.65)
            time.sleep(.9)
            batch=first_rows(driver,self.capacity)
            before=len(rows)
            if not rows:
                rows=batch
            else:
                prior={(r['surface'],r['name']) for r in rows}
                overlap=any((r['surface'],r['name']) in prior for r in batch)
                if overlap:
                    rows.extend(r for r in batch if (r['surface'],r['name']) not in prior)
            if len(rows)==before and advanced['top']==p['top'] and not advanced.get('loading'):
                break
        reader.list_position(driver,0)
        if not rows or (not self.timed and len(rows)<LIMIT):
            print('Incomplete roster:',len(rows),flush=True)
            raise RuntimeError('Lista incompleta')
        targets=freeze(rows,len(rows) if self.previous and self.timed else self.capacity)
        if len({(t['name'],t['surface'],t['id'] if resumed else '') for t in targets})!=len(targets):
            raise RuntimeError('Filas repetidas')
        write(self.path/'targets.json',targets)
        print('Fixed targets:',len(targets), 'IDs:',sum(bool(t['id']) for t in targets),flush=True)
        prior_count=max([int(f.stem) for f in self.previous.glob('[0-9][0-9].json')],default=0) if self.previous else 0
        if resumed:
            prior_count=len(resumed)
        slots=range(1,min(100,self.capacity+prior_count)+1) if self.timed else range(1,len(targets)+1)
        for slot in slots:
            target=targets[slot-1] if slot<=len(targets) else None
            saved=self.previous/f'{slot:02}.json' if self.previous else None
            recovery=None
            if slot<=len(resumed):
                old=resumed[slot-1][1]
                recovery=dict(old,step=slot,previous_step=old['step'],previous_session=self.resume.name)
                write(self.path/f'{slot:02}.json',recovery)
            if saved and target and saved.exists():
                item=load(saved)
                if item.get('state')!='unverified':
                    if (item.get('step')!=slot or item.get('name')!=target['name']
                            or turns.check_target(item['url'])!=item['thread']):
                        raise ValueError('El registro anterior no pertenece al grupo.')
                    if self.timed:
                        write(self.path/saved.name,item)
                        if item.get('state') not in ('deferred','unconfirmed') or (item.get('text') and item.get('state')!='unconfirmed'):
                            self.seen.add(item['thread'])
                            self.seen_messages.add((item['thread'],item['anchor']))
                            continue
                        recovery=item
                    elif item.get('state')!='kept' or item.get('status')!='Revisar compra':
                        self.seen.add(item['thread'])
                        write(self.path/saved.name,item)
                        continue
                    target=dict(target,id=item['thread'],fixed_id=True)
            while self.valid(reader):
                with jobs.transaction() as db:
                    now=time.time()
                    if not queue.active(db,reader.owner):
                        return
                    db.execute('UPDATE meta_reader SET lease=? WHERE owner=?',(now+180,reader.owner))
                    gap=queue.state(db)['next_allowed_read_at']-now
                if gap<=0:
                    break
                reader.stop_event.wait(min(gap,10))
            if not self.valid(reader):
                return
            reader.excluded_ids=settings()
            with jobs.transaction() as db:
                token=queue.begin(db,reader.owner,'pilot',time.time())
            if not token:
                return
            ok=False
            try:
                if not inbox(driver) or not self.valid(reader,token):
                    return
                if self.timed and slot>prior_count and (not target or (slot>1 and (slot-1)%5==0)):
                    # Refresh the live inbox only in a reserved turn, so shorter
                    # lists cannot exhaust a long shift early.
                    reader.list_position(driver,0)
                    reader.stop_event.wait(.8)
                    if not self.valid(reader,token):
                        return
                    fresh=freeze(first_rows(driver,LIMIT))
                    if fresh:
                        prior={(t['name'],t['id']) for t in targets}
                        new=[t for t in fresh if (t['name'],t['id']) not in prior]
                        if target and new:
                            targets=targets[:slot-1]+tuple(new)+targets[slot-1:]
                        elif not target:
                            self.seen.clear()
                            targets+=tuple({'invalid':True,'name':'','id':'','surface':''}
                                           for _ in range(slot-1-len(targets)))+fresh
                        write(self.path/'targets.json',targets)
                        target=targets[slot-1]
                if not target:
                    continue
                snap=select(reader,driver,target,self.seen,reader.excluded_ids)
                if recovery and recovery['state']=='unconfirmed':
                    self.uncertain_threads.add(recovery['thread'])
                    if snap:
                        recovered=reconcile_only(recovery,snap)
                        proof=self.previous/f'absent-{slot:02}.json' if self.previous else None
                        if (proof and proof.exists() and verified_absence(recovered,snap,load(proof),time.time())
                                and self.valid(reader,token)):
                            self.uncertain_threads.discard(recovery['thread'])
                            self.handle(reader,driver,slot,snap,token,missing=recovered)
                        else:
                            if recovered['state']=='sent':
                                self.uncertain_threads.discard(recovery['thread'])
                                self.seen_messages.add((recovery['thread'],recovery['anchor']))
                            self.seen.add(snap['thread_id'])
                            write(self.path/f'{slot:02}.json',recovered)
                        ok=True
                elif snap:
                    self.handle(reader,driver,slot,snap,token)
                    ok=True
                elif not recovery:
                    write(self.path/f'{slot:02}.json',{'state':'unverified','step':slot})
            except (TimeoutException,StaleElementReferenceException) as exc:
                turns.guard(driver)
                if not recovery:
                    write(self.path/f'{slot:02}.json',{'state':'unverified','step':slot,'error':type(exc).__name__})
            finally:
                with jobs.transaction() as db:
                    queue.finish(db,reader.owner,token,time.time(),ok=ok)
                print('Processed',slot,'/',len(targets),flush=True)


def deadline_local(value):
    now=datetime.now()
    end=datetime.strptime(value,'%Y-%m-%dT%H:%M')
    if end.date()!=now.date() or end<=now:
        raise ValueError('Indica una hora futura de hoy. Una prueba no se programa para mañana.')
    return int(end.timestamp())


def run(path,until,previous=None,timed=False,*,scan_only=False,resume=None):
    path.mkdir(parents=True,exist_ok=False)
    pilot=Pilot(path,until,previous,timed,scan_only=scan_only,resume=resume)
    reader=MetaInboxReader()
    reader.incremental=True
    reader.pilot_once=pilot.run
    reader.check_once=None
    reader.excluded_ids=settings()
    with jobs.transaction() as db:
        queue.setup(db)
        s=queue.state(db)
        if (s['status'] not in ('stopped','error','paused') or s['owner'] or s['restriction_active']
                or s['dispatch'] or s['turn'] or s['next_allowed_read_at']>time.time()):
            raise RuntimeError('Lector no disponible.')
        reader.owner=queue.acquire(db,time.time(),pilot_until=until)
    try:
        reader.start([],None)
        # Independent of the browser, seller panel and any outstanding wait.
        while reader.thread.is_alive() and not reader.stop_event.is_set():
            remaining=min(pilot.limit-time.monotonic(),until-time.time())
            if remaining<=0 or pilot.stop.exists():
                break
            with jobs.transaction(read=True) as db:
                if not queue.active(db,reader.owner):
                    break
            reader.thread.join(min(remaining,2))
        if reader.thread.is_alive():
            reader.stop()
            reader.thread.join(65)
    finally:
        with jobs.transaction() as db:
            if queue.state(db)['owner']==reader.owner:
                queue.halt(db,'stopped','Fin del horario de prueba.' if time.time()>=until else 'Piloto cerrado.',reader.owner)
            state=queue.state(db)
        write(path/'closed.json',dict(status=state['status'],running=reader.thread.is_alive(),reason=state['pause_reason'],at=time.time()))
        print('Reader:', state['status'],state['pause_reason'], flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser()
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument('--attended',choices=['ten-messenger','timed-messenger'])
    mode.add_argument('--scan-only',action='store_true',help='Solo lectura de Messenger. No acepta decisiones de envío.')
    p.add_argument('session',type=str)
    p.add_argument('--prior',type=str)
    p.add_argument('--resume',type=str)
    p.add_argument('--until',required=True)
    args=p.parse_args()
    if not re.fullmatch(r'[a-z0-9_-]{6,45}',args.session):
        p.error('Nombre inválido')
    os.environ.update(AREPO_PILOT='0',AREPO_EMAIL_ENABLED='false',SE_OFFLINE='true')
    previous=None
    if args.scan_only and args.prior:
        p.error('No se pueden procesar envíos anteriores en modo de solo lectura.')
    if args.prior:
        if not re.fullmatch(r'[a-z0-9_-]{6,45}',args.prior):
            p.error('Nombre inválido')
        previous=ROOT/'reports'/args.prior
        count=len(load(previous/'targets.json'))
        if (load(previous/'closed.json')['status'] not in ('stopped','error','paused') or
                load(previous/'closed.json')['running'] or not 1<=count<=100 or
                (args.attended=='ten-messenger' and count!=LIMIT)):
            p.error('No se puede repetir una acción.')
    if args.resume and (args.prior or args.attended!='timed-messenger'
                        or not re.fullmatch(r'[a-z0-9_-]{6,45}',args.resume)):
        p.error('Turno de continuación inválido')
    run(ROOT/'reports'/args.session,deadline_local(args.until),previous,
        args.scan_only or args.attended=='timed-messenger',scan_only=args.scan_only,
        resume=ROOT/'reports'/args.resume if args.resume else None)
