@echo off
setlocal
cd /d "%~dp0"
echo Verificando credenciales de produccion y tienda publicada...
".venv\Scripts\python.exe" check_mercadopago.py --production --frontend --enable
if errorlevel 1 (
  echo No se habilitaron cobros. Corrige los pendientes indicados arriba.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m uvicorn main:app --loop server_runtime:event_loop --host 127.0.0.1 --port 8000
