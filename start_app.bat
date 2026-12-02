@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist "logs" mkdir logs
if not exist "data" mkdir data

set "PYW=venv\Scripts\pythonw.exe"
set "PY=venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [ERROR] Khong tim thay venv\Scripts\python.exe
    exit /b 1
)

:: Check if already listening on port 8000
netstat -ano | findstr ":8000 " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [INFO] App dang chay tren cong 8000.
    exit /b 0
)

set "HEADLESS=0"
if /i "%~1"=="--headless" set "HEADLESS=1"
if "%HEADLESS_APP%"=="1" set "HEADLESS=1"

if "%HEADLESS%"=="1" (
    if exist "%PYW%" (
        start "" "%PYW%" -c "import subprocess, sys; subprocess.Popen([sys.executable, '-m', 'uvicorn', 'app.main:app', '--host', '0.0.0.0', '--port', '8000'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))"
    ) else (
        start "" /B "%PY%" -m uvicorn app.main:app --host 0.0.0.0 --port 8000 >nul 2>&1
    )
    exit /b 0
)

set "LAUNCHER=app_launcher.py"
if exist "app_launcher.pyc" set "LAUNCHER=app_launcher.pyc"

if exist "%PYW%" (
    start "" "%PYW%" %LAUNCHER%
) else (
    start "" /B "%PY%" %LAUNCHER%
)
exit /b 0
