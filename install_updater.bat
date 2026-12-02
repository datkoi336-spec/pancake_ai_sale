@echo off
chcp 65001 >nul
title Cai dat Silent Auto Updater - Pancake AI Sale
cd /d "%~dp0"

set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "PYW=%APP_DIR%\venv\Scripts\pythonw.exe"
set "PY=%APP_DIR%\venv\Scripts\python.exe"
set "TASK_NAME=PancakeAISale_AutoUpdater"

if not exist "%PY%" (
    echo [LOI] Khong tim thay venv\Scripts\python.exe. Hay chay run.bat truoc!
    pause
    exit /b 1
)

if not exist "logs" mkdir logs
if not exist "updates" mkdir updates
if not exist "backups" mkdir backups

echo [1/4] Khoi tao update_config.json va MACHINE_ID...
"%PY%" -c "from updater_core import load_update_config; c = load_update_config(); print('MACHINE_ID:', c['machine_id'])"
if errorlevel 1 (
    echo [LOI] Khong khoi tao duoc update_config.json!
    pause
    exit /b 1
)

echo [2/4] Dang ky Windows Task Scheduler (%TASK_NAME%)...
set "EXEC_BIN=%PYW%"
if not exist "%EXEC_BIN%" set "EXEC_BIN=%PY%"
set "UPDATER_SCRIPT=updater.py"
if exist "%APP_DIR%\updater.pyc" set "UPDATER_SCRIPT=updater.pyc"

:: Thu dang ky ONSTART (neu chay voi quyen Administrator), neu khong thi dung ONLOGON
net session >nul 2>&1
if not errorlevel 1 (
    schtasks /create /tn "%TASK_NAME%" /tr "\"%EXEC_BIN%\" \"%APP_DIR%\%UPDATER_SCRIPT%\"" /sc ONSTART /ru SYSTEM /rl HIGHEST /f >nul 2>&1
    if not errorlevel 1 (
        echo [OK] Da dang ky chay ngam khi Windows khoi dong ^(ONSTART / SYSTEM^).
        goto :start_now
    )
)

schtasks /create /tn "%TASK_NAME%" /tr "\"%EXEC_BIN%\" \"%APP_DIR%\%UPDATER_SCRIPT%\"" /sc ONLOGON /f >nul 2>&1
if errorlevel 1 (
    echo [CANH BAO] Khong the tao Task Scheduler tu dong. Thu tao Shortcut trong Startup...
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
      "$ws = New-Object -ComObject WScript.Shell; " ^
      "$s = $ws.CreateShortcut([Environment]::GetFolderPath('Startup') + '\PancakeAISale_Updater.lnk'); " ^
      "$s.TargetPath = '%EXEC_BIN%'; " ^
      "$s.Arguments = '\"%APP_DIR%\%UPDATER_SCRIPT%\"'; " ^
      "$s.WorkingDirectory = '%APP_DIR%'; " ^
      "$s.WindowStyle = 7; " ^
      "$s.Save()"
    echo [OK] Da tao Startup Shortcut chay ngam khi mo may.
) else (
    echo [OK] Da dang ky chay ngam khi dang nhap Windows ^(ONLOGON^).
)

:start_now
echo [3/4] Khoi dong Silent Auto Updater ngay bay gio...
start "" /D "%APP_DIR%" "%EXEC_BIN%" "%APP_DIR%\%UPDATER_SCRIPT%"

echo [4/4] Hoan tat!
echo Updater dang chay ngam va se tu dong kiem tra cap nhat moi 5 phut.
echo Xem log tai: %APP_DIR%\logs\updater.log
exit /b 0
