"""Facebook thread safety gates. Only an observed outgoing reply is proof."""
import re
import time
from urllib.parse import urlparse,parse_qs
from fastapi import HTTPException
from arepo_match import words
from arepo_requests import normalized


def reject(code,message):
    raise HTTPException(409,f'[{code}] {message}',headers={'X-Arepo-Reason':code})


def plain(text):
    # Remove UI metadata only. Keep prices, links and all customer instructions.
    text=normalized(text)
    text=re.sub(r'^.{1,100}? · (?:\w+, \d+ de \w+ de \d{4} a las \d+:\d+ ?[ap]m )?(?:\d+ (?:minutos?|horas?|dias?|semanas?|min|h|d|sem) |ayer |hoy )?(?:· autor )?','',text)
    return re.split(r'\bme gusta responder\b',text)[0].strip()


def includes(body,title):
    needle=' '.join(words(title))
    return bool(needle) and ' '+needle+' ' in ' '+' '.join(words(body))+' '


def check_dialog(source,replies):
    reason=r'\b(pago|pague|pagado|deposito|transferencia|cancel\w*|vendido|cerrado|compre|rechazo|agotado|otra edicion|otro libro|no (?:gracias|me interesa|quiero|lo necesito|esta disponible)|ya (?:no|lo tengo|lo encontre))\b'
    if re.search(reason,plain(source['body'])):
        reject('intent_changed','Revisa pago, cierre o cambio de solicitud.')
    confirmations={'si','si gracias','asi es','correcto','si es ese','exactamente'}
    confirmed=any(not r['own'] and normalized(r['author'])==normalized(source['author'])
        and ' '.join(words(plain(r['body']))).removeprefix('los libros de la buena memoria ') in confirmations for r in replies)
    for r in replies:
        text=plain(r['body'])
        if not r['own'] and normalized(r['author'])!=normalized(source['author']):
            reject('identity_mismatch','Hay otra persona en el hilo.')
        if re.search(reason,text):
            reject('intent_changed','Hay indicios de pago, cierre o cambio de pedido.')
        if re.search(r'\$|https?://|\b(mxn|pesos|importe|total|precio final)\b|\b\d{3,}\b',text):
            reject('prior_reply','Hay un precio, enlace o importe anterior. Verifica la ficha y la respuesta.')
        if r['own']:
            if re.search(r'\b(messenger|privado|inbox|mensaje directo)\b',text):
                reject('private_context','Verifica primero el contacto privado.')
            if (confirmed and len(replies)==2 and re.search(r'\b(se refiere a|es el libro|es la edicion)\b',text)
                    and '?' in text and not re.search(r'\b(disponible|enviado|agotado)\b',text)):
                continue
            if (re.fullmatch(r'(hola|buen[ao]s? (dias?|tardes|noches))(\s+\w+)?',' '.join(words(text)))
                    or re.search(r'\b(registramos|recibimos|anotamos|buscaremos|con gusto buscamos|continuaremos buscando|seguiremos buscando|comenzaremos|estamos buscando|iniciaremos|iniciamos|estamos revisando|estamos verificando)\b',text)
                    and not re.search(r'[?¿]|\b(encontramos|disponible|confirmado|enviado|entregado)\b',text)):
                continue
        else:
            answer=' '.join(words(text)).removeprefix('los libros de la buena memoria ')
            if answer in confirmations or answer in ('hola','si','si gracias','de acuerdo','perfecto','precio','cuanto cuesta','cuando llega','muchas gracias','gracias'):
                continue
        reject('context_review','Hay una respuesta que necesita revisión de contexto.')


def snapshot(driver,cid):
    # Limit expansion to the group containing this exact root. Never interact with reply editors.
    return driver.execute_script(r"""
    const id=arguments[0], selector='[role="article"],article,[data-commentid],[data-comment-id]';
    const roots=new Set(), fragments=new Set();
    for(const a of document.querySelectorAll('a[href*="comment_id"]')){
      const p=new URL(a.href).searchParams;
      if(p.get('comment_id')!==id || p.getAll('comment_id').length!==1)continue;
      const el=a.closest(selector); if(!el)continue;
      if(!p.has('reply_comment_id')) roots.add(el);
      fragments.add(el);
    }
    if(!roots.size)return {missing:true};
    const root=[...roots][0], group=root.parentElement?.parentElement||root;
    const html=[];
    for(const el of fragments){
      const copy=el.cloneNode(true);copy.setAttribute('role','article');
      for(const child of copy.querySelectorAll(selector))child.setAttribute('role','article');
      for(const a of copy.querySelectorAll('a[href]'))a.href=new URL(a.getAttribute('href'),document.baseURI).href;
      html.push(copy.outerHTML);
    }
    for(const b of group.querySelectorAll('[role=button],button,a:not([href])')){
      if(!b.getClientRects().length)continue;
      const t=(b.innerText||b.getAttribute('aria-label')||'').trim();
      if(/^(?:(?:ver|mostrar|view|see|show) )?(?:\d+ )?(?:más |more |previous |other )?(?:respuestas?|repl(?:y|ies))(?: anteriores| más| more)?$/i.test(t)
           && !/^(reply|responder)$/i.test(t))return {expand:b,label:t};
      if(/^(ver más|see more)$/i.test(t)&&fragments.has(b.closest(selector)))return {expand:b,label:t};
      if(/^(ver|mostrar|view|see|show).*(respuestas?|replies)/i.test(t))return {incomplete:true};
    }
    return {html:html.join('')};
    """,cid)


def read(driver,url,cid,parse,guard=None):
    driver.get(url)
    end=time.monotonic()+18
    last=None
    expected=0
    clicked=False
    while time.monotonic()<end:
        if guard:
            guard(driver)
        current=urlparse(driver.current_url)
        params=parse_qs(current.query)
        if (current.scheme!='https' or current.hostname not in ('www.facebook.com','facebook.com','m.facebook.com','business.facebook.com')
                or params.get('comment_id',[cid])!=[cid] or 'reply_comment_id' in params
                or params.get('id',['100064161546206'])!=['100064161546206']
                or current.path.startswith(('/login','/checkpoint'))):
            reject('redirect','Facebook redirigió a otra cuenta, sesión o comentario.')
        snap=snapshot(driver,cid)
        if snap.get('missing'):
            last=None
            time.sleep(.4)
            continue
        if snap.get('incomplete'):
            reject('thread_incomplete','Hay respuestas ocultas que no se pudieron desplegar.')
        if snap.get('expand'):
            n=re.search(r'\d+',snap['label'])
            expected=max(expected,int(n[0]) if n else int('resp' in snap['label'].lower() or 'repl' in snap['label'].lower()))
            snap['expand'].click()
            clicked=True
            last=None
            time.sleep(1)
            continue
        items=[m for m in parse(snap['html'],10000) if m[0]==cid or m[1]==cid]
        if not any(m[0]==cid and not m[1] and not m[4] for m in items):
            reject('extraction_failed','Falta el comentario original o su autor.')
        if len(items)-1>=expected and items==last:
            return items
        last=items
        time.sleep(.7)
    if clicked or last:
        reject('thread_incomplete','No se pudieron verificar todas las respuestas.')
    reject('selector_missing','Facebook no mostró el comentario con el ID solicitado.')
