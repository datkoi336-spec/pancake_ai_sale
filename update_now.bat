@echo off
chcp 65001 >nul
title Cap nhat Pancake AI Sale
cd /d "%~dp0"

echo.
echo ====================================================
echo   KIEM TRA VA CAP NHAT PANCAKE AI SALE
echo ====================================================
echo.

set "PY_EXE="
if exist "venv\Scripts\python.exe" (
    set "PY_EXE=venv\Scripts\python.exe"
) else (
    python --version >nul 2>&1
    if not errorlevel 1 (
        set "PY_EXE=python"
    ) else (
        py -3 --version >nul 2>&1
        if not errorlevel 1 set "PY_EXE=py -3"
    )
)

if "%PY_EXE%"=="" (
    echo [LOI] Khong tim thay Python! Hay chay run.bat truoc.
    pause
    exit /b 1
)

echo [INFO] Dang kiem tra phien ban moi tren GitHub...
if exist "updater.py" (
    "%PY_EXE%" updater.py --once
) else if exist "updater.pyc" (
    "%PY_EXE%" updater.pyc --once
) else (
    echo [LOI] Khong tim thay updater.py hoac updater.pyc!
    pause
    exit /b 1
)
if errorlevel 1 (
    echo.
    echo [LOI] Cap nhat that bai! Vui long kiem tra log trong thu muc logs\
    pause
    exit /b 1
)
echo.
echo [XONG] Da kiem tra/cap nhat hoan tat.
pause
