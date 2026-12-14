@echo off
echo Starting ML Platform FastAPI Backend...
if exist ".venv\Scripts\python.exe" (
    set "PYTHON_BIN=.venv\Scripts\python.exe"
) else (
    set "PYTHON_BIN=python"
)
if "%HOST%"=="" set "HOST=127.0.0.1"
"%PYTHON_BIN%" -m uvicorn app.main:app --reload --host %HOST% --port 8000
pause
