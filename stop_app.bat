@echo off
chcp 65001 >nul
cd /d "%~dp0"

:: Stop any process listening on port 8000
for /f "tokens=5" %%a in ('netstat -ano 2^>nul ^| findstr ":8000 " ^| findstr "LISTENING"') do (
    if not "%%a"=="0" (
        taskkill /F /T /PID %%a >nul 2>&1
    )
)

:: Stop app_launcher.py or uvicorn app.main:app belonging to this workspace
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$root = [Regex]::Escape((Get-Location).Path); " ^
  "Get-CimInstance Win32_Process | Where-Object { " ^
  "  ($_.Name -match '^pythonw?\.exe$') -and " ^
  "  ($_.CommandLine -match 'app_launcher\.py|app_launcher\.pyc|app\.main:app') " ^
  "} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1

ping -n 3 127.0.0.1 >nul
exit /b 0
