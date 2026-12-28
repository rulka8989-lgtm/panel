@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "SSHOPTS=-o StrictHostKeyChecking=accept-new -o ConnectTimeout=20"
if not exist "panel.cfg" (
  echo Нет panel.cfg — панель ещё не настроена.
  pause
  exit /b 1
)
for /f "usebackq tokens=1,2 delims==" %%a in ("panel.cfg") do set "%%a=%%b"
ssh %SSHOPTS% -p %SRV_PORT% %SRV_USER%@%SRV_HOST% "cd %REMOTE_DIR% && sh server_stop.sh"
echo Панель на сервере остановлена.
pause
