"""One guarded delivery step on an existing Meta tab. No navigation or retries.

The dispatcher supplies a verified offer and owns the SQLite lease. A permit
commits the step before Enter; any later failure requires reconciliation.
"""
import base64
import io
import logging
import ipaddress
import re
import socket
import ssl
import time
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from PIL import Image, ImageOps
from selenium.webdriver.common.keys import Keys
from urllib3 import HTTPSConnectionPool, Timeout

import arepo_evidence
import arepo_public
import arepo_requests as jobs
import meta_turns
from scrappers.meta_inbox import COMPOSER, PAGE_ID, REGION, parse_conversation, validate_url


class TransportError(RuntimeError):
    pass


def _require(value, reason):
    if not value:
        raise TransportError(reason)


def _guard(driver, reader):
    _require(not reader.stop_event.is_set(), 'Lector detenido.')
    meta_turns.guard(driver)


def _await(driver, reader, check, timeout=20):
    deadline=time.monotonic()+timeout
    while True:
        _guard(driver,reader)
        result=check()
        if result:
            _guard(driver,reader)
            return result
        _require(time.monotonic()<deadline, 'Meta no confirmó el paso dentro del plazo.')
        reader.stop_event.wait(.4)


def _enter(driver, reader, editor, permit, verify):
    verify()
    _guard(driver,reader)
    _require(permit() is True, 'La reserva ya no autoriza el envío.')
    _require(not reader.stop_event.is_set(), 'Lector detenido.')
    editor.send_keys(Keys.ENTER)


def _write(driver, editor, text):
    _require(text.strip() and not re.search(r'[\x00-\x09\x0b-\x1f\ue000-\ue05d]', text),
             'Texto vacío o con teclas de control.')
    _require(not (editor.get_attribute('innerText') or '').strip(), 'Meta ya contiene un borrador.')
    editor.click()
    _require(driver.execute_script('return document.activeElement===arguments[0]',editor),
             'El campo de respuesta perdió el foco.')
    # Paste the entire approved text. No Enter for intermediate lines.
    driver.execute_cdp_cmd('Input.insertText',{'text':text})


def _same_text(editor, text):
    actual=(editor.get_attribute('innerText') or '').rstrip('\n')
    _require(actual==text.rstrip('\n') or (text.strip() and
             jobs.normalize_quote_text(actual)==jobs.normalize_quote_text(text)),
             'El borrador cambió antes del envío.')


def _editor(driver):
    editors=[e for e in driver.find_elements('css selector',COMPOSER) if e.is_displayed() and e.is_enabled()]
    _require(len(editors)==1,f'Se encontraron {len(editors)} editores de Messenger. Se requiere uno.')
    return editors[0]


def _live_chat(driver, reader, snapshot):
    _guard(driver,reader)
    url=driver.current_url
    params=parse_qs(urlsplit(url).query)
    thread=snapshot['thread_id']
    _require(thread.isdigit() and thread not in getattr(reader,'excluded_ids',())
             and urlsplit(url).netloc=='business.facebook.com'
             and params.get('thread_type',['FB_MESSAGE'])==['FB_MESSAGE']
             and params.get('mailbox_id',[PAGE_ID])==[PAGE_ID]
             and params.get('selected_item_id')==[thread] and validate_url(url)==thread
             and snapshot['page_id']==PAGE_ID and snapshot['name'].strip()
             and len(driver.find_elements('css selector',REGION))==1,'No se verificó el destinatario.')
    # The contact heading must come from the page, never a fallback name.
    current=parse_conversation(driver.page_source,url)
    _require(current['thread_id']==thread and current['name']==snapshot['name']
             and current.get('comment_ids',[])==snapshot.get('comment_ids',[])
             and driver.current_url==url,'El chat o el autor cambió.')
    ids=[m['id'] for m in current['messages']]
    _require(len(set(ids))==len(ids),'Hay identificadores de mensaje repetidos en Meta.')
    return current


def stable_snapshot(driver,reader,initial):
    """Re-read only the open tab before validating the full conversation in SQLite."""
    latest=initial
    for _ in range(5):
        reader.stop_event.wait(.45)
        current=_live_chat(driver,reader,initial)
        if current['messages']==latest['messages']:
            original=[m['id'] for m in initial['messages']]
            ids=[m['id'] for m in current['messages']]
            _require(original and [mid for mid in ids if mid in original]==original,
                     'El historial inicial perdió mensajes o cambió de orden.')
            return current
        latest=current
    raise TransportError('Messenger todavía está cargando el historial.')


def _signature_message(m):
    return (m['id'],m['role'],bool(m.get('image_attachment')),
            jobs.normalize_quote_text(m.get('content','')))


def _chat(driver, reader, snapshot, *, after=False):
    current=_live_chat(driver,reader,snapshot)
    old=snapshot['messages']
    now=current['messages']
    ids=[m['id'] for m in now]
    _require(old and old[0]['id'] in ids,'Falta el principio del historial verificado.')
    # Meta loads older messages above the anchor asynchronously. Never count
    # those as receipts, or accept gaps, reordered IDs or an unplanned reply.
    start=ids.index(old[0]['id'])
    _require(all(re.fullmatch(r'mid\.\S+',mid) for mid in ids[:start]),
             'Hay mensajes anteriores sin identificador real.')
    visible=now[start:]
    _require(len(visible)>=len(old),'Faltan mensajes del historial verificado.')
    for a,b in zip(old,visible):
        _require(a['id']==b['id'],'Cambió el orden del historial verificado.')
        _require(_signature_message(a)==_signature_message(b),
                 'Cambió el autor, texto o adjunto de un mensaje verificado.')
    _require(len(visible)<=len(old)+int(after),'Hay mensajes nuevos. Revisa el contexto antes de enviar.')
    return dict(current,messages=visible)


def _delivered(driver, reader, snapshot, text=None):
    current=_chat(driver,reader,snapshot,after=True)
    if len(current['messages'])==len(snapshot['messages']):
        return None
    last=current['messages'][-1]
    _require(last['role']=='assistant', 'El nuevo mensaje no es inequívocamente saliente.')
    if not re.fullmatch(r'mid\.\S+',last['id']):
        return None  # a temporary ID is not a receipt
    if text is None:
        _require(last.get('image_attachment') is True, 'Falta la foto saliente.')
    else:
        _require(not last.get('image_attachment')
                 and jobs.normalize_quote_text(last['content'])==jobs.normalize_quote_text(text),
                 'No coincide el texto enviado.')
    return current


def _preview(driver, editor):
    # Scope the attachment check to this composer, never to chat history.
    count=driver.execute_script(r"""
        let el=arguments[0];
        const field=el;
        // Meta renders the page avatar as the first child beside the
        // textbox. A thumbnail elsewhere (even a profile photo) is a draft.
        const avatar=im=>{
            const {width,height}=im.getBoundingClientRect();
            return im.parentElement.firstElementChild===im && im.nextElementSibling?.contains(field) &&
                im.getAttribute('alt')==='' && width>0 && width===height && width<=52 &&
                getComputedStyle(im).borderRadius==='50%' &&
                /^https:\/\/scontent[.a-z0-9-]*\.fbcdn\.net\/v\/t[\d.]+-1\//i.test(im.src);
        };
        for(let i=0; i<16; i++) {
            el=el.parentElement;
            if(!el || el===document.body || el.querySelector('[data-message-id]'))return -2;
            if(!el.matches('form,[role=form]') && !el.querySelector(
                'input[type=file],[aria-label="Enviar" i],[aria-label="Send" i],[aria-label*="Adjuntar" i],[aria-label*="Attach" i],'+
                '[aria-label*="Subir foto" i],[aria-label*="Add photo" i],[aria-label*="Agregar foto" i],[aria-label*="Upload photo" i]'))continue;
            if(el.querySelector('[role=alert],video,audio'))return -3;
            if(el.querySelectorAll('[contenteditable=true]').length!==1)return -4;
            if(el.querySelector('[aria-busy=true],[role=progressbar]'))return null;
            const remove=el.querySelectorAll('[aria-label*="Remove attachment" i],[aria-label*="Eliminar archivo" i],'+
                '[aria-label*="Quitar foto" i],[aria-label*="Remove photo" i],[aria-label*="Eliminar foto" i]');
            const imgs=[...el.querySelectorAll('img[src^="blob:"],img[src^="data:image/"],img[src*=".fbcdn.net/"]')]
                .filter(im=>!avatar(im));
            if(el.querySelector('[style*="blob:"],[style*="data:image/"]'))return -5;
            if(imgs.some(im=>!im.complete || !im.naturalWidth))return null;
            const files=[...el.querySelectorAll('input[type=file]')].reduce((s,f)=>s+f.files.length,0);
            if(files>imgs.length || remove.length>imgs.length)return -5;
            return imgs.length;
        }
        return -2;
    """,editor)
    if type(count) is int and count<0:
        # No DOM dumps, URLs, labels or customer content in diagnostics.
        try:
            stats=driver.execute_script("""
                let el=arguments[0], rows=[];
                for(let i=0;i<18;i++){
                    el=el.parentElement;
                    if(!el || el===document.body || el.querySelector('[data-message-id]'))break;
                    const counts=['[role=button],button','input[type=file]','img','[aria-label]',
                                  '[contenteditable=true]'].map(q=>el.querySelectorAll(q).length);
                    if(!i || counts.join()!==rows.at(-1).slice(1).join())rows.push([i,...counts]);
                }
                return rows;
            """,editor)
            if isinstance(stats,list) and all(type(n) is int for row in stats for n in row):
                logging.warning('Meta editor (nivel,botones,archivos,imágenes,etiquetas,campos) %s',stats)
        except Exception:
            pass
        raise TransportError({-2:'No se identificó el contenedor de adjuntos de Messenger.',
                              -3:'El editor contiene una alerta, video o audio.',
                              -4:'Hay varios campos en el contenedor de adjuntos.',
                              -5:'Los archivos del editor no coinciden con las vistas previas.'}
                             .get(count,'Bandeja de adjuntos ambigua.'))
    _require(count is None or type(count) is int and count in (0,1), 'No se pudo verificar la bandeja de adjuntos.')
    return count


def send_text(driver, reader, snapshot, text, permit):
    _chat(driver,reader,snapshot)
    _require(not any(m['role']=='assistant' and jobs.normalize_quote_text(m['content'])==jobs.normalize_quote_text(text)
                     for m in snapshot['messages']), 'Existe un mensaje idéntico. Verifica el comprobante.')
    editor=_editor(driver)
    _require(_preview(driver,editor)==0,'Ya existe un adjunto en el editor.')
    _write(driver,editor,text)
    def verify():
        _chat(driver,reader,snapshot)
        _require(_editor(driver)==editor and _preview(driver,editor)==0,'Cambió el editor o sus adjuntos.')
        _same_text(editor,text)
    _enter(driver,reader,editor,permit,verify)
    return _await(driver,reader,lambda: _delivered(driver,reader,snapshot,text))


IMAGE_HOSTS=('mlstatic.com','buscalibre.com','amazon.com','media-amazon.com','ssl-images-amazon.com',
             'abebooks.com','shopify.com','gandhi.com.mx','gandhi.vtexassets.com','libreriavalhalla.com',
             'libreroenandanzas.com','tobeiradeoza.gal','patricksrarebooks.com','porrua.mx','worldofbooks.com')
MAX_BYTES=8*1024*1024


def _image(url):
    """Download one catalog image, with the checked public IP pinned through TLS."""
    u=urlsplit(url)
    host=u.hostname or ''
    _require(u.scheme=='https' and u.netloc in (host,host+':443') and not u.fragment
             and len(url)<=4096 and not re.search(r'[\s\\\x00-\x1f]',url)
             and any(host==h or host.endswith('.'+h) for h in IMAGE_HOSTS),
             'Origen de imagen no autorizado.')
    addresses=socket.getaddrinfo(host,443,socket.AF_INET,socket.SOCK_STREAM)
    ips=[ipaddress.IPv4Address(item[4][0]) for item in addresses]
    _require(ips and all(ip.is_global and not ip.is_multicast for ip in ips),'Origen de imagen no público.')
    deadline=time.monotonic()+15
    data=bytearray()
    with HTTPSConnectionPool(str(ips[0]),443,server_hostname=host,assert_hostname=host,
                             cert_reqs=ssl.CERT_REQUIRED,timeout=Timeout(connect=4,read=5)) as pool:
        target=(u.path or '/')+('?' + u.query if u.query else '')
        response=pool.urlopen('GET',target,headers={'Host':host,'Accept-Encoding':'identity'},
                              preload_content=False,redirect=False,retries=False)
        with response:
            mime=response.headers.get('Content-Type','').split(';')[0].strip().lower()
            _require(response.status==200 and mime in ('image/jpeg','image/png','image/webp')
                     and response.headers.get('Content-Encoding','identity')=='identity'
                     and int(response.headers.get('Content-Length','0'))<=MAX_BYTES,
                     'Respuesta de imagen no válida.')
            for chunk in response.stream(65536,decode_content=False):
                _require(len(data)+len(chunk)<=MAX_BYTES and time.monotonic()<deadline,
                         'La imagen excede el tiempo o tamaño permitido.')
                data.extend(chunk)
    with Image.open(io.BytesIO(data),formats=('JPEG','PNG','WEBP')) as image:
        _require(image.get_format_mimetype()==mime and min(image.size)>=120
                 and image.width*image.height<=20_000_000 and not getattr(image,'is_animated',False),
                 'La imagen no es una fotografía válida.')
        # Re-encode to drop arbitrary metadata, active content and trailing bytes.
        out=io.BytesIO()
        ImageOps.exif_transpose(image).convert('RGB').save(out,format='JPEG',quality=93)
        _require(out.tell()<=MAX_BYTES,'La foto preparada es demasiado grande.')
        return out.getvalue()


def send_photo(driver,reader,snapshot,image_url,permit):
    _chat(driver,reader,snapshot)
    data=_image(image_url)
    _chat(driver,reader,snapshot)
    editor=_editor(driver)
    _same_text(editor,'')
    _require(_preview(driver,editor)==0,'Ya existe un adjunto en el editor.')
    editor.click()
    # Paste only into the chosen field; never change the system clipboard.
    _require(driver.execute_script("""
        const field=arguments[0];
        if(document.activeElement!==field)return false;
        const bytes=Uint8Array.from(atob(arguments[1]),c=>c.charCodeAt(0));
        const transfer=new DataTransfer();
        transfer.items.add(new File([bytes],'libro.jpg',{type:'image/jpeg'}));
        field.dispatchEvent(new ClipboardEvent('paste',{clipboardData:transfer,bubbles:true,cancelable:true}));
        return true;
    """,editor,base64.b64encode(data).decode('ascii')) is True, 'No se pudo preparar el adjunto.')
    _await(driver,reader,lambda: _preview(driver,editor)==1,timeout=10)
    def verify():
        _chat(driver,reader,snapshot)
        _require(_editor(driver)==editor and _preview(driver,editor)==1,'Cambió el editor o la foto.')
        _same_text(editor,'')
    _enter(driver,reader,editor,permit,verify)
    return _await(driver,reader,lambda: _delivered(driver,reader,snapshot))


PAGE_NAME='los libros de la buena memoria'


def _control(driver, cid, author, action):
    # A top-level composer or reply to someone else is never a substitute.
    element=driver.execute_script(r"""
        const [id,author,action,page]=arguments;
        const articles='[role="article"],article,[data-commentid],[data-comment-id]';
        const visible=e=>e.getClientRects().length && !e.closest('[aria-hidden=true],[aria-disabled=true]');
        const targets=new Set();
        for(const a of document.querySelectorAll('a[href*="comment_id"]')){
            const p=new URL(a.href).searchParams;
            if(p.getAll('comment_id').join()!==id || p.has('reply_comment_id')
                || p.getAll('id').join()!=='100064161546206')continue;
            const article=a.closest(articles);
            if(article && visible(article))targets.add(article);
        }
        if(targets.size!==1)return null;
        const [root]=targets;
        const norm=s=>(s||'').trim().replace(/\s+/g,' ').toLowerCase();
        if(action==='open'){
            const buttons=[...root.querySelectorAll('button,[role=button]')].filter(e=>
                visible(e) && e.closest(articles)===root && !e.closest('a[href]') &&
                ['responder','reply'].includes(norm(e.innerText)));
            return buttons.length===1 ? buttons[0] : null;
        }
        const scope=root.parentElement;
        const fields=[...scope.querySelectorAll('[contenteditable=true][role=textbox]')].filter(visible);
        if(fields.length!==1)return null;
        const [editor]=fields;
        const label=norm(editor.getAttribute('aria-label'));
        const inside=editor.closest(articles)===root;
        const target=['responder a '+norm(author),'reply to '+norm(author)].includes(label);
        if(!inside && !target)return null;
        const form=editor.closest('form,[role=form]')||editor.parentElement.parentElement;
        const sender=[editor,...form.querySelectorAll('[aria-label]')].filter(visible).map(e=>
            norm(e.getAttribute('aria-label'))).filter(s=>/^(responder como|reply as|comentar como|comment as) /.test(s));
        if(!sender.length || sender.some(s=>s.replace(/^(responder como|reply as|comentar como|comment as) /,'')!==page))return null;
        if(form.querySelector('img[src^="blob:"],video,[role=progressbar],[aria-busy=true]'))return null;
        return editor;
    """,cid,author,action,PAGE_NAME)
    if element is None and action=='editor':
        return None
    _require(element and element.is_displayed() and element.is_enabled(),
             'No se confirmó el botón o la identidad de la librería en la respuesta pública.')
    return element


def _thread(driver,reader,cid):
    _guard(driver,reader)
    url=driver.current_url
    _require(arepo_evidence.permalink(url) and parse_qs(urlsplit(url).query).get('comment_id')==[cid]
             and 'fb-'+cid not in getattr(reader,'excluded_ids',()),'No se verificó el hilo público.')
    snap=arepo_public.snapshot(driver,cid)
    _require(snap.get('html') and not any(snap.get(k) for k in ('missing','incomplete','expand'))
             and url==driver.current_url,'Lectura incompleta del comentario.')
    markup=BeautifulSoup(snap['html'],'html.parser')
    for draft in markup.select('[contenteditable="true"][role="textbox"]'):
        draft.decompose()
    items=arepo_evidence.parse_comments(str(markup),10000)
    return [item for item in items if item[0]==cid or item[1]==cid]


def _signature(items):
    return {key:(parent,author,arepo_public.plain(body),own) for key,parent,author,body,own in items}


def _known(cid,author):
    with jobs.transaction(read=True) as db:
        rows=db.execute('SELECT id,parent,author,body,own FROM ad_comments WHERE id=? OR parent=?',
                        (cid,cid)).fetchall()
    roots=[r for r in rows if r['id']==cid and not r['own'] and not r['parent']]
    _require(len(roots)==1 and author.strip() and roots[0]['author']==author,
             'No coincide el autor del comentario original.')
    return _signature(rows)


def send_public(driver,reader,cid,author,text,permit):
    _guard(driver,reader)
    _require(cid.isdigit() and jobs.normalize_quote_text(text),'Falta comentario o texto.')
    known=_known(cid,author)
    def unchanged():
        _require(_signature(_thread(driver,reader,cid))==known==_known(cid,author),
                 'El comentario o sus respuestas cambiaron.')
    unchanged()
    _control(driver,cid,author,'open').click()
    editor=_await(driver,reader,lambda: _control(driver,cid,author,'editor'),timeout=5)
    _write(driver,editor,text)
    def verify():
        unchanged()
        _require(_control(driver,cid,author,'editor')==editor,'Cambió el editor de la respuesta.')
        _same_text(editor,text)
    _enter(driver,reader,editor,permit,verify)

    def receipt():
        items=_thread(driver,reader,cid)
        visible=_signature(items)
        _require(known.items()<=visible.items(),'Cambió el hilo durante la publicación.')
        added=[row for row in items if row[0] not in known]
        if not added:
            return None
        key,parent,sender,body,own=added[0]
        _require(len(added)==1 and key.isdigit() and parent==cid and own
                 and sender.casefold()==PAGE_NAME,'No se verificó la respuesta propia al comentario.')
        expected=jobs.normalize_quote_text(text)
        rendered=jobs.normalize_quote_text(body)
        _require(rendered.count(expected)==1 and re.fullmatch(
            r'(?:\s+Me gusta Responder(?: Ocultar)?)?',rendered.partition(expected)[2],re.I),
            'No coincide la cotización publicada.')
        return items
    return _await(driver,reader,receipt)
