"""Email notification for a newly observed Messenger message. No message text is sent."""
import os
import smtplib
import ssl
from email.message import EmailMessage


def configured():
    keys = ('AREPO_EMAIL_TO', 'AREPO_SMTP_HOST', 'AREPO_SMTP_USER',
            'AREPO_SMTP_PASSWORD', 'AREPO_EMAIL_FROM')
    return os.getenv('AREPO_EMAIL_ENABLED', 'false').lower() == 'true' and all(os.getenv(key) for key in keys)


def send_trigger(event):
    if not configured():
        return False
    message = EmailMessage()
    message['From'] = os.environ['AREPO_EMAIL_FROM']
    message['To'] = os.environ['AREPO_EMAIL_TO']
    message['Subject'] = f"AREPO | Nuevo mensaje de Meta | {event['id'][-16:]}"
    history = '\n'.join(f"{item['role']}: {item['content'][:1500]}" for item in event['messages'][-10:])
    message.set_content(f"Cliente: {event['name']}\nID: {event['thread_id']}\n"
                        f"Conversación: {event['url']}\nEvento: {event['id']}\n\n"
                        f"Mensajes recientes, del más antiguo al más nuevo:\n{history}\n\n"
                        "Revisa el estado de la cotización y la conversación antes de responder.\n")
    host = os.environ['AREPO_SMTP_HOST']
    port = int(os.getenv('AREPO_SMTP_PORT', '587'))
    mode = os.getenv('AREPO_SMTP_SECURITY', 'starttls').lower()
    context = ssl.create_default_context()
    if mode == 'ssl':
        client = smtplib.SMTP_SSL(host, port, timeout=20, context=context)
    elif mode == 'starttls':
        client = smtplib.SMTP(host, port, timeout=20)
    else:
        raise ValueError('AREPO_SMTP_SECURITY debe ser ssl o starttls')
    with client:
        if mode == 'starttls':
            client.starttls(context=context)
        client.login(os.environ['AREPO_SMTP_USER'], os.environ['AREPO_SMTP_PASSWORD'])
        client.send_message(message)
    return True
