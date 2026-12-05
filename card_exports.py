"""Write generated book-card PNGs to the operator's local cards directory."""
import io
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from PIL import Image, UnidentifiedImageError

MAX_BYTES = 5 * 1024 * 1024
LOCAL_ORIGINS = {'http://localhost:5174', 'http://127.0.0.1:5174',
                 'http://localhost:5173', 'http://127.0.0.1:5173'}


def card_directory():
    downloads = Path.home() / 'Downloads'
    if sys.platform == 'win32':
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders') as key:
                downloads = Path(os.path.expandvars(winreg.QueryValueEx(key, '{374DE290-123F-4565-9164-39C4925E467B}')[0]))
        except OSError:
            pass
    return Path(os.getenv('BOOK_CARDS_DIR') or downloads / 'store' / 'tarjetas').expanduser().resolve()


def save_card(content, title):
    if not content or len(content) > MAX_BYTES:
        raise HTTPException(413, 'La tarjeta debe medir menos de 5 MB.')
    try:
        with Image.open(io.BytesIO(content)) as image:
            if image.format != 'PNG' or image.width * image.height > 20_000_000:
                raise HTTPException(400, 'Solo se aceptan tarjetas PNG de tamaño válido.')
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise HTTPException(400, 'La imagen PNG no es válida.')
    slug = unicodedata.normalize('NFKD', title).encode('ascii', 'ignore').decode().lower()
    slug = re.sub(r'[^a-z0-9]+', '-', slug).strip('-')[:80] or 'libro'
    filename = f'tarjeta-{slug}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid4().hex[:8]}.png'
    folder = card_directory()
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / filename
    with target.open('xb') as output:
        output.write(content)
    return {'saved': True, 'filename': filename, 'path': str(target)}


def card_exports_router():
    router = APIRouter(prefix='/catalog/cards', tags=['Tarjetas de libros'])

    @router.post('')
    async def download(request: Request, title: str = 'libro'):
        if not request.client or request.client.host not in ('127.0.0.1', '::1'):
            raise HTTPException(403, 'El guardado de tarjetas solo está disponible en esta PC.')
        origin = request.headers.get('origin')
        if origin and origin not in LOCAL_ORIGINS:
            raise HTTPException(403, 'Origen no autorizado para guardar tarjetas.')
        if request.headers.get('content-type', '').split(';')[0] != 'image/png':
            raise HTTPException(415, 'Envía una imagen PNG.')
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > MAX_BYTES:
                raise HTTPException(413, 'La tarjeta debe medir menos de 5 MB.')
        return save_card(bytes(content), title[:300])

    return router
