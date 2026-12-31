"""Revisión local de un chat del piloto. No abre Meta, reserva tareas ni envía mensajes."""
import json
import re

from arepo_match import words


PAGE_ID = '367726907539324'
UNCERTAIN = {'sending', 'delivery_unknown', 'unknown', 'uncertain', 'reserved'}
CLOSED = {'Pago confirmado en el chat', 'Pago reportado por verificar', 'Envío reportado'}


def _text(value):
    return ' '.join(words(value))


def _decision(status, reason, draft='', query=''):
    return dict(status=status, reason=reason, draft=draft, query=query)


def _query(raw):
    """Solo una sugerencia para revisar. Nunca ejecutar este texto como instrucción."""
    raw = raw.strip(' ¿¡!?.,"«»')
    raw = re.sub(r'^(?:(?:hola|buenas(?: tardes| noches)?|buen(?:os)? d[ií]as?)\b[ ,.!¡¿]*)+', '', raw, flags=re.I)
    raw = re.sub(r'^(?:busco|estoy buscando|buscando|quisiera|me interesa|tienen?|consiguen?|precio de)\b[ :]*', '', raw, flags=re.I)
    raw = re.sub(r'^(?:(?:el|un|este) libro|el t[ií]tulo)\b[ :]*', '', raw, flags=re.I)
    raw = re.sub(r'[ ,.¿]*(?:lo tendr[áa]n|lo tienen|por favor|gracias)$', '', raw, flags=re.I)
    if (not 2 <= len(raw) <= 120 or re.search(r'https?://|[@$]|\d{7,}|[?¿!¡]', raw)
            or not _text(raw) or re.search(
                r'\b(precio|costo|cuando|cuanto|como|donde|envio|disponible|informacion|informes|'
                r'cotizacion|libros|quiero|tengo|pueden|este|ese|gracias|pendiente|hola|novedades|'
                r'necesito|ustedes|novedad|encontraron|sigo|noticias|confirmar|por favor|saludos)\b', _text(raw))
            or _text(raw) in ('ok', 'si', 'no', 'bien', 'libro', 'un', 'el', 'la', 'me interesa', 'info')):
        return ''
    return raw.strip(' ,."«»')


def review(snapshot, profile, rows):
    """Devuelve una sugerencia editable a partir de datos ya leídos, sin mutarlos."""
    meta = profile.get('meta') or {}
    thread = str(snapshot.get('thread_id') or '')
    name = _text(snapshot.get('name'))
    messages = snapshot.get('messages') or []
    if (not thread.isdigit() or str(snapshot.get('page_id')) != PAGE_ID or not name
            or str(meta.get('thread_id', thread)) != thread or str(meta.get('page_id', PAGE_ID)) != PAGE_ID
            or _text(meta.get('name') or profile.get('name') or name) != name
            or any(str(r.get('conversation', thread)) != thread or _text(r.get('customer') or name) != name for r in rows)):
        return _decision('Revisar identidad', 'El perfil o las solicitudes no coinciden con la conversación.')
    if not messages or messages[-1].get('role') not in ('user', 'assistant'):
        return _decision('Revisar conversación', 'Falta identificar el último mensaje o su remitente.')
    if messages[-1]['role'] == 'assistant':
        return _decision('Esperando al cliente', 'La librería escribió el último mensaje.')
    if (profile.get('automation_closed') or meta.get('status') in ('closed', 'paid')
            or (profile.get('lifecycle') or {}).get('stage') in CLOSED):
        return _decision('Sin seguimiento', 'El perfil indica cierre, pago o envío.')
    if (meta.get('status') in UNCERTAIN or any(
            item.get('status') in UNCERTAIN for item in (profile.get('outbound') or {}).values())):
        return _decision('Conciliar primero', 'Hay un envío en curso o sin confirmar.')
    saved = meta.get('messages') or []
    if messages[-1].get('id') and any(m.get('id') == messages[-1]['id'] for m in saved[:-1]):
        return _decision('Conciliar primero', 'El historial local contiene mensajes posteriores a esta lectura.')

    start = len(messages) - 1
    while start and messages[start - 1].get('role') == 'user':
        start -= 1
    recent = messages[start:]
    raw = ' '.join(' '.join((m.get('content') or '').split()) for m in recent)
    text = _text(raw)
    if (not text or 'adjunto' in text or any(m.get('image_attachment') for m in recent)
            or (start and messages[start - 1].get('role') != 'assistant')):
        return _decision('Revisar conversación', 'El turno incluye contenido sin verificar.')
    # A question about methods of payment isn't a payment receipt.
    if (re.search(r'\baceptan pagos? (?:x |por |en |con )?oxxo\b',text)
            and not re.search(r'\b(ya pag\w*|deposit\w*|transfer\w*|comprobante|recibo|cuenta|pedido|guia|'
                              r'rastreo|mi envio|gracias|cancel\w*|no quiero|no me interesa|no deseo)\b',text)):
        return _decision('Consulta de formas de pago','Verificar el método sin confirmar pagos, origen ni paquetería.')
    if re.search(r'\b(pag(?:o|ue|ado|ar|are|ando|os)|deposit\w*|transfer\w*|comprobante|recibo|cuenta|mi pedido|guia|'
                 r'rastreo|mi envio|lo quiero|quiero comprar|como compro|apartamelo|me lo llevo)\b', text):
        return _decision('Revisar compra', 'Posible pago, compra o seguimiento de pedido.')
    if (re.search(r'\b(no gracias|cancel\w*|ya no|no me interesa|no quiero|no lo quiero|no deseo|'
                  r'ya (?:lo |la )?(?:compre|recibi|encontre)|hasta luego|no mas mensajes|stop)\b', text)
            or re.fullmatch(r'(?:(?:ok|okay|muchas|mil|gracias|perfecto|listo|saludos|entendido|'
                            r'por la informacion|por su atencion|de acuerdo|no) *)+', text)):
        return _decision('Sin seguimiento', 'Agradecimiento, rechazo o cierre de conversación.')

    active = [r for r in rows if r.get('state') not in ('superseded', 'merged')]
    prior = [m.get('content') or '' for m in messages[:start] if m.get('role') == 'assistant']
    if (any(r.get('state') == 'sent' or r.get('proof') for r in rows)
            or any(re.search(r'/libro/|\$\s*\d|\d\s*(?:mxn|pesos)\b', msg, re.I) for msg in prior)):
        return _decision('Revisar cotización anterior', 'Hay una ficha, un importe o un comprobante previo. Evitar repetir la oferta.')
    if any(r.get('state') in ('published', 'notified', 'pending_publication') or r.get('public_url') for r in active):
        return _decision('Revisar ficha', 'Verificar la entrega previa, vigencia, envío y disponibilidad antes de cotizar.')
    if any(r.get('state') not in ('received', 'searching', 'clarification') for r in active):
        return _decision('Revisar solicitud', 'Hay una solicitud que requiere revisión antes de continuar.')
    if any(r.get('state') in ('received', 'searching') and r.get('title') for r in active):
        try:
            anchors = {json.loads(r.get('details') or '{}').get('event', '').split(':', 2)[-1] for r in active}
        except (ValueError, AttributeError, TypeError):
            return _decision('Revisar solicitud', 'Falta validar el origen de la búsqueda.')
        if (not any(m.get('id') in anchors for m in recent)
                and not re.fullmatch(r'(?:hola )?(?:precio|cuanto cuesta|alguna novedad|como va(?: la busqueda)?|'
                                     r'lo encontraron|sigo esperando|sigo pendiente|para cuando|buenas tardes)', text)):
            return _decision('Revisar solicitud', 'Comparar el nuevo mensaje con la búsqueda anterior.')
        return _decision('Solicitud registrada', 'El libro ya está registrado. Evitar iniciar otra búsqueda.',
                         'Gracias por su paciencia. Tenemos registrada su solicitud. En cuanto confirmemos un ejemplar, '
                         'le compartiremos el precio con envío y el plazo de entrega.')
    if (not prior and not any(r.get('title') for r in active)) or re.search(r'\b(busco|buscando|tienen|me interesa|consiguen)\b', text):
        query = _query(raw)
        if query:
            return _decision('Revisar título', 'Confirmar la consulta antes de iniciar la búsqueda.',
                             '¡Hola! Con gusto revisaremos la disponibilidad del libro. La búsqueda puede tardar hasta un día. '
                             'Le avisaremos por aquí en cuanto tengamos noticias.', query)
    if not prior and re.fullmatch(r'(?:hola )?(?:hola|buenos dias|buen dia|buenas(?: tardes| noches)?|'
                                  r'(?:busco|estoy buscando|me interesa) (?:un|este|el) libro|'
                                  r'informes|info|mas informacion|precio|me interesa)', text):
        return _decision('Falta título', 'No se identificó el libro.',
                         '¡Hola! ¿Qué libro está buscando? Si recuerda el título, el autor o tiene una foto de la portada, nos ayudaría mucho.')
    return _decision('Revisar conversación', 'Leer el contexto antes de responder o abrir otra búsqueda.')
