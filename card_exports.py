"""Write generated book-card PNGs to the operator's local cards directory."""
import io
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError
import requests

logger = logging.getLogger(__name__)
MEXICO_CITY = ZoneInfo('America/Mexico_City')

MAX_BYTES = 5 * 1024 * 1024
LOCAL_ORIGINS = {'http://localhost:5174', 'http://127.0.0.1:5174',
                 'http://localhost:5173', 'http://127.0.0.1:5173'}


class RecentCardsRequest(BaseModel):
    queries: list[str] = Field(min_length=1, max_length=12)


def _slug(value):
    plain = unicodedata.normalize('NFKD', str(value)).encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]+', '-', plain).strip('-')[:65] or 'libro'


def _font(size, bold=False):
    family = 'arialbd.ttf' if bold else 'arial.ttf'
    try:
        return ImageFont.truetype(family, size)
    except OSError:
        return ImageFont.load_default()


def _lines(draw, text, font, width, max_lines):
    words = str(text or '').split()
    lines, current = [], ''
    for word in words:
        candidate = f'{current} {word}'.strip()
        if current and draw.textbbox((0, 0), candidate, font=font)[2] > width:
            lines.append(current)
            current = word
            if len(lines) >= max_lines:
                break
        else:
            current = candidate
    if current and len(lines) < max_lines:
        lines.append(current)
    if len(lines) == max_lines and len(words) > sum(len(line.split()) for line in lines):
        lines[-1] = lines[-1].rstrip(' .') + '…'
    return lines


def _cover(url):
    parsed = urlparse(str(url or ''))
    host = (parsed.hostname or '').lower()
    if parsed.scheme != 'https' or not host or not any(
        host == domain or host.endswith('.' + domain)
        for domain in ('mlstatic.com', 'buscalibre.com', 'amazon.com', 'media-amazon.com',
                       'ssl-images-amazon.com', 'abebooks.com', 'shopify.com',
                       'gandhi.com.mx', 'libreriavalhalla.com', 'libreroenandanzas.com',
                       'tobeiradeoza.gal', 'patricksrarebooks.com', 'porrua.mx')
    ):
        return None
    try:
        response = requests.get(url, timeout=12, allow_redirects=False,
                                headers={'User-Agent': 'Mozilla/5.0'}, stream=True)
        if response.status_code != 200 or not response.headers.get('content-type', '').startswith('image/'):
            return None
        content = bytearray()
        for chunk in response.iter_content(65536):
            content.extend(chunk)
            if len(content) > MAX_BYTES:
                return None
        with Image.open(io.BytesIO(content)) as image:
            if min(image.size) < 120 or image.width * image.height > 20_000_000:
                return None
            return image.convert('RGB')
    except (requests.RequestException, OSError, ValueError, Image.DecompressionBombError):
        return None


def render_recent_card(book, cover, price):
    canvas = Image.new('RGB', (1080, 1500), '#f4f8f5')
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, 1080, 185), fill='#143927')
    draw.text((62, 49), 'LOS LIBROS DE LA BUENA MEMORIA', font=_font(39, True), fill='white')
    draw.text((62, 111), 'El libro que buscas, hasta tu hogar', font=_font(28), fill='#d0e7d1')
    frame = (140, 220, 940, 1040)
    draw.rounded_rectangle(frame, radius=28, fill='white')
    fitted = ImageOps.contain(cover, (750, 770), Image.Resampling.LANCZOS)
    canvas.paste(fitted, ((1080-fitted.width)//2, 245+(770-fitted.height)//2))
    title_font = _font(48, True)
    y = 1070
    for line in _lines(draw, book.get('title', ''), title_font, 950, 2):
        draw.text((62, y), line, font=title_font, fill='#143927')
        y += 59
    author = str(book.get('author') or '').strip()
    if author:
        draw.text((62, min(y+8, 1205)), ' · '.join(_lines(draw, author, _font(30), 950, 1)),
                  font=_font(30), fill='#526b5a')
    draw.text((62, 1280), f'${price:,.0f} MXN', font=_font(70, True), fill='#143927')
    draw.rectangle((0, 1410, 1080, 1500), fill='#143927')
    draw.text((62, 1434), 'Encuéntralo en nuestra librería', font=_font(30), fill='white')
    output = io.BytesIO()
    canvas.save(output, format='PNG', optimize=True)
    return output.getvalue()


def export_recent_cards(queries, cache=None, cover_loader=None):
    from catalog_cache import get_catalog_cache, normalize
    from promotions import promotional_price
    cache = cache or get_catalog_cache()
    cover_loader = cover_loader or _cover
    folder = card_directory()
    saved, existing, skipped, seen = [], [], [], set()
    for raw in queries[:12]:
        query = str(raw or '').strip()[:200]
        if not query or normalize(query) in seen:
            continue
        seen.add(normalize(query))
        try:
            candidates = cache.page(query=query, rank_titles=True)['books']
        except RuntimeError as error:
            raise HTTPException(503, str(error)) from error
        found = False
        for book in candidates:
            if book.get('availability') is False or book.get('stock') == 0:
                continue
            try:
                price = float(promotional_price(book))
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            identifier = str(book.get('id') or '')
            signature = hashlib.sha256(f'{identifier}|{price}|{book.get("imageUrl")}'.encode()).hexdigest()[:10]
            filename = f'tarjeta-{_slug(book.get("title"))}-{_slug(identifier)}-{signature}.png'
            target = folder / filename
            if target.is_file():
                existing.append(filename)
                found = True
                break
            cover = cover_loader(book.get('imageUrl'))
            if cover is None:
                continue
            folder.mkdir(parents=True, exist_ok=True)
            content = render_recent_card(book, cover, price)
            try:
                with target.open('xb') as output:
                    output.write(content)
                saved.append(filename)
            except FileExistsError:
                existing.append(filename)
            found = True
            break
        if not found:
            skipped.append(query)
    return {'saved': saved, 'existing': existing, 'skipped': skipped, 'directory': str(folder)}


def recent_queries(report):
    """Prefer the newest customer events; aggregated searches fill gaps in the sample."""
    events = sorted((row for row in (report.get('activity') or {}).get('events', [])
                     if row.get('action') in ('catalog_search', 'deep_search_requested')),
                    key=lambda row: row.get('at') or '', reverse=True)
    aggregates = sorted(report.get('searches') or [],
                        key=lambda row: row.get('lastSearchedAt') or '', reverse=True)
    from catalog_cache import normalize
    seen, queries = set(), []
    for row in [*events, *aggregates]:
        query = str(row.get('query') or '').strip()[:200]
        key = normalize(query)
        if key and key not in seen:
            seen.add(key)
            queries.append(query)
            if len(queries) == 12:
                break
    return queries


def daily_state_path():
    return card_directory() / '.daily-export.json'


def read_daily_state():
    try:
        return json.loads(daily_state_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def write_daily_state(data):
    path = daily_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    os.replace(temporary, path)


async def run_daily_export(payments, *, today=None, fetcher=None, exporter=None):
    today = today or datetime.now(MEXICO_CITY).date().isoformat()
    if read_daily_state().get('date') == today:
        return None
    if not payments.cloud_url or not payments.cloud_token:
        return None
    if fetcher is None:
        async def fetcher():
            async with httpx.AsyncClient(timeout=35) as client:
                response = await client.get(payments.cloud_url + '/admin/catalog/analytics',
                    headers={'Authorization': 'Bearer ' + payments.cloud_token})
                response.raise_for_status()
                return response.json()
    report = await fetcher()
    queries = recent_queries(report)
    if not queries:
        return None
    result = await asyncio.to_thread(exporter or export_recent_cards, queries)
    status = {'date': today, 'completedAt': datetime.now(timezone.utc).isoformat(),
              'queries': len(queries), 'saved': len(result['saved']),
              'existing': len(result['existing']), 'skipped': len(result['skipped']),
              'directory': result['directory']}
    await asyncio.to_thread(write_daily_state, status)
    return status


def install_daily_card_export(app):
    from contextlib import asynccontextmanager
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with previous(application):
            async def loop():
                while True:
                    try:
                        await run_daily_export(application.state.payments)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception('No se pudo completar la exportación diaria de tarjetas; se reintentará.')
                    await asyncio.sleep(3600)
            task = asyncio.create_task(loop())
            try:
                yield
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    app.router.lifespan_context = lifespan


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

    @router.post('/recent')
    async def download_recent(request: Request, payload: RecentCardsRequest):
        if not request.client or request.client.host not in ('127.0.0.1', '::1'):
            raise HTTPException(403, 'La exportación solo está disponible en esta PC.')
        origin = request.headers.get('origin')
        if origin and origin not in LOCAL_ORIGINS:
            raise HTTPException(403, 'Origen no autorizado para guardar tarjetas.')
        return await asyncio.to_thread(export_recent_cards, payload.queries)

    @router.get('/recent/status')
    async def recent_status(request: Request):
        if not request.client or request.client.host not in ('127.0.0.1', '::1'):
            raise HTTPException(403, 'El estado de tarjetas solo está disponible en esta PC.')
        return await asyncio.to_thread(read_daily_state)

    return router
