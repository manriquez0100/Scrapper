"""Local publishing loop owned by the backend lifespan."""
import asyncio
import logging
import os
from pathlib import Path
from threading import Lock

from dotenv import set_key
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool

import arepo_publisher
from arepo_requests import local, transaction
from arepo_email_trigger import configured

router = APIRouter(prefix='/arepo/pilot', dependencies=[Depends(local)])
env_file = Path(__file__).with_name('.env')
lock = Lock()
running = busy = False
failure = ''


class Switch(BaseModel):
    enabled: StrictBool


@router.get('')
def status():
    with transaction() as db:
        db.execute('CREATE TABLE IF NOT EXISTS deep_mail(id TEXT PRIMARY KEY, state TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS pilot_activity(id INTEGER PRIMARY KEY, sent REAL)')
        pending, waiting, errors = db.execute("""
            SELECT count(*), count(*) FILTER (WHERE m.id IS NULL AND r.origin='deep'),
                   count(*) FILTER (WHERE m.state IN ('failed','uncertain'))
            FROM customer_requests r LEFT JOIN deep_mail m ON m.id=r.id
            WHERE r.state='received'""").fetchone()
        last = db.execute('SELECT max(sent) FROM pilot_activity').fetchone()[0]
    enabled = os.getenv('AREPO_PILOT') == '1'
    return dict(enabled=enabled, running=running and enabled, busy=busy,
                smtp=configured(), pending=pending, waiting=waiting, errors=errors,
                last=last, failure=failure)


@router.post('')
def toggle(body: Switch):
    value = '1' if body.enabled else '0'
    with lock:
        if not set_key(str(env_file), 'AREPO_PILOT', value, quote_mode='never')[0]:
            raise HTTPException(500, 'No se pudo guardar el cambio')
        os.environ['AREPO_PILOT'] = value
    return status()


async def run(stop):
    global running, busy, failure
    running = True
    try:
        while not stop.is_set():
            if os.getenv('AREPO_PILOT') == '1':
                busy = True
                try:
                    await asyncio.to_thread(arepo_publisher.tick)
                    failure = ''
                except Exception as exc:
                    failure = type(exc).__name__
                    logging.exception('Error del publicador AREPO')
                finally:
                    busy = False
            try:
                await asyncio.wait_for(stop.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
    finally:
        running = False
