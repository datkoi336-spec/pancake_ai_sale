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
"%PY_EXE%" updater.py --once
echo.
echo [XONG] Da kiem tra/cap nhat hoan tat.
pause
