@echo off
chcp 65001 >nul
title Pancake AI Sale - Run Tests

cd /d "%~dp0"

if not exist "venv" (
    echo [LỖI] Chưa cài đặt. Hãy chạy run.bat trước!
    pause
    exit /b 1
)

call venv\Scripts\activate.bat

echo.
echo ════════════════════════════════════════════════
echo  🧪 CHẠY KIỂM THỬ PANCAKE AI SALE
echo ════════════════════════════════════════════════
echo.

python -m pytest tests/ -v --tb=short --no-header -rN 2>&1

echo.
echo Kiểm thử hoàn tất. Nhấn phím bất kỳ để thoát...
pause >nul
