"""Bucle de red estable para el backend local en Windows."""
import asyncio
import sys


def event_loop():
    # Proactor puede cerrar el socket de escucha tras WinError 64 en Windows.
    # Los scrapers usan Popen + to_thread y funcionan con Selector.
    return asyncio.SelectorEventLoop() if sys.platform == 'win32' else asyncio.new_event_loop()
