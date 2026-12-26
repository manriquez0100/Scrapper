"""Temporary local entry point while an older seller backend is still running."""
import asyncio
from urllib.error import HTTPError
from urllib.request import urlopen

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from manual_catalog import manual_catalog_router


PATH = '/catalog/import/manual'
ORIGINS = {f'http://{host}:{port}' for host in ('localhost', '127.0.0.1')
           for port in (5173, 5175)}


def legacy_backend():
    """A GET on a POST-only endpoint gives 405 once the new router is loaded."""
    try:
        with urlopen('http://127.0.0.1:8000' + PATH, timeout=4):
            return False
    except HTTPError as error:
        with error:
            return error.code == 404
    except OSError:
        return False


def create_app(persist):
    app = FastAPI(openapi_url=None)

    @app.middleware('http')
    async def local_only(request: Request, call_next):
        if request.headers.get('origin') not in ORIGINS:
            return Response(status_code=403)
        if request.method == 'POST' and request.headers.get('content-type') != 'application/json':
            return Response(status_code=415)
        return await call_next(request)

    app.add_middleware(CORSMiddleware, allow_origins=sorted(ORIGINS),
                       allow_methods=['GET', 'POST'], allow_headers=['Content-Type'])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1'])
    app.include_router(manual_catalog_router(persist))

    @app.get('/ready')
    def ready():
        return {'service': 'lbm-manual-catalog'}

    return app


async def serve():
    if not await asyncio.to_thread(legacy_backend):
        return
    load_dotenv()
    from firestore_catalog import catalog_writer, persist_catalog_books
    if not catalog_writer.enabled or catalog_writer.db is None:
        raise RuntimeError('Firebase no está disponible.')
    app = create_app(persist_catalog_books)
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=8017, access_log=False))

    async def monitor():
        missing = 0
        while not server.should_exit:
            await asyncio.sleep(30)
            missing = 0 if await asyncio.to_thread(legacy_backend) else missing + 1
            if missing >= 2:
                server.should_exit = True

    watcher = asyncio.create_task(monitor())
    try:
        await server.serve()
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


if __name__ == '__main__':
    asyncio.run(serve())
