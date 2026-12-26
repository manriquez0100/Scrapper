"""Move signed Meta webhook events from Firestore into the local sales workflow."""
import asyncio
import logging
import os
from datetime import datetime, timezone

from scrappers.meta_inbox import PAGE_ID


log = logging.getLogger(__name__)


def _pending(db, limit=40):
    return list(db.collection('meta_webhook_events').where('status', '==', 'pending').limit(limit).stream())


async def sync_once(db, ingest, load, page_id=PAGE_ID):
    """Import once and acknowledge only after the local conversation is durable."""
    documents = await asyncio.to_thread(_pending, db)
    imported = 0
    for document in sorted(documents, key=lambda item: item.to_dict().get('sentAt', '')):
        event = document.to_dict()
        if event.get('pageId') != page_id or not event.get('psid') or not event.get('messageId'):
            log.warning('Invalid Meta webhook event %s needs review', document.id)
            continue
        key = f"meta:{page_id}:{event['psid']}"
        data = await load()
        existing = data.get('clients', {}).get(key, {})
        name = existing.get('name') or f"Cliente de Messenger {str(event['psid'])[-4:]}"
        url = (f'https://business.facebook.com/latest/inbox/all/?asset_id={page_id}'
               f'&mailbox_id={page_id}&selected_item_id={event["psid"]}&thread_type=FB_MESSAGE')
        snapshot = {'thread_id': str(event['psid']), 'page_id': page_id,
                    'name': name, 'profile_url': '', 'url': url,
                    'observed_at': event.get('sentAt'),
                    'messages': [{'id': event['messageId'], 'role': 'user', 'content': event.get('text') or '[Adjunto: revisar en Meta]'}]}
        await ingest(snapshot)
        await asyncio.to_thread(document.reference.update, {
            'status': 'processed', 'processedAt': datetime.now(timezone.utc),
        })
        imported += 1
    return imported


async def sync_forever(db, ingest, load):
    interval = max(5.0, float(os.getenv('META_WEBHOOK_POLL_SECONDS', '30')))
    while True:
        try:
            count = await sync_once(db, ingest, load)
            await asyncio.sleep(1 if count else interval)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('Could not import Meta webhook events; retrying')
            await asyncio.sleep(interval)
