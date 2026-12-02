@echo off
chcp 65001 >nul
title Pancake AI Sale System

cd /d "%~dp0"

echo.
echo ====================================================
echo   PANCAKE AI SALE v1.0.0
echo ====================================================
echo.

if exist "venv\Scripts\python.exe" (
    venv\Scripts\python.exe -c "import sys" >nul 2>&1
    if errorlevel 1 (
        echo [INFO] Phat hien venv tu may cu khong tuong thich. Dang tao lai venv...
        rmdir /s /q venv
    )
)

if not exist "venv\Scripts\python.exe" (
    set "PY_CMD=python"
    python --version >nul 2>&1
    if errorlevel 1 (
        py -3 --version >nul 2>&1
        if errorlevel 1 (
            echo [LOI] Khong tim thay Python! Hay cai Python 3.11/3.12 va tick "Add Python to PATH".
            pause
            exit /b 1
        )
        set "PY_CMD=py -3"
    )
    echo [INFO] Dang tao moi truong ao venv...
    %PY_CMD% -m venv venv
    if errorlevel 1 (
        echo [LOI] Khong tao duoc venv!
        pause
        exit /b 1
    )
)

call venv\Scripts\activate.bat
if errorlevel 1 (
    echo [LOI] Khong kich hoat duoc venv!
    pause
    exit /b 1
)

venv\Scripts\python.exe -c "import uvicorn, openpyxl, multipart, cryptography" >nul 2>&1
if errorlevel 1 (
    echo [INFO] Dang cai dat thu vien tu requirements.txt...
    venv\Scripts\python.exe -m pip install --upgrade pip
    venv\Scripts\python.exe -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [LOI] Cai dat thu vien that bai! Kiem tra ket noi mang.
        pause
        exit /b 1
    )
)

if not exist ".env" (
    if exist ".env.example" (
        copy .env.example .env >nul
        echo [INFO] Da tao file .env tu .env.example. Vui long cau hinh .env!
        pause
        exit /b 1
    )
)

if not exist "logs" mkdir logs
if not exist "data" mkdir data

for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8000 " ^| findstr "LISTENING"') do (
    echo [INFO] Dang tat tien trinh cu tren cong 8000 ^(PID %%a^)...
    taskkill /F /PID %%a >nul 2>&1
)

echo.
echo ====================================================
echo   Dang mo Pancake AI Sale App...
echo ====================================================
echo.

set "LAUNCHER=app_launcher.py"
if exist "app_launcher.pyc" set "LAUNCHER=app_launcher.pyc"

if exist "venv\Scripts\pythonw.exe" (
    start "" "venv\Scripts\pythonw.exe" %LAUNCHER%
) else (
    start "" "venv\Scripts\python.exe" %LAUNCHER%
)
exit /b 0
