@echo off
setlocal
cd /d "%~dp0" || goto :start_error

if not exist ".venv\Scripts\python.exe" (
    echo No se encontro el entorno de Python en Scrapper\.venv.
    echo Instala las dependencias antes de iniciar el backend.
    goto :start_error
)

powershell -NoProfile -Command "try { if ((Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:8000/health' -TimeoutSec 4).StatusCode -eq 200) { exit 0 } } catch {} ; exit 1" >nul 2>&1
if not errorlevel 1 (
    echo El backend ya esta funcionando en http://127.0.0.1:8000
    echo No es necesario abrir otra instancia.
    pause
    exit /b 0
)

powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>&1
if not errorlevel 1 (
    echo El puerto 8000 esta ocupado, pero el backend no responde.
    echo Cierra la otra instancia o revisa su ventana antes de reintentar.
    goto :start_error
)

echo Iniciando backend en http://127.0.0.1:8000
".venv\Scripts\python.exe" -m uvicorn main:app --loop server_runtime:event_loop --host 127.0.0.1 --port 8000
set "backend_exit=%errorlevel%"
echo.
echo El backend se detuvo. Codigo de salida: %backend_exit%
pause
exit /b %backend_exit%

:start_error
echo.
pause
exit /b 1
