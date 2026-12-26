"""Análisis local de conversaciones: no envía el historial a ningún modelo."""
import hashlib
import html
import json
import re
import threading
from collections import Counter
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


PATTERNS = {
    'Búsqueda de libros': r'\b(busco|buscando|tienen|tendrá|tendran|conseguir|libro)\b',
    'Compra y pago': r'\b(comprar|compra|pagar|pago|transferencia|oxxo|paypal|pedido)\b',
    'Entrega y envío': r'\b(envío|envio|entrega|tarda|llega|paquetería|guía|guia)\b',
    'Precio': r'\b(precio|cuánto cuesta|cuanto cuesta|costo|total)\b',
    'Recomendaciones': r'\b(recomendaci[oó]n|recomendaciones|suscrib|suscrip|cancelar)\b',
}
_report_lock = threading.Lock()


def lifecycle(messages):
    incoming = [m.get('content', '') for m in messages if m.get('role') == 'user']
    outgoing = [m.get('content', '') for m in messages if m.get('role') == 'assistant']
    customer_text = '\n'.join(incoming)
    latest = incoming[-1] if incoming else ''
    # Las preguntas sobre pagos y las instrucciones del vendedor no prueban una venta.
    payment_reported = bool(re.search(r'\b(ya\s+(?:le\s+)?pagu[eé]|(?:ya\s+)?(?:hice|realic[eé])\s+(?:el\s+|la\s+)?(?:pago|transferencia|dep[oó]sito))\b', customer_text, re.I))
    def confirmed(text):
        match = re.search(r'\b(?:recibimos|recib[ií])\s+(?:su\s+|el\s+|tu\s+)?pago\b|^\s*(?:pago recibido|pago confirmado)\b', text, re.I)
        return bool(match and not re.search(r'\b(cuando|si|una vez que)\b', text[max(0, match.start()-30):match.start()], re.I))
    payment_confirmed = any(confirmed(m) for m in outgoing)
    shipped = any(re.search(r'\b(?:ya\s+(?:fue|est[aá])\s+enviado|(?:su|tu)\s+pedido\s+(?:ya\s+)?fue\s+enviado)\b', m, re.I) for m in outgoing)
    purchase_intent = bool(re.search(r'\b(?:quiero comprar|me interesa|c[oó]mo (?:lo |le )?(?:compro|pago)|proceso de compra|hacer (?:el |mi )?pedido)\b', latest, re.I))
    if shipped:
        stage, action = 'Envío reportado', 'Revisar recepción y ofrecer ayuda con la entrega.'
    elif payment_confirmed:
        stage, action = 'Pago confirmado en el chat', 'Confirmar los datos necesarios y el estado del envío.'
    elif payment_reported:
        stage, action = 'Pago reportado por verificar', 'Verificar el comprobante antes de confirmar la compra.'
    elif purchase_intent:
        stage, action = 'Compra por concretar', 'Confirmar opción, disponibilidad, entrega y total; acompañar el pedido.'
    elif incoming:
        stage, action = 'Atención y búsqueda', 'Identificar la solicitud actual y presentar opciones verificadas.'
    else:
        stage, action = 'Sin solicitud registrada', 'Esperar el mensaje del cliente.'
    return {'stage': stage, 'next_action': action, 'payment_reported': payment_reported,
            'payment_confirmed': payment_confirmed, 'shipped': shipped, 'purchase_intent': purchase_intent}


def analyze_conversations(data):
    conversations = [(p.get('name', ''), p['meta'].get('messages', []), p['meta'].get('history_complete', False))
                     for p in data.get('clients', {}).values() if p.get('meta')]
    conversations.extend((c.get('client_name', ''), c.get('messages', []), False)
                         for c in data.get('conversations', []) if not c.get('id', '').startswith('meta-'))
    topics, stages = Counter(), Counter()
    inbound = outbound = formal = informal = complete = 0
    reported = confirmed = shipped = 0
    digest = hashlib.sha256()
    for _, messages, full in conversations:
        complete += bool(full)
        # Las consultas manuales incluyen borradores: solo Meta aporta evidencia de ventas.
        actual = bool(messages and 'id' in messages[0])
        state = lifecycle(messages if actual else [m for m in messages if m.get('role') == 'user'])
        stages[state['stage']] += 1
        reported += state['payment_reported']
        confirmed += state['payment_confirmed']
        shipped += state['shipped']
        for message in messages:
            text = message.get('content', '')
            digest.update((message.get('id', '') + text).encode('utf-8'))
            if message.get('role') == 'user':
                inbound += 1
                for label, pattern in PATTERNS.items():
                    if re.search(pattern, text, re.I): topics[label] += 1
            elif message.get('role') == 'assistant':
                outbound += 1
                formal += bool(re.search(r'\b(usted|le comparto|le ayudamos|su pedido|le comento)\b', text, re.I))
                informal += bool(re.search(r'\b(te comparto|te ayudamos|tu pedido|tú)\b', text, re.I))
    recommendations = [
        'Saludar una sola vez, explicar brevemente el servicio y avisar que comenzará la búsqueda.',
        'Buscar después del saludo aprobado y mostrar hasta tres opciones verificadas; distinguir alternativas relacionadas.',
        'Indicar precio total, entrega y estado del ejemplar sin inventar existencias ni promesas de reserva.',
        'Cerrar con una pregunta amable sobre la opción preferida y ofrecer acompañamiento para hacer el pedido.',
        'Ante intención de compra, confirmar opción y total antes de pedir datos de envío o pago.',
        'Distinguir intención de compra, pago reportado, pago confirmado y envío: no inferir ventas por una pregunta.',
        'Solicitar consentimiento para recomendaciones y respetar CANCELAR; revisar y aprobar cada envío.',
    ]
    return {'updated_at': datetime.now(timezone.utc).isoformat(), 'corpus_hash': digest.hexdigest(),
            'conversations': len(conversations), 'complete_meta_histories': complete,
            'messages': inbound + outbound, 'customer_messages': inbound, 'business_messages_and_drafts': outbound,
            'topics': dict(topics.most_common()), 'stages': dict(stages), 'payments_reported': reported,
            'payments_confirmed_in_chat': confirmed, 'shipments_reported_in_chat': shipped,
            'tone': 'cercano y respetuoso, usando usted' if formal >= informal else 'cercano, con trato de tú',
            'recommendations': recommendations,
            'method': 'Reglas locales, sin enviar historiales completos a LM Studio. Los pagos y envíos son indicios textuales, no conciliación bancaria. Solo se cubre el historial que Meta permitió cargar; adjuntos y audio no se transcriben automáticamente.'}


def write_report(data, folder):
    with _report_lock:
        return _write_report(data, folder)


def _write_report(data, folder):
    result = analyze_conversations(data)
    folder.mkdir(parents=True, exist_ok=True)
    temporary = folder / 'customer_insights.json.tmp'
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(folder / 'customer_insights.json')
    esc = lambda value: html.escape(str(value))
    stats = ''.join(f'<article><strong>{esc(result[key])}</strong><span>{label}</span></article>' for key,label in [
        ('conversations','Conversaciones importadas'), ('messages','Mensajes leídos'),
        ('complete_meta_histories','Historiales que alcanzaron el inicio'), ('payments_confirmed_in_chat','Pagos confirmados en el texto')])
    topics = ''.join(f'<tr><td>{esc(label)}</td><td>{number}</td></tr>' for label,number in result['topics'].items())
    stages = ''.join(f'<li>{esc(label)}: <strong>{number}</strong></li>' for label,number in result['stages'].items())
    advice = ''.join(f'<li>{esc(text)}</li>' for text in result['recommendations'])
    local_time = datetime.fromisoformat(result['updated_at']).astimezone(ZoneInfo('America/Mexico_City')).strftime('%d/%m/%Y %H:%M')
    content = f'''<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Informe de atención · Buena memoria</title>
<style>body{{font:16px/1.7 system-ui,sans-serif;background:#f3f1e8;color:#294636;max-width:1000px;margin:auto;padding:35px}}h1{{font:42px Georgia}}.stats{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:16px}}article{{background:white;padding:20px;border-radius:10px}}strong{{font-size:1.15em}}article strong{{font-size:36px;display:block}}article span,small{{color:#75846d}}table{{width:100%;border-collapse:collapse}}td{{padding:9px;border-bottom:1px solid #ccd6c3}}section{{margin:35px 0}}li{{margin:12px 0}}</style>
<small>LOS LIBROS DE LA BUENA MEMORIA · INFORME LOCAL</small><h1>Atención que acompaña la compra</h1><p>Actualizado: {local_time} (hora de México). El informe se actualiza conforme se importan conversaciones.</p>
<div class="stats">{stats}</div><section><h2>Qué preguntan los clientes</h2><table>{topics}</table><p>Un mensaje puede pertenecer a más de un tema.</p></section>
<section><h2>Ciclo de vida observado</h2><ul>{stages}</ul><p>Pagos reportados por clientes: {result['payments_reported']}. Envíos mencionados como realizados: {result['shipments_reported_in_chat']}.</p></section>
<section><h2>Cómo responder con más eficacia</h2><p>Estilo observado: {esc(result['tone'])}.</p><ol>{advice}</ol></section><section><h2>Alcance y método</h2><p>{esc(result['method'])}</p><p>Las etapas son sugerencias de atención; no sustituyen la revisión del pedido y sus comprobantes.</p></section></html>'''
    (folder / 'customer_report.html').write_text(content, encoding='utf-8')
    return result
