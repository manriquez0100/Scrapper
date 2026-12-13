@echo off
cd /d "%~dp0"
call ".venv\Scripts\activate.bat"
python -m uvicorn main:app --loop server_runtime:event_loop --host 127.0.0.1 --port 8000
